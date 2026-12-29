"""Compact lifetime totals, owned by the history transaction, never by QML."""

from __future__ import annotations

from typing import Any

from mediadl.database.achievements import (
    acknowledge_notification,
    download_totals,
    pending_notifications,
    read_achievements,
)
from mediadl.database.connection import Database, get_database


class StatisticsRepository:
    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    def snapshot(self) -> dict[str, Any]:
        with self._db.transaction() as conn:
            totals = download_totals(conn)
            days = conn.execute("SELECT day,count,bytes FROM statistics_downloads ORDER BY day").fetchall()
            awards = read_achievements(conn, "downloads")
        return {**totals, "days": [dict(day) for day in days], "achievements": awards}

    def pending_notifications(self, acknowledge: tuple[str, ...] = ()) -> list[dict[str, Any]]:
        with self._db.transaction() as conn:
            for identity in acknowledge:
                acknowledge_notification(conn, identity)
            return pending_notifications(conn)
