"""Финальный критик 3: копия ролика комнаты — решение по времени при публикации.

Настоящие здесь `ChunkStore` и файловая система Windows: открытый файл
нельзя переименовать (`ERROR_SHARING_VIOLATION`), пока его держит чтение.
Медленный диск подменён по договору: чтение готового фрагмента для
проигрывателя (`_read_ready`) держит файл открытым, пока диск отдаёт байты, —
здесь полторы секунды, как у занятого HDD.
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time
from pathlib import Path

import pytest

from mediadl.downloader.exceptions import DownloadError
from mediadl.watch import fragmented, pinned_http


def _remote(size: int) -> pinned_http.RemoteFile:
    return pinned_http.RemoteFile(size=size, etag='"clip-v1"', content_type="video/mp4")


class _Sink:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, block: bytes) -> None:
        self.data.extend(block)


@pytest.mark.skipif(sys.platform != "win32", reason="запрет переименовать открытый файл — Windows")
def test_finished_room_copy_is_kept_while_the_player_reads_from_a_slow_disk(
    tmp_path: Path, monkeypatch
):
    """CF3-5. Ключевое требование: докачанная копия публикуется, а не бросается из-за чтения проигрывателя.

    Что видит человек: он смотрит ролик комнаты, который ещё докачивается
    (ноутбук с HDD, рядом идёт другая загрузка). В момент, когда докачался
    последний фрагмент, видео обрывается, а приложение говорит «Приложению
    запрещено сохранять файлы в выбранную папку». Ролик скачан целиком,
    права есть — просто проигрыватель в эту секунду читал файл.

    Причина: `watch/fragmented.py:388-404` — `ChunkStore.publish`
    переименовывает подложку, пока шлюз проигрывателя может держать её
    открытой (`_read_ready`, `fragmented.py:342-361`, читает без замка),
    и решает «перенести нельзя» по сроку: 20 попыток по 50 мс — секунда.
    Чтение 4 МиБ с занятого диска бывает дольше. Отказ уходит в
    `LocalCopy._take_from_room` (`local_copy.py:660-680`): шлюз
    закрывается под проигрывателем, человеку — `_give_up`. Факт, который
    знает ответ точно, — сами читатели подложки: хранилище открывает их и
    может дождаться последнего, а не гадать по секундам.
    """
    store = fragmented.ChunkStore(
        tmp_path / "partial", "https://rooms.example.com/media/clip", _remote(12), chunk_size=4
    )
    for index, block in enumerate((b"abcd", b"efgh", b"ijkl")):
        store.write(index, block)
    assert store.complete()

    reading = threading.Event()
    reader_thread: list[threading.Thread] = []
    original_open = pathlib.Path.open

    class SlowDiskFile:
        """Файл на занятом диске: чтение держит дескриптор полторы секунды."""

        def __init__(self, handle) -> None:
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self._handle.close()

        def seek(self, offset: int) -> int:
            return self._handle.seek(offset)

        def read(self, count: int) -> bytes:
            reading.set()
            time.sleep(1.5)
            return self._handle.read(count)

    def opener(self, mode="r", *args, **kwargs):
        handle = original_open(self, mode, *args, **kwargs)
        if (
            reader_thread
            and threading.current_thread() is reader_thread[0]
            and self.name == fragmented._DATA
            and "r" in mode
            and "+" not in mode
        ):
            return SlowDiskFile(handle)
        return handle

    monkeypatch.setattr(pathlib.Path, "open", opener)

    sink = _Sink()
    failures: list[BaseException] = []

    def player_reads() -> None:
        try:
            store.read(0, 12, sink)
        except BaseException as exc:
            failures.append(exc)

    reader = threading.Thread(target=player_reads, name="gateway-read")
    reader_thread.append(reader)
    reader.start()
    assert reading.wait(5), "шлюз не начал читать подложку"

    target = tmp_path / "copy" / "Серия.mp4"
    started = time.monotonic()
    refusal = ""
    try:
        store.publish(target)
    except DownloadError as exc:
        refusal = f"{exc.code.value}: {exc.user_message}"
    spent = time.monotonic() - started
    reader.join(10)

    assert not refusal and target.is_file(), (
        "ролик докачан целиком, проигрыватель в эту секунду читал фрагмент с "
        f"занятого диска (1,5 с) — и публикация копии отказала через {spent:.2f} с: "
        f"{refusal or 'без отказа, но файла нет'}. Решение «перенести нельзя» "
        "принято по сроку (20 × 50 мс), а не по тому, что чтение закончилось"
    )
