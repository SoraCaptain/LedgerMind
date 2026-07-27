"""Persistent memory — stores conversation summaries and task history in SQLite."""

import json
import os
import sqlite3
import uuid
from datetime import datetime
from typing import Optional


class PersistentMemory:
    """SQLite store for conversation summaries and task history."""

    def __init__(self, db_path: str = "data/memory/ledger_memory.sqlite3"):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._init_db()

    def _connect(self):
        return sqlite3.connect(self.db_path)

    def _init_db(self):
        with self._connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    session_id TEXT,
                    user_id INTEGER,
                    intent TEXT,
                    question TEXT,
                    reply TEXT,
                    serialized_state TEXT,
                    created_at TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id)
            """)

    def save_task(self, data: dict) -> str:
        task_id = data.get("task_id") or str(uuid.uuid4())
        created_at = datetime.utcnow().isoformat()
        with self._connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO tasks (task_id, session_id, user_id, intent, question, reply, serialized_state, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task_id,
                    data.get("session_id"),
                    data.get("user_id"),
                    data.get("intent"),
                    data.get("text"),
                    data.get("reply"),
                    json.dumps(data, ensure_ascii=False, default=str),
                    created_at,
                ),
            )
            conn.commit()
        return task_id

    def get_recent_tasks(self, session_id: Optional[str] = None, limit: int = 5) -> list[dict]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            if session_id:
                cursor.execute(
                    "SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (session_id, limit),
                )
            else:
                cursor.execute(
                    "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                )
            return [dict(row) for row in cursor.fetchall()]
