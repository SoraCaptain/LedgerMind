"""Layer B+ — full feature matrix on real PostgreSQL (Alembic schema).

Covers everything shipped in the 2026-09/10 hardening sprint, end to end
through REST and the agent runtime:

1. REST CRUD — accounts (aliases/off-book), transactions (all fields incl.
   ledger move + currency), attachments (0-3 + lifecycle), chat messages
   (history + single delete with image cleanup), ledgers.
2. FX — rate endpoint, manual/live rate conversion on create & edit,
   cross-currency ledger moves, receipt-time tz conversion, off-book stats
   exclusion.
3. Name resolution — CI exact, aliases, contains, near-tie similarity,
   category synonyms, currency-matched cash suggestions.
4. Agent multimodal — text-only, image-only, image+text (note-as-account,
   note-as-amount), the account-ask loop regression, and the runtime-level
   currency-mismatch ①②③ menu (reachable since the asked/user_choice fix).

All LLM/OCR calls are mocked (canned payloads); DB and HTTP layers are real.
"""

import io
import json
import os
from datetime import datetime
from decimal import Decimal

import pytest
from PIL import Image

pytestmark = pytest.mark.integration


# ── shared helpers ────────────────────────────────────────────────────────────


def _jpeg(path: str, width=800, height=600, color=(90, 120, 200)) -> str:
    Image.new("RGB", (width, height), color).save(path, "JPEG", quality=90)
    return path


@pytest.fixture()
def store_dirs(tmp_path, monkeypatch):
    """Redirect BOTH image stores to a temp dir (never touch real data)."""
    from app.core.config import settings
    import app.routers.upload as upload_mod

    atts = tmp_path / "atts"
    ups = tmp_path / "ups"
    atts.mkdir()
    ups.mkdir()
    monkeypatch.setattr(settings, "ATTACHMENT_DIR", str(atts))
    monkeypatch.setattr(upload_mod, "UPLOAD_DIR", str(ups))
    return {"atts": atts, "ups": ups}


@pytest.fixture()
def rates(monkeypatch):
    """Pin every get_rate reference the routers/services hold (from,to)->r."""
    table: dict[tuple[str, str], float | None] = {}

    def fake(f, t, on_date=None):
        return table.get((f.upper(), t.upper()))

    import app.routers.currencies as cur_mod
    import app.routers.transactions as tx_mod
    import app.services.account_balance as bal_mod
    import app.services.account_currency as acc_cur

    for mod in (cur_mod, tx_mod, bal_mod):
        monkeypatch.setattr(mod, "get_rate", fake)
    monkeypatch.setattr(acc_cur, "get_rate", fake)
    return table


@pytest.fixture()
def receipt_stub(tmp_path, monkeypatch):
    """Mock OCR + extraction inside the receipts node; returns a setter.

    set(ocr_text=..., fields=...) arms the next parse; image files still need
    to exist on disk (the node guards with os.path.isfile)."""
    import app.agent.graphs.nodes.receipts as rm

    state = {"ocr": {"text": "SHOP TOTAL 100"}, "fields": {}}

    class _OCR:
        @staticmethod
        def invoke(payload):
            return json.dumps(state["ocr"], ensure_ascii=False)

    class _VLM:
        @staticmethod
        def invoke(payload):
            return json.dumps({"text": "", "source": "vlm"})

    class _LLM:
        async def ainvoke(self, messages):
            return type("R", (), {"content": json.dumps(state["fields"], ensure_ascii=False)})()

    monkeypatch.setattr(rm, "ocr_image_tool", _OCR)
    monkeypatch.setattr(rm, "vlm_understand_image_tool", _VLM)
    monkeypatch.setattr(rm, "get_text_llm", lambda temperature=0.0: _LLM())

    def set(ocr_text: str, fields: dict):
        state["ocr"] = {"text": ocr_text, "source": "ocr"}
        state["fields"] = fields

    return set


def _classifier(fake_llm, intent: str, data: dict | None = None, **kw):
    fake_llm({"intent": intent, "confidence": 0.95, "data": data or {}, **kw})


def _seed_as(client, seed_user, phone, **kw):
    """Seed a user and immediately impersonate it — every authenticated call
    below then acts as that user (identity comes from the token)."""
    user, ledger = seed_user(phone, **kw)
    client.impersonate(user.id)
    return user, ledger


# ══ 1. REST CRUD ══════════════════════════════════════════════════════════════


class TestAccountCrud:
    def test_create_with_aliases_and_off_book(self, client, seed_user):
        user, _ = _seed_as(client, seed_user, "+8529000001")
        r = client.post("/api/v1/accounts/?user_id=%d" % user.id, json={
            "name": "公司卡", "type": "credit_card", "default_currency": "HKD",
            "aliases": ["Corp", " corp ", ""], "off_book": True,
        })
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["aliases"] == ["Corp"]  # stripped + CI-deduped
        assert body["off_book"] is True

    def test_create_duplicate_ci_409(self, client, seed_user):
        user, _ = _seed_as(client, seed_user, "+8529000002", accounts=())
        client.post("/api/v1/accounts/?user_id=%d" % user.id,
                    json={"name": "Cash", "type": "cash", "default_currency": "HKD"})
        r = client.post("/api/v1/accounts/?user_id=%d" % user.id,
                        json={"name": "CASH", "type": "cash", "default_currency": "CNY"})
        assert r.status_code == 409

    def test_update_rename_aliases_off_book(self, client, seed_user, db):
        user, _ = _seed_as(client, seed_user, "+8529000003")
        acc = client.post("/api/v1/accounts/?user_id=%d" % user.id,
                          json={"name": "旧名", "type": "cash", "default_currency": "HKD"}).json()
        r = client.put("/api/v1/accounts/%d?user_id=%d" % (acc["id"], user.id),
                       json={"name": "新名", "aliases": ["aka"], "off_book": True})
        assert r.status_code == 200
        body = r.json()
        assert body["name"] == "新名" and body["aliases"] == ["aka"] and body["off_book"] is True

    def test_delete_blocked_by_txn_then_ok(self, client, seed_user, db):
        from app.models.transaction import Transaction, TransactionType

        user, ledger = _seed_as(client, seed_user, "+8529000004")
        from app.models.account import Account
        acc = db.query(Account).filter(Account.user_id == user.id).first()
        db.add(Transaction(type=TransactionType.expense, ledger_id=ledger.id, user_id=user.id,
                           account_id=acc.id, original_amount=5, currency="HKD",
                           base_amount=5, base_currency="HKD"))
        db.commit()
        r1 = client.delete("/api/v1/accounts/%d?user_id=%d" % (acc.id, user.id))
        assert r1.status_code == 409

        db.query(Transaction).filter(Transaction.user_id == user.id).delete()
        db.commit()
        r2 = client.delete("/api/v1/accounts/%d?user_id=%d" % (acc.id, user.id))
        assert r2.status_code == 204


class TestTransactionCrud:
    def _mk(self, client, user, ledger, **over):
        payload = {"type": "expense", "ledger_id": ledger.id, "account_id": 1,
                   "original_amount": "100", "currency": ledger.currency}
        payload.update(over)
        return client.post("/api/v1/transactions/", json=payload).json()

    def test_full_field_edit(self, client, seed_user, db, rates):
        from app.models.account import Account, AccountType
        from app.models.category import Category, CategoryType
        from app.models.ledger import Ledger

        user, ledger = _seed_as(client, seed_user, "+8529000011", currency="CNY")
        acc2 = Account(user_id=user.id, name="编辑卡", type=AccountType.bank, default_currency="CNY")
        cat = Category(user_id=user.id, name="购物", type=CategoryType.expense)
        led2 = Ledger(owner_id=user.id, name="编辑账本", currency="CNY")
        db.add_all([acc2, cat, led2])
        db.commit()
        tx = self._mk(client, user, ledger)
        tid = tx["id"]

        r = client.put("/api/v1/transactions/%d" % tid, json={
            "title": "新标题", "original_amount": "200", "merchant": "M",
            "notes": "N", "category_id": cat.id, "account_id": acc2.id,
            "ledger_id": led2.id,
        })
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["title"] == "新标题" and Decimal(body["original_amount"]) == 200
        assert body["merchant"] == "M" and body["notes"] == "N"
        assert body["category_id"] == cat.id and body["account_id"] == acc2.id
        assert body["ledger_id"] == led2.id  # same-currency move relinks only

        # clearing: '' merchant/notes, null category
        r2 = client.put("/api/v1/transactions/%d" % tid, json={"merchant": "", "notes": "", "category_id": None})
        assert r2.status_code == 200
        assert r2.json()["merchant"] == "" and r2.json()["notes"] == ""
        assert r2.json()["category_id"] is None

    def test_transfer_and_adjustment_shapes(self, client, seed_user, db):
        from app.models.account import Account, AccountType

        user, ledger = _seed_as(client, seed_user, "+8529000012", currency="CNY")
        db.add(Account(user_id=user.id, name="卡B", type=AccountType.bank, default_currency="CNY"))
        db.commit()
        accs = {a.name: a.id for a in db.query(Account).filter(Account.user_id == user.id)}
        tr = client.post("/api/v1/transactions/", json={
            "type": "transfer", "ledger_id": ledger.id, "account_id": accs["现金"],
            "to_account_id": accs["卡B"], "original_amount": "50", "currency": "CNY",
        }).json()
        assert tr["to_account_id"] == accs["卡B"]

        adj = client.post("/api/v1/transactions/", json={
            "type": "adjustment", "ledger_id": None, "account_id": accs["现金"],
            "original_amount": "-25", "currency": "CNY",
        }).json()
        assert adj["ledger_id"] is None and adj["base_currency"] == "CNY"

    def test_delete_txn_cascades_attachments(self, client, seed_user, store_dirs):
        user, ledger = _seed_as(client, seed_user, "+8529000013", currency="CNY")
        tx = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": 1,
            "original_amount": "10", "currency": "CNY"}).json()
        img = io.BytesIO()
        Image.new("RGB", (400, 300), "red").save(img, "JPEG")
        up = client.post("/api/v1/transactions/%d/attachments" % tx["id"],
                         files={"files": ("r.jpg", img.getvalue(), "image/jpeg")})
        assert up.status_code == 201
        assert len(list(store_dirs["atts"].rglob("*.jpg"))) == 2  # orig + thumb

        assert client.delete("/api/v1/transactions/%d" % tx["id"]).status_code == 204
        assert list(store_dirs["atts"].rglob("*.jpg")) == []  # files gone too
        assert client.get("/api/v1/transactions/%d/attachments" % tx["id"]).status_code == 404


class TestAttachmentRules:
    def test_cap_of_three_and_422_on_fourth(self, client, seed_user):
        user, ledger = _seed_as(client, seed_user, "+8529000021", currency="CNY")
        tx = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": 1,
            "original_amount": "10", "currency": "CNY"}).json()
        buf = io.BytesIO()
        Image.new("RGB", (300, 300), "blue").save(buf, "JPEG")
        for _ in range(3):
            r = client.post("/api/v1/transactions/%d/attachments" % tx["id"],
                            files={"files": ("a.jpg", buf.getvalue(), "image/jpeg")})
            assert r.status_code == 201
        r4 = client.post("/api/v1/transactions/%d/attachments" % tx["id"],
                         files={"files": ("b.jpg", buf.getvalue(), "image/jpeg")})
        assert r4.status_code == 422

    def test_shortest_edge_1024_and_thumb(self, client, seed_user):
        user, ledger = _seed_as(client, seed_user, "+8529000022", currency="CNY")
        tx = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": 1,
            "original_amount": "10", "currency": "CNY"}).json()
        buf = io.BytesIO()
        Image.new("RGB", (3000, 1500), "green").save(buf, "JPEG", quality=95)
        r = client.post("/api/v1/transactions/%d/attachments" % tx["id"],
                        files={"files": ("big.jpg", buf.getvalue(), "image/jpeg")})
        att = r.json()[0]
        assert (att["width"], att["height"]) == (2048, 1024)  # shortest edge = 1024

        orig = Image.open(io.BytesIO(client.get("/api/v1/attachments/key/%s" % att["storage_key"]).content))
        assert min(orig.size) == 1024
        thumb = Image.open(io.BytesIO(client.get("/api/v1/attachments/key/%s?size=thumb" % att["storage_key"]).content))
        assert max(thumb.size) == 300


class TestChatMessageApi:
    async def test_delete_message_removes_image(self, client, seed_user, store_dirs):
        user, _ = _seed_as(client, seed_user, "+8529000031")  # delete is scoped to the token user
        buf = io.BytesIO()
        Image.new("RGB", (500, 400), "red").save(buf, "JPEG")
        up = client.post("/api/v1/upload/", files={"file": ("x.jpg", buf.getvalue(), "image/jpeg")}).json()
        fname = up["filename"]
        assert (store_dirs["ups"] / fname).exists()

        from app.models.chat_message import ChatMessage
        from app.database import SessionLocal
        s = SessionLocal()
        s.add(ChatMessage(user_id=user.id, session_id=f"user:{user.id}", role="user",
                          content="", image_url=up["url"]))
        s.commit()
        mid = s.query(ChatMessage).filter(ChatMessage.user_id == user.id).first().id
        s.close()

        r = client.delete("/api/v1/agent/messages/%d?user_id=%d" % (mid, user.id))
        assert r.status_code == 204
        assert not (store_dirs["ups"] / fname).exists()
        base = fname.rsplit(".", 1)[0]
        assert not (store_dirs["ups"] / f"{base}.thumb.jpeg").exists()


# ══ 2. FX & off-book stats ════════════════════════════════════════════════════


class TestFx:
    def test_rate_endpoint(self, client, seed_user, rates):
        rates[("JPY", "CNY")] = 0.048
        r = client.get("/api/v1/currencies/rate?from_currency=jpy&to_currency=cny")
        assert r.status_code == 200
        assert r.json() == {"from": "JPY", "to": "CNY", "rate": 0.048, "date": None}
        rates[("XXX", "YYY")] = None
        assert client.get("/api/v1/currencies/rate?from_currency=xxx&to_currency=yyy").status_code == 503

    def test_foreign_txn_manual_rate_and_edit_recompute(self, client, seed_user, rates):
        user, ledger = _seed_as(client, seed_user, "+8529000041", currency="CNY")
        tx = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": 1,
            "original_amount": "1000", "currency": "JPY", "exchange_rate": "0.05",
        }).json()
        assert Decimal(tx["exchange_rate"]) == Decimal("0.05")
        assert Decimal(tx["base_amount"]) == Decimal("50.0000")
        assert tx["foreign_currency"] == "JPY"  # create derives the markers
        assert Decimal(tx["foreign_currency_rate"]) == Decimal("0.05")

        rates[("JPY", "CNY")] = 0.06
        # amount-only edit KEEPS the recorded rate (original conversion preserved)
        r = client.put("/api/v1/transactions/%d" % tx["id"], json={"original_amount": "2000"})
        body = r.json()
        assert Decimal(body["base_amount"]) == Decimal("100.0000")
        # an explicit new rate recomputes
        r = client.put("/api/v1/transactions/%d" % tx["id"], json={"exchange_rate": "0.06"})
        body = r.json()
        assert Decimal(body["base_amount"]) == Decimal("120.0000")
        assert body["foreign_currency"] == "JPY"  # edit syncs the markers

        # currency switch back to the ledger currency clears the conversion
        r2 = client.put("/api/v1/transactions/%d" % tx["id"], json={"currency": "CNY"})
        b2 = r2.json()
        assert b2["exchange_rate"] is None and Decimal(b2["base_amount"]) == 2000
        assert b2["foreign_currency"] is None

    def test_cross_currency_ledger_move_recomputes(self, client, seed_user, db, rates):
        from app.models.ledger import Ledger

        user, ledger = _seed_as(client, seed_user, "+8529000042", currency="CNY")
        hkd = Ledger(owner_id=user.id, name="港账", currency="HKD")
        db.add(hkd)
        db.commit()
        tx = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": 1,
            "original_amount": "100", "currency": "CNY"}).json()

        rates[("CNY", "HKD")] = 1.1
        r = client.put("/api/v1/transactions/%d" % tx["id"], json={"ledger_id": hkd.id})
        body = r.json()
        assert body["ledger_id"] == hkd.id and body["base_currency"] == "HKD"
        assert Decimal(body["base_amount"]) == Decimal("110.0000")
        assert body["foreign_currency"] == "CNY"

    def test_off_book_stats_exclusion_and_toggle(self, client, seed_user, db, rates):
        from app.models.account import Account, AccountType

        user, ledger = _seed_as(client, seed_user, "+8529000043", currency="CNY")
        corp = Account(user_id=user.id, name="公司卡", type=AccountType.credit_card,
                       default_currency="CNY", off_book=True)
        db.add(corp)
        db.commit()
        post = client.post("/api/v1/transactions/", json={
            "type": "expense", "ledger_id": ledger.id, "account_id": corp.id,
            "original_amount": "500", "currency": "CNY"})
        assert post.status_code == 201, post.text

        def _expense(summary: dict) -> Decimal:
            # a missing CNY group means "no in-book expense" — same as 0
            g = next((g for g in summary["groups"] if g["base_currency"] == "CNY"), None)
            return Decimal(str(g["total_expense"])) if g else Decimal("0")

        s = client.get("/api/v1/reports/summary").json()
        assert _expense(s) == 0  # excluded by default
        s_all = client.get("/api/v1/reports/summary?include_off_book=true").json()
        assert _expense(s_all) == 500

        client.put("/api/v1/accounts/%d?user_id=%d" % (corp.id, user.id), json={"off_book": False})
        s2 = client.get("/api/v1/reports/summary").json()
        assert _expense(s2) == 500  # toggled back in


# ══ 3. Name resolution ════════════════════════════════════════════════════════


class TestNameResolution:
    def test_account_tiers(self, client, seed_user, db):
        from app.agent.graphs.resolvers import _resolve_account
        from app.models.account import Account, AccountType

        user, _ = _seed_as(client, seed_user, "+8529000051")
        db.add_all([
            Account(user_id=user.id, name="招商银行", type=AccountType.bank,
                    default_currency="CNY", aliases=["CMB"]),
            Account(user_id=user.id, name="WechatHK", type=AccountType.wechat, default_currency="HKD"),
        ])
        db.commit()

        assert _resolve_account(db, "CMB", user.id)[1] == "alias"
        assert _resolve_account(db, "wechathk", user.id)[1] == "exact"  # CI exact
        assert _resolve_account(db, "招商", user.id)[1] == "fuzzy"      # contains
        acc, reason = _resolve_account(db, "招商银行B", user.id)
        assert acc is not None and reason == "similar"

    def test_category_synonym_travel(self, client, seed_user, db):
        from app.agent.graphs.resolvers import _resolve_category
        from app.models.category import Category, CategoryType

        user, _ = _seed_as(client, seed_user, "+8529000052")
        db.add(Category(user_id=user.id, name="旅行", type=CategoryType.expense))
        db.commit()
        assert _resolve_category(db, "旅游", user.id).name == "旅行"

    async def test_agent_off_book_synonyms(self, fake_llm, agent_rt, seed_user, db):
        from app.models.account import Account, AccountType

        user, _ = seed_user("+8529000053")
        db.add(Account(user_id=user.id, name="报销卡", type=AccountType.credit_card,
                       default_currency="HKD"))
        db.commit()
        _classifier(fake_llm, "update_account",
                    {"name": "报销卡", "updates": {"off_book": "代付"}})
        r = await agent_rt.chat(text="报销卡是代付的", user_id=user.id)
        assert "转为表外" in r["reply"]
        db.expire_all()
        acc = db.query(Account).filter(Account.name == "报销卡").first()
        assert acc.off_book is True


# ══ 4. Agent multimodal (text / image / both) ═════════════════════════════════


def _receipt_fields(**over):
    base = {"type": "expense", "amount": 100, "currency": "CNY",
            "account": "现金", "category": "饮食", "merchant": "测试店",
            "date": None, "item_lines": [{"name": "A", "qty": 1, "total": 100}]}
    base.update(over)
    return base


class TestAgentTextFlows:
    async def test_plain_record_and_ledger_switch_menu(self, fake_llm, agent_rt, seed_user, db):
        from app.models.ledger import Ledger

        user, jpy = seed_user("+8529000061", currency="JPY")
        db.add(Ledger(owner_id=user.id, name="港账", currency="HKD"))
        db.commit()

        # 1) HKD income in a JPY ledger → mismatch menu (objective check)
        _classifier(fake_llm, "record_transaction",
                    {"type": "income", "amount": 60, "currency": "HKD", "account": "现金",
                     "title": "药费"})
        r1 = await agent_rt.chat(text="收入 现金 60 报销", user_id=user.id)
        assert "①" in r1["reply"] and "③" in r1["reply"]

        # 2) 「3」 — menu answer goes straight back to the asking flow
        r2 = await agent_rt.chat(text="3", user_id=user.id)
        assert "切到哪本账本" in r2["reply"] and "港账（HKD）" in r2["reply"]

        # 3) ledger name — deterministic switch + record (no re-typing)
        r3 = await agent_rt.chat(text="港账", user_id=user.id)
        assert "已记录 income" in r3["reply"] and "已切换到账本「港账」" in r3["reply"]

        from app.models.transaction import Transaction
        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        hkd = db.query(Ledger).filter(Ledger.name == "港账").one()
        assert tx.ledger_id == hkd.id
        db.expire_all()  # runtime wrote via its own session
        from app.models.user import User
        assert db.get(User, user.id).last_ledger_id == hkd.id  # active switched


class TestAgentImageFlows:
    async def test_image_with_account_note_records_directly(
        self, fake_llm, agent_rt, seed_user, db, receipt_stub, tmp_path
    ):
        from app.models.account import Account, AccountType

        user, ledger = seed_user("+8529000071", currency="CNY")
        db.add(Account(user_id=user.id, name="储蓄卡", type=AccountType.bank,
                       default_currency="CNY"))
        db.commit()
        img = _jpeg(str(tmp_path / "r1.jpg"))

        # classifier fires for image+text; the image rerouting maps it into
        # parse_receipt regardless of which intent the canned LLM picked
        _classifier(fake_llm, "record_transaction", {"account": "储蓄卡"})
        receipt_stub("GOZZO 合計 190", _receipt_fields(
            amount=190, account="储蓄卡", date="2026-10-01 12:30"))
        r = await agent_rt.chat(text="储蓄卡", user_id=user.id, image_path=img, tz_offset=-540)
        assert "已从小票识别并记录" in r["reply"], r
        assert "12:30" in r["reply"]  # receipt local time shown

        from app.models.transaction import Transaction
        tx = db.query(Transaction).filter(Transaction.user_id == user.id).one()
        assert tx.txn_date.strftime("%H:%M") == "03:30"  # JST→UTC
        assert tx.item_lines

    async def test_image_cash_label_asks_then_answer_records(
        self, fake_llm, agent_rt, seed_user, db, receipt_stub, tmp_path
    ):
        user, ledger = seed_user("+8529000072", currency="CNY")
        img = _jpeg(str(tmp_path / "r2.jpg"))

        # pure image → deterministic parse_receipt (no classifier call at all)
        receipt_stub("TOTAL 100 現金", _receipt_fields(account="现金"))
        r1 = await agent_rt.chat(text="", user_id=user.id, image_path=img)
        assert "用哪个账户记" in r1["reply"]  # cash is a payment METHOD, asks

        # answer names an account with a DIFFERENT currency — user's word wins
        from app.models.account import Account, AccountType
        db.add(Account(user_id=user.id, name="美元卡", type=AccountType.credit_card,
                       default_currency="USD"))
        db.commit()
        r2 = await agent_rt.chat(text="美元卡", user_id=user.id)
        assert "已从小票识别并记录" in r2["reply"], r2
        assert "按你的确认记账" in r2["reply"]  # no infinite re-ask

    async def test_note_as_amount_overrides_receipt(
        self, fake_llm, agent_rt, seed_user, db, receipt_stub, tmp_path
    ):
        user, ledger = seed_user("+8529000073", currency="CNY")
        img = _jpeg(str(tmp_path / "r3.jpg"))
        _classifier(fake_llm, "record_transaction", {})
        receipt_stub("TOTAL 100", _receipt_fields(amount=100, account="现金"))
        # 「午餐 777」: note carries no account → the cash label still asks,
        # but with the NOTE amount (777), not the receipt's 100
        r1 = await agent_rt.chat(text="午餐 777", user_id=user.id, image_path=img)
        assert "这笔 777" in r1["reply"], r1

        # second round = the receipts MERGE LLM; the real one echoes the saved
        # fields (incl. the note amount) — arm the stub accordingly
        receipt_stub("TOTAL 100", _receipt_fields(amount=777, account="现金"))
        r2 = await agent_rt.chat(text="现金", user_id=user.id)
        assert "已从小票识别并记录" in r2["reply"], r2
        assert "777" in r2["reply"]
