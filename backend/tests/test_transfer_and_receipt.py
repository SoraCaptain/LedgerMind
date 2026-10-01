"""Transfer destination + receipt payment-account HITL.

Covers two regressions:
1. `record_transaction` transfers must persist `to_account_id` (previously the
   destination was silently dropped, so transfer_in never counted anywhere).
2. `parse_receipt` must not silently fall back to the user's first account when
   the receipt's payment account is missing/unresolvable — it asks the user.

NOTE: durable SessionLocal() commits (handler nodes open their own
engine-bound sessions) — same pattern as tests/test_update_account.py.
"""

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
