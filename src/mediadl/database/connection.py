"""Подключение к SQLite с потокобезопасным доступом.

Соединение одно на приложение, режим WAL, доступ сериализуется мьютексом —
воркеры пишут историю из фоновых потоков.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mediadl.database.migrations import apply_migrations
from mediadl.utils import paths

log = logging.getLogger(__name__)


class Database:
    """Обёртка над sqlite3 с сериализацией доступа."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or paths.database_path()
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    @property
    def path(self) -> Path:
        return self._path

    def open(self) -> None:
        if self._conn is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self._path,
            check_same_thread=False,
            timeout=15.0,
            isolation_level=None,  # autocommit; транзакции — явные
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        self._conn = conn
        apply_migrations(conn)
        log.info("База данных открыта: %s", self._path)

    def close(self) -> bool:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA optimize")
                except sqlite3.Error as exc:
                    log.warning("Оптимизация базы при закрытии не выполнена: %s", exc)
                try:
                    self._conn.close()
                except sqlite3.Error as exc:
                    log.warning("Ошибка при закрытии базы: %s", exc)
                    return False
                self._conn = None
        return True

    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    # ------------------------------------------------------------ операции

    def execute(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._require().execute(sql, params)

    def executemany(self, sql: str, seq: list[tuple[Any, ...]]) -> sqlite3.Cursor:
        with self._lock:
            return self._require().executemany(sql, seq)

    def query(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._require().execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] | dict[str, Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._require().execute(sql, params).fetchone()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._require()
            conn.execute("BEGIN")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")



_instance: Database | None = None


def get_database() -> Database:
    """Единственный экземпляр базы на процесс."""
    global _instance
    if _instance is None:
        _instance = Database()
        _instance.open()
    return _instance


def set_database(db: Database) -> None:
    """Подменить экземпляр (используется в тестах)."""
    global _instance
    _instance = db
