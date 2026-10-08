"""LangGraph state definition for the LedgerMind agent."""

from typing import Any, Optional

from typing_extensions import TypedDict


class LedgerGraphState(TypedDict, total=False):
    # ── request ──
    session_id: str
    text: str                              # user message text
    image_path: Optional[str]              # uploaded receipt image
    file_path: Optional[str]               # uploaded statement PDF (reconcile)
    sender: Optional[str]                  # Signal sender phone number
    # JS getTimezoneOffset() (UTC+9 → -540): receipt-printed LOCAL times are
    # stored as naive UTC. Must be declared here — LangGraph DROPS state keys
    # that are absent from the schema.
    tz_offset: Optional[int]

    # ── user & ledger ──
    user_id: Optional[int]
    user_name: Optional[str]
    current_ledger_id: Optional[int]
    current_ledger_currency: Optional[str]
    current_ledger_name: Optional[str]
    has_any_ledger: bool

    # a READ-scoped ledger the previous report ran on; the runtime injects
    # it only when the report reply directly precedes the current message
    # (SessionMemory freshness window) so follow-ups like「其它包括哪些」「那上周呢」
    # keep that report's ledger scope — never persisted as a ledger switch
    last_report_ledger: Optional[dict[str, Any]]
    # out-of-band: report nodes tell the runtime which ledger they ran on
    # (LangGraph drops result keys absent from this schema)
    report_ledger: Optional[dict[str, Any]]

    # ── intent ──
    intent: Optional[str]
    intent_confidence: Optional[float]
    detected_currency: Optional[str]
    currency_mismatch: bool
    preliminary_data: dict[str, Any]

    # ── memory ──
    conversation_history: list[dict[str, Any]]
    # one-line habit summary (services/suggestions.build_habit_context) fed
    # to the classifier so unstated account/category can default from history
    habit_context: Optional[str]
    # LLM-summarized long-term portrait (services/user_profile), injected
    # alongside habit_context as richer context
    profile_context: Optional[str]

    # ── record / query paths ──
    transaction_data: dict[str, Any]        # fields extracted for recording
    missing_fields: list[str]
    suggested_defaults: dict[str, Any]
    query_result: Optional[Any]             # raw query output
    report_result: Optional[Any]

    # ── clarify (HITL) ──
    asked_count: int
    pending_interrupt_reason: Optional[str]
    interrupt_payload: Optional[dict[str, Any]]
    pending_question: Optional[str]      # last question the system asked (HITL resume hint)
    hitl_data: dict[str, Any]            # fields saved before an interrupt (resume merge source)
    # classifier's verdict on whether the current message ANSWERS the pending
    # question — False means unrelated: hitl_data must not contaminate it
    answers_pending: bool
    # a completed record whose category fell back (记其它警告 / 按历史预填) —
    # runtime opens a one-shot correction window for the txn it names
    correction_hint: Optional[dict[str, Any]]

    # ── critic ──
    critic_decision: Optional[str]
    critic_reason: Optional[str]
    retry_count: int
    max_retries: int

    # ── final ──
    reply: Optional[str]                    # text reply to user
    task_id: Optional[str]
