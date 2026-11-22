"""scheduled_txn node — create (currency/ledger rules), list, update, delete.

Data is seeded/asserted via SessionLocal() (engine-bound, durable commits) —
the node opens its own engine-bound sessions, same pattern as
tests/test_switch_ledger.py.
"""

from datetime import date, timedelta

import pytest

from app.agent.graphs.nodes.scheduled import scheduled_txn_node
from app.database import SessionLocal
from app.models.account import Account
from app.models.ledger import Ledger
from app.models.scheduled_txn import ScheduledTxn
from app.models.user import User

LEDGER_HKD = "SchedTestHK"
LEDGER_JPY = "SchedTestJP"


def _state(prelim: dict, **extra) -> dict:
    s = {
        "text": "每月15号自动记3500房租",
        "user_id": 1,
        "current_ledger_id": 1,
        "current_ledger_currency": "CNY",
        "current_ledger_name": "TestLedger",
        "has_any_ledger": True,
        "conversation_history": [],
        "retry_count": 0,
        "max_retries": 2,
        "asked_count": 0,
        "preliminary_data": prelim,
        "intent": "scheduled_txn",
    }
    s.update(extra)
    return s


@pytest.fixture()
def seed():
    """Durable CNY account + an HKD ledger for cross-currency rounds."""
    db = SessionLocal()
    ids = {}
    try:
        user = db.get(User, 1)
        acc = Account(user_id=1, name="Sched招商", type="bank", default_currency="CNY")
        hkd_acc = Account(user_id=1, name="SchedHSBC", type="bank", default_currency="HKD")
        cash_acc = Account(user_id=1, name="Sched现金", type="cash", default_currency="CNY")
        db.add_all([acc, hkd_acc, cash_acc])
        db.flush()
        led = Ledger(owner_id=1, name=LEDGER_HKD, currency="HKD")
        db.add(led)
        db.flush()
        user.last_ledger_id = 1
        db.commit()
        ids = {"acc": acc.id, "hkd_acc": hkd_acc.id, "cash_acc": cash_acc.id,
               "hkd_ledger": led.id}
    finally:
        db.close()
    yield ids
    db = SessionLocal()
    try:
        db.query(ScheduledTxn).delete()
        for name in ("Sched招商", "SchedHSBC", "Sched现金"):
            row = db.query(Account).filter(Account.name == name).first()
            if row:
                db.delete(row)
        row = db.query(Ledger).filter(Ledger.name == LEDGER_HKD).first()
        if row:
            db.delete(row)
        db.commit()
    finally:
        db.close()


def _rules():
    db = SessionLocal()
    try:
        return db.query(ScheduledTxn).order_by(ScheduledTxn.id).all()
    finally:
        db.close()


class TestCreate:
    async def test_parked_leaks_stripped_not_laundered(self, seed):
        """Round-1 leaks (account/currency/ledger from prompt context, none in
        the user's words) must not survive the interrupt into round 2 as
        "parked = user-stated" — the parked copy is evidence-stripped."""
        r1 = await scheduled_txn_node(_state({
            "action": "create", "amount": None, "account": "SchedHSBC",
            "currency": "HKD", "ledger": "TestLedger",
        }, text="定时记个 icloud"))
        assert "多少" in r1["pending_interrupt_reason"]
        parked = r1["preliminary_data"]
        assert parked.get("account") is None and parked.get("currency") is None
        assert parked.get("ledger") is None
        # round 2 answers the amount only — with leaks stripped, the flow
        # asks for the account instead of silently building an HKD rule
        r2 = await scheduled_txn_node(_state(
            {**parked, "action": "create", "amount": 64},
            text="每月64", asked_count=1, answers_pending=True,
            pending_question=r1["pending_interrupt_reason"], hitl_data=parked))
        assert "账户" in r2["pending_interrupt_reason"]
        assert not _rules()

    async def test_two_interrupt_chain_keeps_r1_values(self, seed):
        """Consecutive interrupts must not lose R1-stated gated values:
        每周三 (R1) survives ask_amount → ask_account re-parks into the rule."""
        anchor = (date.today() + timedelta(days=(2 - date.today().weekday()) % 7 or 7)).isoformat()
        r1 = await scheduled_txn_node(_state(
            {"action": "create", "amount": None, "frequency": "weekly", "start_date": anchor},
            text="每周三定时记 icloud"))
        assert "多少" in r1["pending_interrupt_reason"]
        assert r1["preliminary_data"].get("frequency") == "weekly"
        r2 = await scheduled_txn_node(_state(
            {**r1["preliminary_data"], "amount": 64}, text="64",
            asked_count=1, answers_pending=True,
            pending_question=r1["pending_interrupt_reason"], hitl_data=r1["preliminary_data"]))
        assert "账户" in r2["pending_interrupt_reason"]
        # the re-park keeps weekly via the incoming parked equality
        assert r2["preliminary_data"].get("frequency") == "weekly"
        r3 = await scheduled_txn_node(_state(
            {**r2["preliminary_data"], "account": "Sched招商"}, text="用Sched招商",
            asked_count=2, answers_pending=True,
            pending_question=r2["pending_interrupt_reason"], hitl_data=r2["preliminary_data"]))
        assert "已创建" in r3["reply"]
        rule = _rules()[0]
        assert rule.frequency == "weekly"
        assert rule.start_date.isoformat() == anchor
        assert rule.currency == "CNY"

    async def test_menu_chain_keeps_stated_currency(self, seed):
        """R1 states 港币 + account, R2 answers amount, R3 picks ① — the
        stated HKD must survive both re-parks into the cross-ledger rule."""
        r1 = await scheduled_txn_node(_state(
            {"action": "create", "amount": None, "account": "Sched招商", "currency": "HKD"},
            text="定时记 icloud 港币，用Sched招商出"))
        assert "多少" in r1["pending_interrupt_reason"]
        r2 = await scheduled_txn_node(_state(
            {**r1["preliminary_data"], "amount": 64}, text="64",
            asked_count=1, answers_pending=True,
            pending_question=r1["pending_interrupt_reason"], hitl_data=r1["preliminary_data"]))
        assert "货币 HKD" in r2["pending_interrupt_reason"]
        assert r2["preliminary_data"].get("currency") == "HKD"
        r3 = await scheduled_txn_node(_state(
            r2["preliminary_data"], text="1", asked_count=2, answers_pending=True,
            pending_question=r2["pending_interrupt_reason"], hitl_data=r2["preliminary_data"]))
        assert "已创建" in r3["reply"]
        rule = _rules()[0]
        assert rule.currency == "HKD"
        assert rule.ledger_id == 1

    async def test_missing_amount_asks(self, seed):
        r = await scheduled_txn_node(_state({"action": "create", "account": "Sched招商"}))
        assert "多少" in r["pending_interrupt_reason"]

    async def test_missing_account_asks(self, seed):
        r = await scheduled_txn_node(_state({"action": "create", "amount": 3500}))
        assert "账户" in r["pending_interrupt_reason"]

    async def test_same_currency_uses_current_ledger(self, seed):
        anchor = (date.today() + timedelta(days=20)).isoformat()
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 3500, "account": "Sched招商",
            "frequency": "monthly", "title": "房租", "start_date": anchor,
        }, text=f"每月{anchor[-2:]}号自动记3500房租，从Sched招商出"))
        assert "已创建" in r["reply"]
        rules = _rules()
        assert len(rules) == 1
        assert rules[0].ledger_id == 1
        assert rules[0].currency == "CNY"       # unstated → ledger's currency
        assert rules[0].frequency == "monthly"
        assert rules[0].next_due.isoformat() == anchor  # future anchor fires on it
        assert "Sched招商" in r["reply"] and "CNY" in r["reply"]  # echo

    async def test_currency_from_user_text(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 3500, "account": "Sched招商", "currency": "CNY",
        }, text="每月自动记3500人民币房租，用Sched招商付"))
        rules = _rules()
        assert rules[0].currency == "CNY"

    async def test_hkd_account_cny_ledger_records_cny(self, seed):
        """Regression (prod): 花呗 is an HKD-currency account, the active
        ledger CNY, user states no currency → rule records in the LEDGER's
        CNY directly — never the account's HKD, no menu."""
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 64, "account": "SchedHSBC",
            "title": "icloud",
        }, text="定时记账 icloud 64 SchedHSBC"))
        assert "已创建" in r["reply"]
        rules = _rules()
        assert len(rules) == 1
        assert rules[0].currency == "CNY"
        assert rules[0].ledger_id == 1
        assert "CNY" in r["reply"] and "SchedHSBC" in r["reply"]
        assert "不同" not in r["reply"]  # no cross-currency note

    async def test_leaked_ledger_slot_ignored(self, seed):
        """Regression (prod): the extractor copies the active ledger's name
        into the ledger slot from prompt context; unevidenced, it must not
        bypass anything or mis-target the rule."""
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 64, "account": "SchedHSBC",
            "ledger": "TestLedger", "currency": "HKD", "title": "icloud",
        }, text="定时记账 icloud 64 SchedHSBC"))
        assert "已创建" in r["reply"]
        rules = _rules()
        # leaked ledger AND leaked currency both dropped → current CNY ledger
        assert rules[0].ledger_id == 1
        assert rules[0].currency == "CNY"

    async def test_mismatch_menu_then_cross(self, seed):
        # user STATES an HKD amount, active ledger is CNY → menu
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 900, "account": "Sched招商", "currency": "HKD",
        }, text="每月自动记900港币房租，从Sched招商出"))
        assert "货币 HKD" in r["pending_interrupt_reason"]
        assert r["preliminary_data"]["currency"] == "HKD"
        # answer ① cross-ledger → records into the CURRENT ledger
        r2 = await scheduled_txn_node(_state(
            r["preliminary_data"], text="1", asked_count=1, answers_pending=True,
            pending_question=r["pending_interrupt_reason"],
            hitl_data=r["preliminary_data"]))
        rules = _rules()
        assert len(rules) == 1
        assert rules[0].ledger_id == 1
        assert rules[0].currency == "HKD"
        assert "汇率" in r2["reply"]  # cross-note discloses conversion

    async def test_mismatch_menu_switch_ledger_round(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 900, "account": "Sched招商", "currency": "HKD",
        }, text="每月自动记900港币房租，从Sched招商出"))
        # answer ② → ledger picker with the switch_ledger marker parked
        r2 = await scheduled_txn_node(_state(
            r["preliminary_data"], text="2", asked_count=1, answers_pending=True,
            pending_question=r["pending_interrupt_reason"],
            hitl_data=r["preliminary_data"]))
        assert r2["preliminary_data"]["user_choice"] == "switch_ledger"
        assert LEDGER_HKD in r2["pending_interrupt_reason"]
        # ledger NAME answer → rule goes there, active ledger NOT switched
        r3 = await scheduled_txn_node(_state(
            r2["preliminary_data"], text=LEDGER_HKD, asked_count=2, answers_pending=True,
            pending_question=r2["pending_interrupt_reason"],
            hitl_data=r2["preliminary_data"]))
        rules = _rules()
        assert rules[0].ledger_id == seed["hkd_ledger"]
        # the pick must NOT have switched the user's active ledger
        from app.models.user import User as _U
        db = SessionLocal()
        try:
            assert db.get(_U, 1).last_ledger_id == 1
        finally:
            db.close()

    async def test_named_ledger_direct(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "amount": 900, "account": "SchedHSBC",
            "ledger": LEDGER_HKD,
        }, text=f"每月自动记900房租到{LEDGER_HKD}里，用SchedHSBC出"))
        rules = _rules()
        assert rules[0].ledger_id == seed["hkd_ledger"]
        assert rules[0].currency == "HKD"  # unstated → the named ledger's own
        assert "已创建" in r["reply"]


class TestTransferCreate:
    async def test_transfer_direct_same_currency(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 5000,
            "account": "Sched招商", "to_account": "Sched现金", "title": "房贷",
        }, text="每月15号自动从Sched招商转5000到Sched现金"))
        assert "已创建" in r["reply"]
        assert "Sched招商 → Sched现金" in r["reply"]
        rule = _rules()[0]
        assert rule.type == "transfer"
        assert rule.to_account_id == seed["cash_acc"]
        assert rule.currency == "CNY"        # pinned to the from-account
        assert rule.to_amount is None and rule.to_currency is None
        assert rule.ledger_id == 1           # active ledger, no menu

    async def test_transfer_cross_currency_asks_to_amount(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 5000,
            "account": "Sched招商", "to_account": "SchedHSBC",
        }, text="每月自动从Sched招商转5000到SchedHSBC"))
        assert "CNY → HKD" in r["pending_interrupt_reason"]
        r2 = await scheduled_txn_node(_state(
            {**r["preliminary_data"], "to_amount": 5500}, text="5500",
            asked_count=1, answers_pending=True,
            pending_question=r["pending_interrupt_reason"],
            hitl_data=r["preliminary_data"]))
        assert "已创建" in r2["reply"]
        rule = _rules()[0]
        assert float(rule.to_amount) == 5500.0
        assert rule.to_currency == "HKD"     # validation snapshot

    async def test_transfer_missing_to_account_asks(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 5000,
            "account": "Sched招商",
        }, text="每月自动转5000，从Sched招商出"))
        assert "转入" in r["pending_interrupt_reason"]

    async def test_transfer_wrong_stated_currency_rejected(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 5000,
            "account": "Sched招商", "to_account": "Sched现金", "currency": "HKD",
        }, text="每月自动从Sched招商转5000港币到Sched现金"))
        assert "重发" in r["reply"] and not _rules()

    async def test_transfer_same_account_rejected(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 5000,
            "account": "Sched招商", "to_account": "Sched招商",
        }, text="每月自动从Sched招商转5000到Sched招商"))
        assert "同一个账户" in r["reply"] and not _rules()

    async def test_transfer_leaked_to_account_stripped(self, seed):
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": None,
            "account": "Sched招商", "to_account": "Sched现金",
        }, text="定时转个账，从Sched招商出"))
        # Sched现金 never appeared in the user's words → stripped from park
        assert r["preliminary_data"].get("to_account") is None

    async def test_transfer_does_not_open_ledger_menu(self, seed):
        # from-account is HKD, active ledger CNY — transfers never ask
        r = await scheduled_txn_node(_state({
            "action": "create", "type": "transfer", "amount": 900,
            "account": "SchedHSBC", "to_account": "Sched招商", "to_amount": 850,
        }, text="每月自动从SchedHSBC转900到Sched招商，到账850"))
        assert "已创建" in r["reply"]
        rule = _rules()[0]
        assert rule.currency == "HKD" and rule.to_currency == "CNY"
        assert rule.ledger_id == 1   # cross-ledger recorded, no menu round


class TestListUpdateDelete:
    def _make_rule(self, seed, **over):
        db = SessionLocal()
        try:
            fields = dict(
                user_id=1, ledger_id=1, account_id=seed["acc"], category_id=None,
                type="expense", title="房租", frequency="monthly", amount=3500,
                currency="CNY", start_date=date(2026, 8, 15),
                next_due=date(2026, 8, 15),
            )
            fields.update(over)
            rule = ScheduledTxn(**fields)
            db.add(rule)
            db.commit()
            db.refresh(rule)
            return rule.id
        finally:
            db.close()

    async def test_list(self, seed):
        rid = self._make_rule(seed)
        r = await scheduled_txn_node(_state({"action": "list"}, text="看看定时记账"))
        assert f"#{rid}" in r["reply"]
        assert "房租" in r["reply"]

    async def test_list_empty(self, seed):
        r = await scheduled_txn_node(_state({"action": "list"}, text="看看定时记账"))
        assert "还没有" in r["reply"]

    async def test_update_by_id(self, seed):
        rid = self._make_rule(seed)
        r = await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid, "updates": {"amount": 4000}},
            text="把金额改成4000"))
        assert "已更新" in r["reply"]
        db = SessionLocal()
        try:
            assert db.get(ScheduledTxn, rid).amount == 4000
        finally:
            db.close()

    async def test_update_leaked_slots_skipped(self, seed):
        """Extractor context leak (account/ledger names) in updates must not
        silently re-target an existing rule; evidenced fields apply."""
        rid = self._make_rule(seed)
        r = await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid,
             "updates": {"amount": 70, "account": "SchedHSBC", "ledger": LEDGER_HKD}},
            text="把金额改成70"))
        assert "已更新" in r["reply"]
        db = SessionLocal()
        try:
            rule = db.get(ScheduledTxn, rid)
            assert rule.amount == 70
            assert rule.account_id == seed["acc"]      # leak skipped
            assert rule.ledger_id == 1                 # leak skipped
        finally:
            db.close()

    async def test_update_transfer_to_account(self, seed):
        rid = self._make_rule(seed, type="transfer",
                              to_account_id=seed["cash_acc"])
        await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid,
             "updates": {"to_account": "SchedHSBC", "to_amount": 800}},
            text=f"转入账户改成SchedHSBC，到账800"))
        db = SessionLocal()
        try:
            rule = db.get(ScheduledTxn, rid)
            assert rule.to_account_id == seed["hkd_acc"]
            assert float(rule.to_amount) == 800.0
            assert rule.to_currency == "HKD"  # re-snapshotted
        finally:
            db.close()

    async def test_transfer_edit_keeps_snapshot_under_drift(self, seed):
        """An unrelated edit on a drifted cross-currency rule must NOT
        re-snapshot to_currency onto the fixed amount (silent relabel) —
        the drift surfaces as a structural skip at fire time instead."""
        rid = self._make_rule(seed, type="transfer",
                              to_account_id=seed["hkd_acc"],
                              to_amount=5500, to_currency="HKD")
        db = SessionLocal()
        try:
            # destination drifts HKD → USD (a THIRD currency) after the rule
            # was created — the effective state stays "cross-currency with
            # to_amount", so the edit succeeds
            db.query(Account).filter(Account.id == seed["hkd_acc"]).update(
                {"default_currency": "USD"})
            db.commit()
        finally:
            db.close()
        r = await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid,
             "updates": {"amount": 6000}},
            text="金额改成6000"))
        assert "已更新" in r["reply"]
        db = SessionLocal()
        try:
            rule = db.get(ScheduledTxn, rid)
            assert float(rule.amount) == 6000.0
            # the fixed amount stays quoted in HKD — NOT re-snapshotted to
            # the drifted USD; fire will surface the drift as a skip
            assert rule.to_currency == "HKD"
            assert float(rule.to_amount) == 5500.0
        finally:
            db.close()

    async def test_update_transfer_rejects_currency_change(self, seed):
        rid = self._make_rule(seed, type="transfer",
                              to_account_id=seed["cash_acc"])
        r = await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid,
             "updates": {"currency": "USD"}},
            text="货币改成美元"))
        assert "跟随转出账户" in r["reply"]
        db = SessionLocal()
        try:
            assert db.get(ScheduledTxn, rid).currency == "CNY"
        finally:
            db.close()

    async def test_list_shows_transfer_sides_and_skip(self, seed):
        rid = self._make_rule(seed, type="transfer", title="房贷",
                              to_account_id=seed["cash_acc"])
        r = await scheduled_txn_node(_state({"action": "list"}, text="看看定时记账"))
        assert "Sched招商 → Sched现金" in r["reply"]
        db = SessionLocal()
        try:
            db.get(ScheduledTxn, rid).last_error = "to-account currency drifted to HKD"
            db.commit()
        finally:
            db.close()
        r = await scheduled_txn_node(_state({"action": "list"}, text="看看定时记账"))
        assert "已跳过" in r["reply"]

    async def test_update_evidenced_ledger_applies(self, seed):
        rid = self._make_rule(seed)
        await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid,
             "updates": {"ledger": LEDGER_HKD}},
            text=f"账本改成{LEDGER_HKD}"))
        db = SessionLocal()
        try:
            assert db.get(ScheduledTxn, rid).ledger_id == seed["hkd_ledger"]
        finally:
            db.close()

    async def test_update_frequency_recomputes_next_due(self, seed):
        rid = self._make_rule(seed)
        await scheduled_txn_node(_state(
            {"action": "update", "schedule_id": rid, "updates": {"frequency": "weekly"}},
            text="改成每周"))
        db = SessionLocal()
        try:
            rule = db.get(ScheduledTxn, rid)
            # weekly anchored 2026-08-15 (a Saturday) → next strictly after today
            assert rule.next_due > date.today() - timedelta(days=1)
            assert (rule.next_due - date(2026, 8, 15)).days % 7 == 0
        finally:
            db.close()

    async def test_update_ambiguous_asks_with_pick_round(self, seed):
        self._make_rule(seed, title="房租")
        self._make_rule(seed, title="房租", amount=2000)
        r = await scheduled_txn_node(_state(
            {"action": "delete", "title": "房租"}, text="删掉房租的定时记账"))
        assert "要操作哪条" in r["pending_interrupt_reason"]
        assert r["preliminary_data"]["user_choice"] == "scheduled_pick"
        # bare #id answers the pick round deterministically
        first_id = _rules()[0].id
        r2 = await scheduled_txn_node(_state(
            r["preliminary_data"], text=f"#{first_id}", asked_count=1, answers_pending=True,
            pending_question=r["pending_interrupt_reason"]))
        assert "已删除" in r2["reply"]
        assert len(_rules()) == 1

    async def test_single_rule_fallback(self, seed):
        rid = self._make_rule(seed, title="网费")
        r = await scheduled_txn_node(_state(
            {"action": "delete"}, text="停掉那个定时记账"))
        assert f"#{rid}" in r["reply"]
        assert "已删除" in r["reply"]
        assert _rules() == []
