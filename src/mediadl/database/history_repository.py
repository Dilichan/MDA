"""История загрузок: запись, поиск, фильтрация, удаление (раздел 19 ТЗ).

Удаление записи никогда не трогает файл на диске — файл удаляется только
явным вызовом ``delete_with_file`` после подтверждения пользователя.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from mediadl.database.connection import Database, get_database
from mediadl.database.migrations import has_fts

log = logging.getLogger(__name__)
RECORD_NOT_FOUND = "Запись не найдена"


@dataclass(slots=True)
class HistoryRecord:
    id: int = 0
    source_url: str = ""
    normalized_url: str = ""
    title: str = ""
    author: str = ""
    platform: str = ""
    media_type: str = ""
    selected_format: str = ""
    resolution: str = ""
    file_path: str = ""
    file_size: int = 0
    duration: float | None = None
    status: str = "completed"
    created_at: str = ""
    completed_at: str | None = None
    thumbnail_path: str = ""
    error: str = ""

    @property
    def file_exists(self) -> bool:
        return bool(self.file_path) and Path(self.file_path).is_file()

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> HistoryRecord:
        # sqlite3.Row не поддерживает оператор `in`, поэтому нужен именно keys().
        return cls(**{key: row[key] for key in row.keys() if key in cls.__slots__})  # noqa: SIM118


@dataclass(slots=True)
class HistoryFilter:
    search: str = ""
    platform: str = ""
    media_type: str = ""
    status: str = ""
    date_from: str = ""     # YYYY-MM-DD
    date_to: str = ""
    limit: int = 500
    offset: int = 0
    only_existing: bool = False
    order: str = "created_at DESC"
    _allowed_order: tuple[str, ...] = field(
        default=("created_at DESC", "created_at ASC", "title ASC", "title DESC",
                 "file_size DESC", "file_size ASC"),
        repr=False,
    )

    def safe_order(self) -> str:
        return self.order if self.order in self._allowed_order else "created_at DESC"


class HistoryRepository:
    """Доступ к таблице ``history``."""

    def __init__(self, db: Database | None = None) -> None:
        self._db = db or get_database()

    # ------------------------------------------------------------ запись

    def add(self, data: dict[str, Any], conn: sqlite3.Connection | None = None) -> int:
        columns = (
            "source_url", "normalized_url", "title", "author", "platform",
            "media_type", "selected_format", "resolution", "file_path",
            "file_size", "duration", "status", "thumbnail_path", "error",
        )
        values = tuple(data.get(column) if data.get(column) is not None else _default_for(column)
                       for column in columns)
        placeholders = ", ".join("?" for _ in columns)
        execute = conn.execute if conn is not None else self._db.execute
        cursor = execute(
            f"INSERT INTO history ({', '.join(columns)}, completed_at) "
            f"VALUES ({placeholders}, ?)",
            (*values, datetime.now().strftime("%Y-%m-%d %H:%M:%S")
             if data.get("status") == "completed" else None),
        )
        record_id = int(cursor.lastrowid or 0)
        log.debug("История: добавлена запись %s (%s)", record_id, data.get("title", ""))
        return record_id

    def update_status(
        self,
        record_id: int,
        status: str,
        *,
        file_path: str | None = None,
        file_size: int | None = None,
        error: str | None = None,
    ) -> None:
        sets = ["status = ?"]
        params: list[Any] = [status]
        if file_path is not None:
            sets.append("file_path = ?")
            params.append(file_path)
        if file_size is not None:
            sets.append("file_size = ?")
            params.append(file_size)
        if error is not None:
            sets.append("error = ?")
            params.append(error)
        if status == "completed":
            sets.append("completed_at = ?")
            params.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        params.append(record_id)
        self._db.execute(f"UPDATE history SET {', '.join(sets)} WHERE id = ?", tuple(params))

    # ------------------------------------------------------------ чтение

    def get(self, record_id: int) -> HistoryRecord | None:
        row = self._db.query_one("SELECT * FROM history WHERE id = ?", (record_id,))
        return HistoryRecord.from_row(row) if row else None

    def find_all(self, filters: HistoryFilter | None = None) -> list[HistoryRecord]:
        criteria = filters or HistoryFilter()
        search = self._search_query(criteria.search) if criteria.search else None
        try:
            rows = self._find_rows(criteria, search)
        except sqlite3.OperationalError:
            if search is None:
                raise
            # Наличие таблицы не гарантирует доступность FTS в текущей
            # сборке SQLite. LIKE использует те же фильтры и границы страницы.
            log.debug("FTS5 недоступен при поиске истории, используется LIKE")
            rows = self._find_rows(criteria, None)
        records = [HistoryRecord.from_row(row) for row in rows]
        if criteria.only_existing:
            records = [r for r in records if r.file_exists]
        return records

    def snapshot(
        self, criteria: HistoryFilter,
    ) -> tuple[list[HistoryRecord], int, int, list[str]]:
        """Read one consistent page and totals; filesystem work is outside SQL."""
        with self._db.transaction() as conn:
            search = self._search_query(criteria.search, conn) if criteria.search else None
            try:
                rows = self._find_rows(criteria, search, conn)
            except sqlite3.OperationalError:
                if search is None:
                    raise
                log.debug("FTS5 недоступен при поиске истории, используется LIKE")
                rows = self._find_rows(criteria, None, conn)
            totals = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(file_size), 0) FROM history"
            ).fetchone()
            platforms = [row[0] for row in conn.execute(
                "SELECT DISTINCT platform FROM history WHERE platform <> '' ORDER BY platform"
            )]
        records = [HistoryRecord.from_row(row) for row in rows]
        if criteria.only_existing:
            records = [record for record in records if record.file_exists]
        return records, int(totals[0]), int(totals[1]), platforms

    def _find_rows(
        self, criteria: HistoryFilter, search: str | None,
        conn: sqlite3.Connection | None = None,
    ) -> list[sqlite3.Row]:
        where: list[str] = []
        params: list[Any] = []

        if criteria.search:
            if search is not None:
                # SQLite выполняет MATCH и LIMIT без материализации всех ID
                # в Python и без отдельного bind-параметра на каждый результат.
                where.append("id IN (SELECT rowid FROM history_fts WHERE history_fts MATCH ?)")
                params.append(search)
            else:
                pattern = f"%{criteria.search}%"
                where.append("(title LIKE ? OR author LIKE ? OR source_url LIKE ?)")
                params.extend([pattern, pattern, pattern])

        if criteria.platform:
            where.append("platform = ?")
            params.append(criteria.platform)
        if criteria.media_type:
            where.append("media_type = ?")
            params.append(criteria.media_type)
        if criteria.status:
            where.append("status = ?")
            params.append(criteria.status)
        if criteria.date_from:
            where.append("date(created_at) >= date(?)")
            params.append(criteria.date_from)
        if criteria.date_to:
            where.append("date(created_at) <= date(?)")
            params.append(criteria.date_to)

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        sql = (
            f"SELECT * FROM history {clause} "
            f"ORDER BY {criteria.safe_order()} LIMIT ? OFFSET ?"
        )
        params.extend([max(1, criteria.limit), max(0, criteria.offset)])

        if conn is not None:
            return conn.execute(sql, tuple(params)).fetchall()
        return self._db.query(sql, tuple(params))

    def _search_query(self, term: str, conn: sqlite3.Connection | None = None) -> str | None:
        """FTS-выражение без выполнения поиска и выборки всех совпадений."""
        if conn is None:
            with self._db.transaction() as owned:
                available = has_fts(owned)
        else:
            available = has_fts(conn)
        if not available:
            return None
        cleaned = term.replace('"', " ").strip()
        return " ".join(f'"{part}"*' for part in cleaned.split() if part) or None

    def platforms(self) -> list[str]:
        rows = self._db.query(
            "SELECT DISTINCT platform FROM history WHERE platform <> '' ORDER BY platform"
        )
        return [row[0] for row in rows]

    def count(self) -> int:
        row = self._db.query_one("SELECT COUNT(*) FROM history")
        return int(row[0]) if row else 0

    def total_size(self) -> int:
        row = self._db.query_one("SELECT COALESCE(SUM(file_size), 0) FROM history")
        return int(row[0]) if row else 0

    def find_by_normalized(self, normalized_url: str) -> list[HistoryRecord]:
        rows = self._db.query(
            "SELECT * FROM history WHERE normalized_url = ? ORDER BY created_at DESC",
            (normalized_url,),
        )
        return [HistoryRecord.from_row(row) for row in rows]

    # ------------------------------------------------------------ удаление

    def delete(self, record_id: int) -> bool:
        """Удалить запись. Файл на диске остаётся нетронутым."""
        cursor = self._db.execute("DELETE FROM history WHERE id = ?", (record_id,))
        return cursor.rowcount > 0

    def delete_many(self, record_ids: list[int]) -> int:
        if not record_ids:
            return 0
        placeholders = ", ".join("?" for _ in record_ids)
        cursor = self._db.execute(
            f"DELETE FROM history WHERE id IN ({placeholders})", tuple(record_ids)
        )
        return cursor.rowcount

    def delete_with_file(self, record_id: int) -> tuple[bool, str]:
        """Удалить запись **и** файл. Вызывается только после подтверждения."""
        record = self.get(record_id)
        if record is None:
            return False, RECORD_NOT_FOUND

        removed = self.delete(record_id)
        if record.file_path:
            path = Path(record.file_path)
            try:
                if path.is_file():
                    path.unlink()
            except OSError as exc:
                return removed, f"Запись удалена, но файл удалить не удалось: {exc}"
        return removed, ""

    def clear(self) -> int:
        cursor = self._db.execute("DELETE FROM history")
        return cursor.rowcount


def _default_for(column: str) -> Any:
    if column in {"file_size"}:
        return 0
    if column in {"duration"}:
        return None
    if column == "status":
        return "completed"
    return ""
