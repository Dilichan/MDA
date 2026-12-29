"""Фрагментарная загрузка ролика комнаты: поломки, найденные взломом.

Движок настоящий (`ChunkStore`, `ChunkScheduler`, `LocalCopy`), подменена
только сеть (`pinned_http.probe_file`, `read_range`) и, где сказано, скорость
диска.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import fragmented, local_copy, pinned_http, protocol

URL = "https://example.com/media/ACDEFG/abc123/film.mp4"
FRAGMENT = protocol.MEDIA_FRAGMENT_BYTES


def remote(size: int) -> pinned_http.RemoteFile:
    return pinned_http.RemoteFile(size=size, etag='"e-1"', content_type="video/mp4")


def pump_until(condition, timeout: float) -> bool:
    app = QCoreApplication.instance() or QCoreApplication([])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


def test_a_broken_connection_is_told_as_a_break_not_as_a_download(
    monkeypatch, settings
):
    """Ключевое требование: обрыв связи с сервером комнаты виден человеку.

    Сценарий: ролик комнаты качается фрагментами, связь с сервером рвётся.
    Планировщик молча повторяет фрагмент с растущей паузой, а сигнал
    `stalled` — «связь прервалась, повтор через N с» — в новом пути не
    посылает никто: при переходе на протокол 13 `_signals.stalled.emit`
    ушёл вместе с прежней загрузкой, а подключение осталось. Под полосой
    минутами висит «Скачиваю ролик · 2 МБ/с · осталось 3 мин» — последняя
    строка до обрыва, — и строка «Связь с сервером прервалась — продолжу с
    того же места» (`PlaybackController.downloadText`) не появляется никогда.
    """
    QCoreApplication.instance() or QCoreApplication([])
    monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(3 * FRAGMENT))

    asked: list[int] = []

    def broken(_url, _pin, start, *_args, **_kwargs):
        asked.append(start)
        raise DownloadError(ErrorCode.NETWORK_ERROR, "соединение сброшено")

    monkeypatch.setattr(pinned_http, "read_range", broken)
    copy = local_copy.LocalCopy(settings)
    stalls: list[float] = []
    failures: list[str] = []
    copy.stalled.connect(stalls.append)
    copy.failed.connect(failures.append)
    try:
        copy.fetch(URL, "")
        told = pump_until(lambda: bool(stalls), timeout=6.0)
    finally:
        copy.cancel()
        copy.release()
        copy._pool.waitForDone(5000)

    assert asked, "загрузка фрагментов не начиналась — проверять нечего"
    assert failures == [], "обрыв — не отказ, загрузка обязана ждать и повторять"
    assert told, (
        f"фрагменты оборвались {len(asked)} раз, а человеку не сказали ни слова"
    )


def test_choosing_a_window_does_not_wait_for_a_slow_disk(tmp_path, monkeypatch):
    """Ключевое требование: интерфейс не ждёт диска, когда двигает окно.

    Сценарий: медленный диск (ноутбук с HDD, антивирус, USB-диск), сброс
    фрагмента на диск (`fsync`) идёт секунду-другую. `ChunkStore.write`
    держит общий замок хранилища всё это время, а `ChunkScheduler.
    set_target` — его зовёт интерфейс при каждой перемотке, при первой
    длительности и при скорости комнаты (`LocalCopy._apply_target`) —
    берёт тот же замок (`completed_indices`). Окно приложения замирает на
    всё время записи. Правило проекта: интерфейс не ждёт дольше ~100 мс.
    """
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(8 * FRAGMENT))
    scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
    inside = threading.Event()
    real_fsync = fragmented.os.fsync

    def slow_fsync(descriptor):
        if not inside.is_set():
            inside.set()
            time.sleep(1.5)
        real_fsync(descriptor)

    monkeypatch.setattr(fragmented.os, "fsync", slow_fsync)
    writer = threading.Thread(target=store.write, args=(3, b"\x01" * FRAGMENT), daemon=True)
    writer.start()
    assert inside.wait(5.0), "запись фрагмента не началась"

    started = time.perf_counter()
    scheduler.set_target(600.0, 3600.0, 2 * FRAGMENT)
    waited = time.perf_counter() - started
    writer.join(5.0)
    scheduler.stop()

    assert waited < 0.3, f"перемотка ждала диска {waited:.2f} с"


@pytest.mark.skipif(sys.platform != "win32", reason="выделение места проверяется у NTFS")
def test_the_tail_fragment_does_not_make_the_whole_file_real(tmp_path):
    """Ключевое требование: подложка разреженная, хвост не пишет гигабайты нулей.

    Сценарий: у ролика в несколько гигабайт окно старта требует и последний
    фрагмент (`set_target`: начало и конец файла нужны всегда). Файл-
    подложка на Windows открыт обычным `open` без признака «разреженный»,
    и запись последних 4 МиБ заставляет NTFS тут же выделить и обнулить
    весь файл до этого места: замер на этой машине — 2,2 с на гигабайт, на
    HDD в разы дольше. Всё это время держится замок хранилища: плеер не
    читает, второй поток не пишет, окно старта стоит, хотя сеть быстрая.
    Модуль обещает «один разреженный файл-подложку» — на Windows его нет.
    """
    size = 64 * FRAGMENT  # 256 МиБ: достаточно, чтобы разница была видна
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(size))
    last = store.count - 1

    store.write(last, b"\x01" * store.size_of(last))

    high = ctypes.c_ulong(0)
    size_of = ctypes.windll.kernel32.GetCompressedFileSizeW
    size_of.restype = ctypes.c_ulong
    low = size_of(str(store.data), ctypes.byref(high))
    allocated = (high.value << 32) + low
    assert allocated <= 4 * FRAGMENT, (
        f"после одного фрагмента на диске занято {allocated // (1024 * 1024)} МиБ "
        f"из {size // (1024 * 1024)} МиБ"
    )
