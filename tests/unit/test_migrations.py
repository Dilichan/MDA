"""Миграции схемы: применяются целиком или не применяются вовсе.

Обе сегодняшние миграции идемпотентны (``CREATE ... IF NOT EXISTS``), и это
скрывает беду: первая же миграция с ``ALTER TABLE`` при падении на середине
оставила бы половину изменений и прежний номер версии. Повторный запуск упал
бы на «duplicate column name», и база стала бы неоткрываемой навсегда.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from mediadl.database import migrations


@pytest.fixture
def conn(tmp_path: Path):
    """Пустая база в том же режиме, в каком её открывает приложение."""
    connection = sqlite3.connect(tmp_path / "schema.db", isolation_level=None)
    yield connection
    connection.close()


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ?", (name,)
    ).fetchone()
    return row is not None


def _version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _half_applied(connection: sqlite3.Connection) -> None:
    """Миграция, падающая после первого удачного оператора."""
    connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    connection.execute("ALTER TABLE отсутствующая ADD COLUMN title TEXT")


class TestRollback:
    def test_failed_migration_leaves_no_trace(self, conn, monkeypatch):
        """Ключевое требование: половины миграции в базе остаться не может.

        Иначе следующий запуск приложения увидит объект, которого по номеру
        версии ещё не существует, и упадёт на его повторном создании.
        """
        monkeypatch.setattr(migrations, "MIGRATIONS", (_half_applied,))
        monkeypatch.setattr(migrations, "SCHEMA_VERSION", 1)

        with pytest.raises(sqlite3.OperationalError):
            migrations.apply_migrations(conn)

        assert not _table_exists(conn, "notes")
        assert not conn.in_transaction

    def test_version_rises_only_with_the_whole_migration(self, conn, monkeypatch):
        """Ключевое требование: номер версии и содержимое базы не расходятся.

        Версия поднимается в той же транзакции, что и сама миграция: откат
        возвращает и её, поэтому повтор начинает шаг с чистого листа.
        """
        monkeypatch.setattr(migrations, "MIGRATIONS", (_half_applied,))
        monkeypatch.setattr(migrations, "SCHEMA_VERSION", 1)

        with pytest.raises(sqlite3.OperationalError):
            migrations.apply_migrations(conn)

        assert _version(conn) == 0

    def test_retry_after_a_failure_starts_the_migration_over(self, conn, monkeypatch):
        """Ключевое требование: сломавшаяся база чинится исправлением миграции.

        Первый запуск падает на середине, второй — с исправленной миграцией —
        обязан пройти целиком, не спотыкаясь об остатки предыдущей попытки.
        """
        monkeypatch.setattr(migrations, "MIGRATIONS", (_half_applied,))
        monkeypatch.setattr(migrations, "SCHEMA_VERSION", 1)
        with pytest.raises(sqlite3.OperationalError):
            migrations.apply_migrations(conn)

        def fixed(connection: sqlite3.Connection) -> None:
            connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
            connection.execute("ALTER TABLE notes ADD COLUMN title TEXT")

        monkeypatch.setattr(migrations, "MIGRATIONS", (fixed,))

        assert migrations.apply_migrations(conn) == 1
        assert _version(conn) == 1
        assert _table_exists(conn, "notes")


class TestRealMigrations:
    def test_fresh_database_gets_the_whole_schema(self, conn):
        """Ключевое требование: перевод миграций на пооператорное выполнение
        не потерял ни одной таблицы. Отсутствие любой из них приложение
        замечает только в работе — при первой записи в историю."""
        assert migrations.apply_migrations(conn) == migrations.SCHEMA_VERSION

        assert _version(conn) == migrations.SCHEMA_VERSION
        for table in ("history", "queue_state", "app_state"):
            assert _table_exists(conn, table), table
        assert _table_exists(conn, "idx_history_created")

    def test_second_run_applies_nothing(self, conn):
        """Ключевое требование: повторное открытие базы не трогает схему —
        миграции применяются ровно по одному разу."""
        migrations.apply_migrations(conn)
        assert migrations.apply_migrations(conn) == migrations.SCHEMA_VERSION
        assert not conn.in_transaction

    def test_search_index_is_created_with_its_triggers(self, conn):
        """Ключевое требование: полнотекстовый поиск бесполезен без триггеров.

        Таблица без них выглядит рабочей — ``has_fts`` говорит «есть», — но
        остаётся пустой, и поиск по истории молча ничего не находит.
        """
        migrations.apply_migrations(conn)
        if not migrations.has_fts(conn):
            pytest.skip("сборка SQLite без FTS5")

        for trigger in ("history_ai", "history_ad", "history_au"):
            assert _table_exists(conn, trigger), trigger


def test_migrations_do_not_use_executescript(tmp_path):
    """Ключевое требование: ``executescript`` в миграции недопустим.

    Он делает COMMIT перед выполнением скрипта и молча закрывает транзакцию,
    ради которой всё затевалось: миграция снова становится неатомарной, и
    заметить это по зелёным тестам нельзя — падать будет чужая база.
    """

    class Strict(sqlite3.Connection):
        def executescript(self, *args, **kwargs):  # type: ignore[override]
            raise AssertionError("миграция обязана выполнять операторы по одному")

    connection = sqlite3.connect(tmp_path / "strict.db", isolation_level=None, factory=Strict)
    try:
        assert migrations.apply_migrations(connection) == migrations.SCHEMA_VERSION
    finally:
        connection.close()
