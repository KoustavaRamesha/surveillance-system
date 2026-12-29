"""Persistent SMS notification queue with delivery state tracking.

States:
    queued  - request stored, not yet accepted by the provider
    sent    - provider accepted the message
    failed  - provider rejected it, a network error occurred, or SMS is disabled

Notifications are deduplicated per incident, retried up to a fixed limit, and
survive application restarts.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from config import DATABASE_PATH
from database import get_connection
from core.sms_notifier import send_sms_alert

DEFAULT_MAX_ATTEMPTS = 3

_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER,
    camera_id TEXT,
    event_type TEXT,
    source_type TEXT NOT NULL DEFAULT 'live',
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    provider_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class NotificationService:
    def __init__(
        self,
        db_path: Path = DATABASE_PATH,
        sender: Callable[[str], bool] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> None:
        self.db_path = db_path
        self._sender = sender or (
            lambda message: send_sms_alert(message, async_send=False, source="live")
        )
        self.max_attempts = max_attempts

    def _ensure_table(self, connection) -> None:
        connection.execute(_CREATE_TABLE_SQL)
        existing = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(notifications)").fetchall()
        }
        if "source_type" not in existing:
            connection.execute(
                "ALTER TABLE notifications ADD COLUMN source_type TEXT NOT NULL DEFAULT 'live'"
            )
            connection.commit()

    def enqueue(
        self,
        incident_id: int | None,
        message: str,
        camera_id: str | None = None,
        event_type: str | None = None,
        status: str = "queued",
        source_type: str = "live",
    ) -> int:
        if source_type != "live":
            raise ValueError(
                f"Notifications are only allowed for live sources (got '{source_type}')."
            )
        now = _now()
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            cursor = connection.execute(
                """
                INSERT INTO notifications (
                    incident_id, camera_id, event_type, source_type, message, status,
                    attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (incident_id, camera_id, event_type, source_type, message, status, now, now),
            )
            connection.commit()
            return int(cursor.lastrowid)

    def _find_existing(self, connection, incident_id: int | None) -> dict[str, Any] | None:
        if incident_id is None:
            return None
        row = connection.execute(
            """
            SELECT * FROM notifications
            WHERE incident_id = ?
            ORDER BY id DESC LIMIT 1
            """,
            (incident_id,),
        ).fetchone()
        return dict(row) if row else None

    def _deliver(self, notification_id: int, message: str) -> dict[str, Any]:
        success = False
        error: str | None = None
        try:
            success = bool(self._sender(message))
            if not success:
                error = "Provider did not accept the message (disabled, unconfigured or rejected)"
        except Exception as exc:
            error = str(exc)
        status = "sent" if success else "failed"
        now = _now()
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            connection.execute(
                """
                UPDATE notifications
                SET status = ?, attempts = attempts + 1, error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, error, now, notification_id),
            )
            connection.commit()
        return {"id": notification_id, "status": status, "error": error}

    def notify(
        self,
        incident_id: int | None,
        message: str,
        camera_id: str | None = None,
        event_type: str | None = None,
        source_type: str = "live",
    ) -> dict[str, Any]:
        """Queue and send one notification. Duplicate incidents are not re-sent.

        Only live monitoring may notify. Replay, demo and unknown sources are rejected.
        """
        if source_type != "live":
            return {
                "id": None,
                "status": "rejected",
                "error": f"Notifications are disabled for source '{source_type}'.",
            }
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            existing = self._find_existing(connection, incident_id)
        if existing is not None:
            already_done = existing["status"] == "sent"
            exhausted = int(existing["attempts"]) >= self.max_attempts
            if already_done or exhausted or existing["status"] == "queued":
                return {
                    "id": existing["id"],
                    "status": existing["status"],
                    "error": existing.get("error"),
                }

        notification_id = self.enqueue(
            incident_id=incident_id,
            message=message,
            camera_id=camera_id,
            event_type=event_type,
            status="queued",
            source_type=source_type,
        )
        return self._deliver(notification_id, message)

    def retry_pending(self) -> dict[str, int]:
        """Retry queued and failed notifications that still have attempts left."""
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            rows = connection.execute(
                """
                SELECT id, message FROM notifications
                WHERE status IN ('queued', 'failed') AND attempts < ?
                  AND COALESCE(source_type, 'live') = 'live'
                ORDER BY id
                """,
                (self.max_attempts,),
            ).fetchall()

        sent = 0
        failed = 0
        for row in rows:
            result = self._deliver(int(row["id"]), str(row["message"]))
            if result["status"] == "sent":
                sent += 1
            else:
                failed += 1
        return {"sent": sent, "failed": failed}

    def get_notification(self, notification_id: int) -> dict[str, Any] | None:
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            row = connection.execute(
                "SELECT * FROM notifications WHERE id = ?", (notification_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_notifications(self, limit: int = 100) -> list[dict[str, Any]]:
        with get_connection(self.db_path) as connection:
            self._ensure_table(connection)
            rows = connection.execute(
                "SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(row) for row in rows]
