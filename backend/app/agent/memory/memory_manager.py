"""MemoryManager — session-scoped conversation memory for one user."""

from typing import Optional

from app.agent.memory.session_memory import SessionMemory


class MemoryManager:
    """Session memory holder for one user (`user:{user_id}`).

    History lives in-process; on cold start the runtime backfills it from the
    persisted `chat_messages` table so a restart doesn't wipe classifier context.
    """

    def __init__(self, session_id: str, max_turns: int = 20):
        self.session_id = session_id
        self.session = SessionMemory(max_turns=max_turns)

    def set_current_image(self, image_path: str | None):
        self.session.set_image(image_path)

    def get_current_image(self) -> Optional[str]:
        return self.session.get_image()

    def add_user_message(self, content: str):
        self.session.add_message("user", content)

    def add_assistant_message(self, content: str):
        self.session.add_message("assistant", content)

    def get_conversation_history(self) -> list[dict]:
        return self.session.get_messages()

    def set_last_report_ledger(self, ledger: dict):
        self.session.set_last_report_ledger(ledger)

    def fresh_last_report_ledger(self) -> Optional[dict]:
        return self.session.fresh_last_report_ledger()
