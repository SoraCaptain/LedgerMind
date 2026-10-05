"""In-memory session memory — conversation turns + current image."""

from typing import Optional


class SessionMemory:
    """Lightweight session memory — last N turns, current image, last result."""

    def __init__(self, max_turns: int = 20):
        self.max_turns = max_turns
        self.current_image_path: Optional[str] = None
        self.messages: list[dict] = []
        self.last_result: Optional[str] = None

    def set_image(self, image_path: str | None):
        self.current_image_path = image_path

    def get_image(self) -> Optional[str]:
        return self.current_image_path

    def add_message(self, role: str, content: str):
        self.messages.append({"role": role, "content": content})
        self.messages = self.messages[-self.max_turns :]

    def load_messages(self, messages: list[dict]):
        """Bulk-load history (oldest first) and trim to the rolling window."""
        self.messages.extend(messages)
        self.messages = self.messages[-self.max_turns :]

    def get_messages(self) -> list[dict]:
        return self.messages

    def set_last_result(self, result: str):
        self.last_result = result

    def get_last_result(self) -> Optional[str]:
        return self.last_result
