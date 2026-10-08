"""In-memory session memory — conversation turns + current image."""

from typing import Optional


class SessionMemory:
    """Lightweight session memory — last N turns, current image."""

    def __init__(self, max_turns: int = 20):
        self.max_turns = max_turns
        self.current_image_path: Optional[str] = None
        self.messages: list[dict] = []
        self.last_report_ledger: Optional[dict] = None
        # messages appended since that report's reply; None = no report yet.
        # Trim-safe alternative to storing a messages index.
        self._report_age: Optional[int] = None

    def set_image(self, image_path: str | None):
        self.current_image_path = image_path

    def get_image(self) -> Optional[str]:
        return self.current_image_path

    def add_message(self, role: str, content: str):
        self.messages.append({"role": role, "content": content})
        self.messages = self.messages[-self.max_turns :]
        if self._report_age is not None:
            self._report_age += 1

    def load_messages(self, messages: list[dict]):
        """Bulk-load history (oldest first) and trim to the rolling window."""
        self.messages.extend(messages)
        self.messages = self.messages[-self.max_turns :]

    def get_messages(self) -> list[dict]:
        return self.messages

    def set_last_report_ledger(self, ledger: dict):
        """Ledger of the report reply just appended — call AFTER
        add_assistant_message so the reply itself is not counted as age."""
        self.last_report_ledger = ledger
        self._report_age = 0

    def fresh_last_report_ledger(self) -> Optional[dict]:
        """The report's ledger only while exactly one message (the current
        user follow-up) follows the report reply; older reports are stale
        and must not hijack the ledger scope of later queries."""
        if self.last_report_ledger and self._report_age == 1:
            return self.last_report_ledger
        return None
