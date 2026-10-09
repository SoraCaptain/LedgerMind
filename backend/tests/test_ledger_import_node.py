"""ledger_import node (P4) — parse → account mapping HITL → ledger →
report → confirm-gated actions, non-chunked path.

The LLM is only needed for unknown-schema column mapping — mocked at the
node's import site. wechat_pay files parse deterministically with no LLM.
"""

import json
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

_ACCOUNTS_MADE = ["招行", "招行二", "零钱", "零钱通", "WeChat Pay HK", "现金钱包", "招商银行储蓄卡", "不计入账户", "八达通 w"]
_LEDGERS_MADE = ["第二人民币本"]


@pytest.fixture(autouse=True)
def upload_dir(tmp_path, monkeypatch):
    # path validation happens in parse_statement_node before the routing;
    # the node itself reads state["file_path"] directly
    return tmp_path


@pytest.fixture()
def clean_db():
    yield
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


# ── happy path ─────────────────────────────────────────────────────────

async def test_wechat_full_flow_record_and_report(clean_db, tmp_path):
    acc_card = _mk_account("招行", number="6225 0000 0000 7211")
    acc_wallet = _mk_account("零钱", atype=AccountType.wechat)
    _mk_account("零钱通", atype=AccountType.wechat)
    _mk_txn(acc_wallet, Decimal("68.12"), "2026-09-03T12:00:00", "永辉超市")
    path = _wechat_file(tmp_path, [CARD, WALLET_INCOME, NEUTRAL, MATCHED])

    r = await _run(path)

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
        assert card_tx.txn_date == datetime(2026, 10, 5, 12, 0)   # time preserved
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
    r = await _run(path)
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


# ── account mapping HITL ───────────────────────────────────────────────

async def test_last4_multi_hit_asks_then_alias_persists(clean_db, tmp_path):
    a1 = _mk_account("招行", number="00007211")
    _mk_account("招行二", number="11117211")
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "招商银行储蓄卡(7211)" in ask and "尾号都是" in ask

    done = await import_ledger_node(_resume(path, r["preliminary_data"], f"1=招行"))
    assert "招商银行储蓄卡(7211)→招行（映射）" in done["pending_interrupt_reason"]
    assert "漏记 1 笔" in done["pending_interrupt_reason"]

    db = SessionLocal()
    try:
        acc = db.get(Account, a1)
        assert "招商银行储蓄卡(7211)" in (acc.aliases or [])
    finally:
        db.close()

    # re-import the same file: alias + number ambiguity resolved silently
    again = await _run(_wechat_file(tmp_path, [CARD], name="wx2.xlsx"))
    assert "pending_interrupt_reason" not in again or "还没对上" not in again.get(
        "pending_interrupt_reason", "")


async def test_create_wallet_and_skip(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [WALLET_INCOME, NEUTRAL])
    r = await _run(path)
    ask = r["pending_interrupt_reason"]
    assert "零钱" in ask

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "1=新建 2=跳过"))
    report = done["pending_interrupt_reason"]
    assert "零钱→零钱（新建）" in report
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


async def test_card_create_stores_last4(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    done = await import_ledger_node(_resume(path, r["preliminary_data"], "1=新建"))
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

    done = await import_ledger_node(_resume(path, r["preliminary_data"], "现金钱包"))
    assert "零钱→现金钱包（映射）" in done["pending_interrupt_reason"]


async def test_give_up_after_three_rounds_lists_unaccounted(clean_db, tmp_path):
    path = _wechat_file(tmp_path, [CARD])
    r = await _run(path)
    # resume with asked_count beyond threshold and a non-answer
    done = await import_ledger_node(_resume(path, r["preliminary_data"], "不知道", asked=4))
    report = done["pending_interrupt_reason"] if "pending_interrupt_reason" in done \
        else done.get("reply", "")
    assert "账户未映射" in report


async def test_offbook_label_prefers_offbook_account(clean_db, tmp_path):
    _mk_account("不计入账户", off_book=True)
    path = _wechat_file(tmp_path, [[46300.5, "商户消费", "公司代付", "团建", "支出", 100.0,
                                "不计入账户", "支付成功", "4200003225202610055", "/", "/"]])
    r = await _run(path)
    assert "不计入账户→不计入账户（自动）" in r["pending_interrupt_reason"]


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

    r = await _run(path)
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
    r = await _run(path)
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


GENERIC_MAP = {
    "date_col": 0, "amount_col": 1, "direction_col": 2,
    "direction_map": {"支出": "expense", "收入": "income"},
    "account_col": 4, "currency_col": 6, "category_col": 3,
    "merchant_col": None, "title_col": None, "notes_col": 7, "date_format": None,
}


async def test_generic_csv_via_llm_mapping(clean_db, tmp_path, monkeypatch):
    monkeypatch.setattr(li_mod, "get_text_llm", _mock_llm(GENERIC_MAP))
    _mk_account("八达通 w", atype=AccountType.other)
    csv_text = (
        "时间,金额,收支,分类,资产账户,账本,货币,备注\n"
        "2026-09-25 20:30:46,17.1,支出,交通,八达通 w,人民币,人民币,\n"
    )
    p = tmp_path / "tuan.csv"
    p.write_text(csv_text, encoding="utf-8")

    r = await _run(str(p))
    assert "疑似漏记 1 笔" in r["pending_interrupt_reason"]
    parked = r["preliminary_data"]
    item = parked["missing"][0]
    assert item["txn_dt"] == "2026-09-25T20:30:46"

    done = await import_ledger_node(_resume(str(p), parked, "1"))
    assert "已补记 1 笔" in done["reply"]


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
