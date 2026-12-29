"""Критик 2, блок «Скачивание по ссылке»: падающие проверки найденных дефектов.

Проверки идут настоящим yt-dlp и FFmpeg из поставки и локальным HTTP-сервером:
дефекты живут в договоре чужой программы (что значат её ключи, чем кончается
отказ на субтитрах), и заглушка, которая ведёт себя удобнее настоящей,
спрятала бы их. Там, где настоящее поведение зависит от настройки Windows,
которую на машине проверки менять нельзя, договор системы повторяет явно
описанная заглушка.

Каждая проверка падает на нынешнем коде ровно по причине дефекта.
"""

from __future__ import annotations

import contextlib
import errno
import functools
import http.server
import os
import pathlib
import shutil
import subprocess
import threading
import time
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


class _Served:
    """Локальный сервер: отдаёт файлы, честно держит Range и пишет журнал запросов.

    ``routes`` — путь → (код ответа, тип содержимого, байты). ``chunk_delay``
    замедляет отдачу, чтобы загрузка шла, пока проверка что-то делает.
    """

    def __init__(self, routes: dict[str, tuple[int, str, bytes]], *, chunk_delay: float = 0.0):
        self.requests: list[tuple[str, str, str | None]] = []
        served = self

        class Handler(http.server.BaseHTTPRequestHandler):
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
                self.end_headers()
                if head:
                    return
                try:
                    view = memoryview(body)[start:]
                    step = 64 * 1024
                    for offset in range(0, len(view), step):
                        self.wfile.write(view[offset:offset + step])
                        if chunk_delay:
                            time.sleep(chunk_delay)
                except ConnectionError:
                    pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _pattern(size: int) -> bytes:
    """Байты, по которым видно и порядок, и потерю куска."""
    return (bytes(range(256)) * (size // 256 + 1))[:size]


def _collect(worker) -> dict[str, list]:
    said: dict[str, list] = {"finished": [], "failed": [], "cancelled": [], "warning": []}
    worker.signals.finished.connect(lambda *args: said["finished"].append(args))
    worker.signals.failed.connect(lambda *args: said["failed"].append(args))
    worker.signals.cancelled.connect(lambda *args: said["cancelled"].append(args))
    worker.signals.warning.connect(lambda *args: said["warning"].append(args))
    return said


# ---------------------------------------------------------------- C2-1


CLIP_BYTES = 40 * 1024 * 1024


class TestUnfinishedDownloadResumes:
    """C2-1. Недокачанное не докачивается: после выхода загрузка идёт с нуля."""

    def test_exit_keeps_what_was_already_downloaded(
        self, tmp_path, settings, database, monkeypatch, qtbot
    ):
        """Ключевое требование: выход из приложения не выбрасывает скачанное.

        Что видит человек: качается большой ролик, он закрывает приложение
        («Выйти», перезагрузка Windows, «Обновить» в окне новой версии).
        После запуска задача на месте — «Очередь на паузе», — но «Продолжить»
        начинает с 0 %: всё, что было скачано, стёрто при выходе.

        Причина: `QueueManager.shutdown` (`queue/manager.py:577-578`) снимает
        задачу той же `worker.cancel()`, что и кнопка «Отменить», а воркер на
        отмене чистит каталог задачи по `keep_partial_on_cancel`
        (`download_worker.py:189`), которое по умолчанию выключено
        (`config/settings.py:190`) и в интерфейсе не показано. Каталог задачи
        при этом обещан ей же: «у них лежат части для возобновления»
        (`manager.py:110`, `cleanup.sweep_task_leftovers`).
        """
        from PySide6.QtCore import QCoreApplication

        from mediadl.database.settings_repository import QueueStateRepository
        from mediadl.queue.manager import QueueManager
        from mediadl.services.cookies import CookieService
        from mediadl.utils import paths

        QCoreApplication.instance() or QCoreApplication([])
        _use_real_ytdlp(monkeypatch)
        server = _Served(
            {"/clip.mp4": (200, "video/mp4", _pattern(CLIP_BYTES))}, chunk_delay=0.05
        )
        settings.general.download_directory = str(tmp_path / "Загрузки")
        boot = SimpleNamespace(ffmpeg_path=_real_ffmpeg(), ffprobe_path=None)
        manager = QueueManager(settings, CookieService(settings), boot)
        try:
            task_id, error = manager.add(server.url("/clip.mp4"))
            assert task_id, error
            folder = paths.temp_root() / task_id

            deadline = time.monotonic() + 90
            downloaded = 0
            while time.monotonic() < deadline:
                parts = list(folder.glob("*.part")) if folder.is_dir() else []
                downloaded = max((part.stat().st_size for part in parts), default=0)
                if downloaded >= 3 * 1024 * 1024:
                    break
                qtbot.wait(50)
            assert downloaded >= 3 * 1024 * 1024, "загрузка не началась"

            # Человек выходит из приложения: ровно то, что зовёт `_on_quit`.
            manager.shutdown()
            qtbot.waitUntil(lambda: manager.drained, timeout=5000)
        finally:
            manager.begin_shutdown()
            qtbot.waitUntil(lambda: manager.drained, timeout=5000)
            server.close()

        pending = [entry["task_id"] for entry in QueueStateRepository().load_pending()]
        assert pending == [task_id], "задача не сохранилась для следующего запуска"
        left = list(folder.glob("*.part")) if folder.is_dir() else []
        assert left, (
            f"после выхода от {downloaded // (1024 * 1024)} МБ скачанного не осталось "
            f"ничего: папка задачи {'пуста' if folder.is_dir() else 'удалена'}"
        )

    def test_resumed_task_continues_from_the_partial_file(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: «Продолжить» докачивает, а не качает заново.

        Что видит человек: половина ролика уже лежит в папке задачи (свет
        выключили, приложение сняли — `restore_pending` эту папку бережёт),
        он жмёт «Продолжить» — и полоса снова идёт с нуля, трафик и время
        тратятся второй раз. То же с частично скачанными дорожками YouTube.

        Причина: `ytdlp_cli.base_arguments` (`ytdlp_cli.py:309-310`) передаёт
        `--force-overwrites --continue`, а у yt-dlp `--force-overwrites`
        включает `--no-continue` («This option includes --no-continue»,
        `yt_dlp/__init__.py`: `if opts.overwrites: opts.continue_dl = False`).
        Ключ `--continue` после него ничего не меняет. Во времена библиотеки
        было `overwrites=True, continuedl=True`, и докачка работала:
        перевод на командную строку (cff836c) молча поменял смысл.
        """
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker
        from mediadl.utils import paths

        _use_real_ytdlp(monkeypatch)
        data = _pattern(8 * 1024 * 1024)
        half = len(data) // 2
        server = _Served({"/clip.mp4": (200, "video/mp4", data)})
        task = DownloadTask(
            id="c0ffee000001",
            url=server.url("/clip.mp4"),
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        # Что осталось от прошлого сеанса: первая половина файла.
        folder = paths.task_temp_dir(task.id)
        (folder / "media.mp4.part").write_bytes(data[:half])

        worker = DownloadWorker(task, settings, None, _real_ffmpeg(), None)
        said = _collect(worker)
        try:
            worker.run()
        finally:
            server.close()

        assert said["finished"], f"загрузка не завершилась: {said['failed']}"
        saved = Path(said["finished"][0][1])
        assert saved.read_bytes() == data, "файл собран неверно"
        ranges = [wanted for method, path, wanted in server.requests
                  if method == "GET" and path == "/clip.mp4" and wanted]
        assert f"bytes={half}-" in ranges, (
            f"yt-dlp скачал файл заново с нуля: запросы Range {ranges or 'не посылались'}, "
            f"а {half // (1024 * 1024)} МБ уже лежали в папке задачи"
        )


# ---------------------------------------------------------------- C2-3


PAGE = b"""<html><head><title>Clip page</title></head><body>
<video controls><source src="/clip.mp4" type="video/mp4">
<track kind="subtitles" srclang="ru" label="Russian" src="/subs.ru.vtt"></video>
</body></html>"""


class TestSubtitleRefusalKeepsTheVideo:
    """C2-3. Отказ сервиса на субтитрах выбрасывает уже скачанное видео."""

    def test_video_is_saved_when_subtitles_are_refused(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: скачанное видео сохраняется, субтитры — как выйдет.

        Что видит человек: ставит ролик с отмеченными субтитрами (на
        «Главной» ru и en отмечены сами — `link_controller.py:373`), видео
        качается целиком, а затем задача падает: «Слишком много запросов».
        Скачанный файл удалён вместе с временным каталогом, «Повторить»
        качает всё заново — и снова натыкается на тот же отказ. YouTube
        отвечает HTTP 429 на субтитры часто.

        Причина: `_run_video` зовёт `_download_requested_subtitles`
        (`download_worker.py:418`) после скачивания видео, а тот идёт через
        `_run_ytdlp`, который на любом ненулевом коде бросает `DownloadError`
        (`download_worker.py:719-720`). yt-dlp на отказе субтитров
        завершается с ошибкой («Unable to download video subtitles»): без
        `--ignore-errors` это отказ всей работы. Ошибку встраивания и
        наложения воркер переживает предупреждением (`download_worker.py:486`),
        ошибку скачивания — нет.
        """
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker

        _use_real_ytdlp(monkeypatch)
        ffmpeg = _real_ffmpeg()
        if ffmpeg is None:
            pytest.skip("нет FFmpeg")
        clip = tmp_path / "clip.mp4"
        subprocess.run(
            [str(ffmpeg), "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2",
             "-c:v", "libx264", "-c:a", "aac", "-shortest", str(clip)],
            check=True, capture_output=True, timeout=60,
        )
        server = _Served({
            "/page": (200, "text/html; charset=utf-8", PAGE),
            "/clip.mp4": (200, "video/mp4", clip.read_bytes()),
            "/subs.ru.vtt": (429, "text/plain", b"Too Many Requests"),
        })
        task = DownloadTask(
            url=server.url("/page"),
            options=DownloadOptions(
                output_directory=str(tmp_path / "Загрузки"),
                subtitles_enabled=True,
                subtitle_languages=["ru"],
                subtitle_manual_languages=["ru"],
            ),
        )
        worker = DownloadWorker(task, settings, None, ffmpeg, None)
        said = _collect(worker)
        try:
            worker.run()
        finally:
            server.close()

        downloaded_video = [path for method, path, _ in server.requests
                            if method == "GET" and path == "/clip.mp4"]
        assert downloaded_video, "видео не качалось вовсе — проверка ничего не проверила"
        saved = list((tmp_path / "Загрузки").glob("*.mp4"))
        failure = said["failed"][0][1] if said["failed"] else {}
        assert said["finished"] and saved, (
            "видео скачано и выброшено из-за отказа на субтитрах: "
            f"задача упала с «{failure.get('message', '')}» ({failure.get('code', '')}), "
            f"в папке загрузок: {[path.name for path in saved]}"
        )
        assert any("Субтитры" in message for _task, message in said["warning"]), (
            "субтитров нет, а человеку об этом не сказано"
        )


# ---------------------------------------------------------------- C2-4


class TestSameNameDownloadsDoNotOverwrite:
    """C2-4. Две загрузки с одинаковым названием: вторая молча затирает первую."""

    def make_worker(self, folder: Path, settings):
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker

        task = DownloadTask(
            url="https://www.instagram.com/reel/x/",
            options=DownloadOptions(output_directory=str(folder)),
        )
        return DownloadWorker(task, settings, None, None, None)

    def test_two_reels_of_one_author_both_stay_in_downloads(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: каждая завершённая загрузка — свой файл.

        Что видит человек: ставит два рилса одного автора — у Instagram оба
        называются «Video by <автор>» (так yt-dlp называет каждый ролик
        без подписи). Загрузок одновременно две, обе завершаются «Готово»,
        в истории две записи — а файл один, и обе записи открывают его.
        Второй ролик пропал молча.

        Причина: `_place_file` (`download_worker.py:899`) выбирает свободное
        имя проверкой «файла ещё нет» (`filename.resolve_output_path`), а
        занимает его только в конце `_publish_file` (`download_worker.py:963`)
        — после `fsync` всего ролика, а для папки на другом диске ещё и после
        копирования целиком. Всё это время имя свободно и для соседней
        задачи; `os.replace` второй из них затирает файл первой без вопроса.
        Здесь сброс на диск первой задачи просто длится, пока вторая
        выбирает имя, — как это бывает с настоящим диском.
        """
        from mediadl.core.models import MediaInfo
        from mediadl.downloader import download_worker
        from mediadl.downloader.format_selector import Selection

        folder = tmp_path / "Загрузки"
        first, second = self.make_worker(folder, settings), self.make_worker(folder, settings)
        info = MediaInfo(title="Video by some.author", platform="Instagram")

        second_chose = threading.Event()
        first_flushing = threading.Event()
        real_resolve = download_worker.resolve_output_path
        real_fsync = os.fsync
        calls = {"resolve": 0, "fsync": 0}
        lock = threading.Lock()

        def resolve(*args, **kwargs):
            chosen = real_resolve(*args, **kwargs)
            with lock:
                calls["resolve"] += 1
                if calls["resolve"] == 2:
                    second_chose.set()
            return chosen

        def slow_fsync(descriptor):
            with lock:
                calls["fsync"] += 1
                mine = calls["fsync"]
            if mine == 1:
                first_flushing.set()
                second_chose.wait(timeout=5)
            return real_fsync(descriptor)

        monkeypatch.setattr(download_worker, "resolve_output_path", resolve)
        monkeypatch.setattr(download_worker.os, "fsync", slow_fsync)

        sources = []
        for number, content in enumerate((b"first reel", b"second reel")):
            source = tmp_path / f"task{number}" / "media.mp4"
            source.parent.mkdir()
            source.write_bytes(content)
            sources.append(source)

        placed: dict[str, Path] = {}

        def place(name: str, worker, source: Path) -> None:
            placed[name] = worker._move_to_output(source, info, "mp4", Selection(container="mp4"))

        one = threading.Thread(target=place, args=("first", first, sources[0]))
        one.start()
        assert first_flushing.wait(timeout=10)
        two = threading.Thread(target=place, args=("second", second, sources[1]))
        two.start()
        one.join(timeout=20)
        two.join(timeout=20)

        contents = sorted(path.read_bytes() for path in folder.glob("*.mp4"))
        assert contents == [b"first reel", b"second reel"], (
            f"обе задачи сохранили в {placed.get('first')} и {placed.get('second')}; "
            f"в папке загрузок: {[path.name for path in folder.glob('*.mp4')]}"
        )


# ---------------------------------------------------------------- C2-5

# Название рилса в «красивом» шрифте — то же, что у C1-1.
FANCY_TITLE = "".join(chr(0x1D400 + (index % 52)) for index in range(120))

# Папка загрузок по умолчанию (`paths.default_download_dir`) у пользователя
# со стандартным именем учётной записи русской Windows.
DEFAULT_FOLDER = r"C:\Users\Пользователь\Downloads\Video"

# Предел пути Windows без включённых длинных путей: MAX_PATH = 260 вместе с
# завершающим нулём. `LongPathsEnabled` по умолчанию выключен; на машине
# разработчика он включён, поэтому проверка C1-1 здесь и проходит.
MAX_PATH_CHARS = 259


def _units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


class TestFancyTitleFitsDefaultWindowsPath:
    """C2-5. Исправление C1-1 работает только там, где включены длинные пути."""

    def test_fancy_title_is_saved_into_default_downloads(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: ролик с длинным «красивым» названием сохраняется.

        Что видит человек: то же, что в C1-1, — рилс с подписью в «красивом»
        шрифте качается целиком, а на «Сохранении» задача падает, скачанное
        удаляется. Происходит на обычной Windows с именем учётной записи от
        семи букв и папкой загрузок по умолчанию.

        Причина: `filename.MAX_STEM_UTF16 = 200` (`utils/filename.py:30`)
        отмерен под предел имени NTFS (255), но не под предел всего пути.
        Временное имя `.{имя}.{задача}.mda-part` (`download_worker.py:947`)
        добавляет к основе 27 единиц, и в `C:\\Users\\Пользователь\\Downloads\\Video`
        путь выходит за MAX_PATH. `LongPathsEnabled` в Windows по умолчанию
        выключен; проверка C1-1 проходит на этой машине только потому, что
        здесь он включён.

        Договор системы здесь повторяет заглушка: путь длиннее MAX_PATH
        Windows отвергает («Системе не удается найти указанный путь»), как
        если бы папка загрузок была папкой по умолчанию.
        """
        from mediadl.core.models import DownloadOptions, DownloadTask, MediaInfo
        from mediadl.downloader.download_worker import DownloadWorker
        from mediadl.downloader.exceptions import DownloadError
        from mediadl.downloader.format_selector import Selection

        folder = tmp_path / "Загрузки"
        worker = DownloadWorker(
            DownloadTask(
                url="https://www.instagram.com/reel/abc/",
                options=DownloadOptions(output_directory=str(folder)),
            ),
            settings, None, None, None,
        )
        seen: list[int] = []

        def as_on_default_windows(path: object) -> None:
            text = str(path)
            if not text.startswith(str(folder)):
                return
            length = _units(text) - _units(str(folder)) + _units(DEFAULT_FOLDER)
            seen.append(length)
            if length > MAX_PATH_CHARS:
                raise FileNotFoundError(
                    errno.ENOENT, "Системе не удается найти указанный путь", text
                )

        def guard(original):
            @functools.wraps(original)
            def checked(self, *args, **kwargs):
                try:
                    as_on_default_windows(self)
                    for argument in args[:1]:
                        if isinstance(argument, (str, pathlib.PurePath)):
                            as_on_default_windows(argument)
                except FileNotFoundError:
                    # `unlink(missing_ok=True)` проглатывает этот отказ и в Windows.
                    if original is real_unlink and kwargs.get("missing_ok"):
                        return None
                    raise
                return original(self, *args, **kwargs)
            return checked

        real_unlink = pathlib.Path.unlink

        real_copy2 = shutil.copy2

        def copy2(source, target, *args, **kwargs):
            as_on_default_windows(target)
            return real_copy2(source, target, *args, **kwargs)

        for name in ("replace", "unlink", "open"):
            monkeypatch.setattr(pathlib.Path, name, guard(getattr(pathlib.Path, name)))
        monkeypatch.setattr(shutil, "copy2", copy2)

        source = tmp_path / "media.mp4"
        source.write_bytes(b"video bytes")
        info = MediaInfo(title=FANCY_TITLE, platform="Instagram")

        error: DownloadError | None = None
        try:
            worker._move_to_output(source, info, "mp4", Selection(container="mp4"))
        except DownloadError as exc:
            error = exc

        saved = [path for path in folder.iterdir() if path.suffix == ".mp4"] if folder.is_dir() else []
        assert saved and error is None, (
            f"ролик не сохранён: путь длиной {max(seen, default=0)} единиц UTF-16 "
            f"при пределе Windows {MAX_PATH_CHARS} ({error})"
        )


# ------------------------------------------------------- критик 1, заметное


class TestChosenContainerAppliesToOneFile:
    """Выбранный контейнер применяется и к ролику, который источник отдаёт одним файлом."""

    def test_mkv_is_saved_as_mkv_when_the_source_is_one_mp4(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: выбрал MKV — в папке MKV, а не исходный mp4.

        yt-dlp применял выбранный контейнер только к склейке дорожек
        (`--merge-output-format`). Готовый файл одним куском оставался mp4,
        а проверка совпадения имени до скачивания смотрела на «.mkv».
        """
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker

        _use_real_ytdlp(monkeypatch)
        ffmpeg = _real_ffmpeg()
        if ffmpeg is None:
            pytest.skip("нет FFmpeg")
        clip = tmp_path / "clip.mp4"
        subprocess.run(
            [str(ffmpeg), "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
             "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2",
             "-c:v", "libx264", "-c:a", "aac", "-shortest", str(clip)],
            check=True, capture_output=True, timeout=60,
        )
        server = _Served({"/clip.mp4": (200, "video/mp4", clip.read_bytes())})
        task = DownloadTask(
            url=server.url("/clip.mp4"),
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки"), container="mkv"),
        )
        worker = DownloadWorker(task, settings, None, ffmpeg, None)
        said = _collect(worker)
        try:
            worker.run()
        finally:
            server.close()

        assert said["finished"], f"загрузка не завершилась: {said['failed']}"
        saved = Path(said["finished"][0][1])
        assert saved.suffix == ".mkv", f"выбран MKV, а сохранено {saved.name}"


# ------------------------------------------------------- критик 2, мелочи


class TestCancelWhileFetchingInfo:
    """«Отменить» на «Получении сведений» снимает yt-dlp сразу, а не через десять минут."""

    def test_cancel_during_analysis_stops_the_task_at_once(
        self, tmp_path, settings, monkeypatch, qtbot
    ):
        """Ключевое требование: отмена на разборе ссылки отменяет, а не ждёт ответа сайта.

        Разбор шёл `subprocess.run` с пределом в 600 с, и признак отмены в
        него не заглядывал: задача числилась отменяемой, пока сайт молчал,
        а место в очереди оставалось занятым.
        """
        import socket

        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader.download_worker import DownloadWorker

        _use_real_ytdlp(monkeypatch)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        asked = threading.Event()
        held: list[socket.socket] = []

        def stall() -> None:
            # Сайт принял запрос и молчит: ровно так висит разбор ссылки.
            with contextlib.suppress(OSError):
                while True:
                    connection, _ = listener.accept()
                    held.append(connection)
                    asked.set()

        threading.Thread(target=stall, daemon=True).start()
        port = listener.getsockname()[1]
        task = DownloadTask(
            url=f"http://127.0.0.1:{port}/clip",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        worker = DownloadWorker(task, settings, None, _real_ffmpeg(), None)
        said = _collect(worker)
        running = threading.Thread(target=worker.run, daemon=True)
        try:
            running.start()
            assert asked.wait(timeout=60), "yt-dlp так и не пришёл за сведениями"
            cancelled_at = time.monotonic()
            worker.cancel()
            running.join(timeout=30)
            took = time.monotonic() - cancelled_at
        finally:
            listener.close()
            for connection in held:
                connection.close()

        assert not running.is_alive() and took < 10, f"отмена на разборе ссылки заняла {took:.1f} с"
        # Сигналы из рабочего потока доходят через цикл событий.
        qtbot.waitUntil(lambda: bool(said["cancelled"] or said["failed"]), timeout=5000)
        assert said["cancelled"] and not said["failed"], (
            f"отменённая задача не отменена: {said['failed']}"
        )

