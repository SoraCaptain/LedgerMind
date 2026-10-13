"""LedgerGraphRuntime v2 — manual HITL (pending state store) for langgraph 0.1.5 compat."""

import asyncio
import json
import os
import time
from typing import Optional

import structlog

from app.agent.config import settings as agent_settings
from app.agent.graphs.ledger_graph import build_ledger_graph
from app.agent.graphs.resolvers import _resolve_category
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

    def _set_pending(self, uid: str, state: dict, step: str, question: str):
        # a NEW import pending supersedes any parked walk — resurrecting the
        # old one later would replay chunks the new import already recorded
        if step == "parse_statement":
            self._suspended.pop(uid, None)
        self._pending[uid] = {
            "state": state, "step": step, "question": question,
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
        data = (state.get("preliminary_data") or state.get("hitl_data") or {})
        keys = data.get("chunk_keys") or []
        idx = data.get("chunk_index")
        if keys and isinstance(idx, int) and 0 <= idx < len(keys):
            return f"{keys[idx]} 块（{idx + 1}/{len(keys)}）"
        return "之前的追问"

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

    def _maybe_set_correction_pending(self, uid: str, result: dict) -> None:
        """Open a one-shot category-correction window after a record whose
        category fell back (记其它警告 / 按历史预填披露). Same slot as HITL
        pendings — the latest writer wins; TTL applies on pop like any other."""
        hint = result.get("correction_hint")
        if hint and hint.get("tx_id"):
            self._pending[uid] = {
                "state": {}, "step": "category_correction",
                "question": result.get("reply", ""),
                "tx_id": hint["tx_id"], "ts": time.monotonic(),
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
            return f"✅ 已把 #{tx_id} 改为「{cat.name}」"
        return f"修正失败: {r.get('error')}"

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

    async def chat(
        self,
        text: str,
        sender: str | None = None,
        user_id: int | None = None,
        image_path: str | None = None,
        file_path: str | None = None,
        tz_offset: int | None = None,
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
                return {"reply": corrected, "intent": "category_correction",
                        "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}
            pending = None

        if pending:
            # Resume: merge user's answer into the saved checkpoint and re-run
            saved = pending["state"]
            step = pending.get("step", "")
            saved["text"] = text  # user's answer is the new "text"
            saved["conversation_history"] = mem.get_conversation_history()
            # Preserve the question + extracted fields: the classifier overwrites
            # preliminary_data on resume, so the merge source must live elsewhere.
            saved["pending_question"] = pending.get("question") or ""
            saved["hitl_data"] = saved.get("preliminary_data") or {}

            # Re-run graph with saved state for all interrupt types (including create_ledger)
            options = None
            try:
                result = await self._invoke(saved, user_id, sender)
                if result.get("pending_interrupt_reason"):
                    # Side detour with its own HITL (P2a): the gate judged this
                    # message unrelated to the pending question and it routed
                    # elsewhere — park the pending instead of losing it, then
                    # let the side flow's question own the conversation.
                    suspend_note = ""
                    if (result.get("answers_pending") is False
                            and result.get("intent") not in ("parse_statement", "clarify")
                            and pending.get("step") == "parse_statement"
                            and uid not in self._suspended):
                        self._suspend_pending(uid, pending)
                        suspend_note = (f"⏸️ 对账先挂起（{self._suspended[uid]['desc']}），"
                                        "办完自动回到这里。\n\n")
                    saved_state = {
                        "text": text,
                        "intent": result.get("intent"),
                        "preliminary_data": result.get("preliminary_data", {}),
                        "user_id": user_id,
                        "current_ledger_id": saved.get("current_ledger_id"),
                        "current_ledger_currency": saved.get("current_ledger_currency"),
                        "current_ledger_name": saved.get("current_ledger_name"),
                        "conversation_history": mem.get_conversation_history(),
                        "has_any_ledger": saved.get("has_any_ledger", False),
                        "habit_context": saved.get("habit_context"),
                        "profile_context": saved.get("profile_context"),
                        "retry_count": 0,
                        "max_retries": 2,
                        "asked_count": result.get("asked_count", 0) + 1,
                        # keep the receipt image alive across HITL rounds —
                        # the final record step binds it to the txn
                        "image_path": saved.get("image_path"),
                        # a node-attached file (recovery replay) must keep the
                        # chain alive for every later HITL round
                        "file_path": saved.get("file_path") or result.get("file_path"),
                        "tz_offset": saved.get("tz_offset"),
                    }
                    reply = suspend_note + result.get("pending_interrupt_reason", "请提供更多信息。")
                    options = (result.get("interrupt_payload") or {}).get("options")
                    self._set_pending(uid, saved_state, result.get("intent", "clarify"), reply)
                else:
                    reply = result.get("reply", "完成。")
                    # the correction window and the walk re-arm both want the
                    # pending slot; the walk wins — the window is ephemeral,
                    # the walk is long progress (recovery paths exist)
                    self._maybe_set_correction_pending(uid, result)
                    if (result.get("answers_pending") is False
                            and result.get("intent") not in ("parse_statement", "clarify")
                            and pending.get("step") == "parse_statement"):
                        # one-shot side detour (a query answered in this very
                        # call): the walk never left — re-arm it and say so.
                        # Non-walk pendings keep today's drop semantics (an
                        # abandoned clarify must not resurface on its own).
                        self._set_pending(uid, pending["state"],
                                          pending.get("step", "parse_statement"),
                                          pending.get("question", ""))
                        reply += (f"\n\n⏳ 对账还在进行（{self._walk_desc(pending['state'])}）"
                                  "——回「继续」接着走。")
                    else:
                        # a multi-turn side flow just completed — bring the
                        # parked flow back (or report its expiry)
                        parked = uid in self._suspended
                        restored = self._restore_suspended(uid)
                        if restored is not None:
                            self._set_pending(uid, restored["state"],
                                              restored.get("step", "parse_statement"),
                                              restored.get("question", ""))
                            reply += (f"\n\n✅ 已回到对账（{restored['desc']}），"
                                      "回「继续」接着走。")
                        elif parked:
                            reply += "\n\n⏸️ 之前挂起的对账已超时——重发文件或回复「对账」可找回。"
                    mem.add_assistant_message(reply)   # after the notes — history must match what was persisted
                _persist("assistant", reply, intent=result.get("intent"))
                return {"reply": reply, "intent": result.get("intent"), "ledger_id": result.get("current_ledger_id") or saved.get("current_ledger_id"), "options": options, "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}
            except Exception as e:
                _persist("assistant", f"处理失败: {e}")
                return {"reply": f"处理失败: {e}", "user_msg_id": ids.get("user_id")}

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
            "retry_count": 0, "max_retries": 2, "asked_count": 0,
        }

        # Handle no-ledger: let the graph classify & route.
        # If user explicitly asks to create_ledger, create_ledger_node handles it
        # (with HITL if name/currency missing). For all other intents, give a soft
        # prompt and keep pending for the user's next reply.
        if not has_ledger:
            try:
                result = await self._invoke(initial_state, user_id, sender)
            except Exception as e:
                _persist("assistant", f"处理错误: {e}")
                return {"reply": f"处理错误: {e}", "user_msg_id": ids.get("user_id")}

            intent = result.get("intent")
            # If graph produced a reply or interrupt, surface it
            if result.get("pending_interrupt_reason"):
                saved_state = {
                    "text": text,
                    "intent": intent,
                    "preliminary_data": result.get("preliminary_data", {}),
                    "user_id": user_id,
                    "current_ledger_id": result.get("current_ledger_id"),
                    "current_ledger_currency": result.get("current_ledger_currency"),
                    "current_ledger_name": result.get("current_ledger_name"),
                    "conversation_history": mem.get_conversation_history(),
                    "has_any_ledger": has_ledger,
                    "habit_context": habit_context,
                    "profile_context": profile_context,
                    "retry_count": 0,
                    "max_retries": 2,
                    "asked_count": result.get("asked_count", 0) + 1,
                    "image_path": initial_state.get("image_path"),
                    "file_path": initial_state.get("file_path"),
                    "tz_offset": initial_state.get("tz_offset"),
                }
                reply = result.get("pending_interrupt_reason", "请提供更多信息。")
                self._set_pending(uid, saved_state, intent or "create_ledger", reply)
                mem.add_assistant_message(reply)
                _persist("assistant", reply, intent=intent)
                return {"reply": reply, "pending": True, "intent": intent, "options": (result.get("interrupt_payload") or {}).get("options"), "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}

            if intent == "create_ledger":
                # Graph handled it and returned a reply (no interrupt needed)
                reply = result.get("reply", "完成。")
                mem.add_assistant_message(reply)
                _persist("assistant", reply, intent=intent)
                return {"reply": reply, "intent": intent,
                        "ledger_id": result.get("current_ledger_id") or current_ledger_id,
                        "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}

            # Non-create-ledger intent: soft prompt, keep pending
            soft_reply = (
                "👋 你还没有账本——直接告诉我名称和货币即可创建，例如\n"
                "「创建账本 日常 HKD」或「建一本旅行账本，用日元」"
            )
            self._set_pending(uid, initial_state, "create_ledger", soft_reply)
            mem.add_assistant_message(soft_reply)
            _persist("assistant", soft_reply, intent=intent or "help")
            return {"reply": soft_reply, "pending": True, "intent": intent or "help", "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}

        # Auto-select ledger if active one not set
        if current_ledger_id is None:
            db2 = SessionLocal()
            try:
                first = db2.query(Ledger).filter(Ledger.owner_id == user_id).first()
                if first:
                    u = db2.get(User, user_id)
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
            result = await self._invoke(initial_state, user_id, sender)

            # Check if the graph requested clarification (manual interrupt flag)
            if result.get("pending_interrupt_reason"):
                # Not a real langgraph interrupt — just a dict we set in the node
                saved_state = {
                    "text": text,
                    "intent": result.get("intent"),
                    "preliminary_data": result.get("preliminary_data", {}),
                    "user_id": user_id,
                    "current_ledger_id": initial_state.get("current_ledger_id"),
                    "current_ledger_currency": initial_state.get("current_ledger_currency"),
                    "current_ledger_name": initial_state.get("current_ledger_name"),
                    "conversation_history": mem.get_conversation_history(),
                    "has_any_ledger": has_ledger,
                    "habit_context": habit_context,
                    "profile_context": profile_context,
                    "retry_count": 0,
                    "max_retries": 2,
                    "asked_count": result.get("asked_count", 0) + 1,
                    "image_path": initial_state.get("image_path"),
                    "file_path": initial_state.get("file_path"),
                    "tz_offset": initial_state.get("tz_offset"),
                }
                reply = result.get("pending_interrupt_reason", "请提供更多信息。")
                self._set_pending(uid, saved_state, result.get("intent", "clarify"), reply)
            else:
                reply = result.get("reply", "完成。")
                self._maybe_set_correction_pending(uid, result)
                # a parked flow whose side pending expired unnoticed — bring
                # it back here rather than leaking the slot until TTL
                parked = uid in self._suspended
                restored = self._restore_suspended(uid)
                if restored is not None:
                    self._set_pending(uid, restored["state"],
                                      restored.get("step", "parse_statement"),
                                      restored.get("question", ""))
                    reply += (f"\n\n✅ 已回到对账（{restored['desc']}），"
                              "回「继续」接着走。")
                elif parked:
                    reply += "\n\n⏸️ 之前挂起的对账已超时——重发文件或回复「对账」可找回。"
                mem.add_assistant_message(reply)   # after the notes — history must match what was persisted
                # store AFTER appending the reply so SessionMemory's age
                # counter counts the follow-up, not the report reply itself
                if result.get("report_ledger"):
                    mem.set_last_report_ledger(result["report_ledger"])

            _persist("assistant", reply, intent=result.get("intent"))
            return {"reply": reply, "intent": result.get("intent"),
                    "confidence": result.get("intent_confidence"),
                    "pending": uid in self._pending,
                    "options": (result.get("interrupt_payload") or {}).get("options") if uid in self._pending else None,
                    "ledger_id": result.get("current_ledger_id") or initial_state.get("current_ledger_id"),
                    "user_msg_id": ids.get("user_id"), "assistant_msg_id": ids.get("assistant_id")}
        except Exception as e:
            _persist("assistant", f"处理错误: {e}")
            return {"reply": f"处理错误: {e}", "user_msg_id": ids.get("user_id")}


agent_runtime = LedgerGraphRuntime()
