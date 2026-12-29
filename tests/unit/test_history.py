"""Тесты истории загрузок (раздел 43 ТЗ)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.database.history_repository import HistoryFilter, HistoryRepository


@pytest.fixture
def repo(database) -> HistoryRepository:
    return HistoryRepository(database)


def _record(**overrides) -> dict:
    base = {
        "source_url": "https://youtube.com/watch?v=abc",
        "normalized_url": "https://youtube.com/watch?v=abc",
        "title": "Тестовый ролик",
        "author": "Канал",
        "platform": "YouTube",
        "media_type": "video_audio",
        "selected_format": "Оригинал — 1080 × 1920",
        "resolution": "1080 × 1920",
        "file_path": "",
        "file_size": 15_000_000,
        "duration": 47.0,
        "status": "completed",
        "thumbnail_path": "",
    }
    base.update(overrides)
    return base


class TestCreate:
    def test_add_returns_id(self, repo):
        record_id = repo.add(_record())
        assert record_id > 0

    def test_record_readable(self, repo):
        record_id = repo.add(_record(title="Мой ролик"))
        found = repo.get(record_id)
        assert found is not None
        assert found.title == "Мой ролик"
        assert found.platform == "YouTube"
        assert found.file_size == 15_000_000

    def test_completed_gets_timestamp(self, repo):
        found = repo.get(repo.add(_record(status="completed")))
        assert found is not None
        assert found.completed_at

    def test_failed_record_stores_error(self, repo):
        found = repo.get(repo.add(_record(status="failed", error="Видео удалено")))
        assert found is not None
        assert found.status == "failed"
        assert found.error == "Видео удалено"

    def test_count_and_total_size(self, repo):
        repo.add(_record(file_size=1000))
        repo.add(_record(file_size=2000))
        assert repo.count() == 2
        assert repo.total_size() == 3000


class TestSearch:
    def test_search_by_title(self, repo):
        repo.add(_record(title="Урок по Python"))
        repo.add(_record(title="Кот играет"))
        found = repo.find_all(HistoryFilter(search="Python"))
        assert len(found) == 1
        assert found[0].title == "Урок по Python"

    def test_search_by_author(self, repo):
        repo.add(_record(author="Иван Петров"))
        repo.add(_record(author="Другой канал"))
        assert len(repo.find_all(HistoryFilter(search="Петров"))) == 1

    def test_search_no_results(self, repo):
        repo.add(_record(title="Ролик"))
        assert repo.find_all(HistoryFilter(search="несуществующее")) == []

    def test_filter_by_platform(self, repo):
        repo.add(_record(platform="YouTube"))
        repo.add(_record(platform="TikTok"))
        assert len(repo.find_all(HistoryFilter(platform="TikTok"))) == 1

    def test_filter_by_media_type(self, repo):
        repo.add(_record(media_type="audio_only"))
        repo.add(_record(media_type="video_audio"))
        assert len(repo.find_all(HistoryFilter(media_type="audio_only"))) == 1

    def test_filter_by_status(self, repo):
        repo.add(_record(status="completed"))
        repo.add(_record(status="failed"))
        assert len(repo.find_all(HistoryFilter(status="failed"))) == 1

    def test_platforms_list(self, repo):
        repo.add(_record(platform="YouTube"))
        repo.add(_record(platform="TikTok"))
        repo.add(_record(platform="YouTube"))
        assert set(repo.platforms()) == {"YouTube", "TikTok"}

    def test_find_by_normalized_url(self, repo):
        repo.add(_record(normalized_url="https://youtube.com/watch?v=xyz"))
        assert len(repo.find_by_normalized("https://youtube.com/watch?v=xyz")) == 1


class TestDelete:
    def test_delete_keeps_file(self, repo, tmp_path: Path):
        """Ключевое требование: удаление записи не удаляет скачанный файл."""
        media = tmp_path / "video.mp4"
        media.write_text("содержимое файла")

        record_id = repo.add(_record(file_path=str(media)))
        assert repo.delete(record_id)

        assert repo.get(record_id) is None
        assert media.exists(), "файл не должен удаляться вместе с записью"

    def test_delete_with_file_removes_both(self, repo, tmp_path: Path):
        media = tmp_path / "video.mp4"
        media.write_text("содержимое")

        record_id = repo.add(_record(file_path=str(media)))
        removed, error = repo.delete_with_file(record_id)

        assert removed
        assert error == ""
        assert not media.exists()
        assert repo.get(record_id) is None

    def test_delete_missing_record(self, repo):
        assert not repo.delete(99999)

    def test_delete_many(self, repo):
        ids = [repo.add(_record()) for _ in range(3)]
        assert repo.delete_many(ids) == 3
        assert repo.count() == 0

    def test_clear_keeps_files(self, repo, tmp_path: Path):
        media = tmp_path / "video.mp4"
        media.write_text("x")
        repo.add(_record(file_path=str(media)))

        repo.clear()

        assert repo.count() == 0
        assert media.exists()


class TestFileExists:
    def test_existing_file_detected(self, repo, tmp_path: Path):
        media = tmp_path / "video.mp4"
        media.write_text("x")
        found = repo.get(repo.add(_record(file_path=str(media))))
        assert found is not None and found.file_exists

    def test_missing_file_detected(self, repo, tmp_path: Path):
        found = repo.get(repo.add(_record(file_path=str(tmp_path / "нет.mp4"))))
        assert found is not None and not found.file_exists

    def test_only_existing_filter(self, repo, tmp_path: Path):
        media = tmp_path / "есть.mp4"
        media.write_text("x")
        repo.add(_record(file_path=str(media)))
        repo.add(_record(file_path=str(tmp_path / "нет.mp4")))

        assert len(repo.find_all(HistoryFilter(only_existing=True))) == 1


class TestOrdering:
    def test_safe_order_rejects_injection(self):
        criteria = HistoryFilter(order="title; DROP TABLE history")
        assert criteria.safe_order() == "created_at DESC"

    def test_valid_order_kept(self):
        assert HistoryFilter(order="title ASC").safe_order() == "title ASC"


class TestHistoryFollowsTheQueue:
    def test_failed_download_appears_in_open_history(self, database, settings, qapp, qtbot):
        """Ключевое требование: упавшая загрузка видна в открытой «Истории» сразу.

        Обновление было подписано только на готовые задачи: запись об ошибке
        уже лежала в базе, а страница её не показывала.
        """
        from PySide6.QtCore import QObject, Signal

        from mediadl.ui.controllers.history_controller import HistoryController

        class Queue(QObject):
            historyPersisted = Signal()

        queue = Queue()
        controller = HistoryController(settings)
        controller.follow(queue)
        HistoryRepository(database).add(_record(status="failed", error="Сервис отказал"))

        try:
            queue.historyPersisted.emit()
            qtbot.waitUntil(lambda: controller.model.rowCount() == 1, timeout=3000)
            assert controller.model.rowCount() == 1
            assert controller.model.get(0)["isFailed"]
        finally:
            controller.shutdown()
            assert controller._reads._pool.waitForDone(3000)

