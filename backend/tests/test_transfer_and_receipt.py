"""Transfer destination + receipt payment-account HITL.

Covers two regressions:
1. `record_transaction` transfers must persist `to_account_id` (previously the
   destination was silently dropped, so transfer_in never counted anywhere).
2. `parse_receipt` must not silently fall back to the user's first account when
   the receipt's payment account is missing/unresolvable — it asks the user.

NOTE: durable SessionLocal() commits (handler nodes open their own
engine-bound sessions) — same pattern as tests/test_update_account.py.
"""

import json
from decimal import Decimal

from app.agent.graphs.ledger_graph import parse_receipt_node, record_transaction_node
from app.database import SessionLocal
from app.models.account import Account, AccountType
from app.models.transaction import Transaction

UID = 1  # seeded test user / ledger 1 (CNY)


def _mk_account(name: str, uid: int = UID, currency: str = "CNY") -> int:
    db = SessionLocal()
    try:
        acc = Account(user_id=uid, name=name, type=AccountType.cash, default_currency=currency)
        db.add(acc)
        db.commit()
        db.refresh(acc)
        return acc.id
    finally:
        db.close()


def _seed_last_used(account_id: int, ledger_id: int = 1) -> None:
    """Make this account the user's most-recently-used one — the receipt
    fallback default. Needed for determinism in the FULL suite, where other
    files leave their own recent txns behind."""
    db = SessionLocal()
    try:
        db.add(Transaction(
            type="expense", ledger_id=ledger_id, user_id=UID, account_id=account_id,
            original_amount=1, currency="CNY", base_amount=1, base_currency="CNY",
            title="seed-last-used",
        ))
        db.commit()
    finally:
        db.close()


def _cleanup(acc_ids=()) -> None:
    db = SessionLocal()
    try:
        ids = list(acc_ids)
        if ids:
            db.query(Transaction).filter(Transaction.account_id.in_(ids)).delete(synchronize_session=False)
            db.query(Transaction).filter(Transaction.to_account_id.in_(ids)).delete(synchronize_session=False)
            db.query(Account).filter(Account.id.in_(ids)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _tx_for_account(account_id: int) -> Transaction | None:
    db = SessionLocal()
    try:
        tx = (
            db.query(Transaction)
            .filter(Transaction.account_id == account_id)
            .order_by(Transaction.id.desc())
            .first()
        )
        if tx is not None:
            db.expunge(tx)
        return tx
    finally:
        db.close()


def _state(prelim: dict, **extra) -> dict:
    s = {
        "text": "测试",
        "user_id": UID,
        "current_ledger_id": 1,
        "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger",
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "preliminary_data": prelim,
    }
    s.update(extra)
    return s


# ── transfer: destination account ────────────────────────────────────────────


async def test_transfer_missing_to_account_asks():
    result = await record_transaction_node(_state({
        "type": "transfer", "amount": 100, "currency": "CNY", "account": "TRF工资卡",
    }))
    assert "转入哪个账户" in (result.get("pending_interrupt_reason") or "")
    assert result.get("intent") == "record_transaction"


async def test_transfer_persists_to_account_id():
    src = _mk_account("TRF工资卡")
    dst = _mk_account("TRF信用卡")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 100, "currency": "CNY",
            "account": "TRF工资卡", "to_account": "TRF信用",  # fuzzy → unique
        }))
        assert "已记录 transfer" in result["reply"], result
        assert "TRF工资卡 → TRF信用卡" in result["reply"]

        tx = _tx_for_account(src)
        assert tx is not None
        assert tx.type == "transfer"
        assert tx.account_id == src
        assert tx.to_account_id == dst
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_unknown_to_account_asks_and_writes_nothing():
    src = _mk_account("TRF工资卡2")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 100, "currency": "CNY",
            "account": "TRF工资卡2", "to_account": "TRF不存在",
        }))
        assert "未找到转入账户" in result["reply"], result
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src])


async def test_transfer_same_account_rejected():
    acc = _mk_account("TRF同账户")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 100, "currency": "CNY",
            "account": "TRF同账户", "to_account": "TRF同账户",
        }))
        assert "不能是同一个" in result["reply"], result
        assert _tx_for_account(acc) is None
    finally:
        _cleanup(acc_ids=[acc])


async def test_transfer_from_currency_mismatch_rejected():
    """A transfer must leave the from-account in its own currency — a
    currency belonging to NEITHER account is rejected with an actionable
    reply. (A single amount in the DESTINATION currency is not rejected —
    it's treated as the received side and the out amount gets asked.)"""
    src = _mk_account("TRF外币户", currency="HKD")
    dst = _mk_account("TRF外币对手")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 100, "currency": "USD",
            "account": "TRF外币户", "to_account": "TRF外币对手",
        }, text="恒生转招行 500美元"))
        assert "HKD 账户" in result["reply"], result
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_history_inherited_currency_still_asks():
    """The extractor inherits currency from conversation history/ledger
    context despite its rule — an unevidenced currency must not suppress the
    transfer-side question."""
    src = _mk_account("TRF史继CNY")
    dst = _mk_account("TRF史继HKD", currency="HKD")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 5000, "currency": "HKD",
            "account": "TRF史继CNY", "to_account": "TRF史继HKD",
        }, text="恒生转招行 5000"))
        q = result.get("pending_interrupt_reason") or ""
        assert "① 支出：转出 5000 CNY" in q and "② 收入：到账 5000 HKD" in q, result
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_stated_out_amount_asks_for_to_side():
    """A currency evidenced in the user's message settles the side — then
    the OTHER amount is still mandatory."""
    src = _mk_account("TRF明说CNY")
    dst = _mk_account("TRF明说HKD", currency="HKD")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 5000, "currency": "CNY",
            "account": "TRF明说CNY", "to_account": "TRF明说HKD",
        }, text="招行转恒生 5000块"))
        q = result.get("pending_interrupt_reason") or ""
        assert "转出 5000 CNY" in q and "到账金额是多少（HKD）" in q, result
        assert _tx_for_account(src) is None

        fill = result["preliminary_data"]
        assert fill["user_choice"] == "transfer_fill_to"
        assert fill["out_amount"] == "5000"

        r2 = await record_transaction_node(_state(
            {k: v for k, v in fill.items() if k not in ("user_choice", "out_amount")} | {"amount": 54600},
            text="54600", asked_count=2, hitl_data=fill,
        ))
        assert "已记录 transfer" in r2["reply"], r2
        assert "到账 54600 HKD" in r2["reply"], r2
        tx = _tx_for_account(src)
        assert tx.currency == "CNY"
        assert tx.original_amount == Decimal("5000")
        assert Decimal(str(tx.to_amount)) == Decimal("54600")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_dest_stated_amount_asks_for_out_side():
    """A single amount named in the DESTINATION currency is the received
    side — the outgoing amount gets asked, not the record rejected."""
    src = _mk_account("TRF到币CNY")
    dst = _mk_account("TRF到币HKD", currency="HKD")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 5000, "currency": "HKD",
            "account": "TRF到币CNY", "to_account": "TRF到币HKD",
        }, text="招行转恒生 到账5000港元"))
        q = result.get("pending_interrupt_reason") or ""
        assert "到账 5000 HKD" in q and "转出金额是多少（CNY）" in q, result
        assert _tx_for_account(src) is None

        fill = result["preliminary_data"]
        assert fill["user_choice"] == "transfer_fill_from"
        assert fill["in_amount"] == "5000"

        r2 = await record_transaction_node(_state(
            {k: v for k, v in fill.items() if k not in ("user_choice", "in_amount", "to_amount")} | {"amount": 3600},
            text="3600", asked_count=2, hitl_data=fill,
        ))
        assert "已记录 transfer" in r2["reply"], r2
        tx = _tx_for_account(src)
        assert tx.currency == "CNY"
        assert tx.original_amount == Decimal("3600")
        assert Decimal(str(tx.to_amount)) == Decimal("5000")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_side_answer_ignores_stray_currency():
    """Resume ① with a context-hallucinated currency in the pending fields —
    the follow-up asks for the to amount and records at the from-account's
    currency, never the stray."""
    src = _mk_account("TRF杂币CNY")
    dst = _mk_account("TRF杂币HKD", currency="HKD")
    try:
        pending = {
            "type": "transfer", "currency": "TWD",
            "account": "TRF杂币CNY", "to_account": "TRF杂币HKD",
            "user_choice": "transfer_side", "amount": None, "side_amount": "5000",
        }
        r1 = await record_transaction_node(_state(
            {k: v for k, v in pending.items() if k not in ("user_choice", "side_amount")},
            text="1", asked_count=2, hitl_data=pending,
        ))
        q = r1.get("pending_interrupt_reason") or ""
        assert "到账金额是多少（HKD）" in q, r1
        assert _tx_for_account(src) is None

        fill = r1["preliminary_data"]
        r2 = await record_transaction_node(_state(
            {k: v for k, v in fill.items() if k not in ("user_choice", "out_amount")} | {"amount": 54600},
            text="54600", asked_count=3, hitl_data=fill,
        ))
        assert "已记录 transfer" in r2["reply"], r2
        tx = _tx_for_account(src)
        assert tx.currency == "CNY"  # from-account's currency, not the stray TWD
        assert Decimal(str(tx.to_amount)) == Decimal("54600")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


def test_currency_stated_evidence():
    from app.agent.graphs.nodes.transactions import _currency_stated

    assert _currency_stated("HKD", "恒生转招行 58564.45港币")
    assert _currency_stated("CNY", "到账5000块")
    assert _currency_stated("CNY", "到账5000元")
    assert _currency_stated("CNY", "50 RMB")
    assert _currency_stated("TWD", "2500台币")
    # a bare 元 inside another currency's name is NOT CNY evidence
    assert not _currency_stated("CNY", "500美元")
    assert not _currency_stated("CNY", "500港元")
    # history/ledger context without a textual mention never counts
    assert not _currency_stated("HKD", "恒生转招行 5000")
    assert not _currency_stated("TWD", "1")


async def test_transfer_records_to_amount_for_cross_currency():
    """The stated received amount is persisted with the to-currency derived
    from the destination account (was silently dropped before)."""
    src = _mk_account("TRF跨币转出")
    dst = _mk_account("TRF跨币转入", currency="HKD")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 5000, "currency": "CNY",
            "account": "TRF跨币转出", "to_account": "TRF跨币转入", "to_amount": 54600,
        }))
        assert "已记录 transfer" in result["reply"], result
        assert "到账 54600 HKD" in result["reply"], result
        # the 💳 echo belongs to the no-to_account branch only — a transfer
        # shows the arrow line instead
        assert "💳" not in result["reply"], result

        tx = _tx_for_account(src)
        assert tx is not None
        assert tx.to_account_id == dst
        assert Decimal(str(tx.to_amount)) == Decimal("54600")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_same_currency_drops_to_amount():
    """to_amount is meaningless when both accounts share the currency."""
    src = _mk_account("TRF同币甲")
    dst = _mk_account("TRF同币乙")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 100, "currency": "CNY",
            "account": "TRF同币甲", "to_account": "TRF同币乙", "to_amount": 100,
        }))
        assert "已记录 transfer" in result["reply"], result
        assert "到账" not in result["reply"], result

        tx = _tx_for_account(src)
        assert tx is not None
        assert tx.to_amount is None
        assert tx.to_currency is None
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_invalid_to_amount_warns_instead_of_silent_drop():
    """A stated but unusable received amount (unparseable / non-positive /
    non-finite) is disclosed in the reply, not silently dropped."""
    src = _mk_account("TRF坏到账转出")
    dst = _mk_account("TRF坏到账转入", currency="HKD")
    try:
        for amount, bad_to in ((5000, "abc"), (5001, 0), (5002, "nan")):
            result = await record_transaction_node(_state({
                "type": "transfer", "amount": amount, "currency": "CNY",
                "account": "TRF坏到账转出", "to_account": "TRF坏到账转入", "to_amount": bad_to,
            }))
            assert "已记录 transfer" in result["reply"], result
            assert "到账金额无效" in result["reply"], result

            tx = _tx_for_account(src)
            assert tx is not None
            assert tx.to_amount is None
            # invalid amount, but the cross-currency label is still snapshotted
            assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


# ── transfer: single bare amount between foreign-currency accounts ─────


async def test_transfer_single_amount_cross_currency_asks():
    """One bare number between foreign-currency accounts is ambiguous — the
    agent must ask which side it is, never record a guess."""
    src = _mk_account("TRF单数CNY")
    dst = _mk_account("TRF单数HKD", currency="HKD")
    try:
        result = await record_transaction_node(_state({
            "type": "transfer", "amount": 5000,
            "account": "TRF单数CNY", "to_account": "TRF单数HKD",
        }))
        q = result.get("pending_interrupt_reason") or ""
        assert "① 支出：转出 5000 CNY" in q and "② 收入：到账 5000 HKD" in q, result
        assert result.get("asked_count") == 1
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_menu_out_answer_then_amount_records():
    """① 支出: the number is the outgoing amount — the received amount is
    asked next, then the record carries BOTH sides."""
    src = _mk_account("TRF侧答CNY")
    dst = _mk_account("TRF侧答HKD", currency="HKD")
    try:
        pending = {
            "type": "transfer", "account": "TRF侧答CNY", "to_account": "TRF侧答HKD",
            "user_choice": "transfer_side", "amount": None, "side_amount": "5000",
        }
        # the button's "1" may come back extracted as amount=1 — side_amount
        # must restore the real known amount
        r1 = await record_transaction_node(_state(
            {k: v for k, v in pending.items() if k not in ("user_choice", "side_amount")} | {"amount": 1},
            text="1", asked_count=2, hitl_data=pending,
        ))
        q = r1.get("pending_interrupt_reason") or ""
        assert "转出 5000 CNY" in q and "到账金额是多少（HKD）" in q, r1
        assert _tx_for_account(src) is None  # nothing until both sides known

        fill = r1["preliminary_data"]
        r2 = await record_transaction_node(_state(
            {k: v for k, v in fill.items() if k not in ("user_choice", "out_amount")} | {"amount": 54600},
            text="54600", asked_count=3, hitl_data=fill,
        ))
        assert "已记录 transfer" in r2["reply"], r2
        assert "到账 54600 HKD" in r2["reply"], r2

        tx = _tx_for_account(src)
        assert tx is not None
        assert tx.currency == "CNY"
        assert tx.original_amount == Decimal("5000")
        assert Decimal(str(tx.to_amount)) == Decimal("54600")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_menu_in_answer_then_amount_records():
    """② 收入: the number is the received amount — the outgoing amount is
    asked next, then the record carries BOTH sides."""
    src = _mk_account("TRF收侧CNY")
    dst = _mk_account("TRF收侧HKD", currency="HKD")
    try:
        pending = {
            "type": "transfer", "account": "TRF收侧CNY", "to_account": "TRF收侧HKD",
            "user_choice": "transfer_side", "amount": None, "side_amount": "5000",
        }
        r1 = await record_transaction_node(_state(
            {k: v for k, v in pending.items() if k not in ("user_choice", "side_amount")},
            text="2", asked_count=2, hitl_data=pending,
        ))
        q = r1.get("pending_interrupt_reason") or ""
        assert "到账 5000 HKD" in q and "转出金额是多少（CNY）" in q, r1
        assert _tx_for_account(src) is None

        fill = r1["preliminary_data"]
        r2 = await record_transaction_node(_state(
            {k: v for k, v in fill.items() if k not in ("user_choice", "in_amount", "to_amount")} | {"amount": 3600},
            text="3600", asked_count=3, hitl_data=fill,
        ))
        assert "已记录 transfer" in r2["reply"], r2
        assert "到账 5000 HKD" in r2["reply"], r2

        tx = _tx_for_account(src)
        assert tx.currency == "CNY"
        assert tx.original_amount == Decimal("3600")
        assert Decimal(str(tx.to_amount)) == Decimal("5000")
        assert tx.to_currency == "HKD"
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_fill_from_garbage_answer_reasks():
    """A non-numeric answer to the 转出金额 follow-up re-asks with the known
    received side intact (never records, never loses it)."""
    src = _mk_account("TRF坏答CNY")
    dst = _mk_account("TRF坏答HKD", currency="HKD")
    try:
        pending = {
            "type": "transfer", "currency": "CNY",
            "account": "TRF坏答CNY", "to_account": "TRF坏答HKD",
            "amount": None, "in_amount": "5000", "user_choice": "transfer_fill_from",
        }
        result = await record_transaction_node(_state(
            {k: v for k, v in pending.items() if k not in ("user_choice", "in_amount")},
            text="不知道", asked_count=2, hitl_data=pending,
        ))
        q = result.get("pending_interrupt_reason") or ""
        assert "到账 5000 HKD" in q and "转出金额是多少（CNY）" in q, result
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src, dst])


async def test_transfer_side_unrecognized_answer_reasks():
    src = _mk_account("TRF重问CNY")
    dst = _mk_account("TRF重问HKD", currency="HKD")
    try:
        pending = {
            "type": "transfer", "account": "TRF重问CNY", "to_account": "TRF重问HKD",
            "user_choice": "transfer_side", "amount": None, "side_amount": "5000",
        }
        result = await record_transaction_node(_state(
            {k: v for k, v in pending.items() if k not in ("user_choice", "side_amount")},
            text="不知道", asked_count=2, hitl_data=pending,
        ))
        q = result.get("pending_interrupt_reason") or ""
        assert "请回复 ①/②" in q, result
        assert _tx_for_account(src) is None
    finally:
        _cleanup(acc_ids=[src, dst])


# ── parse_receipt: no silent account fallback ────────────────────────────────


class _EmptyLLM:
    """Step-3 merge LLM stub: empty payload → node keeps preliminary_data as-is."""

    async def ainvoke(self, messages):
        class _Resp:
            content = ""

        return _Resp()


def _patch_receipt_llm(monkeypatch):
    # Patch the consumer module — parse_receipt_node binds get_text_llm at import
    # time (module-level import since the graphs/ decoupling), so patching the
    # source module (local_models) would not take effect.
    import app.agent.graphs.nodes.receipts as receipts_mod

    monkeypatch.setattr(receipts_mod, "get_text_llm", lambda temperature=0.0: _EmptyLLM())


def _receipt_state(prelim: dict, image_path: str, **extra) -> dict:
    extra.setdefault("text", "RCP付款账户")
    return _state(prelim, image_path=image_path, asked_count=1, **extra)


def _fake_image(tmp_path) -> str:
    img = tmp_path / "receipt.jpg"
    img.write_bytes(b"fake")
    return str(img)


async def test_receipt_unresolved_then_user_answer_records(monkeypatch, tmp_path):
    """Receipt names an unknown account → ask; the user's ANSWER naming a real
    account is the final choice (currency check applies to receipt labels,
    not to user answers) → records there."""
    _patch_receipt_llm(monkeypatch)
    acc = _mk_account("RCP付款账户")
    _seed_last_used(acc)
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "CNY",
            "category": "其它", "account": "RCP不存在", "merchant": "测试商家",
        }, _fake_image(tmp_path)))
        # _receipt_state's text ("RCP付款账户") is the user's ANSWER — records
        # (same-currency here, so the reply shows the plain exact-match note)
        assert "已从小票识别并记录" in result["reply"], result
        assert "💳 RCP付款账户" in result["reply"]
        tx = _tx_for_account(acc)
        assert tx is not None and tx.title != "seed-last-used"
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_record_refuses_without_rate(monkeypatch, tmp_path):
    """JPY receipt into a CNY ledger with the rate service down → refuse
    with an actionable reply; never record with base = amount × 1.0."""
    _patch_receipt_llm(monkeypatch)
    from app.agent.tools import transactions_tools as tt
    monkeypatch.setattr(tt, "get_rate", lambda *a, **k: None)
    acc = _mk_account("RCP汇率账户")
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "JPY",
            "category": "其它", "account": "RCP不存在", "merchant": "测试商家",
        }, _fake_image(tmp_path), text="RCP汇率账户"))
        assert "无法获取 JPY→CNY 汇率" in result["reply"], result
        assert "没有记录" in result["reply"]
        assert _tx_for_account(acc) is None
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_missing_account_user_answer_records(monkeypatch, tmp_path):
    """No payment method on the receipt → the answer naming an account records."""
    _patch_receipt_llm(monkeypatch)
    acc = _mk_account("RCP付款账户2")
    _seed_last_used(acc)
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "CNY", "category": "其它",
        }, _fake_image(tmp_path)))
        assert "已从小票识别并记录" in result["reply"], result
        tx = _tx_for_account(acc)
        assert tx is not None and tx.title != "seed-last-used"
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_missing_account_no_answer_asks(monkeypatch, tmp_path):
    """Answer that does NOT resolve to an account still asks, listing them."""
    _patch_receipt_llm(monkeypatch)
    acc = _mk_account("RCP付款账户3")
    _seed_last_used(acc)
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "CNY", "category": "其它",
        }, _fake_image(tmp_path), text="随便什么东西"))
        question = result.get("pending_interrupt_reason") or ""
        assert "用哪个账户记" in question
        assert "RCP付款账户3(CNY)" in question
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_cash_label_asks_with_currency_suggestion(monkeypatch, tmp_path):
    """现金 on a receipt is a payment METHOD — not an exact account match, so
    the agent asks, suggesting the cash account in the receipt's currency."""
    _patch_receipt_llm(monkeypatch)
    jpy_cash = _mk_account("RCP日元现金", currency="JPY")
    hkd_cash = _mk_account("现金", currency="HKD")
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 190, "currency": "JPY",
            "category": "其它", "account": "现金", "merchant": "GOZZO",
        }, _fake_image(tmp_path)))
        question = result.get("pending_interrupt_reason") or ""
        assert "用哪个账户记" in question and "「现金」" in question
        assert "建议：RCP日元现金（JPY）" in question  # currency-matched suggestion
        assert _tx_for_account(jpy_cash) is None
        assert _tx_for_account(hkd_cash) is None
    finally:
        _cleanup(acc_ids=[jpy_cash, hkd_cash])


async def test_receipt_currency_mismatch_asks(monkeypatch, tmp_path):
    """Named account resolves but its currency differs from the receipt —
    ask instead of booking across currencies silently."""
    _patch_receipt_llm(monkeypatch)
    acc = _mk_account("RCP美元卡", currency="USD")
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "JPY",
            "category": "其它", "account": "RCP美元卡",
        }, _fake_image(tmp_path)))
        question = result.get("pending_interrupt_reason") or ""
        assert "用哪个账户记" in question and "不完全一致" in question
        assert "建议：RCP美元卡（USD）" in question
        assert _tx_for_account(acc) is None
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_exact_account_records(monkeypatch, tmp_path):
    _patch_receipt_llm(monkeypatch)
    acc = _mk_account("RCP付款账户")
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "CNY",
            "category": "其它", "account": "RCP付款账户", "merchant": "测试商家",
        }, _fake_image(tmp_path)))
        assert "已从小票识别并记录" in result["reply"], result

        tx = _tx_for_account(acc)
        assert tx is not None
        assert tx.account_id == acc
    finally:
        _cleanup(acc_ids=[acc])


async def test_receipt_ambiguous_account_asks(monkeypatch, tmp_path):
    """An ambiguous account name is not an exact match — ask."""
    _patch_receipt_llm(monkeypatch)
    a = _mk_account("RCP卡A")
    b = _mk_account("RCP卡B")
    _seed_last_used(a)
    try:
        result = await parse_receipt_node(_receipt_state({
            "type": "expense", "amount": 88, "currency": "CNY",
            "category": "其它", "account": "RCP卡",
        }, _fake_image(tmp_path)))
        question = result.get("pending_interrupt_reason") or ""
        assert "用哪个账户记" in question and "「RCP卡」" in question
        assert "RCP卡A(CNY)" in question and "RCP卡B(CNY)" in question
    finally:
        _cleanup(acc_ids=[a, b])


# ── parse_receipt: item_lines must sum to the recorded amount ────────────────


def test_reconcile_overshoot_appends_discount_line():
    """Dropped discount lines (coupons, まとめ値引き) leave lines summing
    ABOVE the amount — the overshoot folds back as a 折扣 line
    (regression: Don Quijote ¥19,457 recorded with lines summing ¥20,680)."""
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    fields = {"amount": 7137, "item_lines": [
        {"name": "ムヒS", "qty": 2, "unit_price": 580, "total": 1160},
        {"name": "サロンパス", "qty": 1, "unit_price": 7200, "total": 7200},
    ]}  # 8360 − 7137 = 1223: the dropped 5% coupon + bundle discount

    _reconcile_item_lines(fields)

    assert fields["item_lines"][-1] == {"name": "折扣", "total": -1223}
    assert sum(l["total"] for l in fields["item_lines"]) == 7137


def test_reconcile_undershoot_leaves_lines_untouched():
    """Lines BELOW the amount mean missed items / extra tax — never fabricate."""
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    fields = {"amount": 100, "item_lines": [{"name": "a", "total": 60}]}

    _reconcile_item_lines(fields)

    assert fields["item_lines"] == [{"name": "a", "total": 60}]


def test_reconcile_undershoot_folds_printed_tax():
    """Dropped tax line (regression: 7-11 上野 txn #153, ¥1,959 total, six
    pre-tax lines summing ¥1,814) folds back as a 消费税 line when the
    receipt itself prints 消費税 ¥145."""
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    ocr_text = (
        "小 計（税抜 8%） ¥1,814\n"
        "消費税等（ 8%） ¥145\n"
        "合 計 ¥1,959\n"
        "（税率 8%対象 ¥1,959）\n"
        "（内消費税等 8% ¥145）"
    )
    fields = {"amount": 1959, "ocr_text": ocr_text, "item_lines": [
        {"name": "ロッテ あんづつみ", "qty": 2, "unit_price": 139, "total": 278},
        {"name": "7PFシャインマスカット大", "qty": 1, "unit_price": 880, "total": 880},
        {"name": "手巻 炭火焼銀しゃけ", "qty": 1, "unit_price": 198, "total": 198},
        {"name": "明治ブルガリアYGジュージー苺", "qty": 1, "unit_price": 168, "total": 168},
        {"name": "7P のむヨーグルトブルーベリー", "qty": 1, "unit_price": 165, "total": 165},
        {"name": "カゴメ 野菜生活100 200ml", "qty": 1, "unit_price": 125, "total": 125},
    ]}

    _reconcile_item_lines(fields)

    assert fields["item_lines"][-1] == {"name": "消费税", "total": 145}
    assert sum(l["total"] for l in fields["item_lines"]) == 1959


def test_reconcile_undershoot_no_matching_tax_amount():
    """Receipt prints a tax, but not the residual's amount (residual is
    missed items) — leave the lines untouched."""
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    fields = {
        "amount": 100, "ocr_text": "消費税等（ 8%） ¥145\n合 計 ¥245",
        "item_lines": [{"name": "a", "total": 60}],  # residual 40 ≠ 145
    }

    _reconcile_item_lines(fields)

    assert fields["item_lines"] == [{"name": "a", "total": 60}]


def test_reconcile_undershoot_ignores_tax_rate_digit():
    """A residual that only matches a tax RATE (税率 8%, %-suffixed) must
    not be folded as tax — it's a coincidence, likely missed items."""
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    fields = {
        "amount": 100, "ocr_text": "（税率 8%対象）\n合 計 ¥100",
        "item_lines": [{"name": "a", "total": 92}],  # residual 8 == the rate
    }

    _reconcile_item_lines(fields)

    assert fields["item_lines"] == [{"name": "a", "total": 92}]


def test_reconcile_noop_without_lines_or_amount():
    from app.agent.graphs.nodes.receipts import _reconcile_item_lines

    for fields in ({"amount": 100, "item_lines": []},
                   {"amount": 0, "item_lines": [{"total": 5}]}):
        before = json.dumps(fields, sort_keys=True)
        _reconcile_item_lines(fields)
        assert json.dumps(fields, sort_keys=True) == before


class _StubOcr:
    """OCR tool stub: canned transcription, no network."""

    def __init__(self, text: str):
        self._text = text

    def invoke(self, args):
        return json.dumps({"text": self._text, "source": "ocr"}, ensure_ascii=False)


class _FixedLLM:
    """Extraction LLM stub: returns a canned JSON as content."""

    def __init__(self, content: str):
        self._resp = type("_Resp", (), {"content": content})()

    async def ainvoke(self, messages):
        return self._resp


async def test_receipt_dropped_discounts_folded_on_record(monkeypatch, tmp_path):
    """End-to-end fresh path: extraction drops the coupon/bundle discount
    lines (the real Don Quijote failure) — the recorded txn's item_lines
    still sum to the amount via an appended 折扣 line."""
    import app.agent.graphs.nodes.receipts as receipts_mod

    extraction = {
        "type": "expense", "amount": 7137, "currency": "CNY", "category": "购物",
        "account": "RCP折扣账户", "merchant": "ドン・キホーテ", "title": "唐吉诃德",
        "notes": None, "date": "2026-09-29 20:03",
        "item_lines": [
            {"name": "ムヒS", "qty": 2, "unit_price": 580, "total": 1160},
            {"name": "サロンパス", "qty": 1, "unit_price": 7200, "total": 7200},
        ],
    }
    monkeypatch.setattr(
        receipts_mod, "get_text_llm",
        lambda temperature=0.0: _FixedLLM(json.dumps(extraction, ensure_ascii=False)))
    monkeypatch.setattr(receipts_mod, "ocr_image_tool", _StubOcr("クーポン割引 5% -1025"))

    acc = _mk_account("RCP折扣账户")
    try:
        result = await parse_receipt_node(
            _state({}, image_path=_fake_image(tmp_path), text=""))
        assert "已从小票识别并记录" in result["reply"], result

        tx = _tx_for_account(acc)
        assert tx is not None
        lines = tx.item_lines
        assert lines[-1]["name"] == "折扣"
        assert lines[-1]["total"] == -1223
        assert sum(l["total"] for l in lines) == 7137
    finally:
        _cleanup(acc_ids=[acc])
