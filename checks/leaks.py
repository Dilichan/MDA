"""Утечки: память, потоки, дескрипторы и мусор на диске за много циклов.

Обычный тест ловит забытый ``rmtree``. Утечку он не ловит по построению:
один проход выглядит исправным, а вырастает всё на сотом. Пользователь же
не закрывает приложение неделями — он сворачивает его в трей.

Здесь один и тот же сценарий повторяется много раз подряд, а между кругами
меряется четыре величины:

* **рабочий набор** — сколько памяти держит процесс;
* **потоки** — их не возвращает ни один сборщик мусора;
* **дескрипторы** — незакрытый файл держит и место на диске;
* **временный каталог** — байты и число каталогов.

Сбоем считается рост, продолжающийся от круга к кругу. Разовый скачок —
не утечка: Qt и Python отдают память системе не сразу.

Запуск::

    .venv\\Scripts\\python.exe -m checks.leaks
    .venv\\Scripts\\python.exe -m checks.leaks --rounds 30
"""

from __future__ import annotations

import argparse
import gc
import os
import re
import sys
import threading
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from checks.common import (
    ROOT,
    Loop,
    Report,
    answer_track_questions,
    register_cleanup,
    register_shutdown_cleanup,
    require_components,
)
from checks.metrics import handle_count, thread_count, working_set_mb

from mediadl.services import cleanup  # isort: skip
from mediadl.utils import paths  # isort: skip
from mediadl.watch import local_copy  # isort: skip
from mediadl.watch.loopback_http import BoundedHTTPServer  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Десятки кругов с настоящим плеером — минуты.
BUILD_CHECK = "full"
BUILD_ARGS = ['--rounds', '10']


# Сколько кругов делать по умолчанию. Десяти хватает: утечка в один объект
# на круг даёт заметный наклон уже на этом числе, а прогон остаётся коротким.
DEFAULT_ROUNDS = 10

# Насколько рабочий набор вправе вырасти за все круги. Qt подгружает часть
# ресурсов лениво, поэтому первые круги дороже последних.
MEMORY_BUDGET_MB = 60.0

# Потоки и дескрипторы обязаны возвращаться: их рост линеен и не прощается.
THREAD_BUDGET = 8
HANDLE_BUDGET = 120
SAMPLE_CLIP = ROOT / "tests" / "media" / "mda_room_sample.mp4"


class LocalMediaSource:
    """Свой медленный источник ролика на loopback с поддержкой Range.

    Нужен, чтобы отменять настоящую загрузку без внешней сети: байты идут
    порциями с паузой, и отмена успевает попасть в середину. Адрес несёт
    случайный токен, остальные пути получают 404.

    Договор тот же, что у сервера комнаты: Range, ETag и If-Match с 412 на
    чужой ETag. Без ETag приложение честно отказывается склеивать фрагменты,
    и круг не скачивал ни байта сверх пробного.
    """

    def __init__(self, clip: Path) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._bytes_sent = 0
        self._clip = clip
        described = clip.stat()
        self._size = described.st_size
        self._etag = f'"{described.st_size:x}-{described.st_mtime_ns:x}"'
        source = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if not re.fullmatch(r"/[0-9a-f]{32}/clip\.mp4", self.path):
                    self.send_error(404)
                    return
                wanted = self.headers.get("If-Match")
                if wanted is not None and wanted != source._etag:
                    self.send_error(412)
                    return
                size = source._size
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                start = int(match[1]) if match else 0
                end = min(size - 1, int(match[2]) if match and match[2] else size - 1)
                if start > end:
                    self.send_error(416)
                    return
                self.send_response(206 if match else 200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("ETag", source._etag)
                if match:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                try:
                    with source._clip.open("rb") as stream:
                        stream.seek(start)
                        remaining = end - start + 1
                        while remaining and not source._stop.is_set():
                            chunk = stream.read(min(32 * 1024, remaining))
                            if not chunk:
                                return
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            with source._lock:
                                source._bytes_sent += len(chunk)
                            remaining -= len(chunk)
                            source._stop.wait(0.05)
                except OSError:
                    pass  # Клиент рвёт ответ намеренно: это и есть отмена.

            def log_message(self, _format: str, *args: object) -> None:
                pass

        self._server = BoundedHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="check-media-source")
        self._closed = False
        register_cleanup(self.close)
        self._thread.start()

    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/{uuid.uuid4().hex}/clip.mp4"

    @property
    def bytes_sent(self) -> int:
        with self._lock:
            return self._bytes_sent

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._thread.is_alive():
            self._server.shutdown()
            self._thread.join(3)
        self._server.server_close()
        if self._thread.is_alive():
            raise RuntimeError("локальный источник ролика не остановился")


def disk_entries(root: Path) -> int:
    """Каталогов внутри временного, кроме постоянных домашних.

    Домашние — готовые копии и недокачанные ролики комнаты: оба каталога
    живут между роликами намеренно. Недокачанные внутри своего дома при
    этом считаются: отмена с отказом от части обязана их убрать.
    """
    if not root.exists():
        return 0
    partials = local_copy.partials_root()
    permanent = {local_copy.copies_root().name, partials.name}
    found = sum(1 for item in root.iterdir() if item.is_dir() and item.name not in permanent)
    if partials.is_dir():
        found += sum(1 for item in partials.iterdir() if item.is_dir())
    return found


def ready_copies() -> int:
    """Готовых копий роликов. Они живут до конца сеанса — но их не десять."""
    root = local_copy.copies_root()
    if not root.is_dir():
        return 0
    return sum(1 for item in root.iterdir() if item.is_dir())


def snapshot() -> dict[str, float]:
    gc.collect()
    root = paths.temp_root()
    return {
        "память": working_set_mb(),
        "потоки": thread_count(),
        "дескрипторы": handle_count(),
        "байты на диске": cleanup.directory_size(root),
        "каталоги": disk_entries(root),
        "копии": ready_copies(),
    }


def growth(first: dict[str, float], last: dict[str, float], key: str) -> float:
    return last[key] - first[key]


# ------------------------------------------------------------------ сценарии


# Каждый круг возвращает, состоялся ли он. Не дождались начала или конца —
# сбой уже записан в отчёт, и main прекращает сценарий: мерить дальше значило
# бы мерить пустоту и отчитаться зелёным. Остановка круга при этом штатная —
# стоп и очистка списка, — а остальное закрывает уборка песочницы.


def cycle_player_window(control, loop: Loop, clip: Path, report: Report) -> bool:
    """Открыть ролик, посмотреть, остановить. Самый частый круг у пользователя."""
    control.addFile(clip.as_uri())
    started = loop.wait_for(lambda: control.position > 0.3, 40)
    report.check("ролик действительно начал воспроизводиться", started)
    player = control._player
    child = player._process if player is not None else None
    control.stop()
    loop.pump(0.6)
    control.clearPlaylist()
    stopped = loop.wait_for(lambda: (
        control.playlistCount == 0 and control._player is None
        and child is not None and child.poll() is not None
    ), 10)
    report.check("дочерний плеер завершился после остановки", stopped)
    return started and stopped


def cycle_download_cancel(control, loop: Loop, url: str, report: Report,
                          progress_reports: Callable[[], int]) -> bool:
    """Начать скачивание ссылки и бросить на полпути.

    Самый опасный круг: недокачанный файл остаётся на диске, если отмена
    не убрала каталог. Отменяем рано — байты уже пишутся, ролик ещё нет.

    Флаг ``downloading`` контроллер ставит сразу при добавлении ссылки,
    ещё до сети, поэтому началом считается живой загрузчик и доклад о
    ходе от него — то есть настоящие байты.
    """
    copy = control._copy
    before = progress_reports()
    control.addLink(url)
    started = loop.wait_for(lambda: (
        control.downloading and copy.active_workers > 0 and progress_reports() > before
    ), 25)
    report.check("внешняя загрузка получила настоящие байты", started)
    if started:
        loop.pump(1.5)  # Байты идут — бросаем на полпути.
    control.stop()
    control.clearPlaylist()
    stopped = loop.wait_for(lambda: (
        not control.downloading and control.playlistCount == 0
        and control._player is None and copy.active_workers == 0
    ), 15)
    report.check("отмена внешней загрузки завершила загрузчик", stopped)
    return started and stopped


def cycle_local_cancel(copy, loop: Loop, source: LocalMediaSource, report: Report) -> bool:
    """Загрузить ролик с локального источника и отменить на полпути.

    ``pin=""`` — обычный путь прямой загрузки файла комнаты в приложении.
    Доверенный источник здесь только собственный loopback-сервер стенда
    со случайным токеном в адресе.
    """
    before = source.bytes_sent
    url = source.url()
    copy.fetch(url, pin="")
    started = loop.wait_for(lambda: (
        copy.busy and copy.active_workers > 0 and source.bytes_sent > before
        and copy.download_map.downloaded > 0 and not copy.download_map.complete
    ), 15)
    report.check("локальная загрузка получила настоящие байты", started)
    copy.cancel(discard_partial=True)
    copy.release()
    # Недокачанное с отказом от части убирает сам worker после закрытия файла.
    partial = local_copy.partial_dir(url)
    stopped = loop.wait_for(lambda: (
        copy.active_workers == 0 and not copy.busy and not partial.exists()
    ), 10)
    report.check("отмена завершила загрузчик и освободила файлы", stopped)
    return started and stopped


def cycle_temp_churn(loop: Loop) -> None:
    """Задачи загрузки и заготовки: заводим и убираем, как это делает очередь."""
    from mediadl.services.cleanup import cleanup_task, prepare_task_dir

    for index in range(5):
        task = f"круг-{index}"
        folder = prepare_task_dir(task)
        (folder / "media.part").write_bytes(b"x" * 262_144)
        cleanup_task(task)
    loop.pump(0.2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rounds", type=int, default=DEFAULT_ROUNDS)
    parser.add_argument("--clip", type=Path, default=SAMPLE_CLIP,
                        help="видеофайл для кругов просмотра")
    parser.add_argument("--link", default="", help="ссылка для кругов скачивания")
    arguments = parser.parse_args()
    if arguments.rounds < 1:
        parser.error("--rounds должен быть положительным")
    arguments.clip = arguments.clip.resolve()

    report = Report("Утечки памяти и мусор на диске")
    report.note(f"кругов: {arguments.rounds}, процесс {os.getpid()}")
    if not report.check("основной тестовый ролик существует", arguments.clip.is_file()):
        return report.finish()
    if not require_components(report):
        return report.finish()

    from PySide6.QtGui import QGuiApplication

    from mediadl.app.bootstrap import bootstrap
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers.player_controller import PlayerController

    qt_application = QGuiApplication.instance()
    if qt_application is not None and not isinstance(qt_application, QGuiApplication):
        report.check("плеер требует отдельный процесс с QGuiApplication", False)
        return report.finish()
    qt_application = qt_application or QGuiApplication([])
    boot = bootstrap()
    loop = Loop()
    control = PlayerController(boot.settings, CookieService(boot.settings), boot)
    stop_control = register_shutdown_cleanup(control, loop)
    copy = local_copy.LocalCopy(boot.settings)
    stop_copy = register_shutdown_cleanup(copy, loop)
    source = LocalMediaSource(arguments.clip)
    # Без ответа о дорожках ролик не откроется, и круг мерил бы пустоту.
    answer_track_questions(control)
    # Доклады о ходе внешней загрузки. Подключаемся один раз: связь на
    # каждом круге сама копилась бы и мерилась как утечка.
    progress = {"reports": 0}
    control._copy.progress.connect(
        lambda *_report: progress.__setitem__("reports", progress["reports"] + 1)
    )

    # Первый круг прогревочный: Qt подгружает ресурсы лениво, и мерить с
    # холодного старта значит мерить загрузку библиотек, а не утечку.
    report.section("Прогрев")
    cycle_temp_churn(loop)
    if not cycle_player_window(control, loop, arguments.clip, report):
        return report.finish()
    if not cycle_local_cancel(copy, loop, source, report):
        return report.finish()
    base = snapshot()
    report.note(" · ".join(f"{name} {value:.0f}" for name, value in base.items()))

    rounds: list[dict[str, float]] = []
    scenarios = ["временные каталоги", "просмотр с диска", "локальная загрузка и отмена"]
    if arguments.link:
        scenarios.append("скачивание и отмена")
    report.section("Круги: " + ", ".join(scenarios))

    for number in range(1, arguments.rounds + 1):
        cycle_temp_churn(loop)
        if not cycle_player_window(control, loop, arguments.clip, report):
            return report.finish()
        if not cycle_local_cancel(copy, loop, source, report):
            return report.finish()
        if arguments.link and not cycle_download_cancel(
            control, loop, arguments.link, report, lambda: progress["reports"],
        ):
            return report.finish()

        measured = snapshot()
        rounds.append(measured)
        if number % max(1, arguments.rounds // 5) == 0 or number == arguments.rounds:
            report.note(
                f"круг {number:3}: память {measured['память']:6.1f} МБ · "
                f"потоки {measured['потоки']:3.0f} · "
                f"дескрипторы {measured['дескрипторы']:5.0f} · "
                f"на диске {measured['байты на диске'] / 1024:8.0f} КБ"
            )

    last = rounds[-1]

    report.section("Диск")
    report.check("каталоги отработавших задач убраны", last["каталоги"] == 0,
                 f"осталось каталогов: {last['каталоги']:.0f}")
    # Готовая копия переживает смену ролика намеренно: тот же ролик
    # включают заново чаще, чем кажется. Копиться она при этом не вправе.
    report.check("копий про запас не больше положенного",
                 last["копии"] <= local_copy._CACHE_COPIES + 1,
                 f"копий на диске: {last['копии']:.0f}")

    # Главное свойство проверяется там, где ему место: приложение закрыли —
    # на чужом диске не осталось ничего.
    stop_control()
    stop_copy()
    source.close()
    report.check("все работы завершились после закрытия", control.drained and copy.drained)
    closed = snapshot()
    report.check("после закрытия ничего не осталось", closed["байты на диске"] == 0,
                 f"осталось {closed['байты на диске']:.0f} байт")
    report.check("копии не пережили сеанс", closed["копии"] == 0,
                 f"копий на диске: {closed['копии']:.0f}")

    report.section("Память и ресурсы процесса")
    for key, budget, unit in (
        ("память", MEMORY_BUDGET_MB, "МБ"),
        ("потоки", THREAD_BUDGET, "шт"),
        ("дескрипторы", HANDLE_BUDGET, "шт"),
    ):
        grew = growth(base, last, key)
        report.check(
            f"{key}: рост в пределах допустимого",
            grew <= budget,
            f"выросло на {grew:.1f} {unit} при пределе {budget} {unit}",
        )

    # Наклон важнее итога: устойчивый рост от круга к кругу — это утечка,
    # даже если она пока укладывается в бюджет.
    if len(rounds) >= 6:
        report.section("Наклон")
        for key in ("память", "потоки", "дескрипторы"):
            half = len(rounds) // 2
            first_half = sum(item[key] for item in rounds[:half]) / half
            second_half = sum(item[key] for item in rounds[half:]) / (len(rounds) - half)
            drift = second_half - first_half
            report.note(f"{key}: первая половина {first_half:.1f}, вторая {second_half:.1f}")
            report.check(
                f"{key} не растёт от круга к кругу",
                drift <= max(1.0, abs(first_half) * 0.15),
                f"прирост между половинами {drift:.1f}",
            )

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
