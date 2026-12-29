"""Критик 1, блок «Скачивание по ссылке»: падающие проверки найденных дефектов.

Каждая проверка здесь падает на нынешнем коде ровно по причине дефекта и
описывает путь человека, а не удобное конечное состояние.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

# Заголовок в «красивом» шрифте Instagram и TikTok: 𝐀𝐁𝐂… — это не буквы
# латиницы, а знаки из дополнительной плоскости Unicode (U+1D400…). В
# Windows каждый такой знак занимает две единицы UTF-16, а предел имени
# файла в NTFS — 255 единиц, а не 255 символов.
FANCY_TITLE = "".join(chr(0x1D400 + (index % 52)) for index in range(120))


class TestLongFancyTitleIsSaved:
    """C1-1. Ролик с длинным «красивым» названием скачивается и не сохраняется."""

    def make_worker(self, tmp_path: Path, settings):
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.downloader import download_worker

        task = DownloadTask(
            url="https://www.instagram.com/reel/abc/",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    def test_fancy_title_of_120_characters_is_saved_to_downloads(self, tmp_path, settings):
        """Ключевое требование: скачанный ролик ложится в папку загрузок.

        Что видит человек: ставит в очередь рилс с подписью в «красивом»
        шрифте, ролик качается целиком, а на этапе «Сохранение» задача
        падает с «Нет прав на запись» и советом выбрать другую папку.
        Скачанное удаляется вместе с временным каталогом.

        Причина: `utils/filename.py:83` режет основу имени до 150 *кодовых
        точек*, а NTFS ограничивает имя 255 единицами UTF-16. 120 знаков
        дополнительной плоскости — уже 240 единиц, а временное имя
        `.{имя}.{task}.mda-part` из `download_worker.py:947` добавляет ещё
        27 — Windows отвечает WinError 123, `output_error` называет это
        отказом в правах (`exceptions.py:376`).
        """
        from mediadl.core.models import MediaInfo
        from mediadl.downloader.format_selector import Selection

        worker = self.make_worker(tmp_path, settings)
        source = tmp_path / "media.mp4"
        source.write_bytes(b"video bytes")
        info = MediaInfo(title=FANCY_TITLE, platform="Instagram")

        saved = worker._move_to_output(source, info, "mp4", Selection(container="mp4"))

        assert saved.is_file(), "ролик не оказался в папке загрузок"
        assert len(saved.name.encode("utf-16-le")) // 2 <= 255


# ------------------------------------------------------------------ C1-3


def _real_ytdlp() -> Path | None:
    """Настоящий yt-dlp: поставочный или указанный переменной MDA_YTDLP.

    Заглушка здесь не годится: дефект живёт в устройстве самой программы —
    это упакованный PyInstaller «один файл», у которого два процесса.
    """
    import os

    from mediadl.services import components

    override = os.environ.get("MDA_YTDLP", "")
    if override and Path(override).is_file():
        return Path(override)
    return components.ytdlp_path()


class TestCancelStopsYtdlp:
    """C1-3. «Отменить» не останавливает yt-dlp: его рабочий процесс живёт дальше."""

    def test_cancel_stops_the_download_and_frees_the_task_folder(self, tmp_path, monkeypatch):
        """Ключевое требование: после отмены yt-dlp не качает и не держит файлы.

        Что видит человек: жмёт «Отменить» — карточка ещё секунд пять
        остаётся «Скачивается», сеть занята дальше, а в журнале строка
        «Временный каталог задачи … занят и не удалён — уберётся при
        следующем запуске». Недокачанный `.part` остаётся в
        `%LOCALAPPDATA%\\MDA\\temp` и, вместе с C1-2, не убирается никогда.
        Так же уходит каждая загрузка, прерванная выходом из приложения.

        Причина: `yt-dlp.exe` — упакованный PyInstaller «один файл»:
        загрузчик запускает второй процесс, и качает именно он.
        `ytdlp_cli._watch_cancel` и `run_download` (`ytdlp_cli.py:540`,
        `ytdlp_cli.py:583`) зовут `process.terminate()` — снимается только
        загрузчик, рабочий процесс держит `.part` и трубу stderr, поэтому
        `drain.join` ждёт полные `DRAIN_WAIT_SECONDS` (`ytdlp_cli.py:557`).
        """
        import functools
        import http.server
        import shutil
        import threading
        import time

        from mediadl.downloader import ytdlp_cli
        from mediadl.services import components

        binary = _real_ytdlp()
        if binary is None:
            pytest.skip("нет настоящего yt-dlp (vendor/ или MDA_YTDLP)")
        monkeypatch.setattr(components, "ytdlp_path", lambda: binary)

        class Slow(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def copyfile(self, source, outputfile):
                try:
                    while chunk := source.read(64 * 1024):
                        outputfile.write(chunk)
                        time.sleep(0.05)
                except ConnectionError:
                    pass

        served = tmp_path / "served"
        served.mkdir()
        (served / "clip.mp4").write_bytes(b"\0" * (40 * 1024 * 1024))
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Slow, directory=str(served))
        )
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        work = tmp_path / "task"
        work.mkdir()

        cancel_at = time.monotonic() + 4.0
        try:
            ytdlp_cli.run_download(
                [
                    "--ignore-config", "--no-playlist",
                    "-o", str(work / "media.%(ext)s"),
                    "--", f"http://127.0.0.1:{server.server_address[1]}/clip.mp4",
                ],
                cancelled=lambda: time.monotonic() >= cancel_at,
            )
            answered_after = time.monotonic() - cancel_at
            shutil.rmtree(work, ignore_errors=True)
            folder_left = work.exists()
        finally:
            server.shutdown()
            # Дать осиротевшему процессу умереть от сломанной трубы, чтобы
            # он не держал временный каталог pytest.
            time.sleep(5)

        assert answered_after < 2.0, f"отмена заняла {answered_after:.1f} с"
        assert not folder_left, "каталог задачи занят процессом yt-dlp после отмены"


# ------------------------------------------------------------------ C1-2
#
# Очередь сохраняется в базу при каждом добавлении и при выходе
# (`QueueManager._persist`, `shutdown`), а восстанавливает её
# `QueueManager.restore_pending` / `QueueController.restorePending`. Проверка
# идёт настоящим путём запуска — `Application.run()` с настоящим `Main.qml`
# на платформе offscreen, — отдельным процессом: QtQuick требует
# `QGuiApplication`, а соседние тесты создают `QCoreApplication`.

TIMEOUT_SEC = 180
LEFTOVER_TASK_DIR = "0123456789ab"
PENDING_URL = "https://example.com/watch/unfinished-video"


def _child() -> int:
    import atexit
    import os
    import shutil
    import tempfile

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sandbox = Path(tempfile.mkdtemp(prefix="mda-critic1-"))
    os.environ["LOCALAPPDATA"] = str(sandbox)
    atexit.register(shutil.rmtree, sandbox, ignore_errors=True)

    from PySide6.QtGui import QGuiApplication
    from PySide6.QtTest import QTest

    from mediadl.app import bootstrap as bootstrap_module
    from mediadl.app.application import Application
    from mediadl.queue.manager import QueueManager
    from mediadl.services import component_update
    from mediadl.services.cookies import CookieService
    from mediadl.utils import paths

    # Сеть в проверке не нужна: компоненты «обновлять нечего».
    component_update.what_is_new = lambda: []
    component_update.drop_broken = lambda: []

    # --- Первый запуск: человек поставил ролик в очередь и закрыл приложение.
    boot = bootstrap_module.bootstrap()
    first = QueueManager(boot.settings, CookieService(boot.settings), boot)
    first.pause_all()               # не запускать настоящий yt-dlp
    task_id, error = first.add(PENDING_URL)
    assert task_id and not error, error
    first.shutdown()

    # Остаток каталога задачи от аварийно завершённого сеанса.
    leftover = paths.temp_root() / LEFTOVER_TASK_DIR
    leftover.mkdir(parents=True, exist_ok=True)
    (leftover / "media.mp4.part").write_bytes(b"\0" * 1024)

    # --- Второй запуск: ровно `run()`, только цикл событий ограничен.
    def short_exec(_self) -> int:
        QTest.qWait(2500)
        return 0

    QGuiApplication.exec = short_exec  # type: ignore[method-assign]
    application = Application(bootstrap_module.bootstrap())
    application.run([sys.argv[0]])

    manager = application._services["queue_manager"]
    result = {
        "urls": [task.url for task in manager.tasks],
        "leftover_exists": leftover.exists(),
    }
    print("CRITIC1-RESULT " + json.dumps(result))
    return 0


@pytest.fixture(scope="module")
def second_launch() -> dict:
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_child"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
        cwd=str(Path(__file__).resolve().parents[2]),
    )
    for line in completed.stdout.splitlines():
        if line.startswith("CRITIC1-RESULT "):
            return json.loads(line[len("CRITIC1-RESULT "):])
    raise AssertionError(
        "второй запуск не дошёл до конца:\n" + completed.stdout[-3000:] + completed.stderr[-3000:]
    )


class TestQueueSurvivesRestart:
    """C1-2. Незавершённые загрузки не возвращаются после перезапуска и обновления."""

    def test_unfinished_download_is_back_in_the_queue_after_restart(self, second_launch):
        """Ключевое требование: «начатые загрузки сохранятся».

        Что видит человек: поставил ролики в очередь, закрыл приложение (или
        нажал «Обновить» — окно обновления обещает «Настройки, история и
        начатые загрузки сохранятся») — после запуска очередь пуста. Ссылки
        лежат в таблице `queue_state`, но на экран не попадают никогда.

        Причина: `QueueManager.restore_pending` (`queue/manager.py:533`) и
        слот `QueueController.restorePending` (`queue_controller.py:409`) не
        зовёт никто — ни `Application.run`, ни `Main.qml`; в истории git
        вызова не было ни разу.
        """
        assert PENDING_URL in second_launch["urls"], (
            f"после перезапуска в очереди: {second_launch['urls']}"
        )

    def test_crashed_task_folder_is_swept_at_startup(self, second_launch):
        """Ключевое требование: остатки задач убираются при запуске.

        Что видит человек: после каждого аварийного завершения (снят через
        диспетчер задач, выключили свет) в `%LOCALAPPDATA%\\MDA\\temp`
        остаётся каталог задачи с недокачанным `.part` — гигабайты, которые
        не убирает уже ничто, кроме кнопки «Очистить кеш».

        Причина: единственная уборка при старте — `cleanup.sweep_task_leftovers`,
        и зовёт её только `QueueManager.restore_pending`
        (`queue/manager.py:563`), который не вызывается (см. выше).
        """
        assert not second_launch["leftover_exists"], (
            "каталог задачи от прошлого сеанса пережил запуск"
        )


if __name__ == "__main__":
    if sys.argv[-1] == "_child":
        src = Path(__file__).resolve().parents[2] / "src"
        sys.path.insert(0, str(src))
        sys.exit(_child())
