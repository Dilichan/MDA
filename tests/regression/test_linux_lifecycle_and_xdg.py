"""Global critic round 2: Linux ownership and XDG path edge cases."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import ModuleType

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.app import single_instance
from mediadl.utils import paths

_REAL_APP_DATA_DIR = paths.app_data_dir


def _uid_without_session_dir() -> int:
    """Номер пользователя, у которого на этом хосте нет ``/run/user/<uid>``."""
    for uid in range(59_000, 59_100):
        if not Path(f"/run/user/{uid}").exists():
            return uid
    pytest.skip("на хосте есть все пробные каталоги /run/user/<uid>")


def test_linux_lock_identity_does_not_change_with_runtime_environment(tmp_path, monkeypatch):
    """The desktop process and a service must not own the same data together.

    A graphical launch normally has ``XDG_RUNTIME_DIR`` while a stripped
    service or recovery launch may not.  The socket path can differ, but the
    ownership lock is about the data directory and therefore must remain the
    same.  Otherwise both processes restore the queue and write one database.

    Каталог сессии хоста — не тестовое окружение. Без ``XDG_RUNTIME_DIR``
    ``paths.runtime_dir`` берёт ``/run/user/<uid>``, и на Steam Deck запуск
    без переменной создавал ``/run/user/1000/mda`` и менял его права —
    рядом с настоящим сокетом службы. Поэтому номер пользователя подменён на
    такой, у которого каталога сессии нет, а каждый ``mkdir`` и ``chmod``
    проверки записывается: всё, что она создаёт или меняет, лежит во
    временном каталоге теста.
    """
    real_server = single_instance.QLocalServer
    opened: dict[int, Path] = {}
    locked: set[Path] = set()
    bound: dict[str, object] = {}
    real_open = os.open

    fake_fcntl = ModuleType("fcntl")
    fake_fcntl.LOCK_EX = 2  # type: ignore[attr-defined]
    fake_fcntl.LOCK_NB = 4  # type: ignore[attr-defined]

    def flock(descriptor: int, _operation: int) -> None:
        lock = opened[descriptor]
        if lock in locked:
            raise BlockingIOError
        locked.add(lock)

    fake_fcntl.flock = flock  # type: ignore[attr-defined]

    def recording_open(path, flags, mode=0o777):
        descriptor = real_open(path, flags, mode)
        opened[descriptor] = Path(path)
        return descriptor

    # `Path.mkdir` и `Path.chmod` идут через эти же функции модуля os.
    touched: list[tuple[str, object]] = []
    real_mkdir = os.mkdir
    real_chmod = os.chmod

    def place(path) -> object:
        if isinstance(path, int):
            return f"дескриптор {path}"
        return Path(os.path.realpath(os.fspath(path)))

    def recording_mkdir(path, *args, **kwargs):
        touched.append(("mkdir", place(path)))
        return real_mkdir(path, *args, **kwargs)

    def recording_chmod(path, *args, **kwargs):
        touched.append(("chmod", place(path)))
        return real_chmod(path, *args, **kwargs)

    class SignalStub:
        def connect(self, _callback) -> None:
            pass

    class ServerStub:
        SocketOption = real_server.SocketOption

        def __init__(self, _parent=None) -> None:
            self.name = ""
            self.newConnection = SignalStub()

        def setSocketOptions(self, _options) -> None:
            pass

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
    data = tmp_path / "data"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(single_instance.paths, "app_data_dir", lambda: data)
    monkeypatch.setattr(single_instance, "QLocalServer", ServerStub)
    monkeypatch.setattr(single_instance.os, "open", recording_open)
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    monkeypatch.setattr(os, "getuid", lambda: _uid_without_session_dir(), raising=False)
    monkeypatch.setattr(os, "mkdir", recording_mkdir)
    monkeypatch.setattr(os, "chmod", recording_chmod)

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    first = single_instance.SingleInstance()
    assert first.acquire() is True

    monkeypatch.delenv("XDG_RUNTIME_DIR")
    second = single_instance.SingleInstance()
    try:
        assert second.acquire() is False, (
            "the same data directory got a second owner merely because "
            "XDG_RUNTIME_DIR was absent"
        )
        # Окружения действительно разные: каналы у запусков разные, замок один.
        assert second.name != first.name
    finally:
        second.release()
        first.release()

    root = Path(os.path.realpath(tmp_path))
    assert ("mkdir", root / "runtime" / "mda") in touched, "запись mkdir не работает"
    outside = [
        (action, target) for action, target in touched
        if not (isinstance(target, Path) and target.is_relative_to(root))
    ]
    assert not outside, f"проверка трогала каталоги вне своего временного: {outside}"


def test_xdg_download_home_with_repeated_separator_stays_under_home(tmp_path, monkeypatch):
    """``$HOME//Downloads`` is still a path below HOME, not ``/Downloads``."""
    home = tmp_path / "home"
    config = home / ".config"
    config.mkdir(parents=True)
    (config / "user-dirs.dirs").write_text(
        'XDG_DOWNLOAD_DIR="$HOME//Загрузки"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda _cls: home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    assert paths.default_download_dir() == home / "Загрузки" / "Video"


def test_relative_xdg_bases_are_ignored_instead_of_using_the_working_directory(
    tmp_path, monkeypatch,
):
    """The XDG specification only permits absolute base-directory values.

    A relative value inherited from a broken launcher must not move MDA's
    database or the parsed Downloads preference whenever the working directory
    changes.
    """
    home = tmp_path / "home"
    config = home / ".config"
    config.mkdir(parents=True)
    (config / "user-dirs.dirs").write_text(
        'XDG_DOWNLOAD_DIR="$HOME/Мои загрузки"\n',
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(paths.Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(paths, "executable_dir", lambda: tmp_path / "program")
    monkeypatch.setattr(paths, "is_portable", lambda: False)
    monkeypatch.setenv("XDG_DATA_HOME", "relative-data")
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-config")

    assert _REAL_APP_DATA_DIR() == home / ".local" / "share" / "MDA"
    assert paths.default_download_dir() == home / "Мои загрузки" / "Video"
