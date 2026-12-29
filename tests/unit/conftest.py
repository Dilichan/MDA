"""Optional immutable source revisions for module reverse checks."""

import pytest

from tests.unit.player_fakes import captured_player_pipes as captured_player_pipes


@pytest.fixture
def player_host_owners(monkeypatch, qapp):
    """Close in-process hosts before their standalone-process timeout can exit Qt."""
    import shiboken6
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtNetwork import QLocalSocket

    from mediadl.watch.player_host import PlayerHost

    owners = []
    original = PlayerHost.__init__

    def construct(owner, *args, **kwargs):
        original(owner, *args, **kwargs)
        owners.append(owner)

    monkeypatch.setattr(PlayerHost, "__init__", construct)
    yield owners
    for owner in owners:
        # A standalone host exits on disconnect; this test owns only its
        # socket, so closing it must not exit the shared pytest application.
        # The former 15 s connect-timeout exit no longer exists: the private
        # channel is connected before the host is constructed.
        owner._socket.blockSignals(True)
        owner._socket.abort()
        owner.shutdown()
        assert owner._socket.state() == QLocalSocket.LocalSocketState.UnconnectedState
        owner.deleteLater()
        QCoreApplication.sendPostedEvents(owner, QEvent.Type.DeferredDelete)
        assert not shiboken6.isValid(owner)


@pytest.fixture
def queue_owners(monkeypatch, database, qtbot, qapp):
    """Register queue cleanup before construction, including legacy fake workers.

    This fixture never changes command or acknowledgement ordering. Controlled
    non-QRunnable reservations have no physical resources; their tests deliver
    outcomes explicitly, and teardown releases only these artificial slots.
    """
    from PySide6.QtCore import QRunnable

    from mediadl.queue.manager import QueueManager

    owners = []
    original = QueueManager.__init__

    def construct(owner, *args, **kwargs):
        original(owner, *args, **kwargs)
        owners.append(owner)

    monkeypatch.setattr(QueueManager, "__init__", construct)
    yield owners
    for owner in owners:
        for task_id, worker in list(owner._workers.items()):
            if not isinstance(worker, QRunnable):
                owner._workers.pop(task_id)
        owner.shutdown()
        assert owner._pool.waitForDone(4000)
        if hasattr(owner, "drained"):
            qtbot.waitUntil(lambda owner=owner: owner.drained, timeout=4000)


def pytest_addoption(parser):
    parser.addoption("--cookie-storage-baseline-revision", default="", help="Immutable cookie/storage boundary reverse check")
    parser.addoption("--shutdown-baseline-revision", default="", help="Immutable application/resource shutdown reverse check")
    parser.addoption("--queue-storage-baseline-revision", default="", help="Immutable queue persistence reverse check")
    parser.addoption("--settings-baseline-revision", default="", help="Immutable settings/probe ownership reverse check")
    parser.addoption("--history-baseline-revision", default="", help="Immutable history ownership reverse check")
    parser.addoption("--wayland-baseline-revision", default="", help="Immutable GlobalShortcuts marshalling reverse check")
    parser.addoption(
        "--startup-baseline-revision", default="",
        help="Load immutable startup/component/Decky sources for cancellation ownership checks",
    )
    parser.addoption(
        "--quiescence-baseline-revision", default="",
        help="Load immutable fragment/copy sources for physical writer ownership checks",
    )
    parser.addoption(
        "--execution-baseline-revision", default="",
        help="Load immutable queue/conversion sources for execution ownership checks",
    )
    parser.addoption("--update-baseline-revision", default="", help="Immutable updater/build/install reverse check")
    parser.addoption(
        "--diagnostics-baseline-revision", default="",
        help="Load immutable diagnostic/application modules for the reverse check",
    )
    parser.addoption(
        "--infrastructure-baseline-revision", default="",
        help="Load immutable live-check and platform-runner sources into runner temp",
    )
    parser.addoption(
        "--decky-baseline-revision", default="",
        help="Load immutable Decky/API modules for independent reverse checks",
    )
    parser.addoption(
        "--ui-baseline-revision", default="",
        help="Load immutable UI services and controllers for the module reverse check",
    )
    parser.addoption("--ssh-baseline-revision", default="", help="Immutable SSH module reverse check")
    parser.addoption(
        "--player-baseline-revision", default="",
        help="Extract player modules from an immutable revision into runner-owned temporary files",
    )
    parser.addoption(
        "--download-baseline-revision", default="",
        help="Load an immutable download/conversion module into runner-owned temporary files",
    )
    parser.addoption(
        "--database-baseline-revision", default="",
        help="Extract historical database/task modules into the runner-owned temp directory",
    )
    parser.addoption(
        "--media-baseline-revision", default="",
        help="Load historical media network/cache modules into runner-owned temporary files",
    )
    parser.addoption(
        "--foreign-thread-baseline-revision", default="",
        help="Import immutable src of this revision in isolated foreign-thread children",
    )
    parser.addoption(
        "--state-owners-baseline-revision", default="",
        help="Run state-file owner checks in isolated children importing src of this revision",
    )
