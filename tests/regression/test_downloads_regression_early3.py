"""Критик 3, блок «Скачивание по ссылке и очередь»: падающие проверки найденных дефектов.

Проверки идут настоящим yt-dlp и FFmpeg из поставки и локальным HTTP-сервером:
дефекты живут на стыке с чужой программой (что она делает с недокачанным
файлом, что она кладёт в каталог задачи), и заглушка, которая ведёт себя
удобнее настоящей, спрятала бы их.

Каждая проверка падает на нынешнем коде ровно по причине дефекта.
"""

from __future__ import annotations

import http.server
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

# ---------------------------------------------------------------- общее


def _real_ytdlp() -> Path | None:
    """Настоящий yt-dlp: указанный переменной MDA_YTDLP или поставочный."""
    from mediadl.services import components

    override = os.environ.get("MDA_YTDLP", "")
    if override and Path(override).is_file():
        return Path(override)
    return components.ytdlp_path()


def _real_ffmpeg() -> Path | None:
    from mediadl.utils import paths

    return paths.find_binary("ffmpeg")


def _use_real_ytdlp(monkeypatch) -> Path:
    from mediadl.services import components

    binary = _real_ytdlp()
    if binary is None:
        pytest.skip("нет настоящего yt-dlp (vendor/ или MDA_YTDLP)")
    monkeypatch.setattr(components, "ytdlp_path", lambda: binary)
    return binary


def _pattern(size: int) -> bytes:
    """Байты, по которым видно и порядок, и потерю куска."""
    return (bytes(range(256)) * (size // 256 + 1))[:size]


def _clip(tmp_path: Path) -> bytes:
    """Настоящий короткий ролик H.264/AAC: его разбирает и FFmpeg, и FFprobe."""
    ffmpeg = _real_ffmpeg()
    if ffmpeg is None:
        pytest.skip("нет FFmpeg")
    clip = tmp_path / "clip-source.mp4"
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=160x120:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "2",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            "-shortest",
            str(clip),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return clip.read_bytes()


class _Served:
    """Локальный сервер: честно держит Range и пишет журнал запросов.

    ``routes`` — путь → (код, тип, байты). Пока поднят флажок ``outage``,
    сервер ведёт себя как оборвавшаяся сеть: запрос целиком отдаёт только
    половину файла и рвёт соединение, а запросы докачки получают 503 — так
    выглядит сеть, которая пропала посреди загрузки и не вернулась, пока
    yt-dlp перебирала свои повторы.
    """

    def __init__(self, routes: dict[str, tuple[int, str, bytes]]):
        self.requests: list[tuple[str, str, str | None]] = []
        self.outage = threading.Event()
        served = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_HEAD(self):
                self._answer(head=True)

            def do_GET(self):
                self._answer(head=False)

            def _answer(self, *, head: bool) -> None:
                path = self.path.split("?", 1)[0]
                wanted = self.headers.get("Range")
                served.requests.append((self.command, path, wanted))
                status, kind, body = routes.get(path, (404, "text/plain", b"nothing here"))
                broken = served.outage.is_set() and kind.startswith("video/")
                if broken and wanted:
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                start = 0
                if status == 200 and wanted and wanted.startswith("bytes="):
                    start = int(wanted[6:].split("-", 1)[0] or 0)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{len(body)}")
                else:
                    self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(body) - start))
                if broken:
                    self.send_header("Connection", "close")
                self.end_headers()
                if head:
                    return
                view = memoryview(body)[start:]
                if broken:
                    # Сеть пропала на середине: полфайла и обрыв.
                    view = view[: len(view) // 2]
                    self.close_connection = True
                try:
                    step = 64 * 1024
                    for offset in range(0, len(view), step):
                        self.wfile.write(view[offset : offset + step])
                    self.wfile.flush()
                except ConnectionError:
                    pass

        class Quiet(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                # Оборванные соединения здесь — часть сценария, а не сбой.
                pass

        self._server = Quiet(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _collect(worker) -> dict[str, list]:
    said: dict[str, list] = {"finished": [], "failed": [], "cancelled": [], "warning": []}
    worker.signals.finished.connect(lambda *args: said["finished"].append(args))
    worker.signals.failed.connect(lambda *args: said["failed"].append(args))
    worker.signals.cancelled.connect(lambda *args: said["cancelled"].append(args))
    worker.signals.warning.connect(lambda *args: said["warning"].append(args))
    return said


# ---------------------------------------------------------------- C3-1


class TestRetryAfterNetworkDropResumes:
    """C3-1. «Повторить» после обрыва сети качает ролик заново с нуля."""

    def test_retry_continues_from_what_was_downloaded(
        self, tmp_path, settings, database, monkeypatch, qtbot
    ):
        """Ключевое требование: «Повторить» после ошибки сети докачивает, а не начинает сначала.

        Что видит человек: качается большой ролик, на середине пропадает
        Wi-Fi. yt-dlp перебирает повторы, задача падает с «Ошибка сети» —
        каталог ошибок сам советует повторить (`retryable=True`). Сеть
        вернулась, человек жмёт «Повторить» — и полоса идёт с 0 %: всё
        скачанное стёрто, трафик и время тратятся второй раз. На ролике в
        несколько гигабайт это часы.

        Причина: `DownloadWorker.run` (`downloader/download_worker.py:222-224`)
        на любом исходе, кроме отмены, зовёт `cleanup_task(task.id,
        keep_partial=False)` — каталог задачи с `.part` сносится вместе с
        ошибкой. Исправление C2-1б (без `--force-overwrites`) докачку
        разрешило, но докачивать после ошибки уже нечего: частей нет.
        Каталог упавшей задачи не нужен никому, кроме её повтора, — уборка
        при запуске и «Очистить кеш» всё равно убирают каталоги задач,
        которых нет в очереди.
        """
        from PySide6.QtWidgets import QApplication

        from mediadl.queue.manager import QueueManager
        from mediadl.services.cookies import CookieService

        assert QApplication.instance() is not None
        _use_real_ytdlp(monkeypatch)
        data = _pattern(8 * 1024 * 1024)
        server = _Served({"/clip.mp4": (200, "video/mp4", data)})
        server.outage.set()
        settings.general.download_directory = str(tmp_path / "Загрузки")
        boot = SimpleNamespace(ffmpeg_path=_real_ffmpeg(), ffprobe_path=None)
        manager = QueueManager(settings, CookieService(settings), boot)
        failed: list[tuple[str, dict]] = []
        finished: list[str] = []
        manager.taskFailed.connect(lambda task_id, error: failed.append((task_id, error)))
        manager.taskFinished.connect(finished.append)
        try:
            task_id, error = manager.add(server.url("/clip.mp4"))
            assert task_id, error
            qtbot.waitUntil(lambda: bool(failed), timeout=120_000)
            downloaded_before = [
                wanted
                for method, path, wanted in server.requests
                if method == "GET" and path == "/clip.mp4" and wanted
            ]
            assert downloaded_before, (
                f"обрыв не дошёл до докачки — проверка ничего не проверила: {server.requests}"
            )

            # Сеть вернулась. Человек жмёт «Повторить» на карточке.
            server.outage.clear()
            seen = len(server.requests)
            assert manager.retry(task_id)
            qtbot.waitUntil(lambda: bool(finished) or len(failed) > 1, timeout=120_000)
        finally:
            manager.shutdown()
            server.close()

        assert finished, f"повтор не завершился: {failed[-1][1].get('message')}"
        saved = Path(manager.task(task_id).output_path)
        assert saved.read_bytes() == data, "файл собран неверно"
        after_retry = [
            wanted
            for method, path, wanted in server.requests[seen:]
            if method == "GET" and path == "/clip.mp4"
        ]
        resumed = [wanted for wanted in after_retry if wanted and not wanted.startswith("bytes=0-")]
        assert resumed, (
            "«Повторить» скачал ролик заново с нуля: запросы после повтора "
            f"{after_retry} — ни одного Range с места обрыва, хотя до ошибки "
            f"yt-dlp уже докачивала с {downloaded_before[-1]}"
        )


# ---------------------------------------------------------------- C3-2


PAGE = b"""<html><head><title>Clip page</title></head><body>
<video controls><source src="/clip.mp4" type="video/mp4">
<track kind="subtitles" srclang="ru" label="Russian" src="/subs.ru.vtt"></video>
</body></html>"""

SUBTITLES = (
    "WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nПривет, это субтитры\n\n"
    "00:00:01.500 --> 00:00:02.000\nВторая строка\n"
).encode()


class TestSeparateTracksKeepSubtitles:
    """C3-2. «Дорожки отдельно» молча выбрасывает отмеченные субтитры."""

    def test_checked_subtitles_are_saved_next_to_separate_tracks(
        self, tmp_path, settings, monkeypatch
    ):
        """Ключевое требование: отмеченные субтитры скачиваются и в режиме «Дорожки отдельно».

        Что видит человек: на «Главной» выбирает «Дорожки отдельно». Блок
        субтитров при этом виден (скрыт только для «Аудио»,
        `HomePage.qml:553-554`), языки отмечены сами по настройке, а подпись
        обещает: «Субтитры: отмеченные скачаются вместе с роликом». Загрузка
        заканчивается «Готово» — в папке видео и звук, субтитров нет, и ни
        одного предупреждения.

        Причина: `_run_separate_tracks` (`downloader/download_worker.py:649-686`)
        не зовёт `_download_requested_subtitles` и `_move_extras` вовсе —
        субтитры просят только `_run_video`. Задача при этом несёт
        `subtitles_enabled=True` и выбранные языки
        (`link_controller.buildOverrides`).
        """
        from mediadl.core.models import DownloadMode, DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker

        _use_real_ytdlp(monkeypatch)
        server = _Served(
            {
                "/page": (200, "text/html; charset=utf-8", PAGE),
                "/clip.mp4": (200, "video/mp4", _clip(tmp_path)),
                "/subs.ru.vtt": (200, "text/vtt; charset=utf-8", SUBTITLES),
            }
        )
        folder = tmp_path / "Загрузки"
        task = DownloadTask(
            url=server.url("/page"),
            options=DownloadOptions(
                mode=DownloadMode.SEPARATE_TRACKS,
                output_directory=str(folder),
                subtitles_enabled=True,
                subtitle_languages=["ru"],
                subtitle_manual_languages=["ru"],
                subtitle_write_manual=True,
            ),
        )
        worker = DownloadWorker(task, settings, None, _real_ffmpeg(), None)
        said = _collect(worker)
        try:
            worker.run()
        finally:
            server.close()

        assert said["finished"], f"загрузка не завершилась: {said['failed']}"
        video = Path(said["finished"][0][1])
        assert video.is_file() and "[video]" in video.name, f"видео не сохранено: {video}"
        saved = sorted(path.name for path in folder.iterdir())
        subtitles = [name for name in saved if name.endswith((".srt", ".vtt"))]
        # Сервер субтитры отдаёт — значит, они обязаны лечь рядом с видео,
        # под его именем, чтобы плеер подхватил их сам.
        beside = [name for name in subtitles if name.startswith(f"{video.stem}.ru.")]
        assert beside, (
            "отмеченные субтитры не скачаны рядом с видео: "
            f"в папке загрузок {saved}, предупреждения {[m for _t, m in said['warning']]}"
        )


# ---------------------------------------------------------------- C3-3


class TestQuitDuringSavingKeepsOneFile:
    """C3-3. Выход на «Сохранении»: ролик уже в папке, а задача остаётся недокачанной."""

    def test_resume_after_quit_during_saving_does_not_download_again(
        self, tmp_path, settings, monkeypatch
    ):
        """Ключевое требование: сохранённый в папку ролик — законченная задача.

        Что видит человек: ролик докачался, идёт «Сохранение» (сброс на
        диск большого файла, а на другой диск — ещё и копирование), и в
        этот момент он закрывает приложение («Выйти», «Обновить» в окне
        новой версии, выключение Windows). Ролик уже лежит в папке
        загрузок. После запуска задача на месте — «Очередь на паузе»;
        «Продолжить» качает ролик целиком второй раз и кладёт рядом
        «Название (1).mp4». В истории записи о первом файле нет.

        Причина: `_place_file` публикует файл, не глядя на остановку, а
        `run` после публикации зовёт `_check_cancel()`
        (`downloader/download_worker.py:201`): остановка до следующего
        запуска (`suspend`, исправление C2-1а) превращается в
        `CancelledError`, сигнал `finished` не уходит, и
        `QueueManager.shutdown` сохраняет задачу как незаконченную. Файл
        при этом уже увезён из каталога задачи — докачивать нечего.
        """
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader import download_worker
        from mediadl.downloader.download_worker import DownloadWorker

        _use_real_ytdlp(monkeypatch)
        data = _clip(tmp_path)
        server = _Served({"/clip.mp4": (200, "video/mp4", data)})
        folder = tmp_path / "Загрузки"
        task = DownloadTask(
            id="c0ffee000003",
            url=server.url("/clip.mp4"),
            options=DownloadOptions(output_directory=str(folder)),
        )
        first = DownloadWorker(task, settings, None, _real_ffmpeg(), None)
        said_first = _collect(first)

        real_fsync = os.fsync
        quit_during = {"done": False}

        def fsync_while_quitting(descriptor):
            # Сброс ролика на диск идёт — человек в этот момент выходит из
            # приложения: `QueueManager.shutdown` зовёт `suspend()`.
            if not quit_during["done"]:
                quit_during["done"] = True
                first.suspend()
            return real_fsync(descriptor)

        monkeypatch.setattr(download_worker.os, "fsync", fsync_while_quitting)
        try:
            first.run()
            monkeypatch.setattr(download_worker.os, "fsync", real_fsync)
            assert quit_during["done"], "до сохранения дело не дошло — проверка ничего не проверила"

            downloads_before = sum(
                1 for method, path, _ in server.requests if method == "GET" and path == "/clip.mp4"
            )
            if not said_first["finished"]:
                # Задача не доложила о конце — `shutdown` сохранил её как
                # незаконченную, после запуска она на паузе. Человек жмёт
                # «Продолжить»: тот же `DownloadTask`, новый воркер.
                second = DownloadWorker(task, settings, None, _real_ffmpeg(), None)
                said_second = _collect(second)
                second.run()
                assert said_second["finished"], (
                    f"«Продолжить» не завершилось: {said_second['failed']}"
                )
        finally:
            server.close()

        downloads_after = sum(
            1 for method, path, _ in server.requests if method == "GET" and path == "/clip.mp4"
        )
        saved = sorted(path.name for path in folder.glob("*.mp4"))
        assert len(saved) == 1, (
            f"выход на «Сохранении» и «Продолжить» оставили в папке загрузок {saved}: "
            f"ролик скачан ещё раз (запросов к файлу {downloads_before} → {downloads_after}), "
            "хотя первый уже лежал в папке"
        )


# ---------------------------------------------------------------- C3-6


class TestRetryOnRestoredPausedQueue:
    """C3-6. «Повторить» на карточке не запускает задачу, пока очередь на паузе после перезапуска."""

    def test_retry_by_hand_starts_the_task(self, settings, database, monkeypatch, qtbot, request):
        """Ключевое требование: «Повторить» на карточке запускает загрузку и на общей паузе.

        Что видит человек: после перезапуска очередь восстановлена «на
        паузе». Он жмёт «Продолжить» на карточке нужной задачи — она идёт
        (исправление ac62f66), — но падает: пропала сеть. Он жмёт
        «Повторить» — задача встаёт «В очереди» и не начинается, пока он не
        найдёт общую кнопку «Продолжить очередь», а та запустит заодно и все
        остальные восстановленные задачи.

        Причина: `QueueManager.retry` (`queue/manager.py:435-459`) ставит
        задачу в `QUEUED` и зовёт `_pump`, а тот на общей паузе запускает
        только задачи из `_chosen` (`manager.py:232-235`). «Продолжить» на
        карточке кладёт задачу в `_chosen` (`resume_task`), «Повторить» —
        нет. Та же карточка и тот же случай, что у исправленной «Продолжить».
        """
        from PySide6.QtCore import QCoreApplication

        from mediadl.database.settings_repository import QueueStateRepository
        from mediadl.queue.manager import QueueManager
        from mediadl.queue.task import create_task, task_to_state
        from mediadl.services.cookies import CookieService

        QCoreApplication.instance() or QCoreApplication([])
        # Что оставил прошлый сеанс: две незаконченные задачи — так их
        # сохраняет `QueueManager.shutdown`.
        repository = QueueStateRepository()
        chosen = create_task("https://youtu.be/chosen0001", settings)
        other = create_task("https://youtu.be/other00001", settings)
        for position, task in enumerate((chosen, other), start=1):
            state = task_to_state(task, position)
            repository.save_task(
                state["task_id"],
                state["url"],
                state["normalized_url"],
                state["platform"],
                state["title"],
                state["options"],
                state["media"],
                "running",
                position,
            )

        boot = SimpleNamespace(ffmpeg_path=None, ffprobe_path=None)
        manager = QueueManager(settings, CookieService(settings), boot)

        def close_manager():
            manager.begin_shutdown()
            qtbot.waitUntil(lambda: manager.drained, timeout=4000)

        request.addfinalizer(close_manager)
        started: list[str] = []
        monkeypatch.setattr(manager, "_start_worker", lambda task: started.append(task.id))
        restored = []
        manager.restoreFinished.connect(restored.append)
        assert manager.restore_pending() is True
        qtbot.waitUntil(lambda: bool(restored), timeout=4000)
        assert restored == [2]
        assert manager.paused

        # «Продолжить» на карточке — задача идёт.
        assert manager.resume_task(chosen.id)
        qtbot.waitUntil(lambda: bool(started), timeout=4000)
        assert started == [chosen.id]

        # Воркер доложил об ошибке сети — ровно то, что приходит сигналом `failed`.
        manager._on_failed(chosen.id, {"code": "network_error", "message": "Ошибка сети"})

        # «Повторить» на той же карточке.
        assert manager.retry(chosen.id)
        qtbot.waitUntil(lambda: len(started) >= 2, timeout=4000)

        status = manager.task(chosen.id).status
        assert started == [chosen.id, chosen.id], (
            f"«Повторить» не запустил задачу: она стоит «{status.label}», пока очередь "
            "на общей паузе после перезапуска"
        )
        assert manager.task(other.id).status.value == "paused", (
            "повтор одной задачи запустил и остальные восстановленные"
        )
