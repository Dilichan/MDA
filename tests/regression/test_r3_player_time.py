"""Финальный критик 3: проигрыватель — решения по времени вместо фактов.

Цепочка настоящая от кнопки до libmpv: `PlayerController` (страница
«Плеер») → `PlayerProcess` → настоящий обмен по петлевому TCP →
`PlayerHost` → `MpvPlayer`. Подменены только две вещи:

* дочерний процесс: `PlayerHost` поднимается в этом же процессе, а не
  отдельным `MDA.exe --player-host` — тот же код, тот же сокет;
* сама libmpv: заглушка повторяет её договор — `loadfile` асинхронен, файл
  открывается позже событием `FILE_LOADED` и `idle-active=no`, а команда
  `stop` обрывает открытие, и тогда файл не откроется вовсе. Окна у
  заглушки нет, поэтому поиск окна mpv ничего не находит (как и есть).
* на Linux — окно Qt дочернего процесса. Там проигрыватель работает только
  в `QGuiApplication` на платформе xcb (XWayland): окно создаёт Qt
  (`LinuxOverlayWindow(render=True)`), libmpv рисует в него через render
  API, а без xcb `PlayerHost` честно отказывает до создания mpv (коммит
  f0c97ca). Платформа xcb и окно подменены по этому договору; кадров
  заглушка окна не рисует — проверка о сроке открытия, не о выводе кадра.

Часы `MpvPlayer` сдвигаются на минуту вперёд — это медленный источник,
который открывается дольше минуты: файл на заснувшем сетевом диске или
NAS за Wi-Fi.
"""

from __future__ import annotations

import sys
import time
import types
from pathlib import Path
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QRect, Signal
from PySide6.QtGui import QGuiApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.watch import player as player_module
from mediadl.watch import player_channel
from mediadl.watch import player_host as host_module
from mediadl.watch import player_ipc as ipc
from mediadl.watch.player_proxy import PlayerProcess
from tests.unit.player_fakes import adoptable_child_end, equip_media
from tests.unit.test_watch_controller_lifecycle import FakeCopy, InstantLooker


class Libmpv:
    """libmpv по договору: асинхронное открытие, `stop` его обрывает."""

    handles: ClassVar[list[Libmpv]] = []

    def __init__(self, *_args, **_kwargs) -> None:
        self.alive = True
        self.numbers: dict[str, float] = {}
        self.flags: dict[str, bool] = {"pause": True, "idle-active": True}
        self.integers: dict[str, int] = {}
        self.texts: dict[str, str] = {}
        self.commands: list[tuple] = []
        self.pending_events: list[int] = []
        # Что mpv сейчас открывает. `stop` и новый `loadfile` заменяют его.
        self.opening = ""
        # Как у `MpvHandle`: библиотека и указатель mpv_handle. На Linux
        # `PlayerHost` отдаёт их окну для render API; после `close` указателя нет.
        self._library = object()
        self._handle: int | None = id(self)
        type(self).handles.append(self)

    def api_version(self):
        return 2, 5

    def number(self, name, default=0.0):
        return self.numbers.get(name, default)

    def flag(self, name, default=False):
        return self.flags.get(name, default)

    def integer(self, name, default=0):
        return self.integers.get(name, default)

    def text(self, name, default=""):
        return self.texts.get(name, default)

    def set_text(self, name, value):
        self.texts[name] = value

    def set_flag(self, name, value):
        self.flags[name] = value

    def set_number(self, name, value):
        if name in ("aid", "sid", "vid"):
            return
        self.numbers[name] = value

    def command(self, *arguments):
        self.commands.append(arguments)
        if arguments and arguments[0] == "loadfile":
            self.opening = str(arguments[1])
        elif arguments and arguments[0] in ("stop", "playlist-clear"):
            self.opening = ""
            self.flags["idle-active"] = True
        return True

    def events(self):
        events, self.pending_events = self.pending_events, []
        return events

    def close(self):
        self.alive = False
        self._handle = None

    def source_finally_opens(self) -> bool:
        """Медленный источник наконец открылся — если его ещё открывают."""
        if not self.opening:
            return False
        self.flags["idle-active"] = False
        self.numbers.update({"duration": 1500.0, "time-pos": 0.0})
        self.pending_events.append(player_module.MPV_EVENT_FILE_LOADED)
        return True


class XcbApplication:
    """Приложение дочернего процесса на Linux: `QGuiApplication` на платформе xcb.

    Настоящий `player_host.main` создаёт его с `QT_QPA_PLATFORM=xcb`, если
    есть XWayland/X11. Здесь `PlayerHost` живёт в процессе проверок с их
    offscreen-приложением, поэтому `PlayerHost` спрашивает платформу у этого.
    """

    def platformName(self) -> str:
        return "xcb"


class XcbCore:
    """`QCoreApplication` глазами `PlayerHost`: экземпляр приложения и выход из него.

    Дочерний процесс на выходе зовёт `quit()` или `exit(0)` своего приложения; здесь
    приложение общее с проверками, и гасить его нельзя.
    """

    application = XcbApplication()

    @staticmethod
    def instance() -> XcbApplication:
        return XcbCore.application

    @staticmethod
    def quit() -> None:
        return None

    @staticmethod
    def exit(_code: int = 0) -> None:
        return None


class XcbRenderWindow(QObject):
    """`LinuxOverlayWindow(render=True)` по договору, без вывода кадра.

    Окно принадлежит Qt; libmpv подключается к нему через render API
    (`attach_player(library, handle)` — отказ, если mpv уже закрыта), а
    отключается до закрытия mpv (`detach_player`) и окна (`shutdown`).
    Видимость, место, прозрачность и сквозные клики — команды самому окну.
    Подгонку растягивания рукой (`fit_resize`) окно получает от хоста, но
    человек окно не трогает, поэтому она не зовётся и сигналы окна здесь
    не испускаются.
    """

    userGeometryChanged = Signal()
    geometrySettled = Signal()
    fullScreenAsked = Signal()
    leaveFullScreenAsked = Signal()
    wheelTurned = Signal(int)
    frameReady = Signal()
    renderFailed = Signal(str)

    instances: ClassVar[list[XcbRenderWindow]] = []

    def __init__(
        self, title: str = "MDA", *, render: bool = False, fit_resize=None,
    ) -> None:
        super().__init__()
        assert render, "на Linux PlayerHost рисует через render API"
        self.title = title
        self.fit_resize = fit_resize
        self.visible = False
        self.attached = False
        self.closed = False
        # Как у настоящего: окно создано заранее с местом по умолчанию.
        self._geometry = QRect(100, 100, 640, 360)
        type(self).instances.append(self)

    def winId(self) -> int:
        return 0x3A00007

    def setVisible(self, visible: bool) -> None:
        self.visible = bool(visible)

    def sync_video_input(self) -> None:
        return None

    def set_requested_geometry(self, x: int, y: int, width: int, height: int) -> None:
        self._geometry = QRect(x, y, width, height)

    def geometry(self) -> QRect:
        return QRect(self._geometry)

    def screen(self):
        return QGuiApplication.primaryScreen()

    def set_click_through(self, enabled: bool) -> None:
        self.click_through = bool(enabled)

    def set_alpha(self, opacity: float) -> None:
        self.opacity = max(0.0, min(1.0, opacity))

    def attach_player(self, library, handle: int) -> None:
        if library is None or not handle:
            raise RuntimeError("Qt не подключил libmpv к окну проигрывателя")
        self.attached = True

    def detach_player(self) -> None:
        self.attached = False

    def shutdown(self) -> None:
        self.detach_player()
        self.closed = True


class InProcessPlayer(PlayerProcess):
    """`PlayerProcess`, чей «дочерний процесс» — `PlayerHost` здесь же."""

    hosts: ClassVar[list[host_module.PlayerHost]] = []

    def start(self) -> bool:
        self._stopping = False
        self._token = ipc.new_token()
        # The same private channel as a real start: the parent end is adopted
        # here, the child end by the in-process host.
        pair = player_channel.create_pair()
        descriptor = adoptable_child_end(pair.child)
        assert self._adopt_channel(pair.parent)
        equip_media(self, self._test_patch, authorise=False)
        type(self).hosts.append(host_module.PlayerHost(descriptor, self._token))
        self._startup_timer.start()
        return True


def _spin(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents()
    return predicate()


@pytest.fixture
def chain(monkeypatch, settings, qapp):
    Libmpv.handles.clear()
    InProcessPlayer.hosts.clear()
    monkeypatch.setattr(InProcessPlayer, "_test_patch", monkeypatch, raising=False)
    FakeCopy.instances.clear()
    shift = [0.0]
    monkeypatch.setattr(
        player_module, "time",
        types.SimpleNamespace(monotonic=lambda: time.monotonic() + shift[0], sleep=time.sleep),
    )
    monkeypatch.setattr(player_module, "MpvHandle", Libmpv)
    monkeypatch.setattr(host_module, "find_own_window", lambda: 0)
    XcbRenderWindow.instances.clear()
    if sys.platform.startswith("linux"):
        # Дочерний процесс Linux — QGuiApplication на xcb с окном Qt для
        # render API (см. описание модуля). Offscreen-приложение проверок
        # `PlayerHost` честно отверг бы до mpv: «требует X11/XWayland».
        monkeypatch.setattr(host_module, "QCoreApplication", XcbCore)
        monkeypatch.setattr(host_module, "QGuiApplication", XcbApplication)
        monkeypatch.setattr(host_module, "LinuxOverlayWindow", XcbRenderWindow)
    else:
        # Здесь PlayerHost живёт в процессе теста с QApplication/offscreen, а
        # настоящий дочерний процесс создаёт свой QGuiApplication. Эта проверка
        # касается таймаута открытия fake mpv, не доступности окна XWayland.
        monkeypatch.setattr(host_module, "QGuiApplication", type(None))
        # Дочерний процесс на выходе зовёт quit() или exit(0) своего приложения; здесь оно
        # общее с проверками, и гасить его нельзя.
        monkeypatch.setattr(host_module.QCoreApplication, "quit", staticmethod(lambda: None))
        monkeypatch.setattr(
            host_module.QCoreApplication, "exit", staticmethod(lambda _code=0: None)
        )
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", InProcessPlayer)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    controller = PlayerController(settings, CookieService(settings), object())
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    yield controller, shift
    controller.shutdown()
    for host in InProcessPlayer.hosts:
        # PlayerHost normally dies with its own process. Here it shares the
        # pytest QApplication, so finish socket disconnect while quit/exit
        # are still isolated by this fixture's monkeypatches.
        host._socket.abort()
        host.shutdown()
    QCoreApplication.processEvents()


def test_video_declared_unopened_does_not_start_playing_later_in_a_hidden_window(
    chain, tmp_path
):
    """CF3-2. Ключевое требование: после «Видео не открылось» оно и не играет.

    Что видит человек: на странице «Плеер» он выбирает фильм с NAS за
    Wi-Fi (или с заснувшего сетевого диска). Через минуту приложение
    прячет окно проигрывателя и говорит «Видео не открылось за минуту.
    Проверьте ссылку и соединение». Он идёт проверять — а через несколько
    секунд из колонок начинается фильм: окна нет, на странице ошибка.

    Причина: `watch/player.py:909-917` — срок `LOAD_TIMEOUT_SECONDS` решает
    «не открылось», хотя mpv продолжает открывать: отказ объявлен, а
    `loadfile` не оборван (нет `stop`). Когда медленный источник всё же
    открывается, `MpvPlayer` честно докладывает `ready`, `PlayerProcess`
    принимает доклад (`player_proxy.py:617`), а `PlayerController`, у
    которого после отказа осталось «играть, как откроется»
    (`player_controller.py:278-291`, `_autoplay` не сброшен в
    `_on_player_failed`), снимает паузу. Срок здесь — не честный отказ, а
    запасной путь (ошибка и спрятанное окно) рядом с ещё живым основным
    (открытием файла).
    """
    controller, shift = chain
    said: list[tuple[str, str]] = []
    controller.notice.connect(lambda text, kind: said.append((text, kind)))
    film = tmp_path / "Фильм.mkv"
    film.write_bytes(b"video")

    controller.addFile(film.as_uri())
    assert _spin(lambda: Libmpv.handles and Libmpv.handles[-1].opening, 10), (
        "проигрыватель не начал открывать файл"
    )
    mpv = Libmpv.handles[-1]
    if sys.platform.startswith("linux"):
        assert XcbRenderWindow.instances and XcbRenderWindow.instances[-1].attached, (
            "проверка не про то: на Linux mpv должна рисовать в окно Qt через render API"
        )

    # Источник открывается дольше минуты.
    shift[0] += player_module.LOAD_TIMEOUT_SECONDS + 1
    assert _spin(lambda: any(kind == "error" for _text, kind in said), 5), (
        "приложение не сказало, что видео не открылось"
    )
    refusal = [text for text, kind in said if kind == "error"]

    # Через несколько секунд медленный источник всё-таки открывается.
    reopened = mpv.source_finally_opens()
    _spin(lambda: not mpv.flags.get("pause", True), 3)
    hidden = not InProcessPlayer.hosts[-1]._visible

    assert mpv.flags.get("pause", True), (
        f"человеку сказано {refusal!r}, окно {'спрятано' if hidden else 'на экране'}, а через несколько "
        "секунд фильм пошёл сам: mpv снял паузу. Открытие не было оборвано "
        f"после отказа (источник {'всё ещё открывался' if reopened else 'остановлен'}), "
        "и «играть, как откроется» сработало на файле, о котором уже сказали "
        "«не открылось»"
    )
