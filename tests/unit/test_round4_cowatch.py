"""Совместный просмотр глазами приложения: поломки четвёртого взлома.

Настоящие ``RoomClient`` и ``WatchSession``: кадры сервера подаются в разбор
клиента теми же строками, что пришли бы по сокету (обвязка из
``test_room_barrier_breaks``). Заглушки — процесс проигрывателя и копия
ролика, с договором настоящих; где договора копии мало, копия настоящая
(`LocalCopy` с настоящим шлюзом), а подменена только сеть до сервера.
Каждая проверка описывает то, что видел человек; на коде до исправления она падала.
"""

from __future__ import annotations

import http.client
import threading
import time
from urllib.parse import urlsplit

from PySide6.QtCore import QCoreApplication

from mediadl.ui.controllers import watch_controller as controller_module
from mediadl.watch import local_copy, pinned_http, protocol
from mediadl.watch.waiting import STALL_LIMIT_SEC
from tests.unit import test_room_barrier_breaks as barrier_module
from tests.unit.test_room_barrier_breaks import (
    BORYA,
    ME,
    URL,
    FaithfulCopy,
    enter_room,
    feed,
    member,
    now_ms,
    playback,
    wired_controller,
)
from tests.unit.test_watch_controller_lifecycle import FakeProcess

FRAGMENT = protocol.MEDIA_FRAGMENT_BYTES


# --------------------------------------------------------------- подписи участников


class TestAReadyWindowIsNotCalledNotStarted:
    def test_a_participant_whose_window_is_ready_is_not_shown_as_not_downloading(
        self, monkeypatch, settings
    ):
        """Ключевое требование: у того, чьё окно готово, подпись не «ещё не качает».

        Сценарий: комната смотрит фильм с сервера, у Бори частичная копия —
        окно у позиции комнаты на диске, остальное докачивается в фоне.
        Его приложение докладывает `playable` (протокол 13), и это
        состояние держится весь фильм, пока файл не докачается целиком.

        `WatchController._member_status` (watch_controller.py:361-389) знает
        только `ready`, `failed` и `running`; `playable` проваливается в
        ветку «ещё не начинал» и получает «ещё не качает». Весь вечер в
        списке участников у Бори — человека, который уже смотрит, — стоит
        «ещё не качает», хозяин ищет, почему тот «не качает».
        """
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
             **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
        feed(
            controller,
            protocol.PEERS_STATE,
            server_ms=now_ms(),
            peers=[
                {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_READY,
                 "downloadShare": 1.0},
                {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_PLAYABLE,
                 "downloadShare": 0.30, "downloadSpeed": 2_000_000, "bufferIntent": 5},
            ],
        )

        borya = next(row for row in controller.members if row["id"] == BORYA)
        assert borya["statusText"] not in {"ещё не качает", "ждёт ролик"}, (
            f"у Бори окно готово и он смотрит (`playable`, скачано 30 %), а в списке "
            f"участников написано «{borya['statusText']}»"
        )
        controller.shutdown()


# ------------------------------------------------ вставший не держит окна остальных


class SizedCopy(FaithfulCopy):
    """Копия, у которой окно считается формулой протокола, — как у `LocalCopy`.

    Настоящая копия ставит окно `protocol.buffer_target_bytes` по самой
    медленной скорости барьера (`LocalCopy._apply_target`) и готова, когда
    всё окно на диске; готовность меняется сразу при установке окна и
    приходит сигналом `playableChanged` (local_copy.py:873-890). На диске —
    первые ``ON_DISK`` байт ролика: окно у начала фильма под быструю
    скорость там помещается, под медленную — нет.
    """

    TOTAL = 4_000_000_000
    DURATION = 3600.0
    ON_DISK = 256 * 1024 * 1024
    OWN_SPEED = 2_000_000

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.window_at = 0.0

    def _recompute(self) -> None:
        wanted = protocol.buffer_target_bytes(
            self.TOTAL, self.duration, self.slowest, position_seconds=self.window_at
        )
        start, end = protocol.buffer_window(self.window_at, self.duration, self.TOTAL, wanted)
        ready = start == 0 and end <= self.ON_DISK
        if ready != self.playable:
            self.playable = ready
            self.playableChanged.emit(ready)

    def set_buffer_policy(self, speed: int, duration: float, intent: int) -> None:
        super().set_buffer_policy(speed, duration, intent)
        self._recompute()

    def prioritize(self, position: float, duration: float, intent: int) -> None:
        super().prioritize(position, duration, intent)
        self.window_at = float(position)
        self._recompute()


class TestAStalledViewerDoesNotHoldTheWindowsOfOthers:
    @staticmethod
    def peers(me_share: float) -> list[dict]:
        """Сводка сервера: ждут обоих, у Бори доля стоит, у хозяина растёт."""
        return [
            {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_RUNNING,
             "downloadShare": me_share, "downloadSpeed": SizedCopy.OWN_SPEED,
             "awaited": True},
            {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
             "downloadShare": 0.05, "downloadSpeed": 60_000, "awaited": True},
        ]

    def test_a_stalled_viewer_is_let_go_although_the_window_was_sized_for_him(
        self, monkeypatch, settings
    ):
        """Ключевое требование: вставший участник не держит комнату дольше полутора минут.

        Сценарий: хозяин (быстрый интернет, частичная копия) и Боря
        (медленный, 60 КБ/с) ждут старта фильма. У Бори загрузка встаёт
        совсем: связь с сервером роликов оборвалась, а комната на связи —
        его доля не двигается. Через полторы минуты приложение хозяина
        должно сказать серверу «не ждать» (`WaitList.release_due`) — ради
        этого случая правило и писалось.

        Но окно хозяина считается по самому медленному из ждущих
        (`WatchController._slowest_buffer_speed`, watch_controller.py:1662-
        1686) — по Боре: при его 60 КБ/с окно — почти весь фильм, на диске
        его нет, и хозяин сам остаётся «качает» и в ожидании сервера. А
        «не ждать» уходит, только когда ждут одних вставших
        (waiting.py:63-71), хозяин же не встал — его доля растёт. Круг:
        Борю не отпускают, пока хозяин не скачает окно под скорость Бори,
        то есть почти весь фильм. Комната стоит полчаса вместо полутора
        минут; с нулевой скоростью Бори (он не получил ни байта) окно
        хозяина не бывает готово вовсе, пока фильм не докачан целиком.
        """
        clock = [1000.0]
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(barrier_module, "FaithfulCopy", SizedCopy)
        controller, wire, reports = wired_controller(monkeypatch, settings)
        copy = controller._copy
        assert isinstance(copy, SizedCopy)
        enter_room(controller, me_host=True, position=0.0, intent=5,
                   members=self.peers(0.02))

        # Начало фильма на диске, плеер открыл локальный адрес и узнал длительность.
        copy.path = "http://127.0.0.1:1/token/media"
        copy.download_map = type(copy.download_map)(
            total=SizedCopy.TOTAL, downloaded=SizedCopy.ON_DISK, speed=SizedCopy.OWN_SPEED,
            ranges=((0, SizedCopy.ON_DISK),), target=(0, SizedCopy.ON_DISK), complete=False,
        )
        copy.ready.emit(copy.path, "Фильм")
        process = FakeProcess.instances[-1]
        process.duration = SizedCopy.DURATION
        process.stateChanged.emit()

        share = 0.064
        start = len(reports)
        # Две минуты: раз в десять секунд сводка сервера, снимок копии и часы ожидания.
        for _ in range(int((STALL_LIMIT_SEC + 30) // 10)):
            clock[0] += 10.0
            share += 0.005
            feed(controller, protocol.PEERS_STATE, server_ms=now_ms(), peers=self.peers(share))
            copy.progress.emit(share, float(SizedCopy.OWN_SPEED), 1000.0)
            controller._refresh_waiting()

        released = [frame for frame in wire if frame["t"] == protocol.BUFFER_OVERRIDE]
        ready = [state for state, details in reports[start:]
                 if state == protocol.DOWNLOAD_PLAYABLE and details["intent"] == 5]
        assert released or ready, (
            f"доля Бори стоит {STALL_LIMIT_SEC + 30:.0f} с, а хозяин его не отпустил и сам "
            f"не объявил окно: окно считается по скорости {copy.slowest} Б/с — вставшего "
            f"Бори; комната ждёт, пока хозяин скачает почти весь фильм"
        )
        controller.shutdown()


# ------------------------------------ потерянное «не ждать» после короткого обрыва


class TestAnOverrideLostInAShortOutageIsRepeated:
    @staticmethod
    def me_ready() -> dict:
        return {**member(ME, "Я", host=True), "download": protocol.DOWNLOAD_READY,
                "downloadShare": 1.0}

    @staticmethod
    def borya_stuck() -> dict:
        return {**member(BORYA, "Боря"), "download": protocol.DOWNLOAD_RUNNING,
                "downloadShare": 0.30, "downloadSpeed": 50_000, "awaited": True}

    def test_an_override_lost_in_a_blink_of_the_connection_is_sent_again(
        self, monkeypatch, settings
    ):
        """Ключевое требование: «не ждать», пропавшее с обрывом, уходит снова и после короткого обрыва.

        Сценарий: доля Бори стоит полторы минуты, приложение хозяина пишет
        «Больше не ждём Боря» и шлёт серверу «не ждать» — в соединение,
        которое как раз умирает (ноутбук перескочил на другую точку Wi-Fi).
        Кадр пропадает. Клиент переподключается по resume-токену через
        секунду (`RECONNECT_BASE_MS`, room_client.py:41) — вся пауза
        короче двух секунд. Сервер по-прежнему ждёт Борю.

        Третий взлом научил хозяина повторять пропавшее «не ждать»
        (`WaitList.restart_clocks` чистит `_released`), но о возврате связи
        приложение узнаёт только по таймеру ожидания: `_refresh_waiting`
        ставит `_waited_offline`, лишь если сработал во время обрыва
        (watch_controller.py:455-458), а тикает он раз в две секунды
        (`WAIT_WATCH_INTERVAL_MS`). Обрыв в полторы секунды таймер чаще
        всего не застаёт: связь «не пропадала», `restart_clocks` не зовут,
        Боря числится отпущенным, и второго «не ждать» нет. Комната стоит,
        хозяину сказано «больше не ждём». Гадание по времени вместо факта:
        о разрыве знает сам клиент (`connectionChanged`).
        """
        clock = [1000.0]
        monkeypatch.setattr(controller_module.time, "monotonic", lambda: clock[0])
        controller, wire, _reports = wired_controller(monkeypatch, settings)
        enter_room(controller, me_host=True, position=0.0, intent=5)
        controller._copy.finish("C:/temp/Фильм.mp4", "Фильм")
        feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
             peers=[self.me_ready(), self.borya_stuck()])
        clock[0] += STALL_LIMIT_SEC + 1
        controller._refresh_waiting()
        sent = [frame for frame in wire if frame["t"] == protocol.BUFFER_OVERRIDE]
        assert sent and sent[-1]["intent"] == 5, "исходно хозяин отпустил Борю"
        after = len(wire)

        # Кадр ушёл в умирающее соединение. Через полторы секунды — снова на
        # связи: таймер ожидания (раз в две секунды) в этот промежуток не попал.
        controller._room._on_disconnected()
        clock[0] += 1.5
        feed(controller, protocol.WELCOME, peer_id=ME, name="Я", server_ms=now_ms(),
             version=protocol.PROTOCOL_VERSION, upload_token="u" * 40,
             resume_token="s" * 40)
        feed(controller, protocol.ROOM, code="ACD-EFG", host=ME, private=False,
             members=[self.me_ready(), self.borya_stuck()],
             source={"kind": protocol.SOURCE_URL, "url": URL, "title": "Фильм",
                     "revision": 3},
             playback=playback(0.0, 5), queue=[], queue_revision=0)
        # Дальше таймер ожидания тикает как обычно, сервер шлёт сводки.
        for _ in range(5):
            clock[0] += 2.0
            feed(controller, protocol.PEERS_STATE, server_ms=now_ms(),
                 peers=[self.me_ready(), self.borya_stuck()])
            controller._refresh_waiting()

        again = [frame for frame in wire[after:] if frame["t"] == protocol.BUFFER_OVERRIDE]
        assert again, (
            "сервер после полуторасекундного обрыва всё ещё ждёт Борю у барьера 5, "
            "хозяину уже сказали «больше не ждём», а второе «не ждать» не ушло"
        )
        controller.shutdown()


# --------------------------------------------- отказ от ролика во время просмотра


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


def answers(address: str) -> bool:
    """Отвечает ли локальный адрес ролика — так, как его спросил бы mpv."""
    parts = urlsplit(address)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=2.0)
    try:
        connection.request("GET", parts.path, headers={"Range": "bytes=0-0"})
        return connection.getresponse().status == 206
    except OSError:
        return False
    finally:
        connection.close()


class TestNothingSavedIsNotCalledSaved:
    def test_a_failure_before_the_first_fragment_does_not_promise_a_resume(
        self, tmp_path, monkeypatch, settings
    ):
        """Ключевое требование: «Скачанное сохранено» говорится, только когда сохранено хоть что-то.

        Сценарий: комната включила фильм с сервера, у Бори на диске кончилось
        место — первый же фрагмент не записался (`ChunkStore.write` →
        `output_error`, «нет места»). Загрузка сдаётся сразу, и Боря читает:
        «…Скачанное сохранено — повтор продолжит с того же места».

        Сохранено ничего: ни одного фрагмента на диске нет. Слова выбирает
        `_FetchTask._give_up(kept=partial.exists())` (local_copy.py:609), а
        каталог докачки `ChunkStore` создаёт вместе с пустой картой ещё до
        первого байта — «сохранено» выходит всегда, когда удался пробный
        байт. Человек освобождает место, жмёт «Попробовать снова» и ждёт
        продолжения, а загрузка начинается с нуля.
        """
        import errno

        from mediadl.downloader.exceptions import output_error
        from mediadl.watch import fragmented

        QCoreApplication.instance() or QCoreApplication([])
        size = 8 * FRAGMENT
        monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))
        monkeypatch.setattr(
            pinned_http, "read_range",
            lambda _url, _pin, start, end, **_kwargs: b"\x00" * (end - start + 1),
        )

        def disk_full(store, _index, _payload):
            raise output_error(OSError(errno.ENOSPC, "No space left on device"), store.url)

        monkeypatch.setattr(fragmented.ChunkStore, "write", disk_full)
        copy = local_copy.LocalCopy(settings)
        told: list[str] = []
        copy.failed.connect(told.append)
        try:
            copy.fetch(URL, "")
            assert pump_until(lambda: bool(told), 10.0), "загрузка не сдалась"
        finally:
            copy.cancel()
            copy.release()
            copy._pool.waitForDone(5000)

        saved = sum(
            item.stat().st_size for item in (tmp_path / "partials").rglob("*.части")
        ) if (tmp_path / "partials").exists() else 0
        assert saved == 0, "исходно ни один фрагмент не записан"
        assert local_copy.KEPT_PARTIAL not in told[-1], (
            f"на диске ни байта ролика, а человеку сказано: «{told[-1]}»"
        )


class TestDecliningWhileWatchingClosesTheClip:
    def test_declining_while_watching_leaves_no_player_on_a_dead_address(
        self, tmp_path, monkeypatch, settings
    ):
        """Ключевое требование: «Не качать этот ролик» во время показа честно закрывает ролик.

        Отказ значит «этот ролик я не смотрю»: плеер выгружается вместе с
        загрузкой, а не остаётся на адресе закрытого шлюза.

        Сценарий: комната смотрит фильм с сервера. У Бори окно скачалось,
        плеер открыл локальный адрес шлюза и показывает фильм, а остальное
        докачивается в фоне — под картинкой висит полоса загрузки и кнопка
        «Не качать этот ролик» (WatchPage.qml:694-713, видна, пока
        `downloading`). Боре жалко трафика, он жмёт её.

        `cancelDownload` (watch_controller.py:2026-2044) зовёт
        `_stop_download` → `LocalCopy.cancel`/`release`: загрузка
        останавливается, а вместе с ней закрывается и шлюз, с которого
        плеер читает фильм (`FragmentedMedia.close`). Плеер при этом не
        выгружается и остаётся на адресе, который больше не отвечает:
        картинка идёт, пока хватает буфера mpv, и обрывается. Дальше mpv
        доходит до конца потока — у хозяина это `_on_playback_finished`,
        то есть пауза всей комнате или «Следующий» посреди фильма.
        """
        QCoreApplication.instance() or QCoreApplication([])
        size = 12 * FRAGMENT
        monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "partials")
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        monkeypatch.setattr(pinned_http, "probe_file", lambda _url, _pin, **_kwargs: remote(size))
        stop = threading.Event()

        def window_now_rest_slowly(_url, _pin, start, end, **_kwargs):
            # Начало и хвост приходят сразу, середина качается «в фоне» бесконечно.
            index = start // FRAGMENT
            if index in {0, 1, 2, 11}:
                return b"\x00" * (end - start + 1)
            stop.wait(15.0)
            raise pinned_http.Stopped

        monkeypatch.setattr(pinned_http, "read_range", window_now_rest_slowly)
        monkeypatch.setattr(barrier_module, "FaithfulCopy", local_copy.LocalCopy)
        controller, _wire, _reports = wired_controller(monkeypatch, settings)
        # Ролик лежит на сервере комнаты: его берут фрагментами, а не yt-dlp.
        controller._room._server_url = "wss://example.com/watch/ws"
        copy = controller._copy
        try:
            enter_room(controller, me_host=False, position=0.0, intent=5)
            feed(controller, protocol.PLAYBACK, action=protocol.PLAY, by="",
                 **playback(0.0, 5, pending=False, paused=False, auto_resume=False))
            assert pump_until(lambda: bool(FakeProcess.instances[-1].loaded), 10.0), (
                "окно не скачалось — плеер ничего не открыл"
            )
            process = FakeProcess.instances[-1]
            address = process.source
            assert address.startswith("http://127.0.0.1:"), f"плеер открыл не шлюз: {address}"
            assert answers(address), "исходно шлюз отдаёт фильм плееру"
            assert controller.downloading, "исходно фон ещё качается — кнопка отказа видна"

            controller.cancelDownload()
            pump_until(lambda: not answers(address), 3.0)

            still_playing_dead_address = process.source == address and not answers(address)
            assert not still_playing_dead_address, (
                f"после «Не качать этот ролик» плеер по-прежнему показывает {address}, "
                "а шлюз по этому адресу уже закрыт: фильм обрывается, как только кончится "
                "буфер mpv"
            )
            assert not process.ready_to_play, "от ролика отказались, а плеер его держит"
        finally:
            stop.set()
            controller.shutdown()
            copy._pool.waitForDone(5000)
