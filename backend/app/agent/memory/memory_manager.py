"""MemoryManager — unified memory for session + persistent storage."""

import re
from typing import Optional

from app.agent.memory.session_memory import SessionMemory
from app.agent.memory.persistent_memory import PersistentMemory


class MemoryManager:
    """Unified memory manager — session (in-memory) + persistent (SQLite)."""

    def __init__(self, session_id: str, db_path: str = "data/memory/ledger_memory.sqlite3", max_turns: int = 20):
        self.session_id = session_id
        self.session = SessionMemory(max_turns=max_turns)
        self.persistent = PersistentMemory(db_path=db_path)

    def set_current_image(self, image_path: str | None):
        self.session.set_image(image_path)

    def get_current_image(self) -> Optional[str]:
        return self.session.get_image()

    def add_user_message(self, content: str):
        self.session.add_message("user", content)

    def add_assistant_message(self, content: str):
        self.session.add_message("assistant", content)
        self.session.set_last_result(content)

    def get_conversation_history(self) -> list[dict]:
        return self.session.get_messages()

    def build_memory_context(self, question: str) -> dict:
        recent_tasks = self.persistent.get_recent_tasks(session_id=self.session_id, limit=3)

        # Simple keyword search over recent tasks
        keywords = re.findall(r"[\u4e00-\u9fa5A-Za-z0-9_]{2,}", question or "")
        keyword_tasks = []
        for kw in keywords[:3]:
            keyword_tasks.extend(self.persistent.get_recent_tasks(limit=2))

        return {
            "session_id": self.session_id,
            "conversation_history": self.get_conversation_history(),
            "last_result": self.session.get_last_result(),
            "recent_tasks": recent_tasks,
            "keyword_tasks": keyword_tasks,
        }

    def save_graph_result(self, state: dict) -> str:
        task_data = {
            "session_id": self.session_id,
            "user_id": state.get("user_id"),
            "intent": state.get("intent"),
            "text": state.get("text"),
            "reply": state.get("reply"),
        }
        return self.persistent.save_task(task_data)
