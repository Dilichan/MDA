"""Исправления финального критика 1: комнаты на ПК.

Контроллер — настоящий `WatchController` с настоящими `RoomClient`,
`WatchSession` и `LocalCopy`; поддельные только процесс проигрывателя
(договор `test_watch_controller_lifecycle.FakeProcess`) и сеть до VPS:
`pinned_http.probe_file`/`read_range`/`read_json` и вопрос
`ServerLoad.check` той же подписи, что у настоящего.
"""

from __future__ import annotations

import inspect
import threading
import time

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QObject, Qt

from mediadl.config.settings import ServerEntry
from mediadl.watch import local_copy, pinned_http, protocol, server_load
from tests.unit.test_round8_cowatch import (
    controller_with_real_copies,
    enter_empty_room_as_host,
    feed,
)

SERVER = "wss://room.example.com:8443/watch/ws"
OWN_URL = (
    "https://room.example.com:8443/watch/media/ACD-EFG/"
    "0123456789abcdef0123456789abcdef/serial.mp4"
)
OTHER_URL = (
    "https://room.example.com:8443/watch/media/ACD-EFG/"
    "fedcba9876543210fedcba9876543210/other.mp4"
)


def _source(controller, url: str) -> None:
    """Комната сама включила ролик (Protocol 14): кадр SOURCE от сервера."""
    feed(
        controller,
        protocol.SOURCE,
        kind=protocol.ITEM_PERSONAL,
        url=url,
        title="Серия",
        revision=1,
        playback={
            "position": 0.0, "paused": True, "at_ms": int(time.time() * 1000),
            "intent": 1, "pending": True, "auto_resume": False,
        },
    )


# ============================================== B4: выход из приложения


def test_quitting_from_a_room_asks_no_server_about_space(monkeypatch, settings, qtbot):
    """Ключевое требование: выход из приложения не опрашивает сохранённые серверы.

    Что видит человек: сидит в комнате на своём сервере, в списке ещё два
    сервера друзей; закрывает MDA — и приложение на выходе запускает по
    вопросу о месте каждому серверу (до 15 секунд на молчащий), а таймер
    обнаружения комнат продолжает тикать у уходящего контроллера. Выход
    из комнаты при закрытии (`RoomClient.close` → `roomChanged` →
    `_on_room_changed`) звал `refreshServerLoad`. Где правка:
    `WatchController.shutdown` и `refreshServerLoad` (`_closing`).
    """
    asked: list[tuple[str, str, str, str, str]] = []

    def check(
        _self,
        server_id: str,
        server_url: str,
        fingerprint: str,
        token: str = "",
        room_code: str = "",
    ) -> None:
        asked.append((server_id, server_url, fingerprint, token, room_code))

    real = list(inspect.signature(server_load.ServerLoad.check).parameters.values())
    fake = list(inspect.signature(check).parameters.values())
    assert [(p.name, p.kind, p.default) for p in fake[1:]] == [
        (p.name, p.kind, p.default) for p in real[1:]
    ], "заглушка разошлась с подписью настоящего ServerLoad.check"
    monkeypatch.setattr(server_load.ServerLoad, "check", check)

    # Серверы сохранены с прошлого раза: обнаружение комнат идёт с запуска.
    for name, url in (
        ("мой", SERVER),
        ("друга", "wss://203.0.113.7:8443/watch/ws"),
        ("второго друга", "wss://198.51.100.9:8443/watch/ws"),
    ):
        settings.watch.servers.append(ServerEntry(id=name, name=name, url=url))
    settings.watch.current_server = "мой"

    controller = controller_with_real_copies(monkeypatch, settings)
    controller._room._server_url = SERVER
    try:
        qtbot.waitUntil(lambda: len(asked) >= 3, timeout=3000)
        assert controller._room_discovery.isActive(), "обнаружение комнат шло, пока приложение открыто"
        enter_empty_room_as_host(controller)
        assert controller._room.in_room
        qtbot.wait(50)
        asked.clear()
    except BaseException:
        controller.shutdown()
        raise

    controller.shutdown()
    qtbot.wait(300)

    assert asked == [], (
        f"выход из приложения опросил серверы о месте ({len(asked)} вопросов): {asked}"
    )
    assert not controller._room_discovery.isActive(), (
        "таймер обнаружения комнат продолжает работать после выхода"
    )


# ============================================== B5: ответ о месте сервера


HEALTH = {"version": protocol.PROTOCOL_VERSION, "peers": 2, "rooms": 1}


def test_an_answer_arriving_after_the_app_closed_does_not_throw(monkeypatch, qapp, qtbot):
    """Ключевое требование: ответ сервера после закрытия приложения не роняет рабочий поток.

    Что видит человек: закрыл MDA, пока сервер друга отвечал на вопрос о
    месте (до 15 секунд), — и в журнал падает трассировка, а выход
    задерживается. Контроллер вместе со своим `ServerLoad` удалён, пул
    ждёт рабочий поток, а тот звал методы удалённого объекта:
    `RuntimeError: Signal source has been deleted`. Где правка:
    `watch/server_load.py` — ответ уходит через `_AskSignals` очередью Qt.
    """
    asked = threading.Event()
    release = threading.Event()

    def read_json(_url, _pin, *, timeout, headers=None, stopped=None):
        asked.set()
        release.wait(10)
        return dict(HEALTH)

    monkeypatch.setattr(pinned_http, "read_json", read_json)

    worker_errors: list[BaseException] = []
    done = threading.Event()
    real_run = server_load._Ask.run

    def run(self) -> None:
        try:
            real_run(self)
        except BaseException as error:  # что вылетело бы из рабочего потока
            worker_errors.append(error)
        finally:
            done.set()

    monkeypatch.setattr(server_load._Ask, "run", run)

    owner = QObject()  # контроллер, которому принадлежит ServerLoad
    load = server_load.ServerLoad(owner)
    delivered: list[str] = []
    load.spaceKnown.connect(lambda *args: delivered.append(args[0]))
    load.unreachable.connect(lambda *args: delivered.append(args[0]))
    load.check("друга", "wss://203.0.113.7:8443/watch/ws", "")
    assert asked.wait(5), "вопрос серверу так и не ушёл"

    # Сервер отвечает, когда приложение уже закрывается.
    threading.Timer(0.3, release.set).start()
    shiboken6.delete(owner)
    assert done.wait(10), "рабочий поток не закончил вопрос"
    # Очередь Qt разбирается дальше, как в уходящем приложении: доставка
    # удалённому объекту здесь бросила бы исключение уже в потоке интерфейса
    # (его ловит pytest-qt через qtbot).
    for _ in range(5):
        QCoreApplication.processEvents()
    qtbot.wait(50)

    assert worker_errors == [], (
        "ответ уже удалённому ServerLoad бросил исключение в рабочем потоке: "
        f"{worker_errors!r}"
    )
    assert delivered == [], "ответ доставлен объекту, которого уже нет"


def test_the_answer_is_handled_in_the_thread_that_owns_server_load(monkeypatch, qapp, qtbot):
    """Ключевое требование: занятые и отложенные вопросы меняет только поток владельца.

    `_busy` и `_pending` — обычные множество и словарь без замка. Ответ,
    обработанный в рабочем потоке пула, меняет их наперегонки с `check`
    из потока интерфейса: повторный вопрос теряется или уходит дважды, и
    карточка сервера застревает на «нет связи». Где правка:
    `watch/server_load.py`.
    """
    monkeypatch.setattr(pinned_http, "read_json", lambda *_a, **_k: dict(HEALTH))
    load = server_load.ServerLoad()
    seen: list[threading.Thread] = []
    load.spaceKnown.connect(
        lambda *_args: seen.append(threading.current_thread()),
        Qt.ConnectionType.DirectConnection,
    )

    load.check("друга", "wss://203.0.113.7:8443/watch/ws", "")
    assert load._pool.waitForDone(5000), "вопрос не закончился"

    # Рабочий поток закончил, а поток владельца очередь Qt ещё не разбирал.
    assert "друга" in load._busy, (
        "ответ обработан в рабочем потоке пула: вопрос снят с занятых "
        "раньше, чем до него дошёл поток владельца"
    )
    assert seen == []

    qtbot.waitUntil(lambda: bool(seen), timeout=3000)
    assert seen == [threading.main_thread()], (
        f"ответ о месте разобран не в потоке владельца: {seen}"
    )
    assert "друга" not in load._busy


# ============================================== B10: свой ролик после отправки


class _Network:
    """Сервер комнаты за медленным каналом: фрагмент идёт долго, но идёт."""

    def __init__(self) -> None:
        self.chunk = protocol.MEDIA_FRAGMENT_BYTES
        self.probed: list[str] = []
        self.requests: list[tuple[str, int]] = []
        self.cancelled: list[tuple[str, int]] = []
        self.gate = threading.Event()
        self._lock = threading.Lock()

    def probe(self, url: str, _fingerprint: str, *, stopped=None) -> pinned_http.RemoteFile:
        with self._lock:
            self.probed.append(url)
        return pinned_http.RemoteFile(
            size=4 * self.chunk, etag=f'"{url[-12:]}"', content_type="video/mp4"
        )

    def read_range(self, url, _fingerprint, start, end, *, stopped=None, **_kwargs):
        with self._lock:
            self.requests.append((url, start))
        while not self.gate.wait(0.05):
            if stopped is not None and stopped():
                with self._lock:
                    self.cancelled.append((url, start))
                raise pinned_http.Stopped
        return b"\0" * (end - start + 1)

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(pinned_http, "probe_file", self.probe)
        monkeypatch.setattr(pinned_http, "read_range", self.read_range)

    def made_after(self, mark: int, url: str) -> list[int]:
        with self._lock:
            return [start for got, start in self.requests[mark:] if got == url]


@pytest.fixture
def host_in_room(monkeypatch, settings):
    network = _Network()
    network.install(monkeypatch)
    controller = controller_with_real_copies(monkeypatch, settings)
    controller._room._server_url = SERVER
    enter_empty_room_as_host(controller)
    prepared = local_copy.copies_root().parent / "prepared" / "serial.mp4"
    prepared.parent.mkdir(parents=True, exist_ok=True)
    prepared.write_bytes(b"\0" * (64 * 1024))
    try:
        yield controller, network, prepared
    finally:
        network.gate.set()
        controller._copy.cancel()
        controller._copy.release()
        controller.shutdown()


def test_publishing_with_nothing_downloading_starts_no_download(host_in_room, qtbot):
    """Ключевое требование: отправка ролика сама по себе загрузку не начинает.

    Комната ещё ничего не включила — качать нечего. Начатая заново
    «загрузка» после каждой отправки (а в папке их десятки) открывала бы
    человеку его собственный ролик посреди чужого и докладывала комнате
    загрузку, которой нет. Где правка: `WatchController._on_published`.
    """
    controller, network, prepared = host_in_room

    from tests.unit.test_personal_publication_ownership import publish_prepared

    publish_prepared(controller, prepared, OWN_URL, "Серия", ours=True)
    qtbot.wait(300)

    assert local_copy.find_copy(OWN_URL) is not None, "отправленный файл лёг копией"
    assert not controller._downloading, "после отправки началась загрузка, которой никто не просил"
    assert controller._pending_url == ""
    assert controller._copy.path == "", "проигрывателю отдан ролик, который комната не включала"
    assert network.probed == [] and network.requests == []


def test_publishing_does_not_restart_the_download_of_another_clip(host_in_room, qtbot):
    """Ключевое требование: отправка своего ролика не трогает загрузку чужого.

    Что видит человек: комната смотрит серию друга, он качает её; в это
    время его собственный ролик доехал до сервера. Загрузка серии друга
    не должна начаться заново или переключиться на его ролик. Где правка:
    `WatchController._on_published`.
    """
    controller, network, prepared = host_in_room
    _source(controller, OTHER_URL)
    qtbot.waitUntil(lambda: bool(network.requests), timeout=3000)
    qtbot.wait(200)
    mark = len(network.requests)

    from tests.unit.test_personal_publication_ownership import publish_prepared

    publish_prepared(controller, prepared, OWN_URL, "Серия", ours=True)
    qtbot.wait(400)

    assert controller._downloading and controller._pending_url == OTHER_URL, (
        "загрузка ролика, который включила комната, подменена или остановлена"
    )
    assert network.cancelled == [], (
        f"загрузку серии друга оборвали ради своего отправленного ролика: {network.cancelled}"
    )
    assert network.probed == [OTHER_URL], (
        f"загрузка серии друга начата заново: {network.probed}"
    )
    assert network.made_after(mark, OWN_URL) == []


def test_own_clip_picked_by_the_room_is_not_fetched_back_from_the_server(
    host_in_room, qtbot
):
    """Ключевое требование: свой ролик, включённый комнатой, владелец не качает с VPS.

    Что видит человек: отправил серию на 1,3 ГБ, комната сразу включила
    её (сервер рассылает SOURCE раньше, чем отвечает на загрузку), и
    полоса загрузки ползёт с нуля — он качает с сервера свой же файл.
    После того как копия сохранена, с сервера не должно уйти ни одного
    нового запроса фрагмента, а начатая загрузка — оборваться. Где правка:
    `WatchController._on_published`.
    """
    controller, network, prepared = host_in_room
    _source(controller, OWN_URL)
    qtbot.waitUntil(lambda: bool(network.requests), timeout=3000)
    qtbot.wait(200)
    mark = len(network.requests)

    from tests.unit.test_personal_publication_ownership import publish_prepared

    publish_prepared(controller, prepared, OWN_URL, "Серия", ours=True)
    kept = local_copy.find_copy(OWN_URL)
    assert kept is not None, "отправленный файл лёг копией"
    # Оборванный запрос успевает заметить отмену (он проверяет её каждые
    # 50 мс), и только потом канал оживает: живая загрузка пошла бы дальше.
    qtbot.wait(200)
    network.gate.set()
    qtbot.wait(600)

    assert network.made_after(mark, OWN_URL) == [], (
        "после сохранения копии с сервера снова запрошены фрагменты своего ролика: "
        f"{network.made_after(mark, OWN_URL)}"
    )
    assert any(url == OWN_URL for url, _start in network.cancelled), (
        "начатая загрузка своего ролика с сервера не оборвана"
    )
    assert controller._copy.path == str(kept.file), (
        f"проигрыватель ждёт {controller._copy.path or 'загрузку'!r}, "
        "а готовый файл лежит копией на диске"
    )
