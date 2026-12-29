"""Global critic: Linux stage-1 paths and the single-owner guarantee."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.app import single_instance
from mediadl.utils import paths


def test_linux_uses_the_xdg_download_directory(tmp_path: Path, monkeypatch):
    """A localized desktop's configured Downloads folder must be honoured.

    KDE/GNOME write the actual folder to ``user-dirs.dirs``.  Falling back to
    the literal English ``~/Downloads`` creates a second, unexpected folder,
    so a completed download appears to have vanished from the user's normal
    Downloads location.
    """
    home = tmp_path / "home"
    configured = home / "Загрузки с пробелом"
    config = home / ".config"
    config.mkdir(parents=True)
    (config / "user-dirs.dirs").write_text(
        'XDG_DOWNLOAD_DIR="$HOME/Загрузки с пробелом"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda _cls: home))
    # `user-dirs.dirs` ищется в `$XDG_CONFIG_HOME`, а без него — в `~/.config`.
    # Переменная внешнего окружения (изолированный прогон на Steam Deck)
    # увела бы поиск из домашнего каталога проверки.
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    assert paths.default_download_dir() == configured / "Video"


def test_two_linux_starts_cannot_both_own_after_the_same_probe(monkeypatch):
    """Two Linux starts that both probed before ``listen`` must not both own.

    Windows has a separate mutex, so losing the wake-up channel there is
    survivable. Linux uses the socket itself as the only lock. This fake only
    schedules the real algorithm deterministically: both preflight probes miss,
    the first binds, then the second calls ``removeServer`` and binds. Removing
    the live first socket lets both queue/database owners continue.
    """

    real_server = single_instance.QLocalServer
    bound: dict[str, RaceServer] = {}

    class ConnectionSignal:
        def connect(self, _callback) -> None:
            pass

    class RaceServer:
        SocketOption = real_server.SocketOption

        def __init__(self, _parent=None) -> None:
            self.options = None
            self.name = ""
            self.newConnection = ConnectionSignal()

        def setSocketOptions(self, options) -> None:
            self.options = options

        def listen(self, name: str) -> bool:
            if name in bound:
                return False
            self.name = name
            bound[name] = self
            return True

        def errorString(self) -> str:
            return "address already in use"

        def close(self) -> None:
            if bound.get(self.name) is self:
                bound.pop(self.name)

        def deleteLater(self) -> None:
            pass

        @staticmethod
        def removeServer(name: str) -> bool:
            bound.pop(name, None)
            return True

    application = QCoreApplication.instance() or QCoreApplication([])
    assert application is not None
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(single_instance.SingleInstance, "_already_running", lambda _self: False)
    monkeypatch.setattr(single_instance, "QLocalServer", RaceServer)

    first = single_instance.SingleInstance()
    second = single_instance.SingleInstance()
    first_owned = first.acquire()
    second_owned = second.acquire()
    try:
        assert first_owned is True
        assert second_owned is False
        assert bound.get(first.name) is first._server
    finally:
        second.release()
        first.release()
