"""LedgerGraphRuntime v2 — manual HITL (pending state store) for langgraph 0.1.5 compat."""

import json
from typing import Optional

from app.agent.graphs.ledger_graph import build_ledger_graph
from app.agent.memory.memory_manager import MemoryManager
from app.agent.tools.tool_registry import ToolRegistry
from app.database import SessionLocal
from app.models.user import User
from app.models.ledger import Ledger


class LedgerGraphRuntime:
    """Runtime that wires the agent graph with memory, tools, and pending HITL state."""

    def __init__(self):
        self.app = None
        self.memory_managers: dict[str, MemoryManager] = {}
        self.tool_registry: ToolRegistry | None = None
        self._pending: dict[str, dict] = {}  # user_id_str → saved graph state (interrupt)

    async def initialize(self):
        self.tool_registry = ToolRegistry()
        await self.tool_registry.initialize()
        self.app = await build_ledger_graph()

    async def chat(
        self,
        text: str,
        sender: str | None = None,
        user_id: int | None = None,
        image_path: str | None = None,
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
                user_id = 1
        finally:
            db.close()

        db = SessionLocal()
        try:
            user = db.get(User, user_id)
            current_ledger_id = user.last_ledger_id if user else None
            current_ledger = db.get(Ledger, current_ledger_id) if current_ledger_id else None
            has_ledger = db.query(Ledger).filter(Ledger.owner_id == user_id).first() is not None
        finally:
            db.close()

        session_id = f"user:{user_id}"
        if session_id not in self.memory_managers:
            self.memory_managers[session_id] = MemoryManager(session_id)
        mem = self.memory_managers[session_id]
        mem.set_current_image(image_path)
        mem.add_user_message(text)

        uid = str(user_id)

        # ── Check pending HITL ──
        pending = self._pending.pop(uid, None)

        if pending:
            # Resume: merge user's answer into the saved checkpoint and re-run
            saved = pending["state"]
            step = pending.get("step", "")
            saved["text"] = text  # user's answer is the new "text"
            saved["conversation_history"] = mem.get_conversation_history()

            if step == "no_ledger":
                # User replied with ledger name+currency → create it
                return await self._create_ledger_from_answer(saved, text, mem, user_id)

            # Re-run graph with saved state for other interrupt types
            try:
                result = await self.app.ainvoke(saved)
                reply = result.get("reply", "完成。")
                mem.add_assistant_message(reply)
                return {"reply": reply, "intent": result.get("intent"), "ledger_id": current_ledger_id}
            except Exception as e:
                return {"reply": f"处理失败: {e}"}

        # ── Fresh run ──
        initial_state = {
            "text": text, "image_path": image_path, "sender": sender,
            "user_id": user_id, "current_ledger_id": current_ledger_id,
            "current_ledger_currency": current_ledger.currency if current_ledger else None,
            "current_ledger_name": current_ledger.name if current_ledger else None,
            "has_any_ledger": has_ledger, "conversation_history": mem.get_conversation_history(),
            "retry_count": 0, "max_retries": 2, "asked_count": 0,
        }

        # Handle no-ledger bootstrap inline (no graph node needed)
        if not has_ledger:
            self._pending[uid] = {"state": initial_state, "step": "no_ledger"}
            reply = "👋 欢迎使用 LedgerMind！你还没有账本。\n请告诉我账本名称和货币，例如：\n`日常 HKD`"
            mem.add_assistant_message(reply)
            return {"reply": reply, "pending": True, "intent": "help"}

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
            result = await self.app.ainvoke(initial_state)

            # Check if the graph requested clarification (manual interrupt flag)
            if result.get("__interrupt__"):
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
                    "retry_count": 0,
                    "max_retries": 2,
                    "asked_count": result.get("asked_count", 0) + 1,
                }
                self._pending[uid] = {"state": saved_state, "step": result.get("intent", "clarify")}
                reply = result.get("__interrupt__", "请提供更多信息。")
            else:
                reply = result.get("reply", "完成。")
                mem.add_assistant_message(reply)

            return {"reply": reply, "intent": result.get("intent"),
                    "confidence": result.get("intent_confidence"),
                    "pending": uid in self._pending,
                    "ledger_id": initial_state.get("current_ledger_id")}
        except Exception as e:
            return {"reply": f"处理错误: {e}"}

    async def _create_ledger_from_answer(self, state: dict, answer: str, mem: MemoryManager, user_id: int) -> dict:
        """Create a ledger from the user's answer to the bootstrap prompt."""
        parts = answer.strip().split()
        name = parts[0] if parts else "Default"
        currency = parts[1].upper() if len(parts) > 1 else "HKD"

        from app.models.ledger import Ledger
        from app.models.user import User
        from app.models.category import Category, CategoryType

        db = SessionLocal()
        try:
            ledger = Ledger(owner_id=user_id, name=name, currency=currency)
            db.add(ledger)
            db.flush()

            defaults = [
                Category(user_id=user_id, name=n, type=t) for n, t in [
                    ("饮食", CategoryType.expense), ("交通", CategoryType.expense),
                    ("购物", CategoryType.expense), ("娱乐", CategoryType.expense),
                    ("住房", CategoryType.expense), ("医疗", CategoryType.expense),
                    ("教育", CategoryType.expense), ("旅行", CategoryType.expense),
                    ("工资", CategoryType.income), ("奖金", CategoryType.income),
                    ("投资收益", CategoryType.income), ("转账", CategoryType.transfer),
                ]
            ]
            for c in defaults:
                db.add(c)

            u = db.get(User, user_id)
            if u:
                u.last_ledger_id = ledger.id
            db.commit()

            reply = f"✅ 账本 [{name}] ({currency}) 已创建，默认分类也已就绪。\n现在可以记账了！比如「支出 饮食 50 {currency} 支付宝」"
            mem.add_assistant_message(reply)
            return {"reply": reply, "ledger_id": ledger.id, "ledger_name": name, "ledger_currency": currency}
        except Exception as e:
            db.rollback()
            return {"reply": f"创建账本失败: {e}"}
        finally:
            db.close()


agent_runtime = LedgerGraphRuntime()
