"""Связь системного сна с контроллерами без фоновых потоков и сети."""

from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QObject, Signal


def test_application_sleep_monitor_reaches_queue_room_player_and_decky(monkeypatch):
    from mediadl.app import application as app_module

    app = QCoreApplication.instance() or QCoreApplication([])
    calls: list[str] = []

    class Target:
        def __init__(self, name):
            self.name = name

        def system_suspend(self):
            calls.append(f"{self.name}:suspend")

        def system_resume(self):
            calls.append(f"{self.name}:resume")

    class LocalApi:
        def reset_clients(self):
            calls.append("decky:reset")

    class QuietMonitor(QObject):
        suspending = Signal()
        resumed = Signal()

        def __init__(self, parent):
            super().__init__(parent)
            self.started = False

        def start(self, _app):
            self.started = True
            return True

    monkeypatch.setattr(app_module, "SystemSleepMonitor", QuietMonitor)
    application = app_module.Application()
    application._controllers = {"watch": Target("watch"), "player": Target("player")}
    application._services = {"queue_manager": Target("queue"), "local_api": LocalApi()}

    application._start_sleep_monitor(app)
    monitor = application._sleep_monitor
    assert monitor.parent() is app
    assert monitor.started
    monitor.suspending.emit()
    monitor.resumed.emit()

    assert calls == [
        "queue:suspend", "watch:suspend", "player:suspend",
        "watch:resume", "player:resume", "queue:resume", "decky:reset",
    ]
