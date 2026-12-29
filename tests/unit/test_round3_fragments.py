"""Фрагментарная загрузка ролика комнаты: поломки третьего взлома.

Движок настоящий (`ChunkStore`, `ChunkScheduler`); подменены только сеть
(`pinned_http.read_range`) и часы замера скорости. Каждая проверка
описывает то, что видел человек; на коде до исправления она падала.
"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import QCoreApplication

from mediadl.watch import fragmented, local_copy, pinned_http, protocol
from mediadl.watch.waiting import STALL_LIMIT_SEC, WaitList

URL = "https://example.com/media/ACDEFG/abc123/film.mp4"
FRAGMENT = protocol.MEDIA_FRAGMENT_BYTES


def remote(size: int) -> pinned_http.RemoteFile:
    return pinned_http.RemoteFile(size=size, etag='"e-1"', content_type="video/mp4")


def wait_until(condition, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class SteadyChannel:
    """Медленный, но ровный канал: байты идут без перерывов.

    Часы общие на оба потока загрузки и двигаются ровно на время, за
    которое канал отдал очередной кусок, — как у настоящей линии, где два
    параллельных диапазона делят одну полосу.
    """

    def __init__(self, rate: int, piece: int = 64 * 1024) -> None:
        self.rate = rate
        self.piece = piece
        self.now = 0.0
        self._lock = threading.Lock()
        self.stop = threading.Event()

    def clock(self) -> float:
        with self._lock:
            return self.now

    def read_range(self, _url, _pin, start, end, *, stopped=None, on_bytes=None, **_kwargs):
        length = end - start + 1
        got = 0
        while got < length:
            if self.stop.is_set() or (stopped is not None and stopped()):
                raise pinned_http.Stopped
            step = min(self.piece, length - got)
            with self._lock:
                self.now += step / self.rate
            if on_bytes is not None:
                on_bytes(step)
            got += step
            time.sleep(0.001)
        return b"\x00" * length


def test_a_slow_but_steady_download_is_not_taken_for_a_stalled_one(tmp_path, monkeypatch):
    """Ключевое требование: пока байты идут, доля в комнате растёт, и участник не «встал».

    Сценарий: у Бори мобильный интернет, около 60 КБ/с (полмегабита). Он
    качает ролик комнаты непрерывно, без единого обрыва. Приложение хозяина
    перестаёт ждать того, чья доля не сдвинулась за полторы минуты
    (`WaitList`, waiting.py:138): «Медленный интернет не наказывается: пока
    доля растёт хоть на процент, ждём сколько угодно».

    Но доля Бори считается только по ЗАКОНЧЕННЫМ фрагментам по 4 МиБ: снимок
    карты (`ChunkScheduler._notify`) уходит лишь по записи фрагмента или по
    смене окна, а пришедшие байты двигают один счётчик скорости
    (`_count_bytes`, fragmented.py:553) и снимка не дают. Два потока делят
    канал, и первые два фрагмента заканчиваются почти одновременно — через
    8 МиБ / 60 КБ/с ≈ 140 с. Всё это время доклад в комнату не уходит
    (`_report_download` шлёт по времени только при сдвиге доли), у хозяина
    доля Бори стоит, и через 90 с приложение пишет «Больше не ждём Боря:
    загрузка стоит на месте» и говорит серверу «не ждать» — человеку,
    который всё это время качал. Порог — около 93 КБ/с (8 МиБ за 90 с);
    """
    channel = SteadyChannel(rate=60_000)
    monkeypatch.setattr(fragmented, "_clock", channel.clock)
    monkeypatch.setattr(pinned_http, "read_range", channel.read_range)
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(40 * FRAGMENT))
    shares: list[tuple[float, float]] = []   # (часы, доля в снимке)

    def on_map(snapshot: fragmented.DownloadMap) -> None:
        shares.append((channel.clock(), snapshot.downloaded / snapshot.total))

    scheduler = fragmented.ChunkScheduler(store, "", lambda: False, on_map, None)
    scheduler.start()
    try:
        assert wait_until(lambda: channel.clock() >= STALL_LIMIT_SEC + 10.0), (
            f"канал не дошёл до {STALL_LIMIT_SEC + 10:.0f} с: {channel.clock():.0f} с"
        )
    finally:
        channel.stop.set()
        scheduler.stop()

    # Так видит Борю приложение хозяина: доля из последнего снимка, сверка
    # раз в две секунды (`WAIT_WATCH_INTERVAL_MS`).
    waiting = WaitList()
    given_up: list[str] = []
    moment = 0.0
    while moment <= STALL_LIMIT_SEC + 10.0:
        known = [share for at, share in shares if at <= moment]
        share = known[-1] if known else 0.0
        given_up += waiting.update(
            [{"id": "borya", "name": "Боря", "awaited": True, "downloadShare": share}],
            moment,
        )
        moment += 2.0

    delivered = int(channel.clock() * channel.rate)
    assert not given_up, (
        f"за {channel.clock():.0f} с канал ровно отдал {delivered // 1024} КиБ, а доля "
        f"в снимках ни разу не сдвинулась ({sorted({share for _at, share in shares})}); "
        f"хозяин объявил «Больше не ждём {given_up[0]}: загрузка стоит на месте»"
    )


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


def test_the_window_shrinks_when_the_slowest_viewer_is_gone(tmp_path, monkeypatch, settings):
    """Ключевое требование: окно считается по тем, кого комната ещё ждёт.

    Сценарий: в комнате Вера (быстрый интернет) и Боря (медленный). Окно
    барьера у всех считается по самому медленному (`_slowest_buffer_speed`),
    и у Веры оно — почти весь фильм: при скорости Бори иначе встанешь на
    середине. Боре надоедает, он жмёт «Не ждать меня» (или выходит из
    комнаты). Приложение Веры тут же зовёт `set_buffer_policy` уже с её
    собственной скоростью — окна в две секунды ей хватило бы.

    Но `LocalCopy.set_buffer_policy` принимает скорость только один раз на
    номер барьера (local_copy.py:840-844: меняется лишь с нуля на
    положительную). Окно остаётся посчитанным под Борю, которого больше нет:
    Вера качает четыре пятых фильма, а вся комната смотрит на «Ждём Веру ·
    скачано 12 %» минуты вместо секунд.
    Запрет задуман против позднего МЕДЛЕННОГО доклада, который двигал бы
    финиш бесконечно, — быстрый финиш только приближает.
    """
    QCoreApplication.instance() or QCoreApplication([])
    size = 100 * FRAGMENT
    duration = 4000.0
    media_rate = size / duration
    borya = int(media_rate * 0.2 / protocol.BUFFER_SPEED_RESERVE)   # V·0,75 = R/5
    vera = int(media_rate * 4)                                      # вчетверо быстрее ролика
    monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))
    stop = threading.Event()

    def silent(*_args, **_kwargs):
        stop.wait(10.0)
        raise pinned_http.Stopped

    monkeypatch.setattr(pinned_http, "read_range", silent)
    copy = local_copy.LocalCopy(settings)
    try:
        copy.fetch(URL, "")
        assert pump_until(lambda: copy._stream is not None, timeout=5.0), "ролик не подключился"
        copy.prioritize(0.0, duration, 5)
        copy.set_buffer_policy(borya, duration, 5)
        assert pump_until(
            lambda: copy.download_map.target[1] - copy.download_map.target[0] >= 60 * FRAGMENT,
            timeout=5.0,
        ), f"окно под Борю не встало: {copy.download_map.target}"

        # Боря отказался: самый медленный теперь сама Вера.
        copy.set_buffer_policy(vera, duration, 5)
        pump_until(lambda: False, timeout=0.3)
        start, end = copy.download_map.target
    finally:
        stop.set()
        copy.cancel()
        copy.release()
        copy._pool.waitForDone(5000)

    enough = protocol.buffer_target_bytes(size, duration, vera, position_seconds=0.0)
    assert end - start <= enough, (
        f"Бори в комнате нет, Вере хватает {enough // FRAGMENT} фрагментов, а окно "
        f"по-прежнему {(end - start) // FRAGMENT} фрагментов — посчитано под его скорость"
    )


def test_a_window_that_shrinks_on_disk_stays_ready(tmp_path, monkeypatch, settings):
    """Ключевое требование: сжавшееся окно, уже лежащее на диске, не бывает «не готово».

    Окно пересчитывают, когда самый медленный ушёл. Новое окно — часть
    прежнего, и оно уже скачано. Копия же сначала объявляла «не готово» и
    лишь потом спрашивала планировщик: «качает» на миг уходило серверу, и
    участник, по которому комната как раз собиралась стартовать, выпадал из
    барьера.
    """
    QCoreApplication.instance() or QCoreApplication([])
    size = 10 * FRAGMENT
    duration = 400.0
    media_rate = size / duration
    slow = int(media_rate * 0.25 / protocol.BUFFER_SPEED_RESERVE)   # окно — 8 фрагментов
    fast = int(media_rate * 4)
    monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
    monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))
    stop = threading.Event()

    def window_only(_url, _pin, start, end, **_kwargs):
        # Окно и хвост приходят сразу, девятый фрагмент — никогда.
        if start // FRAGMENT == 8:
            stop.wait(10.0)
            raise pinned_http.Stopped
        return b"\x00" * (end - start + 1)

    monkeypatch.setattr(pinned_http, "read_range", window_only)
    copy = local_copy.LocalCopy(settings)
    changes: list[bool] = []
    try:
        copy.fetch(URL, "")
        assert pump_until(lambda: copy._stream is not None, timeout=5.0), "ролик не подключился"
        copy.prioritize(0.0, duration, 5)
        copy.set_buffer_policy(slow, duration, 5)
        assert pump_until(lambda: copy.playable, timeout=20.0), "окно под медленного не скачалось"
        copy.playableChanged.connect(changes.append)

        copy.set_buffer_policy(fast, duration, 5)
        pump_until(lambda: False, timeout=0.3)
        still_ready = copy.playable
    finally:
        stop.set()
        copy.cancel()
        copy.release()
        copy._pool.waitForDone(5000)

    assert False not in changes, f"сжавшееся скачанное окно объявлялось «не готово»: {changes}"
    assert still_ready
