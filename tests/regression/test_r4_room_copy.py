"""Финальный критик 4: докачанный ролик комнаты и чужая программа, держащая файл.

Настоящие здесь `_FetchTask` (загрузка ролика комнаты), `FragmentedMedia`
с `ChunkStore`, планировщиком и loopback-шлюзом для проигрывателя,
файловая система Windows и чужой процесс. Подменена только сеть до
сервера комнаты (`pinned_http.probe_file`, `read_range`) — она отдаёт байты
ролика сразу.

Чужая программа — отдельный процесс, который открывает только что
дописанный файл на чтение, как это делают антивирус при проверке нового
файла, резервное копирование или индексатор. Пока файл открыт, Windows не
даёт его переименовать (`ERROR_SHARING_VIOLATION`).
"""

from __future__ import annotations

import http.client
import subprocess
import sys
import threading
import time
import urllib.request

import pytest
from PySide6.QtCore import QCoreApplication, Qt

from mediadl.watch import fragmented, local_copy, pinned_http

URL = "https://rooms.example.com:8443/media/комната/фильм.mp4"

# Чужая программа: открыла файл, сказала об этом, держит, пока не отпустят.
_HOLDER = r'''
import os
import sys
import time

path, held, release = sys.argv[1:4]
with open(path, "rb") as source:
    source.read(1)
    open(held, "w").close()
    while not os.path.exists(release):
        time.sleep(0.05)
'''


@pytest.mark.skipif(sys.platform != "win32", reason="запрет переименовать открытый файл — Windows")
def test_a_finished_room_clip_keeps_playing_while_another_program_holds_the_file(
    tmp_path, settings, monkeypatch
):
    """CF4-3. Ключевое требование: перенос докачанной копии, которому мешает чужая программа, не обрывает просмотр.

    Что видит человек. Он смотрит фильм комнаты, пока тот докачивается.
    Последний фрагмент лёг на диск — и антивирус (или резервное
    копирование) открывает новый большой файл на проверку больше чем на
    секунду. Видео обрывается, приложение говорит «Приложению запрещено
    сохранять файлы в выбранную папку», а комната получает «не скачал».
    Хотя все байты ролика лежат на диске и проигрыватель только что их
    читал.

    Причина. `watch/fragmented.py:417-428` (`ChunkStore.publish`): перенос
    подложки в копию повторяется 20 раз по 50 мс; не вышло — отказ
    `output_error`. `watch/local_copy.py:661-680` (`_take_from_room`)
    понимает любой отказ как провал загрузки: закрывает `FragmentedMedia`
    вместе с шлюзом, из которого читает проигрыватель, и шлёт `failed`.
    Срок здесь решает судьбу целого, уже скачанного ролика: то, что чужая
    программа не отпустила файл за секунду, — не повод бросать копию,
    которая лежит на диске целиком (CF3-5 закрыл ровно это для своих
    чтений, а последствие отказа осталось прежним).
    """
    QCoreApplication.instance() or QCoreApplication([])
    body = bytes(range(256)) * 64
    remote = pinned_http.RemoteFile(size=len(body), etag='"clip-v1"', content_type="video/mp4")
    monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote)

    def read_range(_url, _pin, start, end, **_kwargs):
        return body[start:end + 1]

    monkeypatch.setattr(pinned_http, "read_range", read_range)

    held, release = tmp_path / "чужая-держит", tmp_path / "чужая-отпусти"
    holders: list[subprocess.Popen] = []
    holding = threading.Event()
    original_publish = fragmented.ChunkStore.publish

    def publish_while_held(store, target):
        """Последний фрагмент на диске — и чужая программа открывает новый файл."""
        holders.append(subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(store.data), str(held), str(release)]
        ))
        deadline = time.monotonic() + 60
        while not held.exists():
            if holders[-1].poll() is not None or time.monotonic() > deadline:
                raise AssertionError("чужая программа не открыла файл")
            time.sleep(0.02)
        holding.set()
        return original_publish(store, target)

    monkeypatch.setattr(fragmented.ChunkStore, "publish", publish_while_held)

    signals = local_copy._FetchSignals()
    failed: list[str] = []
    attached: list[fragmented.FragmentedMedia] = []
    direct = Qt.ConnectionType.DirectConnection
    signals.failed.connect(failed.append, direct)
    signals.attached.connect(lambda media, _title: attached.append(media), direct)
    task = local_copy._FetchTask(
        URL, tmp_path / "копия", settings, None, signals, threading.Event(), "",
    )
    worker = threading.Thread(target=task.run, name="room-copy")
    worker.start()
    served: bytes | str = ""
    try:
        assert holding.wait(60), "загрузка не дошла до переноса копии"
        assert attached, "проигрывателю не дали адрес ролика"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            # Проигрыватель читает ролик, пока чужая программа держит файл.
            with opener.open(attached[0].playback_url, timeout=60) as answer:
                served = answer.read()
        except (OSError, http.client.HTTPException) as error:
            served = f"шлюз проигрывателя не отдал ролик: {error!r}"
    finally:
        release.write_bytes(b"")
        for holder in holders:
            holder.wait(timeout=60)
        worker.join(timeout=120)

    assert not failed and served == body, (
        "ролик комнаты докачан целиком; чужая программа больше секунды держала новый файл — "
        f"и просмотр оборвался. Человеку сказано: {failed!r}; проигрыватель получил "
        f"{served if isinstance(served, str) else f'{len(served)} байт из {len(body)}'}"
    )
