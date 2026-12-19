"""
state_manager.py
ماژول مدیریت وضعیت پایدار ربات بر پایه SQLite.

فقط از کتابخانه‌های استاندارد پایتون (sqlite3، datetime، contextlib) استفاده می‌کند.
هر متد اتصال مستقل خود را باز و به‌صورت تمیز می‌بندد تا در محیط‌های چندریسمانی (thread-safe) ایمن باشد.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator, Optional


class StateManager:
    """مدیریت وضعیت پایدار ربات روی پایگاه‌داده SQLite."""

    def __init__(self, db_path: str = "bot_state.db") -> None:
        """ساخت جداول لازم در صورت عدم وجود."""
        self.db_path: str = db_path
        with self._connect() as conn:
            # جدول پیام‌های پردازش‌شده
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    chat_name    TEXT NOT NULL,
                    msg_id       TEXT NOT NULL,
                    action_taken TEXT NOT NULL,
                    created_at   TEXT NOT NULL,
                    PRIMARY KEY (chat_name, msg_id)
                )
                """
            )
            # جدول کول‌داون کلاس‌ها
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS class_cooldowns (
                    chat_name            TEXT PRIMARY KEY,
                    last_attendance_time TEXT NOT NULL
                )
                """
            )
            conn.commit()

    # ---------- ابزار داخلی ----------

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """باز کردن یک اتصال مستقل و بستن تمیز آن پس از استفاده."""
        conn = sqlite3.connect(self.db_path, timeout=10)
        try:
            yield conn
        finally:
            conn.close()

    # ---------- API عمومی ----------

    def is_msg_processed(self, chat_name: str, msg_id: str) -> bool:
        """آیا این پیام/نظرسنجی قبلاً پردازش شده است؟"""
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT 1 FROM processed_messages "
                "WHERE chat_name = ? AND msg_id = ? LIMIT 1",
                (chat_name, str(msg_id)),
            )
            return cur.fetchone() is not None

    def mark_msg_processed(
        self, chat_name: str, msg_id: str, action_taken: str
    ) -> None:
        """ثبت پیام به عنوان پردازش‌شده (بی‌اثر در صورت وجود قبلی)."""
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (chat_name, msg_id, action_taken, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    chat_name,
                    str(msg_id),
                    action_taken,
                    datetime.now().isoformat(),
                ),
            )
            conn.commit()

    def is_in_cooldown(
        self, chat_name: str, cooldown_minutes: int = 45
    ) -> bool:
        """آیا از آخرین اعلام حضور متنی کمتر از cooldown_minutes گذشته است؟"""
        with self._connect() as conn:
            cur = conn.execute(
                "SELECT last_attendance_time FROM class_cooldowns "
                "WHERE chat_name = ?",
                (chat_name,),
            )
            row: Optional[tuple[str]] = cur.fetchone()

        if not row or not row[0]:
            return False

        try:
            last_time = datetime.fromisoformat(row[0])
        except (ValueError, TypeError):
            return False

        return (datetime.now() - last_time) < timedelta(minutes=cooldown_minutes)

    def set_cooldown(self, chat_name: str) -> None:
        """ثبت/به‌روزرسانی زمان آخرین اعلام حضور برای این کلاس."""
        now_iso = datetime.now().isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO class_cooldowns (chat_name, last_attendance_time)
                VALUES (?, ?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    last_attendance_time = excluded.last_attendance_time
                """,
                (chat_name, now_iso),
            )
            conn.commit()