"""Миграции схемы SQLite.

Версия схемы хранится в ``PRAGMA user_version``. Каждая миграция — функция,
применяемая ровно один раз и в порядке возрастания номера.

Миграция применяется целиком или не применяется вовсе: ``apply_migrations``
открывает транзакцию и поднимает версию схемы в ней же. Поэтому тело миграции
обязано выполнять операторы по одному через ``conn.execute`` и никогда — через
``conn.executescript``: тот делает COMMIT перед началом работы и молча закрыл
бы транзакцию, ради которой всё затевалось.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable

log = logging.getLogger(__name__)

Migration = Callable[[sqlite3.Connection], None]


_SCHEMA_001: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS history (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        source_url      TEXT    NOT NULL,
        normalized_url  TEXT    NOT NULL DEFAULT '',
        title           TEXT    NOT NULL DEFAULT '',
        author          TEXT    NOT NULL DEFAULT '',
        platform        TEXT    NOT NULL DEFAULT '',
        media_type      TEXT    NOT NULL DEFAULT '',
        selected_format TEXT    NOT NULL DEFAULT '',
        resolution      TEXT    NOT NULL DEFAULT '',
        file_path       TEXT    NOT NULL DEFAULT '',
        file_size       INTEGER NOT NULL DEFAULT 0,
        duration        REAL,
        status          TEXT    NOT NULL DEFAULT 'completed',
        created_at      TEXT    NOT NULL DEFAULT (datetime('now','localtime')),
        completed_at    TEXT,
        thumbnail_path  TEXT    NOT NULL DEFAULT '',
        error           TEXT    NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_history_created  ON history(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_history_platform ON history(platform)",
    "CREATE INDEX IF NOT EXISTS idx_history_status   ON history(status)",
    "CREATE INDEX IF NOT EXISTS idx_history_norm     ON history(normalized_url)",
    """
    CREATE TABLE IF NOT EXISTS queue_state (
        task_id        TEXT PRIMARY KEY,
        url            TEXT NOT NULL,
        normalized_url TEXT NOT NULL DEFAULT '',
        platform       TEXT NOT NULL DEFAULT '',
        title          TEXT NOT NULL DEFAULT '',
        options_json   TEXT NOT NULL DEFAULT '{}',
        media_json     TEXT NOT NULL DEFAULT '',
        status         TEXT NOT NULL DEFAULT 'queued',
        position       INTEGER NOT NULL DEFAULT 0,
        created_at     TEXT NOT NULL DEFAULT (datetime('now','localtime'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS app_state (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
    )
    """,
)

_SCHEMA_002_FTS: tuple[str, ...] = (
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS history_fts
    USING fts5(title, author, platform, content='history', content_rowid='id')
    """,
    """
    CREATE TRIGGER IF NOT EXISTS history_ai AFTER INSERT ON history BEGIN
        INSERT INTO history_fts(rowid, title, author, platform)
        VALUES (new.id, new.title, new.author, new.platform);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS history_ad AFTER DELETE ON history BEGIN
        INSERT INTO history_fts(history_fts, rowid, title, author, platform)
        VALUES ('delete', old.id, old.title, old.author, old.platform);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS history_au AFTER UPDATE OF title, author, platform ON history BEGIN
        INSERT INTO history_fts(history_fts, rowid, title, author, platform)
        VALUES ('delete', old.id, old.title, old.author, old.platform);
        INSERT INTO history_fts(rowid, title, author, platform)
        VALUES (new.id, new.title, new.author, new.platform);
    END
    """,
)


def _migration_001_initial(conn: sqlite3.Connection) -> None:
    """История загрузок, состояние очереди и key-value хранилище."""
    for statement in _SCHEMA_001:
        conn.execute(statement)


def _migration_002_history_search(conn: sqlite3.Connection) -> None:
    """Полнотекстовый поиск по истории (FTS5 при наличии, иначе LIKE)."""
    # Точка сохранения внутри транзакции миграции: без FTS5 таблица не
    # создастся, и откатить нужно только эту часть — сама миграция считается
    # применённой, поиск уйдёт на LIKE. Без точки сохранения база получила бы
    # виртуальную таблицу без триггеров: has_fts() говорит «есть», а индекс
    # никогда не наполняется.
    conn.execute("SAVEPOINT history_fts")
    try:
        for statement in _SCHEMA_002_FTS:
            conn.execute(statement)
    except sqlite3.OperationalError as exc:
        # Сборка Python без FTS5 — поиск будет работать через LIKE.
        conn.execute("ROLLBACK TO history_fts")
        log.info("FTS5 недоступен (%s), используется поиск по LIKE", exc)
    finally:
        conn.execute("RELEASE history_fts")


def _migration_003_rebuild_history_search(conn: sqlite3.Connection) -> None:
    """Разово наполнить индекс прежней истории, включая уже обновлённые БД."""
    if has_fts(conn):
        conn.execute("INSERT INTO history_fts(history_fts) VALUES ('rebuild')")


def _migration_004_statistics(conn: sqlite3.Connection) -> None:
    """Lifetime download totals survive history deletion; commit owns counting."""
    if has_fts(conn):
        # A counted-flag UPDATE can precede the INSERT's FTS trigger. Only
        # changes to indexed content should issue FTS delete/insert commands.
        conn.execute("DROP TRIGGER IF EXISTS history_au")
        conn.execute(_SCHEMA_002_FTS[-1])
    conn.execute("ALTER TABLE history ADD COLUMN statistics_counted INTEGER NOT NULL DEFAULT 0")
    conn.execute("""CREATE TABLE statistics_downloads (
        day TEXT PRIMARY KEY, count INTEGER NOT NULL, bytes INTEGER NOT NULL,
        duration REAL NOT NULL, audio INTEGER NOT NULL)""")
    conn.execute("""INSERT INTO statistics_downloads
        SELECT substr(coalesce(completed_at, created_at),1,10), count(*),
               sum(max(0,file_size)), sum(max(0,coalesce(duration,0))),
               sum(media_type='audio_only') FROM history WHERE status='completed'
        GROUP BY substr(coalesce(completed_at, created_at),1,10)""")
    conn.execute("UPDATE history SET statistics_counted=1 WHERE status='completed'")
    # The flag and aggregate share the history transaction. Replayed callbacks,
    # rollback, later status edits and history deletion cannot count twice.
    for event in ("INSERT", "UPDATE"):
        conn.execute(f"""CREATE TRIGGER statistics_history_{event.lower()}
            AFTER {event} ON history
            WHEN new.status='completed' AND new.statistics_counted=0 BEGIN
                UPDATE history SET statistics_counted=1 WHERE id=new.id;
                INSERT INTO statistics_downloads(day,count,bytes,duration,audio)
                VALUES(substr(coalesce(new.completed_at,new.created_at),1,10),1,
                       max(0,new.file_size),max(0,coalesce(new.duration,0)),
                       new.media_type='audio_only')
                ON CONFLICT(day) DO UPDATE SET count=count+1, bytes=bytes+excluded.bytes,
                    duration=duration+excluded.duration, audio=audio+excluded.audio;
            END""")


def _migration_005_achievements(conn: sqlite3.Connection) -> None:
    from mediadl.database.achievements import (
        create_schema,
        download_totals,
        install_download_triggers,
        sync_achievements,
    )

    create_schema(conn)
    sync_achievements(conn, "downloads", download_totals(conn), inferred=True)
    install_download_triggers(conn)


def _migration_006_local_progress(conn: sqlite3.Connection) -> None:
    from mediadl.database.local_progress import create_progress_schema

    create_progress_schema(conn)


def _migration_007_achievement_notifications(conn: sqlite3.Connection) -> None:
    from mediadl.database.achievements import create_schema

    create_schema(conn)


MIGRATIONS: tuple[Migration, ...] = (
    _migration_001_initial,
    _migration_002_history_search,
    _migration_003_rebuild_history_search,
    _migration_004_statistics,
    _migration_005_achievements,
    _migration_006_local_progress,
    _migration_007_achievement_notifications,
)

SCHEMA_VERSION = len(MIGRATIONS)


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Применить недостающие миграции. Возвращает итоговую версию схемы."""
    row = conn.execute("PRAGMA user_version").fetchone()
    current = int(row[0]) if row else 0

    if current > SCHEMA_VERSION:
        log.warning(
            "База создана более новой версией приложения (схема %s > %s)", current, SCHEMA_VERSION
        )
        return current

    for index in range(current, SCHEMA_VERSION):
        migration = MIGRATIONS[index]
        log.info("Применяется миграция %s: %s", index + 1, migration.__name__)
        _apply_one(conn, migration, index + 1)

    return SCHEMA_VERSION


def _apply_one(conn: sqlite3.Connection, migration: Migration, version: int) -> None:
    """Применить одну миграцию целиком либо не применять вовсе.

    Соединение открыто в режиме autocommit (``isolation_level=None``), поэтому
    транзакцию открываем сами — ``BEGIN IMMEDIATE``, чтобы право на запись
    досталось сразу, а не после половины операторов. Версия схемы поднимается
    в этой же транзакции: откат вернёт и её, и повторный запуск начнёт
    миграцию заново, а не споткнётся на «duplicate column name».
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        migration(conn)
        conn.execute(f"PRAGMA user_version = {version}")
    except BaseException:
        # На части ошибок (нет места, сбой ввода-вывода) SQLite откатывает
        # транзакцию сам — тогда явный ROLLBACK упал бы и подменил собой
        # настоящую причину поломки.
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        log.error(
            "Миграция %s (%s) отменена, база осталась на версии %s",
            version, migration.__name__, version - 1,
        )
        raise
    conn.execute("COMMIT")


def has_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_fts'"
    ).fetchone()
    return row is not None
