"""Установка в фоне: сигналы, занятость и судьба пароля.

Решения проверяются отдельно (`test_vps_install.py`), здесь — обвязка Qt:
интерфейс не должен ждать чужой apt, кнопка не должна запускать вторую
установку поверх первой, а пароль — оставаться в памяти после того, как
всё закончилось.

Сеть не трогается: подменяется сама установка, а поток настоящий.
"""

from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Qt, Slot

from mediadl.services import vps_install
from mediadl.services.vps_install import (
    Installed,
    InstallError,
    UntrustedHostKeyError,
    VpsInstaller,
)

RESULT = Installed(address="wss://203.0.113.7:8443/ws", fingerprint="sha256:" + "c3" * 32)


@pytest.fixture(autouse=True)
def application():
    return QCoreApplication.instance() or QCoreApplication([])


def settle(application, done, seconds: float = 5.0) -> bool:
    """Покрутить цикл событий, пока фоновая задача не отчитается."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        application.processEvents()
        if done():
            return True
        time.sleep(0.01)
    return False


def install_that(monkeypatch, behaviour):
    """Подменить саму установку, оставив поток и сигналы настоящими."""
    class FakeInstall:
        def __init__(self, _target, *, port=0, say=None, **_rest):
            self.say = say or (lambda _line: None)

        def run(self, password):
            return behaviour(self, password)

    monkeypatch.setattr(vps_install, "VpsInstall", FakeInstall)


class _CompletionProbe(QObject):
    """Observe the emitter's actual thread, bypassing Qt's queued delivery."""

    def __init__(self, installer: VpsInstaller) -> None:
        super().__init__()
        self.installer = installer
        self.events: list[tuple[str, int, bool]] = []

    @Slot()
    def busy_changed(self) -> None:
        self.events.append(("busy", threading.get_ident(), self.installer.busy))

    @Slot(str, str)
    def finished(self, _address: str, _fingerprint: str) -> None:
        self.events.append(("finished", threading.get_ident(), self.installer.busy))

    @Slot(str)
    def failed(self, _message: str) -> None:
        self.events.append(("failed", threading.get_ident(), self.installer.busy))


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_completion_changes_qobject_state_and_emits_in_owner_thread(
    application, monkeypatch, fails,
) -> None:
    """Worker completion must cross into the QObject's thread before touching it."""
    main_thread = threading.get_ident()

    def behaviour(_install, _password):
        if fails:
            raise InstallError("connection closed")
        return RESULT

    install_that(monkeypatch, behaviour)
    installer = VpsInstaller()
    probe = _CompletionProbe(installer)
    direct = Qt.ConnectionType.DirectConnection
    installer.busyChanged.connect(probe.busy_changed, direct)
    installer.finished.connect(probe.finished, direct)
    installer.failed.connect(probe.failed, direct)

    try:
        installer.install("203.0.113.7", "root", "temporary")
        assert settle(application, lambda: len(probe.events) >= 3)
        expected_end = "failed" if fails else "finished"
        # Terminal listeners commit the accepted dialog's server identity
        # before idle admission can synchronously open another operation.
        # Keep all three events and the owner-thread assertion exact.
        assert [name for name, _, _ in probe.events] == [
            "busy", expected_end, "busy",
        ]
        assert [(name, busy) for name, _, busy in probe.events] == [
            ("busy", True), (expected_end, True), ("busy", False),
        ]
        assert all(thread_id == main_thread for _, thread_id, _ in probe.events)
    finally:
        assert installer._pool.waitForDone(5000)


class TestASuccessfulRun:
    def test_lines_and_result_reach_the_interface(self, application, monkeypatch):
        def behaviour(install, _password):
            install.say("Подключаюсь")
            install.say("Система: ubuntu")
            return RESULT

        install_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        lines: list[str] = []
        done: list[tuple[str, str]] = []
        installer.line.connect(lines.append)
        installer.finished.connect(lambda a, f: done.append((a, f)))

        installer.install("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(done)), "установка не отчиталась"
        assert done == [(RESULT.address, RESULT.fingerprint)]
        assert "Система: ubuntu" in lines

    def test_the_interface_knows_it_is_busy(self, application, monkeypatch):
        """Кнопка обязана погаснуть: иначе второй щелчок начнёт всё заново."""
        install_that(monkeypatch, lambda _install, _password: RESULT)
        installer = VpsInstaller()
        states: list[bool] = []
        installer.busyChanged.connect(lambda: states.append(installer.busy))

        installer.install("203.0.113.7", "root", "пароль")
        settle(application, lambda: not installer.busy)

        assert states[0] is True, "занятость не объявлена"
        assert states[-1] is False, "занятость не снята"

    def test_a_second_click_does_not_start_a_second_install(
        self, application, monkeypatch
    ):
        started: list[str] = []

        def behaviour(_install, password):
            started.append(password)
            time.sleep(0.2)
            return RESULT

        install_that(monkeypatch, behaviour)
        installer = VpsInstaller()

        installer.install("203.0.113.7", "root", "первый")
        installer.install("203.0.113.7", "root", "второй")
        settle(application, lambda: not installer.busy, 10.0)

        assert started == ["первый"]


def remove_that(monkeypatch, behaviour):
    """Подменить само снятие, оставив поток и сигналы настоящими."""
    class FakeRemove:
        def __init__(self, _target, *, say=None, **_rest):
            self.say = say or (lambda _line: None)

        def run(self, password):
            return behaviour(self, password)

    monkeypatch.setattr(vps_install, "VpsRemove", FakeRemove)


class TestTakingItDown:
    """Снятие идёт тем же путём: тот же поток, те же сигналы, тот же пароль."""

    def test_the_interface_hears_that_the_server_is_gone(
        self, application, monkeypatch
    ):
        def behaviour(remove, _password):
            remove.say("Снимаю сервер")

        remove_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        lines: list[str] = []
        gone: list[bool] = []
        installer.line.connect(lines.append)
        installer.removed.connect(lambda: gone.append(True))

        installer.remove("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(gone)), "снятие не отчиталось"
        assert "Снимаю сервер" in lines
        assert installer.busy is False

    def test_a_refusal_does_not_pretend_the_server_is_gone(
        self, application, monkeypatch
    ):
        """Ключевое требование: не сняли — значит не сняли.

        Убрать сервер из списка после неудачи означало бы оставить его
        работать на машине, где его уже никто не найдёт.
        """
        def behaviour(_remove, _password):
            raise InstallError("Не подошли имя пользователя или пароль.")

        remove_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        said: list[str] = []
        gone: list[bool] = []
        installer.failed.connect(said.append)
        installer.removed.connect(lambda: gone.append(True))

        installer.remove("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(said))
        assert gone == [], "приложение решило, что сервер снят"
        assert installer.busy is False

    def test_a_second_click_does_not_start_a_second_removal(
        self, application, monkeypatch
    ):
        started: list[str] = []

        def behaviour(_remove, password):
            started.append(password)
            time.sleep(0.3)

        remove_that(monkeypatch, behaviour)
        installer = VpsInstaller()

        installer.remove("203.0.113.7", "root", "первый")
        installer.remove("203.0.113.7", "root", "второй")
        settle(application, lambda: not installer.busy, 10.0)

        assert started == ["первый"]

    def test_the_password_does_not_outlive_the_task(self, application, monkeypatch):
        tasks: list[object] = []
        real_task = vps_install._RemoveTask

        class WatchedTask(real_task):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                tasks.append(self)

        monkeypatch.setattr(vps_install, "_RemoveTask", WatchedTask)
        remove_that(monkeypatch, lambda _remove, _password: None)
        installer = VpsInstaller()
        installer.remove("203.0.113.7", "root", "очень секретный")

        assert settle(application, lambda: not installer.busy)
        assert tasks, "задача не создавалась"
        assert "очень секретный" not in repr(vars(tasks[0]))


class TestTheLimitSignal:
    def test_a_limit_beyond_two_gigabytes_survives_whole(self, application):
        """Ключевое требование: предел в байтах доезжает до экрана целым.

        int в сигнале Qt — 32-битный: предел больше двух гигабайт в него
        не влезает, PySide заворачивает число молча.
        """
        installer = VpsInstaller()
        seen: list[int] = []
        installer.configured.connect(seen.append)

        installer.configured.emit(4_000_000_000)
        application.processEvents()

        assert seen == [4_000_000_000]


class TestWhenItBreaks:
    def test_an_unknown_host_key_becomes_a_confirmation_question(
        self, application, monkeypatch
    ):
        def behaviour(_install, _password):
            raise UntrustedHostKeyError("203.0.113.7", "SHA256:new-key")

        install_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        questions: list[tuple[str, str, str]] = []
        failures: list[str] = []
        installer.hostKeyConfirmationRequired.connect(
            lambda host, current, old: questions.append((host, current, old))
        )
        installer.failed.connect(failures.append)

        installer.install("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(questions))
        assert questions == [("203.0.113.7", "SHA256:new-key", "")]
        assert failures == []
        assert installer.busy is False

    def test_a_refusal_is_told_in_words(self, application, monkeypatch):
        def behaviour(_install, _password):
            raise InstallError("Не подошли имя пользователя или пароль.")

        install_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        said: list[str] = []
        installer.failed.connect(said.append)

        installer.install("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(said))
        assert said == ["Не подошли имя пользователя или пароль."]
        assert installer.busy is False

    def test_an_unexpected_error_does_not_leave_the_button_dead(
        self, application, monkeypatch
    ):
        """Чужая машина умеет ломаться неожиданно — кнопка обязана ожить."""
        def behaviour(_install, _password):
            raise RuntimeError("оборвалось соединение")

        install_that(monkeypatch, behaviour)
        installer = VpsInstaller()
        said: list[str] = []
        installer.failed.connect(said.append)

        installer.install("203.0.113.7", "root", "пароль")

        assert settle(application, lambda: bool(said))
        assert "оборвалось соединение" in said[0]
        assert installer.busy is False


class TestThePassword:
    def test_it_does_not_outlive_the_task(self, application, monkeypatch):
        """Ключевое требование: пароль не остаётся в памяти после установки.

        Это root-пароль от чужой машины. Дольше самой установки он не нужен
        никому — ни настройкам, ни журналу, ни объекту задачи.
        """
        tasks: list[object] = []
        real_task = vps_install._InstallTask

        class WatchedTask(real_task):  # type: ignore[misc, valid-type]
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                tasks.append(self)

        monkeypatch.setattr(vps_install, "_InstallTask", WatchedTask)
        install_that(monkeypatch, lambda _install, _password: RESULT)
        installer = VpsInstaller()
        installer.install("203.0.113.7", "root", "очень секретный")

        assert settle(application, lambda: not installer.busy)
        assert tasks, "задача не создавалась"
        assert "очень секретный" not in repr(vars(tasks[0]))

    def test_it_is_not_kept_by_the_installer_either(self, application, monkeypatch):
        install_that(monkeypatch, lambda _install, _password: RESULT)
        installer = VpsInstaller()

        installer.install("203.0.113.7", "root", "очень секретный")
        settle(application, lambda: not installer.busy)

        assert "очень секретный" not in repr(vars(installer))
