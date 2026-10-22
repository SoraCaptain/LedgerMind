"""LedgerGraphRuntime v2 — manual HITL (pending state store) for langgraph 0.1.5 compat."""

import asyncio
import json
import os
import time
from typing import Callable, NamedTuple, Optional

import structlog

from app.agent.config import settings as agent_settings
from app.agent.graphs.ledger_graph import build_ledger_graph
from app.agent.graphs.resolvers import _resolve_category
from app.agent.i18n import lang_of, tr
from app.agent.memory.memory_manager import MemoryManager
from app.agent.observability import trace_span
from app.agent.tools.tool_registry import ToolRegistry
from app.agent.tools.transactions_tools import update_transaction
from app.database import SessionLocal
from app.models.user import User
from app.models.ledger import Ledger
from app.models.chat_message import ChatMessage
from app.services.suggestions import build_habit_context
from app.services.user_profile import get_profile_summary, is_stale, maybe_refresh_async

logger = structlog.get_logger()

# how long a parked flow survives while a side request owns the conversation
SUSPEND_TTL_SEC = 2 * 60 * 60


class _TurnCtx(NamedTuple):
    """Per-turn context shared by chat() and its resume / no-ledger / fresh
    path methods (`persist` is chat()'s row-id capturing wrapper)."""

    text: str
    user_id: int
    uid: str
    sender: str | None
    mem: MemoryManager
    persist: Callable[..., None]
    ids: dict
    lang: str = "zh"


class LedgerGraphRuntime:
    """Runtime that wires the agent graph with memory, tools, and pending HITL state."""

    def __init__(self):
        self.app = None
        self.memory_managers: dict[str, MemoryManager] = {}
        self.tool_registry: ToolRegistry | None = None
        self._pending: dict[str, dict] = {}  # user_id_str → saved graph state (interrupt)
        # walk/HITL parked while a side request owns the conversation (P2a);
        # single slot per user, own TTL — see _suspend_pending
        self._suspended: dict[str, dict] = {}

    async def initialize(self):
        self.tool_registry = ToolRegistry()
        await self.tool_registry.initialize()
        self.app = await build_ledger_graph()

    def _persist_chat(
        self,
        user_id: int | None,
        role: str,
        content: str,
        intent: str | None = None,
        image_url: str | None = None,
    ) -> int | None:
        """Persist a chat message to the DB; returns its row id (None on
        failure). Must never raise into the chat flow."""
        db = SessionLocal()
        try:
            row = ChatMessage(
                user_id=user_id,
                session_id=f"user:{user_id}",
                role=role,
                content=content,
                intent=intent,
                image_url=image_url,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return row.id
        except Exception as exc:
            db.rollback()
            logger.warning("chat_persist_failed", role=role, error=str(exc))
            return None
        finally:
            db.close()

    def _set_pending(self, uid: str, state: dict, step: str, question: str,
                     options: list | None = None):
        # a NEW import pending supersedes any parked walk — resurrecting the
        # old one later would replay chunks the new import already recorded
        if step == "parse_statement":
            self._suspended.pop(uid, None)
        self._pending[uid] = {
            "state": state, "step": step, "question": question,
            # the options shown with the question — the resume injects them
            # into the graph state so the pending gate can see its own
            # suggested values (bare "#279" otherwise looks unanswerable)
            "options": options or [],
            "ts": time.monotonic(),
        }

    def _pop_pending(self, uid: str) -> Optional[dict]:
        """Pending HITL checkpoint, or None. Expired entries are dropped
        silently — a stale question must never hijack the user's next,
        unrelated message (PENDING_INTERRUPT_TTL_MIN, default 10 min)."""
        pending = self._pending.pop(uid, None)
        if pending is not None:
            age = time.monotonic() - pending.get("ts", 0.0)
            if age > agent_settings.pending_interrupt_ttl_min * 60:
                return None
        return pending

    def _walk_desc(self, state: dict) -> str:
        """One-line description of a parked flow for suspend/restore notes —
        the current chunk when a walk is mid-flight, else a generic label."""
        lang = lang_of(state)
        data = (state.get("preliminary_data") or state.get("hitl_data") or {})
        keys = data.get("chunk_keys") or []
        idx = data.get("chunk_index")
        if keys and isinstance(idx, int) and 0 <= idx < len(keys):
            return tr(lang, "rt.chunk_desc", chunk=keys[idx], i=idx + 1, n=len(keys))
        return tr(lang, "rt.generic_desc")

    def _suspend_pending(self, uid: str, pending: dict) -> None:
        """Park a live pending while a side request's own HITL owns the
        conversation (SUSPEND_TTL_SEC bounds the parking). Single slot: a
        second park keeps the first."""
        if uid in self._suspended:
            return
        self._suspended[uid] = {
            "state": pending.get("state") or {},
            "step": pending.get("step", ""),
            "question": pending.get("question", ""),
            "options": pending.get("options") or [],
            "ts": time.monotonic(),
            "desc": self._walk_desc(pending.get("state") or {}),
        }

    def _restore_suspended(self, uid: str) -> Optional[dict]:
        """Take the parked flow back out; None when nothing was parked or the
        parking outlived SUSPEND_TTL_SEC (the caller then offers recovery)."""
        entry = self._suspended.pop(uid, None)
        if entry is None:
            return None
        if time.monotonic() - entry.get("ts", 0.0) > SUSPEND_TTL_SEC:
            return None
        return entry

    def _maybe_set_correction_pending(self, uid: str, result: dict, lang: str) -> None:
        """Open a one-shot category-correction window after a record whose
        category fell back (记其它警告 / 按历史预填披露). Same slot as HITL
        pendings — the latest writer wins; TTL applies on pop like any other."""
        hint = result.get("correction_hint")
        if hint and hint.get("tx_id"):
            self._pending[uid] = {
                "state": {}, "step": "category_correction",
                "question": result.get("reply", ""),
                "options": [],
                "tx_id": hint["tx_id"], "ts": time.monotonic(),
                "lang": lang,
            }

    def _try_category_correction(self, pending: dict, text: str, user_id: int) -> Optional[str]:
        """Interpret the follow-up as a category correction for the pending
        txn. Returns the reply when the text resolves to one of the user's
        categories; None when it doesn't (the message then processes as
        brand-new — the window is strictly one-shot, never hijacking)."""
        tx_id = pending.get("tx_id")
        if not tx_id or not (text or "").strip():
            return None
        # "#" marks a txn reference (e.g. 把#12改成餐饮) — command-shaped
        # text must reach the classifier, not be typo-matched into a
        # correction for the *pending* txn
        if "#" in text:
            return None
        db = SessionLocal()
        try:
            cat = _resolve_category(db, text.strip(), user_id)
        finally:
            db.close()
        if cat is None:
            return None
        r = json.loads(update_transaction.invoke({
            "tx_id": tx_id, "category_id": cat.id, "user_id": user_id,
        }))
        if r.get("ok"):
            return tr(pending.get("lang") or "zh", "rt.corrected", tx_id=tx_id, category=cat.name)
        return tr(pending.get("lang") or "zh", "rt.correct_failed", error=r.get("error"))

    def _get_memory(self, user_id: int) -> MemoryManager:
        """Get (or cold-start) the user's session memory.

        Cold start backfills the rolling window from persisted chat_messages so
        a process restart doesn't wipe the classifier's conversation context.
        Runs once per user per process lifetime.
        """
        session_id = f"user:{user_id}"
        mem = self.memory_managers.get(session_id)
        if mem is not None:
            return mem
        mem = MemoryManager(session_id)
        db = SessionLocal()
        try:
            rows = (
                db.query(ChatMessage.role, ChatMessage.content)
                .filter(ChatMessage.user_id == user_id)
                .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
                .limit(mem.session.max_turns)
                .all()
            )
            rows.reverse()
            mem.session.load_messages([{"role": r.role, "content": r.content} for r in rows])
        except Exception as exc:
            logger.warning("memory_backfill_failed", user_id=user_id, error=str(exc))
        finally:
            db.close()
        self.memory_managers[session_id] = mem
        return mem

    async def _invoke(self, state: dict, user_id: int, sender: str | None) -> dict:
        """Run the graph; when tracing is enabled, the invocation runs inside
        an enclosing Langfuse observation with propagated attributes so every
        child observation carries user/session (see observability.tracing
        for the v4 delivery contract)."""
        with trace_span(user_id, sender=sender) as config:
            return await self.app.ainvoke(state, config=config)

    def _build_saved_state(self, ctx: _TurnCtx, result: dict, base: dict) -> dict:
        """Park-an-interrupt snapshot shared by the resume / no-ledger / fresh
        paths. `base` is the round's input state (resume: the previous
        checkpoint; fresh paths: initial_state) and wins for every context
        key; `result` contributes the freshly classified bits. This dict is
        what the next resume round re-enters the graph with — key-set
        changes must keep all three callers in sync."""
        return {
            "text": ctx.text,
            "intent": result.get("intent"),
            "preliminary_data": result.get("preliminary_data", {}),
            "user_id": ctx.user_id,
            "current_ledger_id": base.get("current_ledger_id"),
            "current_ledger_currency": base.get("current_ledger_currency"),
            "current_ledger_name": base.get("current_ledger_name"),
            "conversation_history": ctx.mem.get_conversation_history(),
            "has_any_ledger": base.get("has_any_ledger", False),
            "habit_context": base.get("habit_context"),
            "profile_context": base.get("profile_context"),
            "asked_count": result.get("asked_count", 0) + 1,
            # keep the receipt image alive across HITL rounds —
            # the final record step binds it to the txn
            "image_path": base.get("image_path"),
            # a node-attached file (recovery replay) must keep the
            # chain alive for every later HITL round
            "file_path": base.get("file_path"),
            "tz_offset": base.get("tz_offset"),
            # sticky within a pending flow: the HITL continuation keeps the
            # language the flow started in (the header agrees in practice —
            # the frontend sends it on every request)
            "reply_lang": base.get("reply_lang", "zh"),
        }

    def _reattach_suspended(self, uid: str) -> str:
        """Bring a parked walk back into the pending slot (✅), or report its
        expiry (⏸️) — returns the footnote to append to the reply."""
        parked = uid in self._suspended
        parked_lang = lang_of((self._suspended.get(uid) or {}).get("state") or {})
        restored = self._restore_suspended(uid)
        if restored is not None:
            self._set_pending(uid, restored["state"],
                              restored.get("step", "parse_statement"),
                              restored.get("question", ""),
                              restored.get("options"))
            return tr(lang_of(restored["state"]), "rt.restore_note", desc=restored["desc"])
        if parked:
            return tr(parked_lang, "rt.restore_expired")
        return ""

    def _assistant_envelope(self, ctx: _TurnCtx, reply: str, intent: str | None, **extra) -> dict:
        """Chat-response envelope shared by every non-error exit; the message
        ids ride along so the client can delete a just-sent message without
        a history reload."""
        return {"reply": reply, "intent": intent,
                "user_msg_id": ctx.ids.get("user_id"),
                "assistant_msg_id": ctx.ids.get("assistant_id"), **extra}

    async def _chat_resume(self, ctx: _TurnCtx, pending: dict) -> dict:
        """Resume: merge the user's answer into the saved checkpoint and
        re-run the graph with it."""
        saved = pending["state"]
        saved["text"] = ctx.text  # user's answer is the new "text"
        saved["conversation_history"] = ctx.mem.get_conversation_history()
        # Preserve the question + extracted fields: the classifier overwrites
        # preliminary_data on resume, so the merge source must live elsewhere.
        saved["pending_question"] = pending.get("question") or ""
        saved["pending_options"] = pending.get("options") or []
        saved["hitl_data"] = saved.get("preliminary_data") or {}
        lang = lang_of(saved)

        # Re-run graph with saved state for all interrupt types (including create_ledger)
        options = None
        try:
            result = await self._invoke(saved, ctx.user_id, ctx.sender)
            if result.get("pending_interrupt_reason"):
                # Side detour with its own HITL (P2a): the gate judged this
                # message unrelated to the pending question and it routed
                # elsewhere — park the pending instead of losing it, then
                # let the side flow's question own the conversation.
                suspend_note = ""
                if (result.get("answers_pending") is False
                        and result.get("intent") not in ("parse_statement", "clarify")
                        and pending.get("step") == "parse_statement"
                        and ctx.uid not in self._suspended):
                    self._suspend_pending(ctx.uid, pending)
                    suspend_note = tr(lang, "rt.suspend_note",
                                      desc=self._suspended[ctx.uid]["desc"])
                # a node-attached file (recovery replay) must keep the
                # chain alive for every later HITL round
                base = {**saved,
                        "file_path": saved.get("file_path") or result.get("file_path")}
                saved_state = self._build_saved_state(ctx, result, base)
                reply = suspend_note + result.get("pending_interrupt_reason", tr(lang, "rt.provide_more"))
                options = (result.get("interrupt_payload") or {}).get("options")
                self._set_pending(ctx.uid, saved_state, result.get("intent", "clarify"), reply,
                                  options)
            else:
                reply = result.get("reply", tr(lang, "rt.done"))
                # the correction window and the walk re-arm both want the
                # pending slot; the walk wins — the window is ephemeral,
                # the walk is long progress (recovery paths exist)
                self._maybe_set_correction_pending(ctx.uid, result, lang)
                if (result.get("answers_pending") is False
                        and result.get("intent") not in ("parse_statement", "clarify")
                        and pending.get("step") == "parse_statement"):
                    # one-shot side detour (a query answered in this very
                    # call): the walk never left — re-arm it and say so.
                    # Non-walk pendings keep today's drop semantics (an
                    # abandoned clarify must not resurface on its own).
                    self._set_pending(ctx.uid, pending["state"],
                                      pending.get("step", "parse_statement"),
                                      pending.get("question", ""),
                                      pending.get("options"))
                    reply += tr(lang, "rt.side_answer_note",
                                desc=self._walk_desc(pending["state"]))
                else:
                    # a multi-turn side flow just completed — bring the
                    # parked flow back (or report its expiry)
                    reply += self._reattach_suspended(ctx.uid)
                ctx.mem.add_assistant_message(reply)   # after the notes — history must match what was persisted
            ctx.persist("assistant", reply, intent=result.get("intent"))
            return self._assistant_envelope(
                ctx, reply, result.get("intent"),
                ledger_id=result.get("current_ledger_id") or saved.get("current_ledger_id"),
                options=options)
        except Exception as e:
            ctx.persist("assistant", tr(lang, "rt.failed", error=e))
            return {"reply": tr(lang, "rt.failed", error=e), "user_msg_id": ctx.ids.get("user_id")}

    async def _chat_no_ledger(self, ctx: _TurnCtx, initial_state: dict) -> dict:
        """Handle no-ledger: let the graph classify & route. If user
        explicitly asks to create_ledger, create_ledger_node handles it
        (with HITL if name/currency missing). For all other intents, give a
        soft prompt and keep pending for the user's next reply."""
        lang = ctx.lang
        try:
            result = await self._invoke(initial_state, ctx.user_id, ctx.sender)
        except Exception as e:
            ctx.persist("assistant", tr(lang, "rt.error", error=e))
            return {"reply": tr(lang, "rt.error", error=e), "user_msg_id": ctx.ids.get("user_id")}

        intent = result.get("intent")
        # If graph produced a reply or interrupt, surface it
        if result.get("pending_interrupt_reason"):
            base = {**initial_state,
                    "current_ledger_id": result.get("current_ledger_id"),
                    "current_ledger_currency": result.get("current_ledger_currency"),
                    "current_ledger_name": result.get("current_ledger_name")}
            saved_state = self._build_saved_state(ctx, result, base)
            reply = result.get("pending_interrupt_reason", tr(lang, "rt.provide_more"))
            self._set_pending(ctx.uid, saved_state, intent or "create_ledger", reply,
                              (result.get("interrupt_payload") or {}).get("options"))
            ctx.mem.add_assistant_message(reply)
            ctx.persist("assistant", reply, intent=intent)
            return self._assistant_envelope(
                ctx, reply, intent, pending=True,
                options=(result.get("interrupt_payload") or {}).get("options"))

        if intent == "create_ledger":
            # Graph handled it and returned a reply (no interrupt needed)
            reply = result.get("reply", tr(lang, "rt.done"))
            ctx.mem.add_assistant_message(reply)
            ctx.persist("assistant", reply, intent=intent)
            return self._assistant_envelope(
                ctx, reply, intent,
                ledger_id=result.get("current_ledger_id") or initial_state.get("current_ledger_id"))

        # Non-create-ledger intent: soft prompt, keep pending
        soft_reply = tr(lang, "rt.no_ledger_soft")
        self._set_pending(ctx.uid, initial_state, "create_ledger", soft_reply)
        ctx.mem.add_assistant_message(soft_reply)
        ctx.persist("assistant", soft_reply, intent=intent or "help")
        return self._assistant_envelope(ctx, soft_reply, intent or "help", pending=True)

    async def _chat_fresh(self, ctx: _TurnCtx, initial_state: dict) -> dict:
        """Fresh run: auto-select the active ledger when none is set, run the
        graph, park interrupts, and restore any parked walk on completion."""
        # Auto-select ledger if active one not set
        if initial_state.get("current_ledger_id") is None:
            db2 = SessionLocal()
            try:
                first = db2.query(Ledger).filter(Ledger.owner_id == ctx.user_id).first()
                if first:
                    u = db2.get(User, ctx.user_id)
                    if u:
                        u.last_ledger_id = first.id
                        db2.commit()
                    initial_state["current_ledger_id"] = first.id
                    initial_state["current_ledger_currency"] = first.currency
                    initial_state["current_ledger_name"] = first.name
            finally:
                db2.close()

        # Run graph
        try:
            result = await self._invoke(initial_state, ctx.user_id, ctx.sender)

            # Check if the graph requested clarification (manual interrupt flag)
            if result.get("pending_interrupt_reason"):
                # Not a real langgraph interrupt — just a dict we set in the node
                saved_state = self._build_saved_state(ctx, result, initial_state)
                reply = result.get("pending_interrupt_reason", tr(ctx.lang, "rt.provide_more"))
                self._set_pending(ctx.uid, saved_state, result.get("intent", "clarify"), reply,
                                  (result.get("interrupt_payload") or {}).get("options"))
            else:
                reply = result.get("reply", tr(ctx.lang, "rt.done"))
                self._maybe_set_correction_pending(ctx.uid, result, ctx.lang)
                # a parked flow whose side pending expired unnoticed — bring
                # it back here rather than leaking the slot until TTL
                reply += self._reattach_suspended(ctx.uid)
                ctx.mem.add_assistant_message(reply)   # after the notes — history must match what was persisted
                # store AFTER appending the reply so SessionMemory's age
                # counter counts the follow-up, not the report reply itself
                if result.get("report_ledger"):
                    ctx.mem.set_last_report_ledger(result["report_ledger"])

            ctx.persist("assistant", reply, intent=result.get("intent"))
            return self._assistant_envelope(
                ctx, reply, result.get("intent"),
                confidence=result.get("intent_confidence"),
                pending=ctx.uid in self._pending,
                options=(result.get("interrupt_payload") or {}).get("options") if ctx.uid in self._pending else None,
                ledger_id=result.get("current_ledger_id") or initial_state.get("current_ledger_id"))
        except Exception as e:
            ctx.persist("assistant", tr(ctx.lang, "rt.error", error=e))
            return {"reply": tr(ctx.lang, "rt.error", error=e), "user_msg_id": ctx.ids.get("user_id")}

    async def chat(
        self,
        text: str,
        sender: str | None = None,
        user_id: int | None = None,
        image_path: str | None = None,
        file_path: str | None = None,
        tz_offset: int | None = None,
        reply_lang: str = "zh",
    ) -> dict:
        if self.app is None:
            await self.initialize()

        # Resolve user
        db = SessionLocal()
        try:
            if user_id is None and sender:
                user = db.query(User).filter(User.phone == sender).first()
                if not user:
                    user = User(phone=sender)
                    db.add(user)
                    db.commit()
                    db.refresh(user)
                user_id = user.id
            elif user_id is None:
                raise ValueError(
                    "chat() requires user_id or sender — refusing to "
                    "attribute the conversation to a fallback user")
        finally:
            db.close()

        db = SessionLocal()
        try:
            user = db.get(User, user_id)
            current_ledger_id = user.last_ledger_id if user else None
            current_ledger = db.get(Ledger, current_ledger_id) if current_ledger_id else None
            has_ledger = db.query(Ledger).filter(Ledger.owner_id == user_id).first() is not None
            try:
                habit_context = build_habit_context(db, user) if user else ""
            except Exception as exc:
                # habit hints must never break the chat flow — degrade to none
                logger.warning("habit_context_build_failed", user_id=user_id, error=str(exc))
                habit_context = ""
            try:
                profile_context = get_profile_summary(db, user_id) if user else ""
                if user and is_stale(db, user_id):
                    # background refresh — never blocks or breaks the chat path
                    asyncio.create_task(maybe_refresh_async(user_id))
            except Exception as exc:
                logger.warning("profile_context_load_failed", user_id=user_id, error=str(exc))
                profile_context = ""
        finally:
            db.close()

        mem = self._get_memory(user_id)
        mem.set_current_image(image_path)
        mem.add_user_message(text)
        # image → browser-servable URL so history can re-render the thumbnail;
        # PDFs reuse the same column and render as a chip client-side
        image_url = f"/api/v1/upload/{os.path.basename(image_path)}" if image_path else None
        file_url = f"/api/v1/upload/{os.path.basename(file_path)}" if file_path else None

        # per-invocation persisted row ids, surfaced in the response so the
        # client can delete a JUST-SENT message without a history reload
        ids: dict[str, int | None] = {}

        def _persist(role: str, content: str, **kw) -> None:
            ids[f"{role}_id"] = self._persist_chat(user_id, role, content, **kw)

        _persist("user", text, image_url=image_url or file_url)

        uid = str(user_id)
        ctx = _TurnCtx(text=text, user_id=user_id, uid=uid, sender=sender,
                       mem=mem, persist=_persist, ids=ids,
                       lang="en" if reply_lang == "en" else "zh")

        # ── Check pending HITL ──
        pending = self._pop_pending(uid)

        # Category-correction window: try the text as a category name first;
        # a miss spends the window (one-shot) and falls through to fresh
        # processing — no hijacking of unrelated messages
        if pending and pending.get("step") == "category_correction":
            corrected = self._try_category_correction(pending, text, user_id)
            if corrected is not None:
                mem.add_assistant_message(corrected)
                _persist("assistant", corrected, intent="category_correction")
                return self._assistant_envelope(ctx, corrected, "category_correction")
            pending = None

        if pending:
            return await self._chat_resume(ctx, pending)

        # ── Fresh run ──
        initial_state = {
            "text": text, "image_path": image_path, "file_path": file_path,
            "sender": sender,
            "tz_offset": tz_offset,
            "user_id": user_id, "current_ledger_id": current_ledger_id,
            "current_ledger_currency": current_ledger.currency if current_ledger else None,
            "current_ledger_name": current_ledger.name if current_ledger else None,
            "has_any_ledger": has_ledger, "conversation_history": mem.get_conversation_history(),
            "last_report_ledger": mem.fresh_last_report_ledger(),
            "habit_context": habit_context,
            "profile_context": profile_context,
            "asked_count": 0,
            "reply_lang": reply_lang,
        }

        if not has_ledger:
            return await self._chat_no_ledger(ctx, initial_state)

        return await self._chat_fresh(ctx, initial_state)


agent_runtime = LedgerGraphRuntime()
