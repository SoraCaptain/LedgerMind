"""Unit contracts for reconcile_common — the shared action-round kernel of
the statement/import executors (P3-4 extraction). The executors' end-to-end
behavior stays covered by test_statement_node / test_ledger_import_node."""

import app.agent.graphs.nodes.reconcile_common as rc


def _fix_item(kind="date_mismatch", txn_id=7):
    return {"key": "A", "kind": kind, "txn_id": txn_id,
            "fix": {"date": "2026-01-02"}, "detail": "01-02 商户"}


# ── ignore-mixed guard ────────────────────────────────────────────────

def test_mixed_ignore_reparks_buttonless():
    parsed = {"ignore": True, "missing": {1}, "fixes": {}, "fills": set()}
    out = rc._mixed_ignore_interrupt(parsed, asked=2, payload={"stage": "actions"})
    assert out == {
        "intent": "parse_statement",
        "asked_count": 3,
        "preliminary_data": {"stage": "actions"},
        "pending_interrupt_reason":
            "「忽略」不能与其他操作混用——本轮未执行任何操作。继续回复操作，或单独回复「忽略」结束。",
    }
    assert "interrupt_payload" not in out


def test_lone_ignore_and_plain_ops_pass_through():
    assert rc._mixed_ignore_interrupt(
        {"ignore": True, "missing": set(), "fixes": {}, "fills": set()}, 0, {}) is None
    assert rc._mixed_ignore_interrupt(
        {"ignore": False, "missing": {1}, "fixes": {}, "fills": set()}, 0, {}) is None


# ── interrupt construction ────────────────────────────────────────────

def test_action_round_interrupt_options_flag():
    bare = rc._action_round_interrupt("r", 5, {"p": 1})
    assert bare["asked_count"] == 6 and "interrupt_payload" not in bare
    with_opts = rc._action_round_interrupt("r", 5, {}, [{"label": "x", "value": "x"}])
    assert with_opts["interrupt_payload"] == {"options": [{"label": "x", "value": "x"}]}


# ── fix runner ────────────────────────────────────────────────────────

def test_no_fx_mode_skips_transfer_verb(monkeypatch):
    seen = []
    monkeypatch.setattr(rc, "_apply_fix", lambda fix, uid: seen.append(fix) or (True, "#1"))
    fixes = {"A": _fix_item("fx_transfer"), "B": _fix_item()}
    lines, errors, done = [], [], set()
    rc._run_fix_actions({"fixes": {"A": "转", "B": "改"}}, fixes, 1, lines, errors, done)
    assert len(seen) == 1                    # 转 skipped — validation reported it
    assert done == {"B"}
    assert lines == ["已修正 B：#7 01-02 商户"]


def test_fx_mode_books_transfer_via_recorder():
    lines, errors, done = [], [], set()
    rc._run_fix_actions({"fixes": {"A": "转"}}, {"A": _fix_item("fx_transfer")}, 1,
                        lines, errors, done,
                        fx_recorder=lambda fix, uid, ledger_for: (True, 42),
                        fx_ledger_for=object())
    assert done == {"A"}
    assert lines == ["🔁 已记转账 A：#42 01-02 商户"]
    assert errors == []


def test_fx_mode_recorder_failure_lands_in_errors():
    lines, errors, done = [], [], set()
    rc._run_fix_actions({"fixes": {"A": "转"}}, {"A": _fix_item("fx_transfer")}, 1,
                        lines, errors, done,
                        fx_recorder=lambda *a: (False, 0), fx_ledger_for=None)
    assert done == set() and errors == ["A 转账失败"]


def test_delete_duplicate_wording(monkeypatch):
    monkeypatch.setattr(rc, "_apply_fix", lambda fix, uid: (True, "ok"))
    lines, errors, done = [], [], set()
    rc._run_fix_actions({"fixes": {"B": "删"}}, {"B": _fix_item("duplicate")}, 1,
                        lines, errors, done)
    assert lines == ["已删除 B：#7 01-02 商户"]


def test_unknown_fix_key_silently_skipped(monkeypatch):
    monkeypatch.setattr(rc, "_apply_fix", lambda fix, uid: (True, "ok"))
    lines, errors, done = [], [], set()
    rc._run_fix_actions({"fixes": {"Z": "改"}}, {}, 1, lines, errors, done)
    assert lines == [] and errors == [] and done == set()


# ── fill runner + key validation ──────────────────────────────────────

def test_fill_vs_note_wording(monkeypatch):
    monkeypatch.setattr(rc, "_apply_fill", lambda item, uid: (True, 9))
    fills = {"C": {"mode": "fill", "txn_id": 1, "merchant": "m"},
             "D": {"mode": "note", "txn_id": 2, "merchant": "n"}}
    lines, errors, done = [], [], set()
    rc._run_fill_actions({"fills": {"C", "D"}}, fills, 1, lines, errors, done)
    assert set(lines) == {"📄 C 已填入商户（#9）", "📄 D 已在备注追加账单商户（#9）"}
    assert done == {"C", "D"} and errors == []


def test_fill_runner_never_reports_unknown_keys(monkeypatch):
    # unknown keys are the validation pass's job — the runner only skips
    monkeypatch.setattr(rc, "_apply_fill", lambda item, uid: (True, 9))
    lines, errors, done = [], [], set()
    rc._run_fill_actions({"fills": {"Z"}}, {}, 1, lines, errors, done)
    assert lines == [] and errors == [] and done == set()


def test_validate_fill_keys_reports_unknown():
    errors = []
    rc._validate_fill_keys({"fills": {"A", "Z"}}, {"A": {}}, errors)
    assert errors == ["没有 Z 这一项"]


# ── remaining summary ─────────────────────────────────────────────────

def test_remaining_items_filters_done():
    payload = {
        "missing": [{"i": 1}, {"i": 2}, {"i": 3}],
        "fixes": [{"key": "A"}, {"key": "B"}],
        "fills": [{"key": "C"}],
    }
    m, f, fl = rc._remaining_items(payload, {2}, {"A"}, {"C"})
    assert m == [{"i": 1}, {"i": 3}]
    assert f == [{"key": "B"}] and fl == []


def test_remaining_parts_numbered_only_for_statement_round():
    rm, rf, rfl = [{"i": 1}, {"i": 2}, {"i": 3}], [{"key": "A"}], [{"key": "C"}]
    assert rc._remaining_parts(rm, rf, rfl, numbered=True) == [
        "漏记 3 笔（序号 1-3）", "修正 A", "补商户 C"]
    assert rc._remaining_parts(rm, rf, rfl)[0] == "漏记 3 笔"
