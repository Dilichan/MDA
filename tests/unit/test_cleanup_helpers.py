"""«Свой каталог» и «убрать и судить по факту» — по одной функции.

Схема имени «<префикс><pid>-<запуск>-<случайное>» и проверка «наш ли» были собраны
руками в шести местах, идиома «rmtree, потом exists()» — в семи; одна копия
уже потеряла проверку и считала убранным занятое.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from mediadl.services import cleanup

SRC = Path(__file__).resolve().parents[2] / "src" / "mediadl"


class TestOwnName:
    def test_the_name_carries_our_process(self):
        name = cleanup.own_name("copy-")

        assert name.startswith(f"copy-{os.getpid()}-")
        assert cleanup.is_own(Path(name), "copy-")

    def test_a_foreign_process_is_not_ours(self):
        assert not cleanup.is_own(Path(f"copy-{os.getpid() + 1}-abc"), "copy-")

    def test_a_previous_run_with_the_same_pid_is_not_ours(self):
        old = Path(f"copy-{os.getpid()}-a-previous-run-abc")

        assert not cleanup.is_own(old, "copy-")

    def test_two_names_differ(self):
        assert cleanup.own_name() != cleanup.own_name()


class TestRemovePath:
    def test_a_folder_is_gone(self, tmp_path):
        folder = tmp_path / "папка"
        folder.mkdir()
        (folder / "файл").write_bytes(b"x")

        assert cleanup.remove_path(folder)
        assert not folder.exists()

    def test_a_file_is_gone(self, tmp_path):
        file = tmp_path / "файл"
        file.write_bytes(b"x")

        assert cleanup.remove_path(file)

    def test_a_missing_path_counts_as_gone(self, tmp_path):
        assert cleanup.remove_path(tmp_path / "нет")


class TestNobodySpellsTheRuleAgain:
    def test_no_module_builds_the_name_by_hand(self):
        """Ключевое требование: формат имени знает один модуль."""
        offenders = [
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if path.name != "cleanup.py" and "os.getpid()}-" in path.read_text(encoding="utf-8")
        ]

        assert offenders == []


class TestTaskLeftoversAskTheQueue:
    """Уборка папок задач — по очереди, а не по часам."""

    def test_only_dead_task_dirs_go(self, tmp_path, monkeypatch):
        """Ключевое требование: папка задачи на паузе живёт, сколько живёт задача."""
        from mediadl.services import cleanup

        monkeypatch.setattr(cleanup.paths, "temp_root", lambda: tmp_path)
        alive, dead = tmp_path / "b817e903957a", tmp_path / "0123456789ab"
        for folder in (alive, dead):
            folder.mkdir()
            (folder / "Фильм.part").write_bytes(b"x")
        upload = tmp_path / "watch-upload-abc"
        upload.mkdir()
        other = tmp_path / "не-задача"
        other.mkdir()

        removed = cleanup.sweep_task_leftovers(["b817e903957a"])

        assert removed == 1
        assert alive.exists() and not dead.exists()
        assert upload.exists() and other.exists()

    @pytest.mark.usefixtures("queue_owners")
    def test_the_manager_sweeps_after_it_knows_its_tasks(self, tmp_path, monkeypatch, settings, qtbot):
        from mediadl.queue.manager import QueueManager
        swept = []
        monkeypatch.setattr(cleanup, "sweep_task_leftovers", lambda keep: swept.append(list(keep)) or 0)
        queue = QueueManager(settings, None, None)
        queue._state.save_task("b817e903957a", "https://example.test/v", "", "", "", {}, None, "paused", 0)
        assert queue.restore_pending()
        qtbot.waitUntil(lambda: bool(swept), timeout=3000)
        assert swept == [["b817e903957a"]]

    @pytest.mark.usefixtures("queue_owners")
    def test_an_unreadable_queue_means_nothing_is_touched(self, monkeypatch, settings, qtbot):
        """Unknown ownership never authorizes deleting task files."""
        from mediadl.queue.manager import QueueManager
        swept = []
        monkeypatch.setattr(cleanup, "sweep_task_leftovers", lambda keep: swept.append(list(keep)) or 0)
        queue = QueueManager(settings, None, None)
        def unreadable(*_args, **_kwargs):
            raise RuntimeError("controlled database refusal")
        monkeypatch.setattr(queue._state, "load_pending", unreadable)
        result = []
        queue.restoreFinished.connect(result.append)
        assert queue.restore_pending()
        qtbot.waitUntil(lambda: bool(result), timeout=3000)
        assert result == [0]
        assert swept == []


class TestClearingCachesSparesLiveWork:
    """«Очистить кеш» освобождает место, а не роняет начатое."""

    class Boot:
        """Подготовка окружения ровно в том виде, в каком её ждёт контроллер."""

        ffmpeg_path = None
        ffprobe_path = None
        ytdlp_version = "2026.08.19"
        warnings: tuple[str, ...] = ()

        @property
        def ytdlp_version_text(self) -> str:
            return self.ytdlp_version

    def test_a_clip_prepared_for_the_room_survives(self, settings, monkeypatch, tmp_path, qtbot, settings_controller_factory):
        """Ключевое требование: подготовленный ролик переживает очистку.

        Фильм пережимается минутами, а потом ждёт места на сервере —
        между этим может пройти час. Человек идёт освобождать место
        (занимает его эта же заготовка), нажимает «Очистить кеш» — и
        отправка падает с «Не удалось открыть подготовленный файл»:
        пережимать заново.
        """
        from mediadl.utils import paths
        from mediadl.watch import personal_video

        monkeypatch.setattr(paths, "app_data_dir", lambda: tmp_path)

        prepared = paths.temp_root() / cleanup.own_name(personal_video.UPLOAD_DIR_PREFIX)
        prepared.mkdir(parents=True)
        (prepared / "ролик.mp4").write_bytes(b"x" * 100)
        rubbish = paths.temp_root() / "остатки"
        rubbish.mkdir()
        (rubbish / "кусок.part").write_bytes(b"x" * 100)

        controller = settings_controller_factory(self.Boot())
        controller.clearCaches()
        qtbot.waitUntil(lambda: not controller.cacheCleaning, timeout=5000)

        assert prepared.is_dir(), "заготовка для комнаты стёрта"
        assert not rubbish.exists(), "очистка не убрала ничего — проверять нечего"

    def test_a_component_update_in_progress_survives(self, settings, monkeypatch, tmp_path, qtbot, settings_controller_factory):
        """«Очистить кеш» не сносит скачанное обновление компонентов из-под установки."""
        from mediadl.services import component_update
        from mediadl.utils import paths

        monkeypatch.setattr(paths, "app_data_dir", lambda: tmp_path)

        work = component_update.work_root() / cleanup.own_name(component_update.UPDATE_DIR_PREFIX)
        work.mkdir(parents=True)
        (work / "загрузка").write_bytes(b"x" * 100)
        rubbish = paths.temp_root() / "остатки"
        rubbish.mkdir()
        (rubbish / "кусок.part").write_bytes(b"x" * 100)

        controller = settings_controller_factory(self.Boot())
        controller.clearCaches()
        qtbot.waitUntil(lambda: not controller.cacheCleaning, timeout=5000)

        assert (work / "загрузка").is_file(), "скачанное обновление компонентов стёрто очисткой"
        assert not rubbish.exists(), "очистка не убрала ничего — проверять нечего"

    def test_a_room_clip_being_downloaded_survives(self, settings, monkeypatch, tmp_path, qtbot, settings_controller_factory):
        """Ключевое требование: «Очистить кеш» не сносит ролик комнаты из-под загрузки."""
        from mediadl.utils import paths
        from mediadl.watch import local_copy

        monkeypatch.setattr(paths, "app_data_dir", lambda: tmp_path)

        partial = local_copy.partial_dir("https://1.2.3.4:8443/media/abc")
        partial.mkdir(parents=True)
        (partial / "ролик.part").write_bytes(b"x" * 100)
        rubbish = paths.temp_root() / "остатки"
        rubbish.mkdir()
        (rubbish / "кусок.part").write_bytes(b"x" * 100)

        controller = settings_controller_factory(self.Boot())
        controller.clearCaches()
        qtbot.waitUntil(lambda: not controller.cacheCleaning, timeout=5000)

        assert (partial / "ролик.part").is_file(), "докачиваемый ролик комнаты стёрт очисткой"
        assert not rubbish.exists(), "очистка не убрала ничего — проверять нечего"
