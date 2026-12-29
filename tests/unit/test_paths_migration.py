"""Переезд данных с прежнего имени приложения.

Приложение называлось Media Downloader. Переименование в MDA сдвинуло и
каталог данных, и файл базы: без переноса пользователь при первом же
обновлении остался бы без истории, настроек и cookies — они лежали бы
рядом, но приложение искало бы их в другом месте.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QUrl

from mediadl.utils import paths


def make_legacy(root: Path) -> Path:
    """Каталог данных прежнего имени с историей и настройками внутри."""
    legacy = root / "MediaDownloader"
    (legacy / "logs").mkdir(parents=True)
    (legacy / "mediadownloader.db").write_bytes(b"history")
    (legacy / "settings.json").write_text("{}", encoding="utf-8")
    return legacy


class TestMove:
    def test_legacy_directory_becomes_ours(self, tmp_path: Path):
        """Ключевое требование: история и настройки переживают переименование."""
        make_legacy(tmp_path)
        base = tmp_path / "MDA"

        paths._adopt_legacy_data(base)

        assert not (tmp_path / "MediaDownloader").exists()
        assert (base / "settings.json").read_text(encoding="utf-8") == "{}"
        assert (base / "logs").is_dir()

    def test_database_gets_the_new_name(self, tmp_path: Path):
        make_legacy(tmp_path)
        base = tmp_path / "MDA"

        paths._adopt_legacy_data(base)

        assert (base / "mda.db").read_bytes() == b"history"
        assert not (base / "mediadownloader.db").exists()

    def test_unsaved_records_come_along(self, tmp_path: Path):
        """Спутники WAL хранят записи, не дошедшие до базы после падения."""
        legacy = make_legacy(tmp_path)
        (legacy / "mediadownloader.db-wal").write_bytes(b"wal")
        (legacy / "mediadownloader.db-shm").write_bytes(b"shm")
        base = tmp_path / "MDA"

        paths._adopt_legacy_data(base)

        assert (base / "mda.db-wal").read_bytes() == b"wal"
        assert (base / "mda.db-shm").read_bytes() == b"shm"

    def test_qt_cache_of_the_old_name_is_dropped(self, tmp_path: Path):
        """Qt держит кеш в подкаталоге с именем приложения.

        После переезда он остался бы внутри навсегда — папкой прежнего
        имени в данных нового. Кеш пересоздаётся, терять нечего.
        """
        legacy = make_legacy(tmp_path)
        (legacy / "MediaDownloader" / "cache" / "qmlcache").mkdir(parents=True)
        base = tmp_path / "MDA"

        paths._adopt_legacy_data(base)

        assert not (base / "MediaDownloader").exists()
        assert (base / "settings.json").is_file()

    def test_nothing_to_move_is_not_an_error(self, tmp_path: Path):
        paths._adopt_legacy_data(tmp_path / "MDA")

        assert not (tmp_path / "MDA").exists()


class TestOwnDataWins:
    def test_existing_directory_is_not_replaced(self, tmp_path: Path):
        """Свои данные важнее прежних: переезд бывает только один раз."""
        make_legacy(tmp_path)
        base = tmp_path / "MDA"
        base.mkdir()
        (base / "settings.json").write_text('{"свои": true}', encoding="utf-8")

        paths._adopt_legacy_data(base)

        assert (base / "settings.json").read_text(encoding="utf-8") == '{"свои": true}'
        assert (tmp_path / "MediaDownloader").is_dir()

    def test_existing_database_is_not_overwritten(self, tmp_path: Path):
        base = tmp_path / "MDA"
        base.mkdir()
        (base / "mediadownloader.db").write_bytes(b"legacy")
        (base / "mda.db").write_bytes(b"current")

        paths._adopt_legacy_data(base)

        assert (base / "mda.db").read_bytes() == b"current"


class TestFailureDoesNotBlockStart:
    def test_locked_directory_lets_application_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Ключевое требование: занятый каталог не должен мешать запуску."""
        make_legacy(tmp_path)

        def deny(_self, _target):
            raise OSError(32, "файл занят другим процессом")

        monkeypatch.setattr(Path, "rename", deny)

        paths._adopt_legacy_data(tmp_path / "MDA")

        assert (tmp_path / "MediaDownloader").is_dir()


class TestNames:
    def test_database_file_is_named_after_the_application(self):
        assert paths.database_path().name == "mda.db"


class TestQmlLocalPath:
    """Все FileDialog должны одинаково декодировать URL от Qt."""

    def test_file_url_decodes_spaces_hash_and_unicode(self, tmp_path: Path):
        source = tmp_path / "Мой ролик #1.mp4"
        encoded = QUrl.fromLocalFile(str(source)).toString()

        assert paths.local_path(encoded) == source

    def test_plain_filesystem_path_is_unchanged(self, tmp_path: Path):
        source = tmp_path / "обычный путь.mkv"

        assert paths.local_path(str(source)) == source


class TestRemovableMedia:
    def test_steamos_sd_card_is_returned_without_user_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(paths.sys, "platform", "linux")
        common = tmp_path / "run-media"
        card = common / "deck" / "MY-SD"
        card.mkdir(parents=True)

        found = paths.removable_media_dirs(
            home=tmp_path / "deck", mount_roots=(common / "deck", common)
        )

        assert found == [card]

    def test_missing_mount_roots_are_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(paths.sys, "platform", "linux")
        assert paths.removable_media_dirs(
            home=tmp_path / "deck", mount_roots=(tmp_path / "missing",)
        ) == []
