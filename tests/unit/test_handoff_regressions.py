"""Передача 06.10: восстановление процесса, секреты и запуск без кадров."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject, Signal

from mediadl.services import graphics
from mediadl.utils import processes
from tests.unit.player_log_capture import captured_child_log


@pytest.mark.parametrize("speed", [0.94, 1.042, 1.1])
def test_reconnected_player_receives_retained_speed(qapp, monkeypatch, speed):
    """После нового HELLO процесс получает скорость синхронизации комнаты."""
    from mediadl.watch import player_ipc as ipc
    from mediadl.watch.player_proxy import PlayerProcess

    player = PlayerProcess()
    messages = []
    monkeypatch.setattr(player, "_send", lambda kind, **data: messages.append((kind, data)))
    player.set_speed(speed)
    messages.clear()
    player._token = "test-restart-token"
    player._handle({"t": ipc.HELLO, "token": player._token})
    assert (ipc.SPEED, {"speed": speed}) in messages


def test_player_log_masks_arguments_and_exception(tmp_path, monkeypatch):
    """Реальная передача child→parent не сохраняет секреты в traceback."""
    with captured_child_log(tmp_path, monkeypatch) as child:
        logger = child.logger
        try:
            raise ValueError("password=exception-secret")
        except ValueError:
            logger.exception("mpv failed: %s", "https://example.test/private-capability?token=url-secret")
        logger.error("X-Media-Token: %s", "header-secret-123456")
        child.drain()
    text = (tmp_path / "mda.log").read_text(encoding="utf-8")
    assert "mpv failed" in text and "ValueError" in text
    for secret in ("exception-secret", "private-capability", "url-secret", "header-secret-123456"):
        assert secret not in text


def test_long_untrusted_header_does_not_block_logging():
    """Недоверенная строка 40 КБ не блокирует поток на квадратичном regexp."""
    code = "from mediadl.utils.logging import sanitize; s='x-'*20000; assert sanitize(s)==s; assert 'secret123' not in sanitize('X-Media-Token: secret123')"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    result = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=3)
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def test_second_start_still_explains_failure_when_log_is_unwritable(monkeypatch):
    """Отказ диска не отменяет сообщение о занятом экземпляре."""
    from mediadl.app import main
    from mediadl.utils import logging as logs

    monkeypatch.setattr(logs, "write_once", Mock(side_effect=OSError("read only")))
    show = Mock()
    monkeypatch.setattr(main, "_show_fatal_dialog", show)
    main._refuse_second_start("owner does not respond")
    show.assert_called_once()
    assert "уже запущено" in show.call_args.args[0]


def test_foreign_program_keeps_system_qt_but_not_bundle_qt(tmp_path, monkeypatch):
    """kde-open получает системные плагины, не плагины упакованного MDA."""
    bundle = tmp_path / "_MEI123"
    external = tmp_path / "_MEI123-other" / "plugins"
    monkeypatch.setattr(processes.sys, "platform", "linux")
    monkeypatch.setattr(processes.sys, "frozen", True, raising=False)
    monkeypatch.setattr(processes.sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setenv("QT_PLUGIN_PATH", os.pathsep.join([str(bundle / "plugins"), str(external)]))
    monkeypatch.setenv("QML2_IMPORT_PATH", str(bundle / "qml"))
    monkeypatch.setenv("LD_LIBRARY_PATH", str(bundle))
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", str(tmp_path / "system-libs"))
    original = dict(os.environ)
    env = processes.foreign_env()
    assert env["QT_PLUGIN_PATH"] == str(external)
    assert "QML2_IMPORT_PATH" not in env
    assert env["LD_LIBRARY_PATH"] == str(tmp_path / "system-libs")
    assert dict(os.environ) == original


def test_browser_player_volume_is_readable_by_service_snapshot(qapp):
    """Панель Decky собирает снимок после изменения громкости веб-плеера."""
    from mediadl.ui.bridge import LocalApiBridge
    from mediadl.ui.controllers.playback_controller import PlaybackController
    from mediadl.watch.browser_player import BrowserPlayer
    from tests.unit.test_local_api_bridge import Queue, Watch

    player = BrowserPlayer()
    controller = PlaybackController.__new__(PlaybackController)
    QObject.__init__(controller)
    controller._player = player

    class BrowserWatch(Watch):
        @property
        def volume(self):
            return controller.volume

    bridge = LocalApiBridge({"queue": Queue(), "watch": BrowserWatch()})
    try:
        for volume in (0, 37, 100):
            player.set_volume(volume)
            room = bridge.snapshot()["room"]
            assert room["volume"] == volume
            assert room["reserved"] is False
    finally:
        bridge.close()
        player.stop()


@pytest.fixture
def graphics_state(tmp_path, monkeypatch):
    path = tmp_path / "graphics.json"
    monkeypatch.setattr(graphics, "_state_path", lambda: path)
    monkeypatch.delenv("MDA_GRAPHICS", raising=False)
    monkeypatch.setattr(graphics, "_probe_direct3d", lambda: True)
    return path


def test_qt_initialization_for_service_and_second_start_does_not_count_failure(graphics_state, monkeypatch):
    """Три подъёма Qt без главного окна не переводят исправный GPU на software."""
    from mediadl.app import application

    monkeypatch.setattr(application.hardening, "requires_software_graphics", lambda: False)
    monkeypatch.setattr(graphics, "apply", lambda _api: None)
    for _ in range(3):
        application.configure_graphics()
    assert not graphics_state.exists()


def test_previous_false_software_verdict_is_discarded(graphics_state):
    """Файл правила 2 мог считать служебные запуски падениями; verdict отменяется."""
    graphics_state.write_text(json.dumps({"counting": 2, "api": "software", "failures": 0}))
    assert graphics.choose()[0] != graphics.SOFTWARE


class WindowSignals(QObject):
    frameSwapped = Signal()
    aboutToQuit = Signal()


def test_clean_exit_without_any_frame_confirms_start(graphics_state, monkeypatch, qapp):
    """Окно осталось в трее без кадров; нормальный выход не обвиняет GPU."""
    from mediadl.app import application

    signal_source = WindowSignals()
    context = SimpleNamespace(setContextProperty=lambda *_args: None)
    engine = SimpleNamespace(
        setNetworkAccessManagerFactory=Mock(),
        addImportPath=lambda _path: None, rootContext=lambda: context,
        objectCreationFailed=Mock(), warnings=Mock(), load=lambda _url: None,
        rootObjects=lambda: [signal_source],
    )
    monkeypatch.setattr(application, "QQmlApplicationEngine", lambda: engine)
    monkeypatch.setattr(application, "PowerSaver", lambda **_kw: SimpleNamespace(attach=lambda _window: None, paceChanged=Mock()))
    app = application.Application()
    app._app = signal_source
    app._vps_installer = None
    app._controllers = {"queue": SimpleNamespace(setPace=lambda _pace: None)}
    monkeypatch.setattr(app, "theme", lambda: None)
    monkeypatch.setattr(app, "close_startup_window", lambda: None)
    graphics.remember_attempt(graphics.OPENGL)
    app.load_qml()
    signal_source.aboutToQuit.emit()
    assert json.loads(graphics_state.read_text())["failures"] == 0
