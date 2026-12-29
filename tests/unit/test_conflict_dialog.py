"""Настройка «Спросить» при совпадении имени файла.

До сих пор она молча переименовывала: сигнал не отправлял никто, а диалог
и обработчик в интерфейсе лежали мёртвым грузом. Спрашиваем до скачивания —
после часа загрузки вопрос был бы издевательством, а «пропустить» уже
ничего не экономило бы.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.core.models import DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader import download_worker
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import CancelledError
from mediadl.downloader.format_selector import Selection
from mediadl.utils.filename import ConflictPolicy


@pytest.fixture(autouse=True)
def application():
    QCoreApplication.instance() or QCoreApplication([])


def make_worker(tmp_path: Path, settings, policy: str) -> DownloadWorker:
    task = DownloadTask(
        url="https://youtu.be/abc",
        options=DownloadOptions(
            output_directory=str(tmp_path),
            conflict_policy=policy,
        ),
    )
    return DownloadWorker(task, settings, None, None, None)


def info_and_selection() -> tuple[MediaInfo, Selection]:
    return MediaInfo(id="abc", title="Ролик", url="https://youtu.be/abc"), Selection()


class TestAskingBeforeDownloading:
    def test_free_name_asks_nothing(self, tmp_path, settings):
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        asked: list[tuple[str, str]] = []
        worker.signals.conflict.connect(lambda task_id, name: asked.append((task_id, name)))
        info, selection = info_and_selection()

        worker._settle_conflict(info, selection)

        assert asked == []

    def test_taken_name_asks_and_waits_for_the_answer(self, tmp_path, settings):
        """Ключевое требование: задача не качает, пока пользователь не ответил."""
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        asked: list[str] = []
        worker.signals.conflict.connect(lambda _task_id, name: asked.append(name))
        info, selection = info_and_selection()

        # Ответ придёт из другого потока — как из интерфейса.
        answered = threading.Timer(
            0.05, lambda: worker.answer_conflict(ConflictPolicy.OVERWRITE)
        )
        answered.start()
        try:
            worker._settle_conflict(info, selection)
        finally:
            answered.cancel()

        assert asked == ["Ролик.mp4"]
        assert worker._effective_policy() == ConflictPolicy.OVERWRITE

    def test_waiting_task_can_still_be_cancelled(self, tmp_path, settings):
        """Иначе отменённая задача висела бы до истечения ожидания."""
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        info, selection = info_and_selection()

        stopper = threading.Timer(0.05, worker.cancel)
        stopper.start()
        try:
            with pytest.raises(CancelledError):
                worker._settle_conflict(info, selection)
        finally:
            stopper.cancel()

    def test_no_answer_falls_back_to_renaming(self, tmp_path, settings, monkeypatch):
        """Пользователь мог отойти, а очередь ждать вечно не должна.

        Переименование — единственный исход, при котором ничего не теряется:
        ни существующий файл, ни скачиваемый.
        """
        monkeypatch.setattr(download_worker, "CONFLICT_ANSWER_TIMEOUT", 0.05)
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        info, selection = info_and_selection()

        worker._settle_conflict(info, selection)

        assert worker._effective_policy() == ConflictPolicy.RENAME

    @pytest.mark.parametrize(
        "policy", [ConflictPolicy.RENAME, ConflictPolicy.OVERWRITE]
    )
    def test_other_policies_never_ask(self, tmp_path, settings, policy):
        worker = make_worker(tmp_path, settings, policy)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        asked: list[str] = []
        worker.signals.conflict.connect(lambda _task_id, name: asked.append(name))
        info, selection = info_and_selection()

        worker._settle_conflict(info, selection)

        assert asked == []


class TestQuestionsAreAskedOneAtATime:
    """Окно вопроса одно на всё приложение."""

    def make_controller(self, settings):
        from unittest.mock import MagicMock

        from mediadl.ui.controllers.queue_controller import QueueController

        manager = MagicMock()
        manager.tasks = []
        controller = QueueController(manager, settings)
        return controller, manager

    def test_second_question_waits_for_the_first_answer(self, settings):
        """Иначе второй вопрос затирал бы первый, и первая задача ждала бы
        ответа до истечения срока — а пользователь его уже не увидит."""
        controller, manager = self.make_controller(settings)
        shown: list[tuple[str, str]] = []
        controller.conflictDetected.connect(lambda task, name: shown.append((task, name)))

        controller._on_conflict("task-1", "Ролик.mp4")
        controller._on_conflict("task-2", "Ролик.mp4")

        assert shown == [("task-1", "Ролик.mp4")]

        controller.resolveConflict("task-1", "rename")

        assert shown == [("task-1", "Ролик.mp4"), ("task-2", "Ролик.mp4")]
        assert manager.answer_conflict.call_args_list[0][0] == ("task-1", "rename")

    def test_question_nobody_waits_for_is_closed_and_the_next_is_asked(self, settings):
        """Ключевое требование: вопрос, срок которого вышел, не держит вопросы других задач.

        После пяти минут без ответа задача сохраняла под новым именем, а
        окно вопроса оставалось открытым, и вопрос следующей задачи ждал за
        ним — та тоже простаивала до своего срока.
        """
        controller, _manager = self.make_controller(settings)
        shown: list[str] = []
        dismissed: list[str] = []
        controller.conflictDetected.connect(lambda task, _name: shown.append(task))
        controller.conflictDismissed.connect(dismissed.append)
        controller._on_conflict("task-1", "Ролик.mp4")
        controller._on_conflict("task-2", "Ролик.mp4")

        controller._on_conflict_settled("task-1")

        assert dismissed == ["task-1"]
        assert shown == ["task-1", "task-2"]

    def test_worker_says_when_it_stops_waiting(self, tmp_path, settings, monkeypatch):
        """Воркер докладывает, что ответа больше не ждёт, — и после срока тоже."""
        monkeypatch.setattr(download_worker, "CONFLICT_ANSWER_TIMEOUT", 0.05)
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        settled: list[str] = []
        worker.signals.conflictSettled.connect(settled.append)
        info, selection = info_and_selection()

        worker._settle_conflict(info, selection)

        assert settled == [worker.task.id]

    def test_unknown_answer_is_ignored(self, settings):
        controller, manager = self.make_controller(settings)

        controller.resolveConflict("task-1", "удалить всё")

        manager.answer_conflict.assert_not_called()


class TestSkipping:
    """«Пропустить» обязано срабатывать до скачивания, а не после."""

    def test_skip_policy_stops_before_a_single_byte_is_downloaded(self, tmp_path, settings):
        """Прежде это означало «скачать целиком и выбросить»."""
        worker = make_worker(tmp_path, settings, ConflictPolicy.SKIP)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        warned: list[str] = []
        worker.signals.warning.connect(lambda _task_id, text: warned.append(text))
        info, selection = info_and_selection()

        with pytest.raises(CancelledError):
            worker._settle_conflict(info, selection)

        assert warned and "пропущена" in warned[0]

    def test_answering_skip_also_stops_before_downloading(self, tmp_path, settings):
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        info, selection = info_and_selection()

        answered = threading.Timer(
            0.05, lambda: worker.answer_conflict(ConflictPolicy.SKIP)
        )
        answered.start()
        try:
            with pytest.raises(CancelledError):
                worker._settle_conflict(info, selection)
        finally:
            answered.cancel()

    def test_free_name_downloads_as_usual_even_with_skip_policy(self, tmp_path, settings):
        worker = make_worker(tmp_path, settings, ConflictPolicy.SKIP)
        info, selection = info_and_selection()

        worker._settle_conflict(info, selection)   # ничего не бросает


class TestTheAnswerBelongsToThisRun:
    def test_skip_answer_is_asked_again_on_retry(self, tmp_path, settings):
        """Ключевое требование: ответ «Пропустить» не меняет задачу навсегда.

        Ответ записывался в настройки самой задачи: «Повторить» пропускало
        снова, уже не спрашивая, хотя человек мог тем временем убрать
        старый файл или передумать.
        """
        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        (tmp_path / "Ролик.mp4").write_bytes(b"old file")
        info, selection = info_and_selection()
        answered = threading.Timer(0.05, lambda: worker.answer_conflict(ConflictPolicy.SKIP))
        answered.start()
        try:
            with pytest.raises(CancelledError):
                worker._settle_conflict(info, selection)
        finally:
            answered.cancel()

        again = DownloadWorker(worker.task, settings, None, None, None)
        asked: list[str] = []
        again.signals.conflict.connect(lambda _task_id, name: asked.append(name))
        stopper = threading.Timer(0.05, again.cancel)
        stopper.start()
        try:
            with pytest.raises(CancelledError):
                again._settle_conflict(info, selection)
        finally:
            stopper.cancel()

        assert asked == ["Ролик.mp4"], "«Повторить» пропустило, не спросив"


class TestSeparateTracksAsk:
    def test_ask_looks_at_the_video_track_name(self, tmp_path, settings):
        """«Дорожки отдельно» спрашивает о «Название [video]», а не о «Название.mp4»."""
        from mediadl.core.models import DownloadMode, MediaFormat

        worker = make_worker(tmp_path, settings, ConflictPolicy.ASK)
        worker.task.options.mode = DownloadMode.SEPARATE_TRACKS
        (tmp_path / "Ролик [video].mp4").write_bytes(b"old track")
        info = MediaInfo(id="abc", title="Ролик", url="https://youtu.be/abc")
        selection = Selection(
            video=MediaFormat(format_id="137", extension="mp4", video_codec="avc1", height=1080)
        )
        asked: list[str] = []
        worker.signals.conflict.connect(lambda _task_id, name: asked.append(name))
        stopper = threading.Timer(0.05, worker.cancel)
        stopper.start()
        try:
            with pytest.raises(CancelledError):
                worker._settle_conflict(info, selection)
        finally:
            stopper.cancel()

        assert asked == ["Ролик [video].mp4"]

