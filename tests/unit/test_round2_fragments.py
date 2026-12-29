"""Фрагментарная загрузка ролика комнаты: поломки второго взлома.

Каждая проверка описывает то, что видел человек; на коде до исправления
она падала.

Движок настоящий (`ChunkStore`, `ChunkScheduler`, `FragmentedMedia`,
`LocalCopy`); подменены только сеть (`pinned_http.probe_file`,
`read_range`) и, где сказано, скорость диска.
"""

from __future__ import annotations

import io
import pathlib
import threading
import time

from PySide6.QtCore import QCoreApplication

from mediadl.watch import fragmented, local_copy, pinned_http, protocol

URL = "https://example.com/media/ACDEFG/abc123/film.mp4"
FRAGMENT = protocol.MEDIA_FRAGMENT_BYTES


def remote(size: int) -> pinned_http.RemoteFile:
    return pinned_http.RemoteFile(size=size, etag='"e-1"', content_type="video/mp4")


def wait_until(condition, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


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


def reading(store: fragmented.ChunkStore, offset: int) -> threading.Thread:
    """Чтение проигрывателя через шлюз: ждёт фрагмент, пока тот не приедет."""

    def run() -> None:
        try:
            store.read(offset, 1024, io.BytesIO())
        except Exception:
            return

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def test_an_abandoned_read_does_not_hold_back_the_window_of_a_seek(tmp_path, monkeypatch):
    """Ключевое требование: после перемотки первым качается окно новой позиции.

    Сценарий: у Бори медленный канал, фильм идёт, mpv читает через шлюз
    10-ю минуту и ждёт недостающий фрагмент. Хозяин перематывает на 40-ю.
    mpv бросает прежнее соединение, но поток шлюза этого не замечает и
    ждёт свой фрагмент дальше (`ChunkStore.wait_for`), а сам фрагмент
    остаётся в голове очереди как «проигрыватель ждёт» (`_DEMAND`):
    `set_target` сохраняет такие записи при перестройке
    (fragmented.py:430), и `_demanded` их не забывает. Окно новой позиции —
    то, по которому сервер решит, что Борю дождались, — встаёт в очередь
    ЗА брошенным фрагментом. Каждая брошенная перемотка — ещё один
    фрагмент в 4 МиБ, который вся комната ждёт зря (на канале 1 МБ/с —
    четыре секунды за каждый).
    """
    monkeypatch.setattr(fragmented, "_WORKERS", 1)
    chunk = 64 * 1024
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(64 * chunk), chunk_size=chunk)
    for index in (0, 1, store.count - 1):   # начало и конец уже на диске
        store.write(index, b"\x00" * store.size_of(index))
    order: list[int] = []
    gate = threading.Event()

    def slow_channel(_url, _pin, start, end, **_kwargs):
        order.append(start // chunk)
        gate.wait(5.0)   # фрагменты стоят в канале, пока проверка не отпустит
        return b"\x00" * (end - start + 1)

    monkeypatch.setattr(pinned_http, "read_range", slow_channel)
    scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
    # Ролик на 6400 с: ровно 100 с на фрагмент.
    scheduler.set_target(0.0, 6400.0, 2 * chunk)
    scheduler.start()
    try:
        assert wait_until(lambda: order == [2]), f"фон не начался: {order}"
        # mpv смотрит 10-ю минуту и ждёт фрагмент 10.
        reading(store, 10 * chunk)
        assert wait_until(lambda: 10 in scheduler._demanded), "чтение проигрывателя не дошло"
        # Перемотка на 4000 с: окно — фрагменты 40 и 41; mpv читает уже там.
        scheduler.set_target(4000.0, 6400.0, 2 * chunk)
        reading(store, 40 * chunk)
        assert wait_until(lambda: 40 in scheduler._demanded), "новое чтение не дошло"
        gate.set()
        assert wait_until(lambda: {10, 41} <= set(order)), f"фрагменты не пришли: {order}"
    finally:
        gate.set()
        scheduler.stop()

    assert order.index(41) < order.index(10), (
        f"порядок загрузки после перемотки {order[1:6]}: брошенный фрагмент 10 "
        "прежней позиции качается раньше окна новой (41)"
    )


def test_the_window_after_a_seek_counts_only_what_is_left_to_watch(
    tmp_path, monkeypatch, settings
):
    """Ключевое требование: окно после перемотки не больше, чем нужно до конца ролика.

    Сценарий: самый медленный в комнате качает вдвое медленнее, чем идёт
    ролик (с учётом запаса в 25 %). Со старта окно — половина файла, и это
    честно: досмотреть до конца, не встав, иначе нельзя. Хозяин
    перематывает на середину. До конца осталась половина ролика, и для неё
    хватает четверти файла: B ≥ (S − p)·(1 − V/R). Но
    `protocol.buffer_target_bytes` не знает позиции (protocol.py:625-662)
    и снова заказывает S·(1 − V/R) — половину файла, то есть весь остаток
    до конца (`buffer_window` обрезает по концу). Вся комната после каждой
    перемотки во второй половине ждёт скачивания всего хвоста — вдвое
    дольше нужного.
    """
    QCoreApplication.instance() or QCoreApplication([])
    size = 100 * FRAGMENT
    duration = 4000.0
    media_rate = size / duration
    slowest = int(media_rate * 0.5 / protocol.BUFFER_SPEED_RESERVE)   # V·0,75 = R/2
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
        copy.prioritize(duration / 2, duration, 7)
        copy.set_buffer_policy(slowest, duration, 7)
        assert pump_until(lambda: copy.download_map.target[0] == size // 2, timeout=5.0), (
            f"окно не встало у середины: {copy.download_map.target}"
        )
        pump_until(lambda: False, timeout=0.2)
        start, end = copy.download_map.target
    finally:
        stop.set()
        copy.cancel()
        copy.release()
        copy._pool.waitForDone(5000)

    needed = (size - size // 2) * (1 - slowest * protocol.BUFFER_SPEED_RESERVE / media_rate)
    assert end - start <= needed + 2 * FRAGMENT, (
        f"после перемотки на середину окно {(end - start) // FRAGMENT} фрагментов, "
        f"а до конца ролика хватает {needed / FRAGMENT:.0f}: комната ждёт весь хвост"
    )


def test_a_seek_does_not_wait_for_the_player_reading_a_slow_disk(tmp_path, monkeypatch):
    """Ключевое требование: перемотка не ждёт, пока проигрыватель читает с диска.

    Сценарий: медленный диск (HDD ноутбука, антивирус проверяет файл на
    открытии), mpv читает через шлюз очередной фрагмент. `ChunkStore.read`
    открывает и читает подложку под общим замком хранилища
    (fragmented.py:255-260) — до 4 МиБ за раз. Хозяин жмёт перемотку:
    интерфейс зовёт `ChunkScheduler.set_target` (`LocalCopy._apply_target`),
    а тот берёт тот же замок (`completed_indices`). Окно приложения
    замирает на всё время чтения. Запись на диск первый взлом из-под замка
    уже вынес — чтение осталось. Правило проекта: интерфейс не ждёт
    дольше ~100 мс.
    """
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(8 * FRAGMENT))
    store.write(0, b"\x01" * FRAGMENT)
    scheduler = fragmented.ChunkScheduler(store, "", lambda: False, None, None)
    inside = threading.Event()
    real_open = pathlib.Path.open

    def slow_open(self, mode="r", *args, **kwargs):
        handle = real_open(self, mode, *args, **kwargs)
        if mode == "rb" and self == store.data and not inside.is_set():
            inside.set()
            time.sleep(1.5)
        return handle

    monkeypatch.setattr(pathlib.Path, "open", slow_open)
    reader = reading(store, 0)
    assert inside.wait(5.0), "чтение проигрывателя не началось"

    started = time.perf_counter()
    scheduler.set_target(600.0, 3600.0, 2 * FRAGMENT)
    waited = time.perf_counter() - started
    reader.join(5.0)
    scheduler.stop()

    assert waited < 0.3, f"перемотка ждала чтения проигрывателя {waited:.2f} с"


def test_a_read_follows_the_clip_that_moved_into_the_copy(tmp_path, monkeypatch):
    """Ключевое требование: чтение, совпавшее с переездом подложки в копию, отдаёт верные байты и не падает.

    Подложку читают без замка карты (шлюз проигрывателя, свой поток), а
    докачанный ролик переносит в каталог копии поток загрузки (`publish`).
    Чтение уже взяло путь подложки, но файл ещё не открыло — и тут перенос.
    Проигрыватель не должен получить «файл не найден» или чужие байты; на
    Windows открытый файл к тому же не переименовать.

    Договор после CF3-5 (коммит 3da3192): чтение учитывается (`_readers`) ДО
    открытия файла, а перенос ждёт, пока не закроется последнее учтённое
    чтение, и только потом переименовывает; новые чтения на время переноса
    ждут его. Поэтому прежнее изображение гонки — `publish` прямо из
    подменённого `Path.open` в том же потоке — стало невозможным: чтение уже
    учтено и не закончится, пока не вернётся `publish`, а `publish` ждёт
    конца этого чтения — самоблокировка навсегда, повесившая весь прогон.
    В приложении чтение и перенос всегда идут в разных потоках, так гонка
    здесь и изображена (переписано независимым агентом-тестировщиком).

    Путь: чтение взяло путь и стоит перед открытием → в другом потоке
    начинается перенос → перенос обязан ждать, не трогая файл → чтение
    открывает подложку и отдаёт верные байты → перенос завершается → новое
    чтение идёт уже из копии.
    """
    store = fragmented.ChunkStore(tmp_path / "part", URL, remote(FRAGMENT))
    payload = bytes(range(256)) * (FRAGMENT // 256)
    store.write(0, payload)
    old = store.data
    target = tmp_path / "copy" / "film.mp4"
    real_open = pathlib.Path.open
    real_replace = pathlib.Path.replace
    took_path = threading.Event()
    go_on = threading.Event()
    closed = threading.Event()
    opened: list[pathlib.Path] = []
    moves: list[bool] = []

    class WatchedFile:
        """Файл, открытый чтением: его закрытие — факт «чтение отпустило подложку»."""

        def __init__(self, file) -> None:
            self.file = file

        def __enter__(self):
            return self.file

        def __exit__(self, *_exc) -> bool:
            self.file.close()
            closed.set()
            return False

    def watched_open(self, mode="r", *args, **kwargs):
        if mode == "rb":
            opened.append(self)
            if self == old and not took_path.is_set():
                # Чтение уже взяло путь, файл ещё не открыт: окно гонки.
                took_path.set()
                go_on.wait(10)
                return WatchedFile(real_open(self, mode, *args, **kwargs))
        return real_open(self, mode, *args, **kwargs)

    def watched_replace(self, destination):
        if self == old:
            moves.append(closed.is_set())
        return real_replace(self, destination)

    monkeypatch.setattr(pathlib.Path, "open", watched_open)
    monkeypatch.setattr(pathlib.Path, "replace", watched_replace)

    sink = io.BytesIO()
    outcome: dict[str, object] = {}

    def player_read() -> None:
        try:
            store.read(1000, 64, sink)
        except Exception as error:  # проверке нужен любой отказ чтения, а не падение потока
            outcome["read"] = error

    def download_publish() -> None:
        try:
            outcome["published"] = store.publish(target)
        except Exception as error:
            outcome["publish"] = error

    reader = threading.Thread(target=player_read, daemon=True)
    reader.start()
    assert took_path.wait(10), "чтение не дошло до открытия подложки"
    mover = threading.Thread(target=download_publish, daemon=True)
    mover.start()
    # Перенос начался: либо уже ждёт учтённое чтение, либо (прежний код) переименовал.
    assert wait_until(lambda: moves or getattr(store, "_publishing", False)), "перенос не начался"
    moved_before_read = list(moves)
    go_on.set()
    reader.join(10)
    mover.join(10)

    assert not reader.is_alive() and not mover.is_alive(), "чтение и перенос ждут друг друга вечно"
    assert moved_before_read == [] and moves == [True], (
        "перенос в копию случился, пока чтение держало путь подложки: на Windows такое "
        f"переименование отказывает, а чтение теряет файл (переносы при открытом чтении: {moves})"
    )
    assert "read" not in outcome and sink.getvalue() == payload[1000:1064], (
        f"чтение, совпавшее с переносом, отдало {sink.getvalue()[:16]!r}… / {outcome.get('read')!r}"
    )
    assert outcome.get("published") == target and target.exists() and not old.exists(), (
        f"перенос не завершился: {outcome.get('publish')!r}"
    )

    opened.clear()
    after = io.BytesIO()
    store.read(4096, 32, after)
    assert after.getvalue() == payload[4096:4128] and opened == [target], (
        f"после переноса чтение открыло {opened}, а не копию {target}"
    )


def test_closing_the_room_clip_does_not_freeze_the_window(tmp_path, monkeypatch):
    """Ключевое требование: смена ролика и выход из комнаты не замораживают окно.

    Сценарий: хозяин включает следующий ролик или человек выходит из
    комнаты. Интерфейс закрывает загрузку прежнего (`LocalCopy.cancel` и
    `release` → `FragmentedMedia.close`, local_copy.py:894-896, 920-922) —
    в своём потоке. `close` зовёт `ThreadingHTTPServer.shutdown`
    (fragmented.py:783), а тот ждёт, пока цикл шлюза заметит флаг: цикл
    проверяет его раз в полсекунды (`serve_forever` с `poll_interval=0.5`).
    Окно приложения встаёт до полусекунды на каждой смене ролика.
    Правило проекта: интерфейс не ждёт дольше ~100 мс.
    """
    monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(8 * FRAGMENT))
    release = threading.Event()

    def silent(*_args, **_kwargs):
        release.wait(5.0)
        raise pinned_http.Stopped

    monkeypatch.setattr(pinned_http, "read_range", silent)
    worst = 0.0
    try:
        for attempt in range(3):
            media = fragmented.FragmentedMedia(
                URL, tmp_path / f"part{attempt}", "", stopped=lambda: False
            )
            media.start()
            time.sleep(0.05)   # шлюз уже в своём цикле ожидания
            started = time.perf_counter()
            media.close()
            worst = max(worst, time.perf_counter() - started)
    finally:
        release.set()

    assert worst < 0.15, f"закрытие ролика держало интерфейс {worst:.2f} с"
