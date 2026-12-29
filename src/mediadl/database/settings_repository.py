"""Key-value состояние приложения и сохранение очереди между запусками.

Пользовательские настройки живут в JSON (``config/settings.py``) — так их
проще резервировать и читать. В SQLite хранится состояние времени выполнения:
незавершённая очередь, отметки о показанных подсказках, пропущенные версии.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from mediadl.database.connection import Database, get_database
from mediadl.database.history_repository import HistoryRepository

log = logging.getLogger(__name__)


class StateRepository:
    """Простое key-value хранилище поверх таблицы ``app_state``."""

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    def get(self, key: str, default: Any = None) -> Any:
        row = self._db.query_one("SELECT value FROM app_state WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row[0])
        except (json.JSONDecodeError, TypeError):
            return row[0]

    def set(self, key: str, value: Any) -> None:
        payload = json.dumps(value, ensure_ascii=False)
        self._db.execute(
            "INSERT INTO app_state(key, value, updated_at) "
            "VALUES (?, ?, datetime('now','localtime')) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, payload),
        )

    def delete(self, key: str) -> None:
        self._db.execute("DELETE FROM app_state WHERE key = ?", (key,))


class QueueStateRepository:
    """Сохранение очереди, чтобы восстановить её после перезапуска."""

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    def save_task(
        self,
        task_id: str,
        url: str,
        normalized_url: str,
        platform: str,
        title: str,
        options: dict[str, Any],
        media: dict[str, Any] | None,
        status: str,
        position: int,
    ) -> None:
        self._db.execute(
            "INSERT INTO queue_state("
            "  task_id, url, normalized_url, platform, title, options_json,"
            "  media_json, status, position) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET "
            "  status = excluded.status, position = excluded.position, "
            "  options_json = excluded.options_json, title = excluded.title, "
            "  media_json = excluded.media_json",
            (
                task_id,
                url,
                normalized_url,
                platform,
                title,
                json.dumps(options, ensure_ascii=False, default=str),
                json.dumps(media, ensure_ascii=False, default=str) if media else "",
                status,
                position,
            ),
        )

    def remove_task(self, task_id: str) -> None:
        self._db.execute("DELETE FROM queue_state WHERE task_id = ?", (task_id,))

    def finish_task(self, task_id: str, history: dict[str, Any] | None = None) -> int:
        """Publish the outcome and retire its resumable row atomically."""
        with self._db.transaction() as conn:
            record_id = HistoryRepository(self._db).add(history, conn) if history else 0
            conn.execute("DELETE FROM queue_state WHERE task_id = ?", (task_id,))
        return record_id

    def pending_ids(self) -> list[str]:
        return [row[0] for row in self._db.query("SELECT task_id FROM queue_state")]

    def load_pending(
        self, *, limit: int | None = None, offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Задачи, не доведённые до конца в прошлой сессии."""
        sql = (
            "SELECT * FROM queue_state WHERE status IN ('queued','running','paused') "
            "ORDER BY position ASC, task_id ASC"
        )
        rows = (self._db.query(sql + " LIMIT ? OFFSET ?", (limit, offset))
                if limit is not None else self._db.query(sql))
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                options = json.loads(row["options_json"] or "{}")
            except json.JSONDecodeError:
                options = {}
            try:
                media = json.loads(row["media_json"]) if row["media_json"] else None
            except json.JSONDecodeError:
                media = None
            result.append(
                {
                    "task_id": row["task_id"],
                    "url": row["url"],
                    "normalized_url": row["normalized_url"],
                    "platform": row["platform"],
                    "title": row["title"],
                    "options": options,
                    "media": media,
                    "status": row["status"],
                }
            )
        return result

    def clear(self) -> None:
        self._db.execute("DELETE FROM queue_state")
