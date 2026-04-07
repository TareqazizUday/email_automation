from __future__ import annotations

import os
import sqlite3
import threading
import time
from typing import Any, Optional


class StateStore:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        # UI (Flask routes) and the worker can hit this store concurrently.
        # SQLite allows concurrency but "database is locked" is still possible without a lock.
        self._lock = threading.RLock()
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                  message_id TEXT PRIMARY KEY,
                  processed_at INTEGER NOT NULL,
                  action TEXT NOT NULL, -- send | draft | ignored | queued
                  reply_subject TEXT,
                  reply_message_id TEXT,
                  from_email TEXT,
                  subject TEXT
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_items (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  created_at INTEGER NOT NULL,
                  message_id TEXT NOT NULL,
                  from_email TEXT,
                  subject TEXT,
                  reply_subject TEXT,
                  reply_body_snippet TEXT,
                  flags_json TEXT,
                  reason TEXT
                );
                """
            )
            self._conn.commit()
            # Backwards compatible migrations for older DBs.
            # If the columns already exist, SQLite raises an error; ignore it.
            for col_name, col_type in [("from_email", "TEXT"), ("subject", "TEXT")]:
                try:
                    self._conn.execute(
                        f"ALTER TABLE processed_messages ADD COLUMN {col_name} {col_type};"
                    )
                except Exception:
                    pass
            self._conn.commit()

    def has_processed(self, message_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE message_id = ? LIMIT 1",
                (message_id,),
            )
            return cur.fetchone() is not None

    def get_processed_meta(self, message_id: str) -> Optional[dict[str, Any]]:
        """Return automation metadata for a Gmail message id, if we have processed it."""
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT processed_at, action, reply_subject, reply_message_id
                FROM processed_messages
                WHERE message_id = ?
                LIMIT 1
                """,
                (message_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "processed_at": row[0],
                "action": row[1],
                "reply_subject": row[2],
                "reply_message_id": row[3],
            }

    def mark_processed(
        self,
        *,
        message_id: str,
        action: str,
        from_email: Optional[str] = None,
        subject: Optional[str] = None,
        reply_subject: Optional[str] = None,
        reply_message_id: Optional[str] = None,
        processed_at: Optional[int] = None,
    ) -> None:
        ts = int(processed_at or time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO processed_messages
                  (message_id, processed_at, action, reply_subject, reply_message_id, from_email, subject)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, ts, action, reply_subject, reply_message_id, from_email, subject),
            )
            self._conn.commit()

    def add_pending_item(
        self,
        *,
        message_id: str,
        from_email: Optional[str],
        subject: str,
        reply_subject: str,
        reply_body_snippet: str,
        flags_json: str,
        reason: str,
    ) -> None:
        ts = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pending_items
                  (created_at, message_id, from_email, subject, reply_subject, reply_body_snippet, flags_json, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, message_id, from_email, subject, reply_subject, reply_body_snippet, flags_json, reason),
            )
            self._conn.commit()

    def list_pending_items(self, limit: int = 50) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT id, created_at, message_id, from_email, subject, reply_subject, reply_body_snippet, flags_json, reason
                FROM pending_items
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "created_at": r[1],
                    "message_id": r[2],
                    "from_email": r[3],
                    "subject": r[4],
                    "reply_subject": r[5],
                    "reply_body_snippet": r[6],
                    "flags_json": r[7],
                    "reason": r[8],
                    "status": "pending",
                }
                for r in rows
            ]

    def list_queue_items(self, limit: int = 50) -> list[dict[str, Any]]:
        """
        Unified items for the Dashboard queue:
        - pending_items (status=pending)
        - processed_messages (status=completed), including sent/draft/ignored/queued
        Ordered newest-first.
        """
        with self._lock:
            cur = self._conn.execute(
                """
                SELECT
                  'pending' AS kind,
                  CAST(id AS TEXT) AS uid,
                  created_at AS ts,
                  message_id,
                  from_email,
                  subject,
                  reason AS reason,
                  'pending' AS status,
                  NULL AS action
                FROM pending_items

                UNION ALL

                SELECT
                  'processed' AS kind,
                  message_id AS uid,
                  processed_at AS ts,
                  message_id,
                  from_email,
                  subject,
                  action AS reason,
                  'completed' AS status,
                  action AS action
                FROM processed_messages

                ORDER BY ts DESC
                LIMIT ?
                """,
                (limit,),
            )
            rows = cur.fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": r[1],
                        "created_at": r[2],
                        "message_id": r[3],
                        "from_email": r[4],
                        "subject": r[5],
                        "reason": r[6],
                        "status": r[7],
                        "action": r[8],
                    }
                )
            return out

    def update_processed_details(
        self, *, message_id: str, from_email: Optional[str], subject: Optional[str]
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                UPDATE processed_messages
                SET from_email = COALESCE(NULLIF(from_email, ''), ?),
                    subject = COALESCE(NULLIF(subject, ''), ?)
                WHERE message_id = ?
                """,
                (from_email, subject, message_id),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

