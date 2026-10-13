"""ledger_import node (P4) — parse → account mapping HITL → ledger →
report → confirm-gated actions, non-chunked path.

The LLM is only needed for unknown-schema column mapping — mocked at the
node's import site. wechat_pay files parse deterministically with no LLM.
"""

import json
import re
from datetime import date, datetime
from decimal import Decimal

import pytest
from openpyxl import Workbook

import app.agent.graphs.nodes.ledger_import as li_mod
from app.agent.graphs.nodes.ledger_import import import_ledger_node
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.ledger import Ledger
from app.models.transaction import Transaction

UID = 1

WECHAT_HEADER = ["交易时间", "交易类型", "交易对方", "商品", "收/支",
                 "金额(元)", "支付方式", "当前状态", "交易单号", "商户单号", "备注"]

# serial 46300.5 == 2026-10-05T12:00, 46296.5 == 2026-10-01T12:00,
# 46268.5 == 2026-09-03T12:00, 46237.5 == 2026-08-03T12:00
CARD = [46300.5, "商户消费", "株式会社ＮＡＡ", "CHANEL", "支出", 906.96,
        "招商银行储蓄卡(7211)", "支付成功", "4200003225202610017", "/", "/"]
WALLET_INCOME = [46296.5, "转账", "唐敏 (饭)", "转账备注:微信转账", "收入", 1200,
                 "/", "已存入零钱", "1000050001202610010", "/", "/"]
NEUTRAL = [46300.49, "转入零钱通-来自零钱", "/", "/", "/", 1207.67,
           "零钱通", "支付成功", "4500000436202610056", "/", "/"]
MATCHED = [46268.5, "商户消费", "永辉超市", "买菜", "支出", 68.12,
           "零钱", "支付成功", "4200003225202610099", "/", "/"]

_ACCOUNTS_MADE = ["招行", "招行二", "零钱", "零钱通", "WeChat Pay HK", "WechatHK", "现金钱包", "现金包", "招商银行储蓄卡", "不计入账户", "八达通 w", "日元现金"]
_LEDGERS_MADE = ["第二人民币本", "旅行", "人民币日常", "人民币贷款", "港币本", "日常"]


@pytest.fixture(autouse=True)
def upload_dir(tmp_path, monkeypatch):
    # path validation happens in parse_statement_node before the routing;
    # the node itself reads state["file_path"] directly
    return tmp_path


_CATS_MADE = ["餐饮", "其它", "利息"]


@pytest.fixture()
def clean_db():
    yield
    from app.models.category import Category
    db = SessionLocal()
    try:
        db.query(Category).filter(Category.user_id == UID,
                                  Category.name.in_(_CATS_MADE)).delete(synchronize_session=False)
        test_ledger = db.query(Ledger).filter(Ledger.owner_id == UID,
                                              Ledger.name == "TestLedger").first()
        if test_ledger is not None:
            test_ledger.aliases = None   # un-persist ledger-map answers from this test
        db.commit()
    finally:
        db.close()
    db = SessionLocal()
    try:
        db.query(Transaction).filter(Transaction.user_id == UID).filter(
            Transaction.notes.like("导入对账补记%")).delete(synchronize_session=False)
        db.query(Transaction).filter(Transaction.user_id == UID).filter(
            Transaction.merchant.in_(["株式会社ＮＡＡ", "唐敏 (饭)", "永辉超市", "AMZN"])).delete(
            synchronize_session=False)
        db.query(Account).filter(Account.user_id == UID,
                                 Account.name.in_(_ACCOUNTS_MADE)).delete(synchronize_session=False)
        db.query(Ledger).filter(Ledger.owner_id == UID,
                                Ledger.name.in_(_LEDGERS_MADE)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _mk_account(name, atype=AccountType.bank, currency="CNY", number=None,
                aliases=None, off_book=False):
    db = SessionLocal()
    try:
        acc = Account(user_id=UID, name=name, type=atype, default_currency=currency,
                      number=number, aliases=aliases, off_book=off_book)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _mk_txn(account_id, amount, date_str, merchant, currency="CNY", type_="expense",
            ledger_id=1):
    db = SessionLocal()
    try:
        tx = Transaction(
            user_id=UID, ledger_id=ledger_id, account_id=account_id, type=type_,
            original_amount=amount, currency=currency, base_amount=amount,
            base_currency=currency, merchant=merchant, title=merchant,
            txn_date=datetime.fromisoformat(date_str),
        )
        db.add(tx)
        db.commit()
        return tx.id
    finally:
        db.close()


def _wechat_file(tmp_path, rows, name="wx.xlsx"):
    wb = Workbook()
    ws = wb.active
    ws.append(["微信支付账单明细"])
    ws.append(["微信昵称：[t]"])
    ws.append(["----------------------微信支付账单明细列表--------------------"])
    ws.append(WECHAT_HEADER)
    for row in rows:
        ws.append(row)
    p = tmp_path / name
    wb.save(p)
    return str(p)


def _state(path, text="", **kw):
    return {"file_path": path, "text": text, "user_id": UID, **kw}


def _resume(path, parked, text, asked=2):
    st = _state(path, text=text)
    st.update({"asked_count": asked, "hitl_data": dict(parked),
               "pending_question": "上一条追问"})
    return st


async def _run(path, text="", **kw):
    return await import_ledger_node(_state(path, text=text, **kw))


async def _settle_ledger(path, r, name="TestLedger"):
    """User rule: WeChat bills always ask which ledger — answer it and
    return whatever comes next (usually the report)."""
    if "记到哪个账本" in (r.get("pending_interrupt_reason") or ""):
        r = await import_ledger_node(_resume(path, r["preliminary_data"], name))
    return r


# ── happy path ─────────────────────────────────────────────────────────

async def test_wechat_full_flow_record_and_report(clean_db, tmp_path):
    acc_card = _mk_account("招行", number="6225 0000 0000 7211")
    acc_wallet = _mk_account("零钱", atype=AccountType.wechat)
    _mk_account("零钱通", atype=AccountType.wechat)
    _mk_txn(acc_wallet, Decimal("68.12"), "2026-09-03T12:00:00", "永辉超市")
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL, MATCHED])

    r = await _settle_ledger(path, await _run(path))

    # report: matched 1, missing 2 (both labels auto-resolved), neutral 1
    assert "已记录 1 笔" in r["pending_interrupt_reason"]
    assert "疑似漏记 2 笔" in r["pending_interrupt_reason"]
    assert "中性交易 1 笔" in r["pending_interrupt_reason"]
    assert "零钱→零钱（自动）" in r["pending_interrupt_reason"]
    assert "招商银行储蓄卡(7211)→招行（自动）" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    assert parked["stage"] == "import_actions" and len(parked["missing"]) == 2

    done = await import_ledger_node(_resume(path, parked, "全部补记"))
    assert "已补记 2 笔" in done["reply"] and "完成" in done["reply"]

    db = SessionLocal()
    try:
        txns = db.query(Transaction).filter(Transaction.user_id == UID,
                                            Transaction.notes.like("导入对账补记%")).all()
        by_merchant = {t.merchant: t for t in txns}
        card_tx = by_merchant["株式会社ＮＡＡ"]
        assert card_tx.account_id == acc_card
        assert card_tx.ledger_id == 1                      # TestLedger (CNY, unique)
        assert card_tx.category_id is None                 # P5 maps categories
        assert card_tx.txn_date == datetime(2026, 10, 5, 4, 0)    # HK 12:00 wall clock as naive UTC
        assert card_tx.title == "CHANEL"
        assert "单号尾02610017" in card_tx.notes
        assert card_tx.original_amount == Decimal("906.96")
        assert by_merchant["唐敏 (饭)"].account_id == acc_wallet
        assert by_merchant["唐敏 (饭)"].type == "income"
    finally:
        db.close()


async def test_month_action_records_only_that_month(clean_db, tmp_path):
    _mk_account("零钱", atype=AccountType.wechat)
    _mk_account("招行", number="00007211")
    aug = [46237.5, "商户消费", "八月店", "东西", "支出", 30.0,
           "零钱", "支付成功", "4200003225202610088", "/", "/"]
    path = _wechat_file(tmp_path, [CARD, aug])
    r = await _settle_ledger(path, await _run(path))
    parked = r["preliminary_data"]
    months = {m["date"][:7] for m in parked["missing"]}
    assert months == {"2026-08", "2026-10"}

    done = await import_ledger_node(_resume(path, parked, "补2026-08"))
    out = done.get("reply") or done["pending_interrupt_reason"]   # re-park when items remain
    assert "已补记 1 笔" in out and "八月店" in out

    db = SessionLocal()
    try:
        rec = db.query(Transaction).filter(Transaction.user_id == UID,
                                           Transaction.merchant == "八月店").one()
        assert rec.txn_date.date() == date(2026, 8, 3)
        assert db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == "株式会社ＮＡＡ").count() == 0
    finally:
        db.close()


async def test_report_pages_missing_details(clean_db, tmp_path, monkeypatch):
    # 5 missing, page size 2 → 3 pages; page 1 shows global 1-2 + nav footer.
    # Replaces the old cap-then-summarize rendering（chat 994 的尾部黑箱）
    monkeypatch.setattr(li_mod.agent_settings, "import_page_size", 2)
    _mk_account("零钱", atype=AccountType.wechat)
    rows = [[46300.5 - i * 0.1, "商户消费", f"店{i}", "东西", "支出", 10.0 + i,
             "零钱", "支付成功", f"42000032252026100{i:02d}", "/", "/"]
            for i in range(5)]
    path = _wechat_file(tmp_path, rows)
    r = await _settle_ledger(path, await _run(path))
    reason = r["pending_interrupt_reason"]
    assert "疑似漏记 5 笔（序号 1-5）· 第 1/3 页：" in reason
    assert "  1. 10-05 店0" in reason and "  2. 10-05 店1" in reason
    assert "店2" not in reason                      # later pages stay invisible
    assert "「下页」看 3-4" in reason
    assert "…其余" not in reason                    # tail is no longer a dead end
    assert "本页全补" in reason                      # footer advertises it
    parked = r["preliminary_data"]
    assert parked["page"] == 1 and len(parked["missing"]) == 5
    assert [o["value"] for o in r["interrupt_payload"]["options"]] == \
        ["本页全补", "下页", "全部补记", "忽略"]


async def test_page_navigation_walks_pages(clean_db, tmp_path, monkeypatch):
    monkeypatch.setattr(li_mod.agent_settings, "import_page_size", 2)
    _mk_account("零钱", atype=AccountType.wechat)
    rows = [[46300.5 - i * 0.1, "商户消费", f"店{i}", "东西", "支出", 10.0 + i,
             "零钱", "支付成功", f"42000032252026100{i:02d}", "/", "/"]
            for i in range(5)]
    path = _wechat_file(tmp_path, rows)
    r = await _settle_ledger(path, await _run(path))
    parked = r["preliminary_data"]

    r2 = await import_ledger_node(_resume(path, parked, "下页"))
    reason2 = r2["pending_interrupt_reason"]
    assert "第 2/3 页" in reason2
    assert "  3. 10-05 店2" in reason2 and "  4. 10-05 店3" in reason2
    assert "店4" not in reason2 and "店0" not in reason2
    assert r2["preliminary_data"]["page"] == 2
    assert r2["asked_count"] == 2           # navigation is not an ask round

    r3 = await import_ledger_node(_resume(path, r2["preliminary_data"], "上页"))
    assert "第 1/3 页" in r3["pending_interrupt_reason"]
    assert "店0" in r3["pending_interrupt_reason"]

    r4 = await import_ledger_node(_resume(path, parked, "第3页"))
    assert "  5. 10-05 店4" in r4["pending_interrupt_reason"]
    assert r4["preliminary_data"]["page"] == 3

    # over-jump clamps; a no-op step notes instead of paging
    r5 = await import_ledger_node(_resume(path, parked, "第99页"))
    assert "只有 3 页——已显示第 3 页" in r5["pending_interrupt_reason"]
    r6 = await import_ledger_node(_resume(path, r4["preliminary_data"], "下页"))
    assert "只有 3 页——已显示第 3 页" in r6["pending_interrupt_reason"]
    r7 = await import_ledger_node(_resume(path, parked, "上页"))
    assert "已在第 1/3 页" in r7["pending_interrupt_reason"]


async def test_this_page_record_expands_to_page_range(clean_db, tmp_path, monkeypatch):
    monkeypatch.setattr(li_mod.agent_settings, "import_page_size", 2)
    _mk_account("零钱", atype=AccountType.wechat)
    rows = [[46300.5 - i * 0.1, "商户消费", f"店{i}", "东西", "支出", 10.0 + i,
             "零钱", "支付成功", f"42000032252026100{i:02d}", "/", "/"]
            for i in range(5)]
    path = _wechat_file(tmp_path, rows)
    r = await _settle_ledger(path, await _run(path))
    parked = r["preliminary_data"]

    r2 = await import_ledger_node(_resume(path, parked, "下页"))   # page 2 → 店2/店3
    r3 = await import_ledger_node(_resume(path, r2["preliminary_data"], "本页全补"))
    reason3 = r3["pending_interrupt_reason"]
    assert "已补记 2 笔" in reason3
    assert "剩余可操作：漏记 3 笔" in reason3
    assert "第 2/2 页" in reason3                      # clamped page of the remainder

    db = SessionLocal()
    try:
        names = {t.merchant for t in db.query(Transaction).filter(
            Transaction.user_id == UID,
            Transaction.notes.like("导入对账补记%")).all()}
        assert names == {"店2", "店3"}                 # exactly the page's entries
    finally:
        db.close()


async def test_record_missing_stores_wall_clock_as_naive_utc(clean_db):
    """Regression: source bills carry the device's local wall clock; storing
    it verbatim made the frontend (naive-UTC + local render) show evening
    entries on the next day."""
    from app.schemas.transaction import to_storage_utc
    assert to_storage_utc(datetime(2026, 9, 25, 20, 30, 46), "Asia/Hong_Kong") \
        == datetime(2026, 9, 25, 12, 30, 46)
    assert to_storage_utc(datetime(2026, 9, 25, 0, 30), "Asia/Hong_Kong") \
        == datetime(2026, 9, 24, 16, 30)
    assert to_storage_utc(datetime(2026, 9, 25), "Asia/Hong_Kong") \
        == datetime(2026, 9, 25)     # date-only passes through
    assert to_storage_utc(None, "Asia/Hong_Kong") is None
    aware = datetime.fromisoformat("2026-09-25T20:30:46+08:00")
    assert to_storage_utc(aware, "UTC") == datetime(2026, 9, 25, 12, 30, 46)

    acc = _mk_account("八达通 w")
    item = {"amount": "17.1", "type": "expense", "currency": "HKD",
            "ledger_currency": "HKD", "txn_dt": "2026-09-25T20:30:46",
            "merchant": "八达通", "account_id": acc, "ledger_id": 1}
    db = SessionLocal()
    try:
        tx = li_mod._record_missing(db, item, UID)
        assert tx.txn_date == datetime(2026, 9, 25, 12, 30, 46)
    finally:
        db.close()


async def test_record_missing_unmapped_category_becomes_title(clean_db):
    """Regression: the missing-list label falls back to the source category
    (「AA还款」 on a 分类-only income row), but the recorded transaction
    dropped it — 原分类不映射 → 记入标题；标题被占用时记入 notes。"""
    acc = _mk_account("零钱")
    base = {"amount": "88", "type": "income", "currency": "CNY",
            "ledger_currency": "CNY", "txn_dt": "2026-09-08T12:00:00",
            "category": "AA还款", "account_id": acc, "ledger_id": 1}
    db = SessionLocal()
    try:
        # 分类-only row: the unmapped category becomes the title
        tx = li_mod._record_missing(db, dict(base), UID, category_map={"AA还款": None})
        assert tx.title == "AA还款" and tx.category_id is None
        assert "原分类" not in tx.notes
        # title slot taken by 备注 → the unmapped category rides in notes
        tx2 = li_mod._record_missing(db, dict(base, notes="聚餐分摊"),
                                     UID, category_map={"AA还款": None})
        assert tx2.title == "聚餐分摊" and "原分类: AA还款" in tx2.notes
        # mapped contrast: the source category lands in category_id + notes
        # 原分类, never the title
        cat = _mk_category("其它")
        tx3 = li_mod._record_missing(db, dict(base, category_target_name="其它"),
                                     UID, category_map={"AA还款": cat})
        assert tx3.title == "导入补记" and tx3.category_id == cat
        assert "原分类: AA还款" in tx3.notes
    finally:
        db.close()


# ── account mapping HITL ───────────────────────────────────────────────

async def test_last4_multi_hit_asks_then_alias_persists(clean_db, tmp_path):
    a1 = _mk_account("招行", number="00007211")
    _mk_account("招行二", number="11117211")
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "招商银行储蓄卡(7211)" in ask and "尾号都是" in ask

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], f"1=招行")))
    assert "招商银行储蓄卡(7211)→招行（映射）" in done["pending_interrupt_reason"]
    assert "漏记 1 笔" in done["pending_interrupt_reason"]

    db = SessionLocal()
    try:
        acc = db.get(Account, a1)
        assert "招商银行储蓄卡(7211)" in (acc.aliases or [])
    finally:
        db.close()

    # re-import the same file: alias + number ambiguity resolved silently
    # (the WeChat ledger ask may still fire — that's the always-ask rule)
    again = await _run(_wechat_file(tmp_path, [CARD], name="wx2.xlsx"))
    assert "还没对上" not in (again.get("pending_interrupt_reason") or "")


async def test_create_wallet_and_skip(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [WALLET_INCOME, NEUTRAL])
    r = await _run(path)
    assert "还没对上" in r["pending_interrupt_reason"]      # account ask (零钱+零钱通)

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "1=新建 2=跳过")))
    report = done["pending_interrupt_reason"]
    assert "零钱→零钱（新建 CNY）" in report
    assert "已跳过账户" in report

    db = SessionLocal()
    try:
        wallet = db.query(Account).filter(Account.user_id == UID, Account.name == "零钱").one()
        assert wallet.type == AccountType.wechat
        assert "零钱" in (wallet.aliases or [])
        # skipped 零钱通 label → its neutral row untouched, income listed 未核对?
        # WALLET_INCOME got 零钱 label (created) so recordable; neutral was 零钱通 (skipped)
    finally:
        db.close()

    parked = done["preliminary_data"]
    final = await import_ledger_node(_resume(path, parked, "1"))
    assert "已补记 1 笔" in final["reply"]


def test_parse_indexed_answers_range_forms():
    a, bad = li_mod._parse_indexed_answers("1=新建 2-6=跳过")
    assert a == {1: "新建", **{i: "跳过" for i in range(2, 7)}}
    assert bad == []
    a, bad = li_mod._parse_indexed_answers("3～1=新建，7=招行")     # reversed + wave
    assert a == {1: "新建", 2: "新建", 3: "新建", 7: "招行"}
    assert bad == []
    a, bad = li_mod._parse_indexed_answers("2至6=跳过")
    assert a == {i: "跳过" for i in range(2, 7)}
    a, bad = li_mod._parse_indexed_answers("1=WeChat-Pay")      # dash in value
    assert a == {1: "WeChat-Pay"} and bad == []
    a, bad = li_mod._parse_indexed_answers("1-5000=跳过 随便")    # absurd span
    assert a == {} and bad == ["1-5000=跳过", "随便"]


def test_parse_indexed_answers_spaced_separators():
    # regression (chat 2026-10-13 msg 989): whitespace around '=' split every
    # token ("22", "=", "奖金") so the whole answer landed in the bad list and,
    # one layer up, the shape check fell to the pending gate which dropped
    # the walk entirely
    a, bad = li_mod._parse_indexed_answers("2=银行利息，22 = 奖金 ，8=生活")
    assert a == {2: "银行利息", 22: "奖金", 8: "生活"} and bad == []
    a, bad = li_mod._parse_indexed_answers("10=新建 : USD")
    assert a == {10: "新建:USD"} and bad == []


async def test_account_range_answer_creates_and_skips(clean_db, tmp_path):
    """「1=新建 2-6=跳过」— the range must expand: the skipped tail used
    to be silently dropped and re-asked (regression, chat 2026-10-12)."""
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)
    assert "还没对上" in r["pending_interrupt_reason"]      # 7211 card + 零钱 + 零钱通

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "1=新建 2-3=跳过")))
    report = done["pending_interrupt_reason"]
    assert "还没对上" not in report                # one round settles all three
    assert "招商银行储蓄卡（新建 CNY）" in report
    assert "已跳过账户" in report and "零钱、零钱通" in report

    final = await import_ledger_node(_resume(path, done["preliminary_data"], "1"))
    assert "已补记 1 笔" in final["reply"]         # only the card row is recordable


def test_create_currency_from_answer():
    f = li_mod._create_currency_from_answer
    assert f("新建", "CNY") == ("CNY", None)
    assert f("新建(不计入)", "HKD") == ("HKD", None)
    assert f("新建:USD", "CNY") == ("USD", None)
    assert f("新建：usd", "CNY") == ("USD", None)
    assert f("新建(港币)", "CNY") == ("HKD", None)
    assert f("新建:HK$", "CNY") == ("HKD", None)
    assert f("新建:USD(不计入)", "CNY") == ("USD", None)
    assert f("新建(不计入):日元", "CNY") == ("JPY", None)
    assert f("新建美元", "CNY") == ("USD", None)      # bare word-list hit honored
    assert f("新建账户", "CNY") == ("CNY", None)      # bare junk → suggested default
    cur, err = f("新建:火星币", "CNY")
    assert cur is None and "火星币" in err            # explicit word must resolve
    cur, err = f("新建:火星币(不计入)", "CNY")      # trailing flag must not mask
    assert cur is None and "火星币" in err            # the separator form


async def test_create_account_currency_per_label_mode(clean_db, tmp_path, monkeypatch):
    """Regression: 新建 used to take the FILE's dominant currency — in a
    multi-currency export 八达通 w (all-HKD rows) got created as CNY. The
    suggestion is now the label's own mode, shown in the ask for confirming."""
    _mk_category("餐饮")   # passthrough: no category round
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,,港币,午饭\n"
        "2026-09-26 08:00:00,12.5,支出,餐饮,现金包,,人民币,早饭\n"
        "2026-09-26 12:00:00,30.0,支出,餐饮,现金包,,人民币,午饭\n"
    )
    p = tmp_path / "multi.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "八达通 w —— 1 笔（没有同名账户；新建币种：HKD）" in ask   # label mode, not file mode
    assert "现金包 —— 2 笔（没有同名账户；新建币种：CNY）" in ask

    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=新建 2=跳过"))
    if "记到哪个账本" in (r.get("pending_interrupt_reason") or ""):
        r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "TestLedger"))
    report = r.get("pending_interrupt_reason") or r.get("reply", "")
    assert "八达通 w→八达通 w（新建 HKD）" in report
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.user_id == UID,
                                       Account.name == "八达通 w").one()
        assert acc.default_currency == "HKD"
    finally:
        db.close()


async def test_create_account_currency_override_and_bad_word(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    assert "招商银行储蓄卡(7211) —— 1 笔（没有尾号匹配的账户；新建币种：CNY）" \
        in r["pending_interrupt_reason"]

    # explicit but unrecognized currency → named error, re-ask, nothing created
    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "1=新建:火星币"))
    assert "❌" in r2["pending_interrupt_reason"] and "火星币" in r2["pending_interrupt_reason"]
    db = SessionLocal()
    try:
        assert db.query(Account).filter(Account.user_id == UID,
                                        Account.name == "招商银行储蓄卡").count() == 0
    finally:
        db.close()

    # override syntax lands on the account
    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r2["preliminary_data"], "1=新建:USD")))
    assert "招商银行储蓄卡（新建 USD）" in done["pending_interrupt_reason"]
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.user_id == UID,
                                       Account.name == "招商银行储蓄卡").one()
        assert acc.default_currency == "USD"
    finally:
        db.close()


def test_validated_norm_answers_filters():
    assert li_mod._validated_norm_answers(
        json.dumps({"0": "跳过", "4": "新建", "2": "跳过", "1": "  ", "3": 7}), 3
    ) == {2: "跳过"}
    assert li_mod._validated_norm_answers("不是 JSON", 3) == {}
    assert li_mod._validated_norm_answers('["跳过"]', 3) == {}
    assert li_mod._validated_norm_answers('{"1": "跳过"}', 3) == {1: "跳过"}


async def test_account_free_text_llm_normalization(clean_db, tmp_path, monkeypatch):
    """「除了1都跳过」— regex can't parse it; one LLM pass fills 2/3 and
    the unanswered item survives as a narrowed re-ask."""
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)
    assert "有 3 个支付账户还没对上" in r["pending_interrupt_reason"]

    monkeypatch.setattr(li_mod, "get_text_llm", _norm_llm({"2": "跳过", "3": "跳过"}))
    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "除了1都跳过"))
    ask = r2["pending_interrupt_reason"]
    assert "有 1 个支付账户还没对上" in ask       # only the card left
    assert "招商银行储蓄卡(7211)" in ask
    assert "未理解" not in ask and "❌" not in ask

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r2["preliminary_data"], "1=新建")))
    report = done["pending_interrupt_reason"]
    assert "招商银行储蓄卡（新建 CNY）" in report
    assert "已跳过账户" in report and "零钱、零钱通" in report


async def test_account_all_skip_shortcut_skips_llm(clean_db, tmp_path, monkeypatch):
    """「都跳过」 resolves deterministically — the LLM must not even be
    consulted (the factory raises if it is)."""
    def _no_llm(temperature=0.0):
        raise AssertionError("LLM must not be consulted for the all-skip shortcut")
    monkeypatch.setattr(li_mod, "get_text_llm", _no_llm)
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "都跳过")))
    out = done.get("pending_interrupt_reason") or done.get("reply", "")
    assert "已跳过账户" in out and "零钱通" in out
    db = SessionLocal()
    try:
        assert db.query(Account).filter(Account.user_id == UID,
                                         Account.name == "招商银行储蓄卡").count() == 0
    finally:
        db.close()


async def test_account_llm_failure_falls_back(clean_db, tmp_path, monkeypatch):
    """API down mid-round must not block the HITL: free text degrades to
    the deterministic 没看懂 re-ask."""
    class _DownLLM:
        async def ainvoke(self, messages):
            raise RuntimeError("api down")
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _DownLLM())
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)

    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "随便处理一下吧"))
    ask = r2["pending_interrupt_reason"]
    assert "有 3 个支付账户还没对上" in ask
    assert "没看懂" in ask


async def test_account_llm_output_validated(clean_db, tmp_path, monkeypatch):
    """Out-of-range ordinals / empty values in the normalizer JSON are
    dropped; only the legal items apply."""
    monkeypatch.setattr(li_mod, "get_text_llm", _norm_llm(
        {"0": "跳过", "9": "新建", "2": "跳过", "1": "  ", "3": "跳过"}))
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)

    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "就按我说的办"))
    assert "有 1 个支付账户还没对上" in r2["pending_interrupt_reason"]

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r2["preliminary_data"], "1=新建")))
    report = done["pending_interrupt_reason"]
    assert "已跳过账户" in report and "零钱、零钱通" in report


async def test_card_create_stores_last4(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)                       # account ask (7211 unmatched)
    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "1=新建")))   # ledger ask → report
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.user_id == UID,
                                       Account.name == "招商银行储蓄卡").one()
        assert acc.type == AccountType.savings_card
        assert acc.number == "7211"
        assert "招商银行储蓄卡(7211)" in (acc.aliases or [])
    finally:
        db.close()
    assert "新建" in done["pending_interrupt_reason"]


async def test_bare_answer_for_single_question(clean_db, tmp_path):
    _mk_account("现金钱包", atype=AccountType.cash)
    path = _wechat_file(tmp_path, [WALLET_INCOME])   # label 零钱, no account matches
    r = await _run(path)
    assert "还没对上" in r["pending_interrupt_reason"]

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "现金钱包")))
    assert "零钱→现金钱包（映射）" in done["pending_interrupt_reason"]


async def test_give_up_after_three_rounds_lists_unaccounted(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    # resume with asked_count beyond threshold and a non-answer
    done = await import_ledger_node(_resume(path, r["preliminary_data"], "不知道", asked=4))
    if "记到哪个账本" in (done.get("pending_interrupt_reason") or ""):
        done = await import_ledger_node(_resume(path, done["preliminary_data"], "x", asked=4))
    report = done.get("pending_interrupt_reason") or done.get("reply", "")
    # account round gave up (账户未映射 on the report) OR the ledger round
    # hit its own give-up reply — both are past-threshold surrenders
    assert "账户未映射" in report or "还是没对上账本" in report


async def test_offbook_label_prefers_offbook_account(clean_db, tmp_path):
    _mk_account("不计入账户", off_book=True)
    path = _wechat_file(tmp_path, [[46300.5, "商户消费", "公司代付", "团建", "支出", 100.0,
                                "不计入账户", "支付成功", "4200003225202610055", "/", "/"]])
    r = await _settle_ledger(path, await _run(path))
    assert "不计入账户→不计入账户（自动）" in r["pending_interrupt_reason"]


# ── note account scope（附言「仅导入X的记录」）─────────────────────

def test_note_scope_names_parsing():
    f = li_mod._note_scope_names
    assert f("仅导入支付宝的记录") == ["支付宝"]
    assert f("只导入招行和微信") == ["招行", "微信"]
    assert f("仅导入WeChat Pay HK的流水") == ["WeChat Pay HK"]
    assert f("只要零钱的") == ["零钱"]
    assert f("仅要零钱的") == ["零钱"]
    assert f("只有支付宝的部分") == ["支付宝"]
    assert f("帮我对账，只导入支付宝，谢谢") == ["支付宝"]
    assert f("只导入支付宝的5-7月记录") == ["支付宝"]
    assert f("仅导入招行(7211)的记录") == ["招行(7211)"]
    assert f("只导入支付宝吧") == ["支付宝"]
    assert f("只要零钱的记录就好") == ["零钱"]
    assert f("只导入支付宝的记录吧") == ["支付宝"]
    assert f("只导入支付宝的5-7月吧") == ["支付宝"]
    assert f("只导入支付宝和微信的记录吧") == ["支付宝", "微信"]
    assert f("只导入支付宝的5-7月记录吧") == ["支付宝"]
    # month phrasing belongs to parse_month_range — never an account scope
    assert f("只对5-7月") is None
    assert f("只导入5-7月") is None
    assert f("只要5-7月的记录") is None
    assert f("只导入第三季度") is None
    assert f("只导入3季度的记录") is None
    # speculative verbs invite garbage objects — only 导入/对账 trigger
    assert f("只处理一下这份文件") is None
    assert f("仅统计本月支出就好") is None
    assert f("导入这份账单") is None
    assert f("只要记完就行") is None
    assert f("") is None


async def test_note_scope_prefills_skip_and_records_only_kept(
        clean_db, tmp_path):
    acc_card = _mk_account("招行", number="6225 0000 0000 7211")
    acc_wallet = _mk_account("零钱", atype=AccountType.wechat)
    _mk_txn(acc_wallet, Decimal("68.12"), "2026-09-03T12:00:00", "永辉超市")
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL, MATCHED])

    r = await _settle_ledger(path, await _run(path, text="仅导入招行的记录"))
    reason = r.get("pending_interrupt_reason") or r.get("reply") or ""
    # card label auto-maps via last-4 and stays; every other label pre-skipped
    assert "已按附言仅导入：招行" in reason
    assert "已跳过账户：零钱、零钱通" in reason
    assert "还没对上" not in reason        # kept label resolved — no account ask
    assert "疑似漏记 1 笔" in reason       # only the CARD entry actionable
    assert "账户已跳过" in reason          # wallet entries → 未核对, not 补记

    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "全部补记"))
    db = SessionLocal()
    try:
        made = db.query(Transaction).filter(Transaction.user_id == UID).filter(
            Transaction.merchant.in_(["株式会社ＮＡＡ", "唐敏 (饭)"])).all()
        assert len(made) == 1 and made[0].merchant == "株式会社ＮＡＡ"
        assert made[0].account_id == acc_card
    finally:
        db.close()
    assert "补记" in (r2.get("reply") or r2.get("pending_interrupt_reason") or "")


async def test_note_scope_partial_names_warn(clean_db, tmp_path):
    _mk_account("招行", number="6225 0000 0000 7211")
    _mk_account("零钱", atype=AccountType.wechat)
    path = _wechat_file(tmp_path, [CARD, MATCHED])

    r = await _settle_ledger(path, await _run(path, text="只导入招行和不存在账户的记录"))
    reason = r.get("pending_interrupt_reason") or r.get("reply") or ""
    assert "已按附言仅导入：招行" in reason
    assert "⚠️ 没认出账户「不存在账户」" in reason
    assert "已跳过账户：零钱" in reason


async def test_note_scope_no_match_fails_open(clean_db, tmp_path):
    _mk_account("零钱", atype=AccountType.wechat)
    path = _wechat_file(tmp_path, [CARD, MATCHED])

    r = await _run(path, text="仅导入支付宝")
    reason = r.get("pending_interrupt_reason") or ""
    # nothing matched → unfiltered ask proceeds as if there were no note
    assert "还没对上" in reason
    assert "1 个支付账户还没对上" in reason       # only the card label unresolved
    assert "⚠️ 没认出账户「支付宝」" in reason
    assert "已跳过账户" not in reason


async def test_note_scope_survives_midwalk_remap(clean_db, tmp_path):
    """The remap redo re-enters the node stage-less — the note scope must
    not re-apply and re-skip a label the user just remapped back in. The
    parked source_note simulates the payload carrying the note (today it
    doesn't; the note_scope marker, not that accident, is the guard)."""
    _mk_account("招行", number="6225 0000 0000 7211")
    wechathk_id = _mk_account("WechatHK", currency="CNY")
    path = _wechat_file(tmp_path, [CARD, MATCHED])

    r = await _settle_ledger(path, await _run(path, text="仅导入招行的记录"))
    assert "已跳过账户：零钱" in (r.get("pending_interrupt_reason") or "")
    r["preliminary_data"]["source_note"] = "仅导入招行的记录"   # worst case

    fixed = await import_ledger_node(
        _resume(path, r["preliminary_data"], "零钱 对应的是 WechatHK"))
    rep = fixed.get("pending_interrupt_reason") or ""
    assert "已把「零钱」改映射到「WechatHK」" in rep
    assert "零钱→WechatHK（映射）" in rep
    assert "已跳过账户：零钱" not in rep        # remap won — no re-skip
    assert "已按附言仅导入：招行" in rep          # scope line still rendered
    assert fixed["preliminary_data"]["account_map"]["零钱"] == wechathk_id


# ── ledger ask ─────────────────────────────────────────────────────────

async def test_ledger_ask_round(clean_db, tmp_path):
    _mk_account("零钱", atype=AccountType.wechat)
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="第二人民币本", currency="CNY"))
        db.commit()
    finally:
        db.close()
    path = _wechat_file(tmp_path, [WALLET_INCOME])

    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "人民币" in ask and "账本" in ask

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "第二人民币本"))
    report = done["pending_interrupt_reason"]
    assert "疑似漏记 1 笔" in report
    parked = done["preliminary_data"]
    assert parked["missing"][0]["ledger_currency"] == "CNY"


# ── fixes / fills / ignore ─────────────────────────────────────────────

async def test_fix_amount_and_fill_merchant(clean_db, tmp_path):
    acc_card = _mk_account("招行", number="00007211")
    acc_wallet = _mk_account("零钱", atype=AccountType.wechat)
    # CARD (906.96, 株式会社ＮＡＡ, 10-05) vs a recorded 806.96 same merchant
    # same day → amount mismatch; MATCHED (68.12 永辉) pairs exactly with a
    # merchant-less record → enrichment fill
    _mk_txn(acc_card, Decimal("806.96"), "2026-10-05T10:00:00", "株式会社ＮＡＡ")
    _mk_txn(acc_wallet, Decimal("68.12"), "2026-09-03T12:00:00", "")
    path = _wechat_file(tmp_path, [CARD, MATCHED])

    r = await _settle_ledger(path, await _run(path))
    report = r["pending_interrupt_reason"]
    assert "疑似记错 1 笔" in report
    parked = r["preliminary_data"]
    assert [f["kind"] for f in parked["fixes"]] == ["amount"]
    assert [f["mode"] for f in parked["fills"]] == ["fill"]

    action = f"改{parked['fixes'][0]['key']} 填{parked['fills'][0]['key']}"
    done = await import_ledger_node(_resume(path, parked, action))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已修正" in out and "已填入商户" in out

    db = SessionLocal()
    try:
        fixed = db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == "株式会社ＮＡＡ").one()
        assert fixed.original_amount == Decimal("906.96")
        filled = db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == "永辉超市").one()
    finally:
        db.close()


async def test_ignore_mix_guard_and_plain_ignore(clean_db, tmp_path):
    _mk_account("招行", number="00007211")
    path = _wechat_file(tmp_path, [CARD])
    r = await _settle_ledger(path, await _run(path))
    parked = r["preliminary_data"]
    mix = await import_ledger_node(_resume(path, parked, "1 忽略"))
    assert "不能与其他操作混用" in mix["pending_interrupt_reason"]
    plain = await import_ledger_node(_resume(path, parked, "忽略"))
    assert "已忽略" in plain["reply"]


# ── generic path (LLM schema mapping) ──────────────────────────────────

def _mock_llm(mapping: dict):
    class _FakeLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = json.dumps(mapping, ensure_ascii=False)
            return _Resp()
    return lambda temperature=0.0: _FakeLLM()


def _norm_llm(mapping: dict):
    """Fake answer-normalizer LLM returning the given {序号: 答案} JSON."""
    class _LLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = json.dumps(mapping, ensure_ascii=False)
            return _Resp()
    return lambda temperature=0.0: _LLM()


GENERIC_MAP = {
    "date_col": 0, "amount_col": 1, "direction_col": 2,
    "direction_map": {"支出": "expense", "收入": "income"},
    "account_col": 4, "currency_col": 6, "category_col": 3, "ledger_col": 5,
    "merchant_col": None, "title_col": None, "notes_col": 7, "date_format": None,
}


async def test_generic_csv_via_llm_mapping(clean_db, tmp_path, monkeypatch):
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 20:30:46,17.1,支出,交通,八达通 w,人民币,人民币,JR 东日本周游券\n"
        "2026-09-25 20:31:02,4.9,支出,交通,八达通 w,人民币,人民币,\n"
    )
    p = tmp_path / "tuan.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    # category column present (交通) but no same-name category → confirm round
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    assert "疑似漏记 2 笔" in r["pending_interrupt_reason"]
    # notes surface in the missing list — no counterparty column in this export
    assert "1. 09-25 JR 东日本周游券 17.1" in r["pending_interrupt_reason"]
    # notes-empty row falls back to its source category (交通), not (无商户)
    assert "2. 09-25 交通 4.9" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    item = parked["missing"][0]
    assert item["txn_dt"] == "2026-09-25T20:30:46"
    assert item["category"] == "交通"
    assert item["notes"] == "JR 东日本周游券"

    done = await import_ledger_node(_resume(str(p), parked, "全部补记"))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 2 笔" in out
    db = SessionLocal()
    try:
        txs = db.query(Transaction).filter(
            Transaction.user_id == UID,
            Transaction.notes.like("导入对账补记%")).all()
        by_title = {t.title: t for t in txs}
        # notes-only rows get the notes as title instead of the generic fallback
        assert "JR 东日本周游券" in by_title and by_title["JR 东日本周游券"].merchant is None
        # notes title + unmapped 交通 → 原分类 rides in notes (title slot taken)
        assert ("导入对账补记；JR 东日本周游券；原分类: 交通；原账本: 人民币"
                in by_title["JR 东日本周游券"].notes)
        # no-notes row: unmapped 交通 (确认 with no valid suggestion) becomes
        # the title instead of the generic fallback
        tx2 = by_title["交通"]
        assert tx2.category_id is None and "原分类" not in tx2.notes
    finally:
        db.close()


# real-world shape: the schema mapper only sees the first 3 rows, so
# direction values absent from the sample stay unmapped in direction_map
MAP_NO_INCOME = {
    "date_col": 0, "amount_col": 1, "direction_col": 2,
    "direction_map": {"支出": "expense"},
    "account_col": 4, "currency_col": 6, "category_col": 3, "ledger_col": 5,
    "merchant_col": None, "title_col": None, "notes_col": 7, "date_format": None,
}


async def test_uncertain_itemized_and_category_label_fallback(
        clean_db, tmp_path, monkeypatch):
    """未核对 entries are listed item-by-item (not a bare count), and a
    分类-only row — no counterparty column, empty 备注 — displays its
    source category instead of "(无商户)" in the missing list and the
    batch-record echo. Neutral direction cells ("/") are the honest
    permanent residents of 未核对."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    rows = ["时间,金额,收支,分类,资产账户,账本,货币,备注",
            "2026-09-25 20:30:46,428.32,支出,生活,八达通 w,人民币,人民币,"]
    rows += [
        f"2026-09-25 1{h}:00:00,{100 + h},/,银行利息,八达通 w,人民币,人民币,"
        for h in range(9)
    ]
    p = tmp_path / "neutral-cells.csv"
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    report = r["pending_interrupt_reason"]
    assert "🕳 疑似漏记 1 笔" in report
    assert "1. 09-25 生活 428.32 CNY → 八达通 w" in report
    assert "❓ 未核对 9 笔：方向信号冲突 9 笔" in report
    assert "· 09-25 银行利息 100 CNY → 八达通 w（方向信号冲突）" in report
    assert "· 09-25 银行利息 107 CNY" in report   # 8 listed…
    assert "108" not in report                    # …the 9th only in the tail count
    assert "…另有 1 笔" in report

    parked = r["preliminary_data"]
    done = await import_ledger_node(_resume(str(p), parked, "全部补记"))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 1 笔" in out
    assert re.search(r"#\d+ 生活", out)       # echo label falls back to the category


class _GapFillLLM:
    """Schema-mapping call → MAP_NO_INCOME (3 all-支出 samples can't show
    收入); direction-gap call → gap_answers. Records the gap payload."""

    def __init__(self, gap_answers: dict):
        self.gap_answers = gap_answers
        self.gap_calls = 0
        self.gap_values = ""

    async def ainvoke(self, messages):
        class _Resp:
            pass
        resp = _Resp()
        if "方向判定" in messages[0]["content"]:
            self.gap_calls += 1
            self.gap_values = "".join(m["content"] for m in messages)
            resp.content = json.dumps(self.gap_answers, ensure_ascii=False)
        else:
            resp.content = json.dumps(MAP_NO_INCOME, ensure_ascii=False)
        return resp


async def test_direction_words_recovers_income_without_llm(
        clean_db, tmp_path, monkeypatch):
    """direction_map missing 收入 (unseen in the 3-row sample) resolves
    via DIRECTION_WORDS — zero gap LLM calls; income rows become
    matchable/recordable instead of parking forever in 未核对."""
    llm = _GapFillLLM({})
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: llm)
    _mk_account("八达通 w", atype=AccountType.other)
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 21:27:20,751.24,收入,银行利息,八达通 w,人民币,人民币,\n"
        "2026-09-25 20:30:46,428.32,支出,生活,八达通 w,人民币,人民币,\n"
        "2026-09-25 11:35:13,49346,收入,工资,八达通 w,人民币,人民币,\n"
    )
    p = tmp_path / "dict-words.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    assert llm.gap_calls == 0              # 收入 resolved by lookup, no LLM
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    report = r["pending_interrupt_reason"]
    assert "方向信号冲突" not in report
    assert "疑似漏记 3 笔" in report
    assert "银行利息 751.24" in report
    assert "工资 49346" in report

    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "全部补记"))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 3 笔" in out
    db = SessionLocal()
    try:
        recs = db.query(Transaction).filter(
            Transaction.user_id == UID,
            Transaction.notes.like("导入对账补记%")).all()
        assert sorted(t.type for t in recs) == ["expense", "income", "income"]
    finally:
        db.close()


async def test_direction_gap_fill_recovers_unknown_tokens(
        clean_db, tmp_path, monkeypatch):
    """Dictionary-unknown direction tokens get ONE gap LLM call; only
    valid income/expense answers merge."""
    llm = _GapFillLLM({"入金": "income"})
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: llm)
    _mk_account("八达通 w", atype=AccountType.other)
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 21:27:20,751.24,入金,银行利息,八达通 w,人民币,人民币,\n"
        "2026-09-25 20:30:46,428.32,支出,生活,八达通 w,人民币,人民币,\n"
        "2026-09-25 11:35:13,49346,入金,工资,八达通 w,人民币,人民币,\n"
    )
    p = tmp_path / "gap-unknown.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    assert llm.gap_calls == 1
    assert "还没映射的取值：\n\n入金" in llm.gap_values
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    report = r["pending_interrupt_reason"]
    assert "方向信号冲突" not in report
    assert "疑似漏记 3 笔" in report
    assert "工资 49346" in report


async def test_direction_gap_fill_ignores_non_direction_answers(
        clean_db, tmp_path, monkeypatch):
    """Values the gap call refuses (null / nonsense) stay unmapped — their
    rows keep parking in 未核对, itemized with the reason."""
    llm = _GapFillLLM({"入金": "both"})     # not an income/expense word
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: llm)
    _mk_account("八达通 w", atype=AccountType.other)
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 21:27:20,751.24,入金,银行利息,八达通 w,人民币,人民币,\n"
        "2026-09-25 20:30:46,428.32,支出,生活,八达通 w,人民币,人民币,\n"
    )
    p = tmp_path / "gap-refuse.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    assert llm.gap_calls == 1
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    report = r["pending_interrupt_reason"]
    assert "🕳 疑似漏记 1 笔" in report
    assert "❓ 未核对 1 笔：方向信号冲突 1 笔" in report
    assert "· 09-25 银行利息 751.24 CNY → 八达通 w（方向信号冲突）" in report


async def test_remap_redo_keeps_settled_category_map(clean_db, tmp_path, monkeypatch):
    """A mid-walk remap redo re-enters the node stage-less — the category
    ask was already answered here (1=跳过), so the redo must go straight
    back to the report; a later answer must never resurrect a mapping the
    user explicitly declined."""
    class _DualLLM:
        def __init__(self):
            self.category_calls = 0

        async def ainvoke(self, messages):
            class _Resp:
                pass
            resp = _Resp()
            if "分类映射器" in messages[0]["content"]:
                self.category_calls += 1
                resp.content = json.dumps({"蔬菜": "餐饮"}, ensure_ascii=False)
            else:
                resp.content = json.dumps({
                    "date_col": 0, "amount_col": 1, "direction_col": 2,
                    "direction_map": {"支出": "expense", "收入": "income"},
                    "account_col": 4, "currency_col": 5, "category_col": 3,
                    "ledger_col": None, "merchant_col": None, "title_col": None,
                    "notes_col": 6, "date_format": None,
                }, ensure_ascii=False)
            return resp

    dual = _DualLLM()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: dual)
    _mk_account("招行", number="6225 0000 0000 7211")
    wechathk_id = _mk_account("WechatHK", atype=AccountType.wechat)
    _mk_category("餐饮")
    csv_text = (
        "时间,金额,收支,分类,账户,货币,备注\n"
        "2026-09-25 20:30:46,17.1,支出,蔬菜,招商银行储蓄卡(7211),CNY,晚饭买菜\n"
    )
    p = tmp_path / "remap-redo.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    assert dual.category_calls == 1

    r = await import_ledger_node(
        _resume(str(p), r["preliminary_data"], "1=跳过", asked=1))
    rep = r.get("pending_interrupt_reason") or ""
    assert "记到哪个账本" not in rep          # single CNY ledger auto-resolves
    assert "漏记 1 笔" in rep
    parked = r["preliminary_data"]
    assert parked["category_map"]["蔬菜"] is None

    redo = await import_ledger_node(_resume(
        str(p), parked, "招商银行储蓄卡(7211) 对应的是 WechatHK"))
    rep = redo.get("pending_interrupt_reason") or redo.get("reply") or ""
    assert "已把「招商银行储蓄卡(7211)」改映射到「WechatHK」" in rep
    assert "建议的分类映射" not in rep        # settled ask must not refire
    assert dual.category_calls == 1           # and no rebuild LLM call either
    reparked = redo["preliminary_data"]
    assert reparked["account_map"]["招商银行储蓄卡(7211)"] == wechathk_id
    assert reparked["category_map"]["蔬菜"] is None


async def test_unknown_schema_fails_closed(clean_db, tmp_path, monkeypatch):
    class _Junk:
        async def ainvoke(self, messages):
            class _Resp:
                content = '{"date_col": 99}'     # invalid index
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm",
                        lambda temperature=0.0: _Junk())
    p = tmp_path / "weird.csv"
    p.write_text("一些说明文字\n另一行说明\n时间,金额\n2026-01-01,5\n", encoding="utf-8")

    r = await _run(str(p))
    assert "无法确定" in r["reply"] and "intent" in r


async def test_empty_and_invalid_files(clean_db, tmp_path):
    empty = tmp_path / "e.csv"
    empty.write_text("", encoding="utf-8")
    r = await _run(str(empty))
    assert "空" in r["reply"]

    r = await _run(str(tmp_path / "nope.csv"))
    assert "无效" in r["reply"]


async def test_import_actions_round_routes_through_statement_node(clean_db, tmp_path, monkeypatch):
    """Regression: the parked import payload must execute in the IMPORT
    action round. parse_statement_node dispatches stage=="actions" to the
    PDF executor BEFORE the extension routing — the import round parks
    "import_actions" so 全部补记/月度语法 work on the product path."""
    import app.agent.graphs.nodes.statements as stmt_mod
    from app.agent.graphs.nodes.statements import parse_statement_node

    monkeypatch.setattr(stmt_mod, "UPLOAD_DIR", str(tmp_path))
    acc = _mk_account("招行", number="00007211")
    _mk_account("零钱", atype=AccountType.wechat)
    sept_income = [46270.5, "转账", "九月的人", "转账备注", "收入", 88.0,
                   "/", "已存入零钱", "1000050001202609090", "/", "/"]   # 2026-09-05
    path = _wechat_file(tmp_path, [CARD, sept_income])
    r = await parse_statement_node({"file_path": path, "text": "", "user_id": UID})
    if "记到哪个账本" in (r.get("pending_interrupt_reason") or ""):
        r = await parse_statement_node({
            "file_path": path, "text": "TestLedger", "user_id": UID, "asked_count": 2,
            "hitl_data": dict(r["preliminary_data"]), "pending_question": "q"})
    assert r.get("pending_interrupt_reason") and "疑似漏记 2 笔" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    assert parked["stage"] == "import_actions"

    st = {"file_path": path, "text": "补2026-10", "user_id": UID, "asked_count": 2,
          "hitl_data": dict(parked), "pending_question": "q"}
    done = await parse_statement_node(st)
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 1 笔" in out            # only CARD is 2026-10; sept income stays

    db = SessionLocal()
    try:
        tx = db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.merchant == "株式会社ＮＡＡ").one()
        assert tx.account_id == acc
    finally:
        db.close()


# ── category mapping (P5) ──────────────────────────────────────────────

def _mk_category(name, ctype="expense"):
    from app.models.category import Category, CategoryType
    db = SessionLocal()
    try:
        cat = Category(user_id=UID, name=name, type=CategoryType(ctype))
        db.add(cat)
        db.commit()
        db.refresh(cat)
        return cat.id
    finally:
        db.close()


def _cats_cleanup(names):
    from app.models.category import Category
    db = SessionLocal()
    try:
        db.query(Category).filter(Category.user_id == UID,
                                  Category.name.in_(names)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


CAT_CSV = (
    "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
    "2026-09-25 20:30:46,17.1,支出,蔬菜,八达通 w,人民币,人民币,\n"
    "2026-09-24 10:00:00,20.0,支出,水果,八达通 w,人民币,人民币,\n"
    "2026-09-23 10:00:00,30.0,支出,餐饮,八达通 w,人民币,人民币,\n"
    "2026-09-22 10:00:00,5.0,支出,借出,八达通 w,人民币,人民币,\n"
)
_CAT_MAP_LLM = {"蔬菜": "餐饮", "水果": "餐饮", "借出": None}


def _cat_llm():
    class _LLM:
        async def ainvoke(self, messages):
            is_category_call = "分类映射器" in str(messages[0].get("content", ""))
            payload = _CAT_MAP_LLM if is_category_call else GENERIC_MAP
            class _Resp:
                content = json.dumps(payload, ensure_ascii=False)
            return _Resp()
    return _LLM()


async def test_category_passthrough_skips_llm(clean_db, tmp_path, monkeypatch):
    """Exact same-name categories map directly — no confirm round, no
    category LLM call (the schema-mapping call for an unknown CSV still runs)."""
    dining = _mk_category("餐饮")

    class _SchemaOnlyLLM:
        calls = 0

        async def ainvoke(self, messages):
            _SchemaOnlyLLM.calls += 1
            class _Resp:
                content = json.dumps(GENERIC_MAP, ensure_ascii=False)
            return _Resp()

    monkeypatch.setattr(li_mod, "get_text_llm",
                        lambda temperature=0.0: _SchemaOnlyLLM())
    p = tmp_path / "c.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,人民币,人民币,\n", encoding="utf-8")
    _mk_account("八达通 w")

    r = await _run(str(p))
    if "源账本还没对上" in (r.get("pending_interrupt_reason") or ""):
        r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=跳过"))
    assert "疑似漏记 1 笔" in r["pending_interrupt_reason"]   # no category ask round
    assert _SchemaOnlyLLM.calls == 1                          # schema only, no category call
    parked = r["preliminary_data"]
    assert parked["category_map"] == {"餐饮": dining}
    assert "1 类同名直通" in r["pending_interrupt_reason"]

    done = await import_ledger_node(_resume(str(p), parked, "1"))
    db = SessionLocal()
    try:
        tx = db.query(Transaction).filter(Transaction.user_id == UID,
                                          Transaction.notes.like("导入对账补记%")).one()
        assert tx.category_id == dining
    finally:
        db.close()


async def test_category_llm_proposal_confirm_and_persist(clean_db, tmp_path, monkeypatch):
    """蔬菜/水果→餐饮 via LLM proposal; 确认 persists aliases + lands on txns;
    re-import then passes through without asking."""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    dining = _mk_category("餐饮")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "蔬菜 → 餐饮（1 笔）" in ask and "水果 → 餐饮（1 笔）" in ask
    assert "借出 → 不映射" in ask
    assert not any(l.startswith("餐饮") for l in ask.split("\n"))  # 直通源不进建议表

    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    report = r["pending_interrupt_reason"]
    assert "🏷 分类映射：1 类同名直通、蔬菜→餐饮、水果→餐饮" in report
    assert "📊 源账本映射：人民币→TestLedger" in report
    parked = r["preliminary_data"]
    assert parked["category_map"]["借出"] is None

    done = await import_ledger_node(_resume(str(p), parked, "全部补记"))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 4 笔" in out

    from app.models.category import Category
    db = SessionLocal()
    try:
        dining_row = db.get(Category, dining)
        assert "蔬菜" in (dining_row.aliases or []) and "水果" in (dining_row.aliases or [])
        txs = {t.original_amount: t for t in db.query(Transaction).filter(
            Transaction.user_id == UID, Transaction.notes.like("导入对账补记%")).all()}
        assert txs[Decimal("17.1")].category_id == dining
        assert "原分类: 蔬菜" in txs[Decimal("17.1")].notes   # mapping provenance kept
        assert txs[Decimal("30.0")].category_id == dining     # 餐饮 passthrough
        assert "原分类" not in txs[Decimal("30.0")].notes     # passthrough adds no noise
        assert txs[Decimal("5.0")].category_id is None      # 借出 unmapped → NULL
    finally:
        db.close()

    # re-import: aliases make 蔬菜/水果 pass through — no confirm round and
    # no CATEGORY LLM call (the schema-mapping call for an unknown CSV reruns)
    class _SchemaOnly:
        async def ainvoke(self, messages):
            if "分类映射器" in str(messages[0].get("content", "")):
                raise AssertionError("category LLM must not re-run: alias passthrough")
            class _Resp:
                content = json.dumps(GENERIC_MAP, ensure_ascii=False)
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _SchemaOnly())
    again = await _run(str(p))
    # 蔬菜/水果 now pass through via aliases — the confirm round only lists
    # 借出 again (跳过/不映射 never persists, by design)
    ask = again["pending_interrupt_reason"]
    assert "借出 → 不映射" in ask
    assert "蔬菜" not in ask and "水果" not in ask


async def test_category_answer_overrides_and_alias_clash(clean_db, tmp_path, monkeypatch):
    """Per-item answers beat suggestions; an alias already claimed by another
    category is refused — mapping works this run, nothing silently re-bound."""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    dining = _mk_category("餐饮")
    other = _mk_category("其它")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    # proposals: 1 蔬菜→餐饮 2 水果→餐饮 3 借出→不映射
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=其它 2=跳过"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=跳过"))
    report = r["pending_interrupt_reason"]
    assert "蔬菜→其它" in report

    from app.models.category import Category
    db = SessionLocal()
    try:
        other_row = db.get(Category, other)
        assert "蔬菜" in (other_row.aliases or [])      # 其它 claimed 蔬菜
        dining_row = db.get(Category, dining)
        # a second import mapping 蔬菜→餐饮 must NOT steal the claimed alias
        assert li_mod._persist_category_alias(db, UID, "蔬菜", dining_row) is False
        assert "蔬菜" not in (dining_row.aliases or [])
        # same-name clash: a category literally named 水果 blocks its alias too
        assert li_mod._persist_category_alias(db, UID, "餐饮", other_row) is False
    finally:
        db.close()


async def test_category_range_answer_skips_all(clean_db, tmp_path, monkeypatch):
    """「1-3=跳过」 clears every proposal in one round — no re-ask of the
    leftovers."""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    _mk_category("餐饮")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1-3=跳过"))
    assert "建议的分类映射" not in (r.get("pending_interrupt_reason") or "")
    parked = r["preliminary_data"]
    assert parked["category_map"]["蔬菜"] is None
    assert parked["category_map"]["水果"] is None
    assert parked["category_map"]["借出"] is None
    r = await import_ledger_node(_resume(str(p), parked, "1=TestLedger"))
    assert "疑似漏记 4 笔" in r["pending_interrupt_reason"]


async def test_category_free_text_llm_normalization(clean_db, tmp_path, monkeypatch):
    """「除了1全跳过」— the LLM fills 2/3; unanswered 蔬菜 stays unmapped
    (documented partial-answer semantic: no category re-ask)."""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    _mk_category("餐饮")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    monkeypatch.setattr(li_mod, "get_text_llm", _norm_llm({"2": "跳过", "3": "跳过"}))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "除了1全跳过"))
    parked = r["preliminary_data"]
    assert parked["category_map"].get("水果") is None
    assert parked["category_map"].get("借出") is None
    assert "蔬菜" not in parked["category_map"]       # unanswered → unmapped
    r = await import_ledger_node(_resume(str(p), parked, "1=TestLedger"))
    assert "疑似漏记 4 笔" in r["pending_interrupt_reason"]


async def test_category_over_threshold_unmapped_not_blocking(clean_db, tmp_path, monkeypatch):
    """Beyond the asked threshold the confirm round gives up: proposals all
    land unmapped and the reconcile proceeds."""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    _mk_category("餐饮")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    # asked beyond threshold with a non-answer → give up, keep reconciling
    done = await import_ledger_node(_resume(str(p), r["preliminary_data"],
                                            "改天再说", asked=4))
    # category round gave up; the source-ledger round is also past threshold
    if "源账本还没对上" in (done.get("pending_interrupt_reason") or ""):
        done = await import_ledger_node(_resume(str(p), done["preliminary_data"],
                                                "再说", asked=4))
    report = done.get("pending_interrupt_reason") or done.get("reply", "")
    assert "疑似漏记 4 笔" in report
    # gave up: unmapped sources simply carry no key
    assert "蔬菜" not in done["preliminary_data"]["category_map"]


async def test_category_invalid_llm_target_treated_null(clean_db, tmp_path, monkeypatch):
    """A hallucinated target (not in the user's list / wrong type) reads as
    no suggestion — never a KeyError or a fabricated category."""
    class _Hallu:
        async def ainvoke(self, messages):
            is_category_call = "分类映射器" in str(messages[0].get("content", ""))
            payload = ({"蔬菜": "不存在的分类", "水果": "利息", "借出": "餐饮"}
                       if is_category_call else GENERIC_MAP)
            class _Resp:
                content = json.dumps(payload, ensure_ascii=False)
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _Hallu())
    _mk_category("餐饮")
    _mk_category("利息", ctype="income")
    _mk_account("八达通 w")
    p = tmp_path / "c.csv"
    p.write_text(CAT_CSV, encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "蔬菜 → 不映射" in ask        # fabricated target → null
    assert "水果 → 不映射" in ask        # income category for an expense source → null
    assert "借出 → 餐饮" in ask          # valid same-type target survives


# ── source-ledger mapping ──────────────────────────────────────────────

SRC_LEDGER_CSV = (
    "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
    "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,旅行,港币,午饭\n"
    "2026-09-26 10:00:00,20.0,支出,餐饮,八达通 w,日常,港币,晚饭\n"
)


async def test_source_ledger_same_name_maps_silently(clean_db, tmp_path, monkeypatch):
    """A source ledger with a same-name system ledger records there — no
    ask round, no currency fallback."""
    _mk_account("八达通 w")
    _mk_category("餐饮")   # passthrough: keeps this test LLM-free
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    db = SessionLocal()
    try:
        travel = Ledger(owner_id=UID, name="旅行", currency="HKD")
        db.add(travel)
        db.commit()
        db.refresh(travel)
        travel_id = travel.id
    finally:
        db.close()
    p = tmp_path / "s.csv"
    p.write_text(SRC_LEDGER_CSV, encoding="utf-8")

    r = await _run(str(p))
    # 旅行 same-name ✓; 日常 unmatched → one ask round listing only 日常
    ask = r["pending_interrupt_reason"]
    assert "源账本还没对上" in ask and "日常 —— 1 笔" in ask
    assert "旅行" not in ask

    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=跳过"))
    report = done["pending_interrupt_reason"]
    assert "已跳过源账本：日常" in report
    parked = done["preliminary_data"]
    by_note = {m["notes"]: m for m in parked["missing"]}
    assert by_note["午饭"]["ledger_id"] == travel_id          # source ledger won
    # 晚饭 (skipped source) falls back to currency resolution — the only
    # HKD ledger happens to be 旅行 itself, so both land there
    assert by_note["晚饭"]["ledger_id"] == travel_id

    final = await import_ledger_node(_resume(str(p), parked, "全部补记"))
    out = final.get("reply") or final["pending_interrupt_reason"]
    assert "已补记 2 笔" in out


async def test_source_ledger_create_persist_and_reimport_direct(clean_db, tmp_path, monkeypatch):
    _mk_account("八达通 w")
    _mk_category("餐饮")   # passthrough: keeps this test LLM-free
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    p = tmp_path / "s.csv"
    p.write_text(SRC_LEDGER_CSV.replace(",日常,", ",旅行,"), encoding="utf-8")  # both 旅行

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "旅行 —— 2 笔" in ask
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=新建"))

    db = SessionLocal()
    try:
        travel = db.query(Ledger).filter(Ledger.owner_id == UID,
                                         Ledger.name == "旅行").one()
        assert travel.currency == "HKD"                       # dominant entry currency
        assert "旅行" in (travel.aliases or [])
        travel_id = travel.id
    finally:
        db.close()
    assert "旅行→旅行(HKD)（新建）" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    assert all(m["ledger_id"] == travel_id for m in parked["missing"])

    await import_ledger_node(_resume(str(p), parked, "全部补记"))
    # re-import: alias passthrough — no ledger ask, and everything already
    # recorded (all matched, nothing actionable)
    again = await _run(str(p))
    rep = again.get("pending_interrupt_reason") or again.get("reply", "")
    assert "源账本还没对上" not in rep
    assert "无需补记" in rep or "已记录 2 笔" in rep


async def test_wechat_bill_always_asks_which_cny_ledger(clean_db, tmp_path):
    """User rule: a WeChat bill always asks which CNY ledger to import
    into — even when only one exists, the source says nothing about it."""
    _mk_account("零钱", atype=AccountType.wechat)
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="人民币日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    path = _wechat_file(tmp_path, [WALLET_INCOME])

    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "记到哪个账本" in ask and "人民币日常" in ask

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "人民币日常"))
    assert "疑似漏记 1 笔" in done["pending_interrupt_reason"]


async def test_wechat_bill_lists_all_cny_ledgers(clean_db, tmp_path):
    _mk_account("零钱", atype=AccountType.wechat)
    db = SessionLocal()
    try:
        daily = Ledger(owner_id=UID, name="人民币日常", currency="CNY")
        db.add(daily)
        db.add(Ledger(owner_id=UID, name="人民币贷款", currency="CNY"))
        db.commit()
        db.refresh(daily)
        daily_id = daily.id
    finally:
        db.close()
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME])
    _mk_account("招行", number="00007211")

    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "人民币日常" in ask and "人民币贷款" in ask

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "人民币日常"))
    parked = done["preliminary_data"]
    assert {m["ledger_id"] for m in parked["missing"]} == {daily_id}


async def test_source_ledger_named_wechat_asks_not_default(clean_db, tmp_path, monkeypatch):
    """A source-app ledger named 微信 goes through the normal mapping ask —
    no silent default target."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("零钱", atype=AccountType.wechat)
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="人民币日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    p = tmp_path / "w.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,零钱,微信,人民币,tea\n",
                 encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "源账本还没对上" in ask and "微信 —— 1 笔" in ask   # asks, no default
    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=人民币日常"))
    assert "微信→人民币日常(CNY)" in done["pending_interrupt_reason"]


async def test_account_ask_parks_base_carry(clean_db, tmp_path):
    """The account-mapping ask parks exactly the base walk carry (parse
    result + account-mapping state) — the resume round replays from it
    without re-parsing the file."""
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)
    assert "支付账户还没对上" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    assert parked["stage"] == "account_map"
    assert set(parked) == {"parse_result", "account_map", "skipped_labels",
                           "created_labels", "mapped_provenance", "source_note",
                           "stage", "unresolved_labels"}
    assert parked["parse_result"] is not None
    assert parked["account_map"] == {} and parked["source_note"] == ""


async def test_ledger_map_ask_parks_settled_carry(clean_db, tmp_path, monkeypatch):
    """The source-ledger ask parks the settled carry: base keys plus
    category/source-ledger state, with category_proposals parked as the
    consumed sentinel [] so a resume round never rebuilds the ask via
    LLM."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    _mk_category("餐饮")
    p = tmp_path / "carry.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,微信,人民币,tea\n",
                 encoding="utf-8")

    r = await _run(str(p))
    assert "源账本还没对上" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    assert parked["stage"] == "ledger_map"
    assert set(parked) == {"parse_result", "account_map", "skipped_labels",
                           "created_labels", "mapped_provenance", "source_note",
                           "category_map", "category_proposals",
                           "source_ledger_map", "skipped_ledgers", "created_ledgers",
                           "stage", "ledger_unresolved"}
    assert parked["category_proposals"] == []
    assert list(parked["account_map"]) == ["八达通 w"]   # auto-resolved, no ask


async def test_source_ledger_range_answer_skips_all(clean_db, tmp_path, monkeypatch):
    """「1-2=跳过」 resolves every unknown source ledger in one round;
    entries fall back to currency resolution."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    _mk_category("餐饮")
    p = tmp_path / "two-ledgers.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,甲本,人民币,a\n"
                 "2026-09-24 10:00:00,20.0,支出,餐饮,八达通 w,乙本,人民币,b\n",
                 encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "源账本还没对上" in ask and "甲本" in ask and "乙本" in ask
    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1-2=跳过"))
    report = done.get("pending_interrupt_reason") or done.get("reply", "")
    assert "已跳过源账本：甲本、乙本" in report
    assert "疑似漏记 2 笔" in report


async def test_ledger_free_text_llm_normalization(clean_db, tmp_path, monkeypatch):
    """「这些账本都不用了」— one LLM pass skips both unknown source ledgers."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    _mk_category("餐饮")
    p = tmp_path / "free.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,甲本,人民币,a\n"
                 "2026-09-24 10:00:00,20.0,支出,餐饮,八达通 w,乙本,人民币,b\n",
                 encoding="utf-8")

    r = await _run(str(p))
    assert "源账本还没对上" in r["pending_interrupt_reason"]
    monkeypatch.setattr(li_mod, "get_text_llm", _norm_llm({"1": "跳过", "2": "跳过"}))
    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "这些账本都不用了"))
    report = done.get("pending_interrupt_reason") or done.get("reply", "")
    assert "已跳过源账本：甲本、乙本" in report
    assert "疑似漏记 2 笔" in report


async def test_wechat_ledger_wrong_then_right_answer_survives(clean_db, tmp_path):
    """Regression: the ledger-stage re-ask must carry its payload — a wrong
    ledger name followed by the right one used to lose ALL state (fresh
    re-parse, note swallowed, asked exhausted → import dead)."""
    _mk_account("零钱", atype=AccountType.wechat)
    db = SessionLocal()
    try:
        daily = Ledger(owner_id=UID, name="人民币日常", currency="CNY")
        db.add(daily)
        db.commit()
        db.refresh(daily)
        daily_id = daily.id
    finally:
        db.close()
    path = _wechat_file(tmp_path, [WALLET_INCOME])

    r = await _run(path)
    assert "记到哪个账本" in r["pending_interrupt_reason"]
    # wrong answer → re-ask carrying the SAME parked state
    wrong = await import_ledger_node(_resume(path, r["preliminary_data"], "不存在的账本"))
    assert "记到哪个账本" in wrong["pending_interrupt_reason"]
    assert wrong["preliminary_data"].get("parse_result") is not None   # state survived
    # correct answer lands the report with the right ledger
    done = await import_ledger_node(_resume(path, wrong["preliminary_data"], "人民币日常"))
    assert "疑似漏记 1 笔" in done["pending_interrupt_reason"]
    assert done["preliminary_data"]["missing"][0]["ledger_id"] == daily_id


async def test_ledger_map_error_retry_does_not_relist_solved(clean_db, tmp_path, monkeypatch):
    """Regression: a partially-wrong ledger-map answer must not re-list the
    item that succeeded — re-answering 新建 hit the ledger UNIQUE constraint."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w")
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="港币本", currency="HKD"))
        db.commit()
    finally:
        db.close()
    p = tmp_path / "m.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,旅行,港币,a\n"
                 "2026-09-26 10:00:00,20.0,支出,餐饮,八达通 w,日常,港币,b\n",
                 encoding="utf-8")

    r = await _run(str(p))
    assert "源账本还没对上" in r["pending_interrupt_reason"]

    # 旅行=新建 succeeds; 日常=坏名字 fails → retry must list ONLY 日常
    partial = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=新建 2=坏名字"))
    ask = partial["pending_interrupt_reason"]
    assert "日常 —— 1 笔" in ask and "坏名字" in ask
    assert "旅行" not in ask

    fixed = await import_ledger_node(_resume(str(p), partial["preliminary_data"], "1=港币本"))
    report = fixed["pending_interrupt_reason"]
    assert "旅行→旅行(HKD)（新建）" in report
    assert "日常→港币本(HKD)" in report


# ── chunked walk + month targeting + batched FX (P6) ───────────────────

def _multi_month_csv(months_amts: dict[str, list[float]]) -> str:
    rows = ["时间,金额,收支,分类,资产账户,账本,货币,备注"]
    for ym, amts in months_amts.items():
        y, m = ym.split("-")
        for i, amt in enumerate(amts, 1):
            rows.append(f"{y}-{m}-{i:02d} 12:00:00,{amt},支出,餐饮,八达通 w,日常,人民币,d{amt}")
    return "\n".join(rows) + "\n"


def _chunked_env(clean_db, tmp_path, monkeypatch, months_amts, note=""):
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 3)
    _mk_account("八达通 w")
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    p = tmp_path / "big.csv"
    p.write_text(_multi_month_csv(months_amts), encoding="utf-8")
    return str(p), note


async def test_chunk_granularity_ask_then_walk_descending(clean_db, tmp_path, monkeypatch):
    """Above the row cap: granularity ask → month blocks walked newest
    first → 继续 advances → 停 finishes with totals."""
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21], "2026-07": [30, 31]})

    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "分块对账" in ask and "按月处理还是按季度" in ask

    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    rep = r["pending_interrupt_reason"]
    assert "2026-07 块（1/3" in rep                     # newest first
    assert "疑似漏记 2 笔" in rep
    parked = r["preliminary_data"]
    assert parked["chunk_keys"] == ["2026-07", "2026-06", "2026-05"]

    done = await import_ledger_node(_resume(path, parked, "全部补记"))
    assert "累计补记 2 笔" in done["pending_interrupt_reason"]
    assert "下一块 2026-06" in done["pending_interrupt_reason"]

    nxt = await import_ledger_node(_resume(path, done["preliminary_data"], "继续"))
    assert "2026-06 块（2/3" in nxt["pending_interrupt_reason"]
    done2 = await import_ledger_node(_resume(path, nxt["preliminary_data"], "全部补记"))
    done3 = await import_ledger_node(_resume(path, done2["preliminary_data"], "停"))
    assert "本次导入完成：共补记 4 笔" in done3["reply"]
    assert "可删除原文件消息" in done3["reply"]


async def test_actionless_blocks_auto_skip(clean_db, tmp_path, monkeypatch):
    """A fully-recorded month auto-skips with a merged line."""
    _mk_account("八达通 w")
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 3)
    from app.models.account import Account as _A
    db2 = SessionLocal()
    acc_id = db2.query(_A).filter(_A.user_id == UID, _A.name == "八达通 w").first().id
    _mk_txn(acc_id, Decimal("20.0"), "2026-06-01T12:00:00", "AMZN")
    _mk_txn(acc_id, Decimal("21.0"), "2026-06-02T12:00:00", "AMZN")
    db2.close()
    path = tmp_path / "b.csv"
    path.write_text(_multi_month_csv({
        "2026-05": [10, 11], "2026-06": [20, 21], "2026-07": [30, 31]}), encoding="utf-8")

    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    rep = r["pending_interrupt_reason"]
    assert "2026-07 块（1/3" in rep          # newest actionable block first

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "全部补记"))
    nxt = await import_ledger_node(_resume(path, done["preliminary_data"], "继续"))
    rep2 = nxt["pending_interrupt_reason"]
    assert "已自动跳过 1 个无需处理的块：2026-06" in rep2
    assert "2026-05 块（3/3" in rep2          # skip advanced past June


async def test_month_range_answer_filters_chronologically(clean_db, tmp_path, monkeypatch):
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21], "2026-07": [30, 31], "2026-08": [40, 41]})

    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "只对 5-7月"))
    rep = r["pending_interrupt_reason"]
    assert "2026-05 块（1/3" in rep              # chronological for explicit ranges
    assert r["preliminary_data"]["chunk_keys"] == ["2026-05", "2026-06", "2026-07"]


async def test_note_carries_range_skips_granularity_ask(clean_db, tmp_path, monkeypatch):
    path, note = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21]}, note="对一下5月的账")
    r = await _run(path, text=note)
    rep = r["pending_interrupt_reason"]
    assert "分块对账" not in rep                    # range in the note skips the ask
    assert "2026-05 块（1/1" in rep
    assert "疑似漏记 2 笔" in rep


async def test_small_file_range_filter(clean_db, tmp_path, monkeypatch):
    """Below the chunk cap an explicit note range still filters entries."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w")
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    p = tmp_path / "s.csv"
    p.write_text(_multi_month_csv({"2026-08": [40, 41], "2026-09": [50]}), encoding="utf-8")

    r = await _run(str(p), text="只对9月")
    rep = r["pending_interrupt_reason"]
    assert "疑似漏记 1 笔" in rep
    assert "50" in rep and "40" not in rep.split("补记")[0]


async def test_note_month_range_scopes_account_ask(clean_db, tmp_path):
    """附言带了月份范围时，账户检查只看范围内的行：范围外才有的标签
    （零钱，9 月）不进账户问询，范围内标签的笔数也只数范围内的行。"""
    aug_card = [46237.5, "商户消费", "株式会社ＮＡＡ", "CHANEL", "支出", 906.96,
                "招商银行储蓄卡(7211)", "支付成功", "4200003225202600803", "/", "/"]
    path = _wechat_file(tmp_path, [aug_card, CARD, MATCHED])   # 8月/10月/9月(零钱)

    r = await _run(path, text="只对10月")
    ask = r["pending_interrupt_reason"]
    assert "有 1 个支付账户还没对上" in ask
    assert "招商银行储蓄卡(7211) —— 1 笔" in ask      # only the Oct row counts
    assert "零钱" not in ask and "2 笔" not in ask

    r2 = await import_ledger_node(_resume(path, r["preliminary_data"], "1=新建"))
    done = await _settle_ledger(path, r2)
    rep = done["pending_interrupt_reason"]
    assert "· 2026-10 块（1/1，1 笔）" in rep        # narrowed single-month block
    assert "2026-08" not in rep and "零钱" not in rep


async def test_note_scope_with_month_range_checks_in_range_rows(
        clean_db, tmp_path):
    """账户范围附言叠加月份范围（只导入招行的10月记录）：范围检查在
    过滤后的行上进行——8 月的招行行不进对账，零钱 label 根本不出现。"""
    acc_card = _mk_account("招行", number="6225 0000 0000 7211")
    _mk_account("零钱", atype=AccountType.wechat)
    aug_card = [46237.5, "商户消费", "株式会社ＮＡＡ", "CHANEL", "支出", 906.96,
                "招商银行储蓄卡(7211)", "支付成功", "4200003225202600803", "/", "/"]
    path = _wechat_file(tmp_path, [aug_card, CARD, MATCHED])

    r = await _settle_ledger(path, await _run(path, text="只导入招行的10月记录"))
    reason = r.get("pending_interrupt_reason") or r.get("reply") or ""
    assert "已按附言仅导入：招行" in reason
    assert "还没对上" not in reason                      # 7211 auto-maps via last-4
    assert "已跳过账户" not in reason                    # 零钱 row filtered out entirely
    assert "疑似漏记 1 笔" in reason                     # Oct card row only
    assert "2026-08" not in reason


async def test_note_month_range_no_rows_replies(clean_db, tmp_path):
    """跨度包含该月但一行都没有（8 月与 10 月夹着的 9 月）→ 直接告知，
    不带着空集走完映射/对账。"""
    aug_card = [46237.5, "商户消费", "株式会社ＮＡＡ", "CHANEL", "支出", 906.96,
                "招商银行储蓄卡(7211)", "支付成功", "4200003225202600803", "/", "/"]
    path = _wechat_file(tmp_path, [aug_card, CARD])      # 2026-08-03 ~ 2026-10-05

    r = await _run(path, text="只对9月")
    assert "附言指定的 2026-09 在文件里没有交易记录" in r.get("reply", "")
    assert "pending_interrupt_reason" not in r


async def test_note_month_range_scopes_category_proposals(
        clean_db, tmp_path, monkeypatch):
    """分类映射同样只看范围内的行：只有 8 月才出现的源分类（水果）
    不进建议清单，范围内分类的笔数也只数范围内的行。"""
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _cat_llm())
    _mk_category("餐饮")
    _mk_account("八达通 w")
    p = tmp_path / "cr.csv"
    p.write_text(
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-08-15 10:00:00,20.0,支出,水果,八达通 w,人民币,人民币," "\n"
        "2026-09-01 10:00:00,17.1,支出,蔬菜,八达通 w,人民币,人民币," "\n"
        "2026-09-02 10:00:00,18.2,支出,蔬菜,八达通 w,人民币,人民币," "\n",
        encoding="utf-8")

    r = await _run(str(p), text="只对9月")
    ask = r["pending_interrupt_reason"]
    assert "建议的分类映射" in ask
    assert "蔬菜 → 餐饮（2 笔）" in ask       # in-range rows only
    assert "水果" not in ask                  # out-of-range source category absent

    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "1=TestLedger"))
    rep = r["pending_interrupt_reason"]
    assert "疑似漏记 2 笔" in rep
    assert "2026-08" not in rep and "水果" not in rep


async def test_nav_month_jump_and_invalid(clean_db, tmp_path, monkeypatch):
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21], "2026-07": [30, 31]})
    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    parked = r["preliminary_data"]

    # finish the current block first, then navigate from the chunk_nav round
    done = await import_ledger_node(_resume(path, parked, "全部补记"))
    bad = await import_ledger_node(_resume(path, done["preliminary_data"], "2027-01"))
    assert "不在文件范围内" in bad["pending_interrupt_reason"]
    jump = await import_ledger_node(_resume(path, bad["preliminary_data"], "去 2026-05"))
    assert "2026-05 块（3/3" in jump["pending_interrupt_reason"]


async def test_batched_fx_success_and_failure(clean_db, tmp_path, monkeypatch):
    """Cross-currency records use ONE timeseries per (pair, month); a failed
    series parks the entry as 未核对 instead of converting at a wrong rate."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("日元现金")
    _mk_category("餐饮")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="日常", currency="HKD"))
        db.commit()
    finally:
        db.close()
    p = tmp_path / "fx.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-01 12:00:00,1000,支出,餐饮,日元现金,日常,日元,a\n"
                 "2026-09-02 12:00:00,2000,支出,餐饮,日元现金,日常,日元,b\n",
                 encoding="utf-8")

    calls = []
    def fake_series(cur, lg, start, end):
        calls.append((cur, lg, start, end))
        return {"2026-09-01": Decimal("0.05"), "2026-09-02": Decimal("0.06")}
    monkeypatch.setattr(li_mod, "get_rate_series", fake_series)

    r = await _run(str(p))
    parked = r["preliminary_data"]
    done = await import_ledger_node(_resume(str(p), parked, "全部补记"))
    out = done.get("reply") or done["pending_interrupt_reason"]
    assert "已补记 2 笔" in out
    assert len(calls) == 1                          # one batched call for the month
    db = SessionLocal()
    try:
        from app.models.transaction import Transaction as _T
        all_tx = db.query(_T).filter(_T.user_id == UID,
                                     _T.notes.like("导入对账补记%")).order_by(_T.id).all()
        assert all_tx[0].exchange_rate == Decimal("0.05")
        assert all_tx[1].exchange_rate == Decimal("0.06")
        assert all_tx[0].base_amount == Decimal("50.00")
    finally:
        db.close()

    # failed series → entries stay unrecorded with a clear error
    monkeypatch.setattr(li_mod, "get_rate_series", lambda *a, **kw: None)
    p2 = tmp_path / "fx2.csv"
    p2.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                  "2026-09-05 12:00:00,3000,支出,餐饮,日元现金,日常,日元,zz\n",
                  encoding="utf-8")
    r2 = await _run(str(p2))
    done2 = await import_ledger_node(_resume(str(p2), r2["preliminary_data"], "1"))
    out2 = done2.get("reply") or done2["pending_interrupt_reason"]
    assert "历史汇率不可得，未补记" in out2


async def test_ttl_recover_skips_recorded_blocks(clean_db, tmp_path, monkeypatch):
    """Lost pending → re-upload: deterministic re-walk, blocks whose entries
    were already recorded come back matched and auto-skip."""
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21]})
    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    parked = r["preliminary_data"]
    await import_ledger_node(_resume(path, parked, "全部补记"))   # June recorded

    # pending lost — a fresh message re-walks the same file
    again = await _run(path)
    again = await import_ledger_node(_resume(path, again["preliminary_data"], "按月"))
    rep = again["pending_interrupt_reason"]
    assert "已自动跳过 1 个无需处理的块：2026-06" in rep
    assert "2026-05 块（2/2" in rep


async def test_wechat_bill_chunked_walk_end_to_end(clean_db, tmp_path, monkeypatch):
    """Regression: a WeChat bill above the row cap walks blocks without the
    ledger ask re-firing on re-entry rounds and eating answers."""
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 3)
    _mk_account("零钱", atype=AccountType.wechat)
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="人民币日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    # 46175 ≈ 2026-06-02, 46205 ≈ 2026-07-02: two months, four rows > trigger 3
    rows = [
        [46175.5, "商户消费", "六月店A", "X", "支出", 11.0, "零钱", "支付成功", "4200003225202606001", "/", "/"],
        [46176.5, "商户消费", "六月店B", "X", "支出", 12.0, "零钱", "支付成功", "4200003225202606002", "/", "/"],
        [46205.5, "商户消费", "七月店A", "X", "支出", 21.0, "零钱", "支付成功", "4200003225202607001", "/", "/"],
        [46206.5, "商户消费", "七月店B", "X", "支出", 22.0, "零钱", "支付成功", "4200003225202607002", "/", "/"],
    ]
    path = _wechat_file(tmp_path, rows)

    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "记到哪个账本" in ask                        # wechat always asks first
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "人民币日常"))
    assert "分块对账" in r["pending_interrupt_reason"]   # granularity ask
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    assert "2026-07 块（1/2" in r["pending_interrupt_reason"]   # no ledger re-ask
    done = await import_ledger_node(_resume(path, r["preliminary_data"], "全部补记"))
    assert "累计补记" in done["pending_interrupt_reason"]
    stop = await import_ledger_node(_resume(path, done["preliminary_data"], "停"))
    assert "本次导入完成" in stop.get("reply", "")


async def test_multiround_block_stats_total(clean_db, tmp_path, monkeypatch):
    """Regression: recording a block across multiple action rounds must
    total correctly at the finish line."""
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21]})
    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    parked = r["preliminary_data"]

    part = await import_ledger_node(_resume(path, parked, "1"))          # one of two
    done = await import_ledger_node(_resume(path, part["preliminary_data"], "全部补记"))
    assert "累计补记 2 笔" in done["pending_interrupt_reason"]            # 1 + 1
    stop = await import_ledger_node(_resume(path, done["preliminary_data"], "停"))
    assert "共补记 2 笔" in stop.get("reply", "")


async def test_all_skipped_label_block_keeps_walking(clean_db, tmp_path, monkeypatch):
    """Regression: a block whose missing entries ALL carry skipped labels
    lands no actions — the walk must continue to the end, not dead-end."""
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21]})
    db = SessionLocal()
    try:
        db.query(Account).filter(Account.user_id == UID,
                                 Account.name == "八达通 w").delete()
        db.commit()
    finally:
        db.close()

    r = await _run(path)                                # account ask fires
    assert "支付账户还没对上" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "1=跳过"))
    r = await _settle_ledger(path, r)
    assert "分块对账" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按月"))
    # every block's entries are 账户已跳过 → all blocks walk-skip → finish
    assert "reply" in r
    assert "本次导入完成" in r["reply"]
    assert "自动跳过 2 个无需处理的块" in r["reply"]


async def test_ignore_advances_and_quarter_granularity(clean_db, tmp_path, monkeypatch):
    """忽略 abandons the current block; quarter blocks cover month jumps."""
    path, _ = _chunked_env(clean_db, tmp_path, monkeypatch, {
        "2026-05": [10, 11], "2026-06": [20, 21], "2026-07": [30, 31]})
    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "按季度"))
    rep = r["pending_interrupt_reason"]
    assert "2026-Q3 块（1/2" in rep                      # newest quarter first
    parked = r["preliminary_data"]
    assert parked["chunk_keys"] == ["2026-Q3", "2026-Q2"]

    ignored = await import_ledger_node(_resume(path, parked, "忽略"))
    assert "累计补记 0 笔" in ignored["pending_interrupt_reason"]
    jump = await import_ledger_node(_resume(path, ignored["preliminary_data"], "去 6月"))
    assert "2026-Q2 块（2/2" in jump["pending_interrupt_reason"]  # June covered by Q2


async def test_unknown_category_no_refire_across_chunk_rounds(clean_db, tmp_path, monkeypatch):
    """Regression (B2): an unmapped category confirms once; chunk_size and
    nav re-entries must not rebuild and re-fire the category ask."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 3)
    _mk_account("八达通 w")
    db = SessionLocal()
    try:
        db.add(Ledger(owner_id=UID, name="日常", currency="CNY"))
        db.commit()
    finally:
        db.close()
    # category 蔬菜 has no same-name category → proposals fire once
    p = tmp_path / "cat.csv"
    p.write_text(_multi_month_csv({"2026-05": [10, 11], "2026-06": [20, 21]}).replace(
        ",餐饮,", ",蔬菜,"), encoding="utf-8")

    r = await _run(str(p))
    assert "建议的分类映射" in r["pending_interrupt_reason"]
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "确认"))
    rep = r["pending_interrupt_reason"]
    assert "分块对账" in rep                      # granularity ask, NOT category again
    r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "按月"))
    assert "2026-06 块（1/2" in r["pending_interrupt_reason"]
    done = await import_ledger_node(_resume(str(p), r["preliminary_data"], "全部补记"))
    assert "分类映射" not in done["pending_interrupt_reason"]   # nav round stays clean
    assert "2026-05" in done["pending_interrupt_reason"]        # next block offered


async def test_ledger_round_rescan_picks_up_ui_created_ledger(clean_db, tmp_path, monkeypatch):
    """Regression (chat 2026-10-12 946-948): user creates the missing-currency
    ledger in the UI and replies 「已新建」— the round must rescan and accept
    the unique same-currency ledger instead of burning its last retry."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    _mk_category("餐饮")
    p = tmp_path / "usd.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,八达通 w,,USD,a\n",
                 encoding="utf-8")

    r = await _run(str(p))
    ask = r["pending_interrupt_reason"]
    assert "USD" in ask and "记到哪个账本" in ask

    db = SessionLocal()
    try:
        usd = Ledger(owner_id=UID, name="美元T", currency="USD")
        db.add(usd)
        db.commit()
        db.refresh(usd)
        usd_id = usd.id
    finally:
        db.close()

    try:
        done = await import_ledger_node(
            _resume(str(p), r["preliminary_data"], "已新建", asked=3))
        report = done.get("pending_interrupt_reason") or done.get("reply", "")
        assert "还是没对上账本" not in report        # asked=3 would give up pre-fix
        assert "疑似漏记 1 笔" in report
        assert done["preliminary_data"]["ledgers"]["USD"] == usd_id
    finally:
        db = SessionLocal()
        try:
            db.query(Ledger).filter(Ledger.owner_id == UID,
                                    Ledger.name == "美元T").delete()
            db.commit()
        finally:
            db.close()


async def test_chunk_walk_account_correction_moves_alias(clean_db, tmp_path, monkeypatch):
    """Regression (chat 2026-10-12 954-956): a label auto-mapped through a
    seeded alias (wechat→微信) must be correctable mid-walk —「wechat 对应的
    是 WechatHK」remaps, MOVES the alias off the wrong claimer, and re-renders
    the current block under the new mapping."""
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    monkeypatch.setattr(li_mod.agent_settings, "import_chunk_trigger_rows", 3)
    _mk_account("微信", atype=AccountType.wechat, aliases=["wechat"])
    wechathk_id = _mk_account("WechatHK", currency="HKD")
    _mk_category("餐饮")
    rows = ["2026-05-01 12:00:00,10,支出,餐饮,wechat,,人民币,a",
            "2026-05-02 12:00:00,11,支出,餐饮,wechat,,人民币,b",
            "2026-06-01 12:00:00,20,支出,餐饮,wechat,,人民币,c",
            "2026-07-01 12:00:00,30,支出,餐饮,wechat,,人民币,d"]
    p = tmp_path / "corr.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n" + "\n".join(rows) + "\n",
                 encoding="utf-8")

    try:
        r = await _run(str(p))                                  # granularity ask
        r = await import_ledger_node(_resume(str(p), r["preliminary_data"], "按月"))
        rep = r["pending_interrupt_reason"]
        assert "wechat→微信（自动）" in rep                     # the wrong automap

        fixed = await import_ledger_node(
            _resume(str(p), r["preliminary_data"], "Wechat 对应的是 WechatHK"))
        rep2 = fixed["pending_interrupt_reason"]
        assert "已把「wechat」改映射到「WechatHK」" in rep2
        assert "wechat→WechatHK（映射）" in rep2
        assert "2026-07 块" in rep2                             # same block re-parked
        parked_map = fixed["preliminary_data"]["account_map"]
        assert parked_map["wechat"] == wechathk_id
        assert "WeChat" not in parked_map   # cased reply must not fork a second key

        db = SessionLocal()
        try:
            wx = db.query(Account).filter(Account.user_id == UID, Account.name == "微信").one()
            hk = db.query(Account).filter(Account.user_id == UID, Account.name == "WechatHK").one()
            assert "wechat" not in (wx.aliases or [])           # alias moved out
            assert "wechat" in (hk.aliases or [])
        finally:
            db.close()

        # unknown label → correction declines, normal 没看懂 still applies
        miss = await import_ledger_node(
            _resume(str(p), fixed["preliminary_data"], "foo 对应的是 bar"))
        assert "没看懂这轮回复" in miss["pending_interrupt_reason"]

        # known label + bad target → named error, mapping untouched
        bad = await import_ledger_node(
            _resume(str(p), fixed["preliminary_data"], "wechat 对应的是 不存在户"))
        assert "不是你的账户" in bad["pending_interrupt_reason"]
        assert bad["preliminary_data"]["account_map"]["wechat"] == wechathk_id
    finally:
        db = SessionLocal()
        try:
            db.query(Account).filter(Account.user_id == UID,
                                     Account.name.in_(["微信", "WechatHK"])).delete()
            db.commit()
        finally:
            db.close()


def test_validated_norm_ops_forms():
    ok, dropped = li_mod._validated_norm_ops(json.dumps({"ops": [
        {"op": "skip", "index": 2, "to": 4},
        {"op": "map", "index": 1, "value": "招行"},
        {"op": "create", "index": 5, "value": "新建:USD"},
    ]}), "account", 5)
    assert ok == {2: "跳过", 3: "跳过", 4: "跳过", 1: "招行", 5: "新建:USD"}
    assert dropped == []

    ok, dropped = li_mod._validated_norm_ops(json.dumps({"ops": [
        {"op": "create", "index": 1},                     # category menu has no create
        {"op": "map", "index": 9, "value": "x"},          # out of the asked list
        {"op": "map", "index": 2},                        # map without a name
        {"op": "remap", "index": 3, "value": "y"},        # not in any mapping menu
        "nonsense",                                       # not an object
    ]}), "category", 3)
    assert ok == {} and len(dropped) == 5

    # legacy flat schema stays accepted (old mocks / model habits)
    ok, dropped = li_mod._validated_norm_ops('{"1": "跳过", "2": "招行"}', "account", 3)
    assert ok == {1: "跳过", 2: "招行"} and dropped == []


def test_validated_norm_ops_garbage_and_clamp():
    # garbage parses to an empty flat object — fails closed to nothing
    ok, _ = li_mod._validated_norm_ops("不是json", "account", 3)
    assert ok == {}
    ok, dropped = li_mod._validated_norm_ops('["跳过"]', "account", 3)
    assert ok == {} and dropped
    # to beyond the list clamps instead of dropping the whole op
    ok, _ = li_mod._validated_norm_ops(
        json.dumps({"ops": [{"op": "skip", "index": 2, "to": 99}]}), "ledger", 3)
    assert ok == {2: "跳过", 3: "跳过"}
    # reversed range swaps
    ok, _ = li_mod._validated_norm_ops(
        json.dumps({"ops": [{"op": "skip", "index": 3, "to": 2}]}), "ledger", 3)
    assert ok == {2: "跳过", 3: "跳过"}


async def test_account_llm_ops_schema_applied(clean_db, tmp_path, monkeypatch):
    """L2 speaking the ops contract ({ops:[...]}) lands the same as the
    legacy {序号:答案} — the validator translates down to the appliers."""
    class _OpsLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = json.dumps({"ops": [
                    {"op": "skip", "index": 2, "to": 3},
                    {"op": "create", "index": 1, "value": "新建"},
                ]}, ensure_ascii=False)
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _OpsLLM())
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL])
    r = await _run(path)

    done = await _settle_ledger(path, await import_ledger_node(
        _resume(path, r["preliminary_data"], "就按我说的办")))
    report = done["pending_interrupt_reason"]
    assert "招商银行储蓄卡（新建" in report
    assert "已跳过账户" in report and "零钱、零钱通" in report


def test_validated_action_ops_matrix():
    ops, dropped = li_mod._validated_action_ops(json.dumps({"ops": [
        {"op": "record", "index": 2, "to": 4},
        {"op": "fix", "key": "A", "verb": "改"},
        {"op": "fix", "key": "B"},                       # verb optional
        {"op": "fill", "key": "C"},
        {"op": "remap", "label": "WeChat", "value": "WechatHK"},   # CI → canonical
    ]}), n_missing=5, fix_keys={"A", "B"}, fill_keys={"C"},
        labels=["wechat", "零钱"])
    assert ops == [
        {"op": "record", "index": 2, "to": 4},
        {"op": "fix", "key": "A", "verb": "改"},
        {"op": "fix", "key": "B"},
        {"op": "fill", "key": "C"},
        {"op": "remap", "label": "wechat", "value": "WechatHK"},
    ]
    assert dropped == []

    ops, dropped = li_mod._validated_action_ops(json.dumps({"ops": [
        {"op": "record", "index": 0},                    # below the list
        {"op": "record", "index": 9},                    # above the list
        {"op": "fix", "key": "Z", "verb": "改"},         # key not in report
        {"op": "fix", "key": "A", "verb": "搞"},         # verb not whitelisted
        {"op": "fill", "key": "X"},                      # key not in report
        {"op": "remap", "label": "未知标签", "value": "招行"},   # label unknown
        {"op": "remap", "label": "wechat"},              # no target
        {"op": "teleport", "index": 1},                  # not in the menu
    ]}), n_missing=3, fix_keys={"A"}, fill_keys={"C"}, labels=["wechat"])
    assert ops == [] and len(dropped) == 8

    # to beyond the list clamps; reversed swaps
    ops, _ = li_mod._validated_action_ops(
        json.dumps({"ops": [{"op": "record", "index": 2, "to": 99}]}),
        n_missing=3, fix_keys=set(), fill_keys=set())
    assert ops == [{"op": "record", "index": 2, "to": 3}]
    ops, _ = li_mod._validated_action_ops(
        json.dumps({"ops": [{"op": "record", "index": 3, "to": 2}]}),
        n_missing=3, fix_keys=set(), fill_keys=set())
    assert ops == [{"op": "record", "index": 2, "to": 3}]

    # ignore mixed with actions loses; alone it survives
    parsed = li_mod._action_ops_to_parsed([
        {"op": "record", "index": 1, "to": 1}, {"op": "ignore"}])
    assert parsed["missing"] == {1} and parsed["ignore"] is False
    parsed = li_mod._action_ops_to_parsed([{"op": "ignore"}])
    assert parsed["ignore"] is True and not parsed["missing"]

    # non-ops JSON fails closed
    ops, dropped = li_mod._validated_action_ops("不是json", n_missing=2,
                                                fix_keys=set(), fill_keys=set())
    assert ops == [] and dropped


async def test_free_text_actions_via_llm_ops(clean_db, tmp_path, monkeypatch):
    """「把那几笔都记上」— regex grammar misses it, the L2 op fallback
    lands record ops through the untouched deterministic executor."""
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME])
    r = await _run(path)
    r = await import_ledger_node(_resume(path, r["preliminary_data"], "1=新建 2=跳过"))
    r = await _settle_ledger(path, r)                     # report parked
    assert "疑似漏记 1 笔" in r["pending_interrupt_reason"]

    class _OpsLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = json.dumps({"ops": [
                    {"op": "record", "index": 1},
                ]}, ensure_ascii=False)
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _OpsLLM())
    done = await import_ledger_node(_resume(path, r["preliminary_data"], "把那笔记上"))
    out = done.get("reply") or done.get("pending_interrupt_reason", "")
    assert "已补记 1 笔" in out


async def test_free_text_remap_via_llm_ops(clean_db, tmp_path, monkeypatch):
    """「wechat 那个弄成 WechatHK」— outside the correction regex's
    separators; the L2 remap op reaches the same alias-move redo."""
    _mk_account("微信", atype=AccountType.wechat, aliases=["wechat"])
    wechathk_id = _mk_account("WechatHK", currency="HKD")
    _mk_category("餐饮")
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    p = tmp_path / "freeremap.csv"
    p.write_text("时间,金额,收支,分类,资产账户,账本,货币,备注\n"
                 "2026-09-25 20:30:46,17.1,支出,餐饮,wechat,,人民币,a\n",
                 encoding="utf-8")
    r = await _run(str(p))                                # wechat auto→微信
    assert "wechat→微信（自动）" in r["pending_interrupt_reason"]

    class _OpsLLM:
        async def ainvoke(self, messages):
            class _Resp:
                content = json.dumps({"ops": [
                    {"op": "remap", "label": "wechat", "value": "WechatHK"},
                ]}, ensure_ascii=False)
            return _Resp()
    monkeypatch.setattr(li_mod, "get_text_llm", lambda temperature=0.0: _OpsLLM())
    fixed = await import_ledger_node(
        _resume(str(p), r["preliminary_data"], "wechat 那个弄成 WechatHK"))
    rep = fixed.get("pending_interrupt_reason") or fixed.get("reply", "")
    assert "已把「wechat」改映射到「WechatHK」" in rep
    assert fixed["preliminary_data"]["account_map"]["wechat"] == wechathk_id
    db = SessionLocal()
    try:
        db.query(Account).filter(Account.user_id == UID,
                                 Account.name.in_(["微信", "WechatHK"])).delete()
        db.commit()
    finally:
        db.close()


async def test_nav_on_fixes_only_park_renders_no_zero_header():
    # a park can carry fixes without missing; nav into it must not print
    # a "疑似漏记 0 笔" header (regression: review nit on empty pages)
    payload = {"stage": "import_actions", "source": None, "page": 1,
               "missing": [],
               "fixes": [{"key": "A", "kind": "amount", "txn_id": 1,
                          "fix": {"original_amount": "5"}, "detail": "金额差 1"}],
               "fills": []}
    r = await import_ledger_node({
        "user_id": UID, "text": "下页", "asked_count": 1,
        "pending_question": "上一条追问", "hitl_data": payload,
    })
    reason = r["pending_interrupt_reason"]
    assert "疑似漏记 0 笔" not in reason
    assert "仍可操作：A" in reason


def test_page_nav_tolerates_trailing_punctuation():
    from app.agent.graphs.classifier import _statement_answer_shaped

    assert li_mod._missing_page_lines([]) == ([], 1, 1)
    two_pages = {"page": 1, "missing": [{"date": "2026-08-01"}, {"date": "2026-08-02"}]}
    assert li_mod._page_nav_request("下页。", two_pages) == 2
    assert li_mod._page_nav_request("第2页！", two_pages) == 2
    assert li_mod._page_nav_request("下页", two_pages) == 2
    assert li_mod._page_nav_request("不是下页的意思", two_pages) is None
    # the zero-LLM bypass stays strict — punctuated nav rides the gate first
    assert not _statement_answer_shaped("下页。")
