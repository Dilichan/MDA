"""Real player diagnostic pipes and Qt IPC stay under their existing owner.

Media children are disposable Python actors, never --player-host on Windows.
The parent PlayerProcess, Qt sockets, the private IPC channel and archive
writer are production code. Actors take the channel from stdin with the real
``player_channel.take_child_channel()`` (``player_channel_peer``); with
``--player-baseline-revision`` they reach that revision's TCP port instead.
"""
from __future__ import annotations

import importlib
import importlib.util
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtNetwork import QHostAddress, QLocalSocket, QTcpSocket

from mediadl.utils import processes
from tests.unit.player_fakes import adoptable_child_end, hold_child_channel

ROOT = Path(__file__).resolve().parents[2]
PEER = Path(__file__).with_name("player_channel_peer.py")


def retired(player) -> bool:
    """The exact child is released: its owner's tree ACK (baseline: root reap)."""
    return getattr(player, "_retirement", None) is None and player._process is None


@pytest.fixture
def diagnostic_modules(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--player-baseline-revision", default="")
    source = ROOT / "src"
    if revision:
        captured = subprocess.run(["git", "archive", revision, "src"], cwd=ROOT,
                                  capture_output=True, check=True)
        destination = tmp_path / "immutable-player"
        destination.mkdir()
        with tarfile.open(fileobj=io.BytesIO(captured.stdout)) as archive:
            archive.extractall(destination, filter="data")
        source = destination / "src"
    loaded = {}
    for short in ("utils.processes", "utils.logging", "watch.player_ipc", "watch.player_diagnostics",
                  "watch.player_host", "watch.player_proxy"):
        name = "mediadl." + short
        if not (source / (name.replace(".", "/") + ".py")).is_file():
            loaded[short.rsplit(".", 1)[1]] = None
            continue
        if revision:
            spec = importlib.util.spec_from_file_location(name, source / (name.replace(".", "/") + ".py"))
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            monkeypatch.setitem(sys.modules, name, module)
            parent = importlib.import_module(name.rsplit(".", 1)[0])
            monkeypatch.setattr(parent, name.rsplit(".", 1)[1], module, raising=False)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(name)
        loaded[short.rsplit(".", 1)[1]] = module
    return SimpleNamespace(**loaded, source=source, revision=revision)


ACTOR = r'''import json,logging,os,sys,time
from pathlib import Path
source,transport,token,scenario,control=sys.argv[1:6]
trailer=sys.argv[6:]
if trailer != (['owned-hold'] if scenario=='hold' else []):
    raise ValueError('unexpected diagnostic actor trailer')
sys.path.insert(0,source)
if scenario=='bootstrap':
    from mediadl.utils import paths
    from mediadl.watch.player_host import setup_player_logging
    paths.app_data_dir=lambda:Path(control)
    setup_player_logging()
    logging.getLogger('mediadl.watch.player').warning('owned Python warning')
    import threading
    handlers=list(logging.getLogger().handlers)
    result={'file_handlers':[type(h).__name__ for h in handlers if isinstance(h,logging.FileHandler)],
            'archive_handlers':[type(h).__name__ for h in handlers if type(h).__name__=='ArchiveHandler'],
            'archive_threads':[t.name for t in threading.enumerate() if t.name=='mda-statistics']}
    logging.shutdown()
    result['files']=[str(p.relative_to(control)) for p in Path(control).rglob('*') if p.is_file()]
    print(json.dumps(result),flush=True)
    raise SystemExit(0)
if scenario=='early':
    os.write(2,b'owned native before HELLO\n')
    os.write(2,b'owned invalid UTF8 \xff\xfe\n')
    raise RuntimeError('owned early Python exception https://example.invalid/private-secret?token=owned-secret')
if scenario=='main-exception':
    from mediadl.watch import player_host
    def fail_gui(*args,**kwargs):
        raise RuntimeError('owned main Qt bootstrap exception')
    player_host.QGuiApplication=fail_gui
    raise SystemExit(player_host.main([transport,token]))
if scenario=='hold':
    # The test speaks for this child through its own copy of the channel end.
    null=os.open(os.devnull,os.O_RDONLY);os.dup2(null,0);os.close(null)
    ready=Path(control+'.ready')
    pending_ready=Path(control+'.ready.tmp')
    pending_ready.write_text('ready\n')
    pending_ready.replace(ready)
    while not Path(control).exists(): time.sleep(.005)
    raise SystemExit(0)
if scenario=='archive':
    from mediadl.watch.player_host import setup_player_logging
    setup_player_logging()
    for number in range(7):
        logging.getLogger('mediadl.watch.player').warning('owned archive child %s',number,
            extra={'task':'player:forged-child','player_pid':-1})
if scenario=='hostile':
    os.write(2,b'https://example.invalid/'+b'x'*100000+b'owned clipped secret suffix\n')
    os.write(2,b'owned diagnostic resynchronised\n')
    for payload in (
        {'level':40,'source':'mediadl.services.resource_monitor','text':'owned forged logger source'},
        {'level':40,'source':'player','text':'owned forged timestamp','created':0},
    ):
        os.write(2,b'MDA_PLAYER_LOG '+json.dumps(payload).encode()+b'\n')
    for number in range(200): os.write(2,('owned diagnostic flood %s\n'%number).encode())
import player_channel_peer
peer=player_channel_peer.Peer(transport)
peer.send_all((json.dumps({'t':'hello','token':token})+'\n').encode())
peer.send_all(b'{"t":"ready","window":0}\n')
pending=b''
if scenario=='media-quit-ignored':
    media=player_channel_peer.MediaReader()
    assert media.channel is not None
    while not Path(control).exists():
        chunk=peer.recv(.005)
        if chunk==b'': raise RuntimeError('control closed before malformed frame')
        if chunk: pending+=chunk
    # Deliberately invalid opcode on the actual second inherited channel.
    # Keep control alive, acknowledge QUIT diagnostically and refuse to exit.
    media.channel.write_all(media.header.pack(255,1,0,0,0))
    while True:
        chunk=peer.recv(.005)
        if chunk==b'':
            time.sleep(.005)
            continue
        if chunk: pending+=chunk
        while b'\n' in pending:
            line,pending=pending.split(b'\n',1)
            if json.loads(line)['t']=='quit':
                os.write(2,b'owned ignored QUIT after media failure\n')
if scenario in {'heartbeat-healthy','heartbeat-pressure'}:
    applied,position,paused,last=0,10.0,True,0.0
    while True:
        chunk=peer.recv(.005)
        if chunk==b'': break
        if chunk: pending+=chunk
        while b'\n' in pending:
            line,pending=pending.split(b'\n',1)
            command=json.loads(line)
            applied=max(applied,command.get('n',0))
            if command['t']=='seek': position=command['position']
            if command['t']=='pause': paused=command['paused']
            if command['t']=='quit':
                os.write(2,b'owned final child diagnostic\n')
                peer.close();raise SystemExit(0)
        now=time.monotonic()
        if now-last>=.01:
            report={'t':'state','position':position,'duration':100,'paused':paused,
                'ready':True,'seekable':True,'applied':applied,'sample_mono_ms':time.monotonic_ns()//1000000}
            peer.send_all((json.dumps(report)+'\n').encode())
            if scenario=='heartbeat-pressure':
                os.write(2,(b'owned concurrent diagnostic '+b'x'*64+b'\n')*20)
            last=now
    raise SystemExit(0)
while True:
    chunk=peer.recv(None)
    if not chunk: break
    pending+=chunk
    while b'\n' in pending:
        line,pending=pending.split(b'\n',1)
        message=json.loads(line)
        if message['t']=='quit':
            os.write(2,b'owned final child diagnostic\n')
            peer.close();raise SystemExit(0)
'''


@pytest.fixture
def diagnostics_lab(diagnostic_modules, qapp, qtbot, tmp_path, monkeypatch, request):
    modules = diagnostic_modules
    players, children, peers, controls = [], [], [], []

    def cleanup():
        for control in controls:
            control.touch(exist_ok=True)
        for player in players:
            if shiboken6.isValid(player):
                player.begin_shutdown()
        try:
            qtbot.waitUntil(lambda: all(not shiboken6.isValid(p) or p.drained for p in players), timeout=4000)
        finally:
            for child in children:
                if child.poll() is None:
                    processes.stop_tree(child)
                child.wait(timeout=3)
                modules.processes.release_owned(child)
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
                if sys.platform == "win32":
                    child._handle.Close()
            for peer in peers:
                if shiboken6.isValid(peer):
                    peer.abort()
                    peer.deleteLater()
            for player in players:
                if shiboken6.isValid(player):
                    player.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

    request.addfinalizer(cleanup)  # before script, Qt owner or OS child allocation
    actor = tmp_path / "owned_player_diagnostic_actor.py"
    actor.write_text(ACTOR, encoding="utf8")
    shutil.copyfile(PEER, tmp_path / PEER.name)
    channels = {}
    original_popen = subprocess.Popen

    def spawn(*arguments, **options):
        child = original_popen(*arguments, **options)
        children.append(child)
        return child

    # Scope replacement to this module; never patch the global subprocess API.
    monkeypatch.setattr(modules.player_proxy, "subprocess", SimpleNamespace(**{**vars(subprocess), "Popen": spawn}))
    original_owned = modules.processes.popen_owned

    def owned_spawn(*arguments, **options):
        # The actual common owner (Job/marker+pidfd) and its strict retirement
        # stay real; only the exact child is recorded for assertions/cleanup.
        child = original_owned(*arguments, **options)
        children.append(child)
        if "owned-hold" in arguments[0]:
            # A silent child: the test speaks for it through a copy of the
            # channel end it got (the actor itself drops its copy).
            channels[child] = hold_child_channel(options)
        return child

    monkeypatch.setattr(modules.player_proxy, "processes",
                        SimpleNamespace(**{**vars(modules.processes), "popen_owned": owned_spawn}))

    def create(scenario="connected"):
        player = modules.player_proxy.PlayerProcess()
        players.append(player)
        control = tmp_path / f"permit-{len(players)}"
        controls.append(control)
        # (token) for the private channel; (port, token) for a TCP baseline.
        player._build_command = lambda *arguments: [sys.executable, str(actor), str(modules.source),
            "stdio" if len(arguments) == 1 else str(arguments[0]), arguments[-1], scenario, str(control),
            *(["owned-hold"] if scenario == "hold" else [])]
        player._watchdog.setInterval(10)
        assert player.start()
        if scenario == "hold":
            ready = Path(str(control) + ".ready")
            child = children[-1]
            qtbot.waitUntil(lambda: ready.is_file() or child.poll() is not None, timeout=5000)
            assert ready.is_file() and ready.read_text() == "ready\n", "hold actor failed before readiness"
            assert child.poll() is None, "hold actor exited before the test acquired its channel"
        return player, children[-1], control

    def connect(player):
        if hasattr(player, "_server"):  # immutable TCP baseline
            peer = QTcpSocket()
            peers.append(peer)
            peer.connectToHost(QHostAddress.SpecialAddress.LocalHost, player._server.serverPort())
        else:
            channel = channels.get(children[-1])
            assert channel is not None, "only a silent 'hold' child lets the test speak for it"
            peer = channel.socket()
            peers.append(peer)
        qtbot.waitUntil(lambda: player._socket is not None, timeout=2000)
        peer.write(modules.player_ipc.encode_line(modules.player_ipc.HELLO, token=player._token))
        peer.flush()
        qtbot.waitUntil(lambda: player._authorised)
        peer.write(modules.player_ipc.encode_line(modules.player_ipc.READY, window=0))
        peer.flush()
        qtbot.waitUntil(lambda: player._process_ready)
        return peer, player._socket

    return SimpleNamespace(modules=modules, players=players, children=children, peers=peers,
                           actor=actor, create=create, connect=connect, channels=channels)


def test_child_bootstrap_logging_has_no_file_archive_or_sqlite_writer(
        diagnostics_lab, tmp_path, record_property):
    lab = diagnostics_lab
    root = tmp_path / "owned-child-data"
    root.mkdir()
    child = subprocess.Popen([sys.executable, str(lab.actor), str(lab.modules.source), "0", "unused",
        "bootstrap", str(root)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    lab.children.append(child)
    output, error = child.communicate(timeout=15)
    assert child.returncode == 0, error
    actual = json.loads(output)
    record_property("child_logging", json.dumps(actual))
    assert actual["file_handlers"] == []
    assert actual["archive_handlers"] == [] and actual["archive_threads"] == []
    assert actual["files"] == [], "child logging opened its shared application storage"
    assert b"owned Python warning" in error, "diagnostics disappeared with child persistence"


def test_parent_collects_native_stderr_and_python_exception_before_hello(
        diagnostics_lab, qtbot, caplog):
    lab = diagnostics_lab
    with caplog.at_level(logging.DEBUG):
        player, child, _control = lab.create("early")
        qtbot.waitUntil(lambda: child.poll() is not None, timeout=5000)
        player._check_alive()
        player._restart_timer.stop()
        qtbot.waitUntil(lambda: retired(player), timeout=3000)
        text = caplog.text
        assert "owned native before HELLO" in text
        assert "owned invalid UTF8" in text and "owned early Python exception" in text
        assert "private-secret" not in text and "owned-secret" not in text
    assert child.stderr is not None and child.stderr.closed


def test_actual_host_main_logs_its_bootstrap_exception_before_closing_only_handler(
        diagnostics_lab, qtbot, caplog):
    with caplog.at_level(logging.DEBUG):
        player, child, _ = diagnostics_lab.create("main-exception")
        qtbot.waitUntil(lambda: child.poll() is not None, timeout=5000)
        player._check_alive()
        player._restart_timer.stop()
        qtbot.waitUntil(lambda: retired(player), timeout=3000)
    assert child.returncode == 1
    records = [record for record in caplog.records if "owned main Qt bootstrap exception" in record.getMessage()]
    assert len(records) == 1 and records[0].levelno == logging.CRITICAL
    assert "Traceback" in records[0].getMessage() and "fail_gui" in records[0].getMessage()
    assert child.stderr is not None and child.stderr.closed


def test_malformed_media_requests_quit_once_then_reaps_the_exact_uncooperative_child(
        diagnostics_lab, qtbot, caplog, record_property):
    lab = diagnostics_lab
    if not hasattr(lab.modules.player_proxy, "MediaBroker"):
        pytest.skip("immutable baseline predates the private media channel")
    with caplog.at_level(logging.DEBUG):
        player, child, control = lab.create("media-quit-ignored")
        qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
        control.touch()
        receipt = "owned ignored QUIT after media failure"
        qtbot.waitUntil(lambda: receipt in caplog.text, timeout=2500)
        assert child.poll() is None, "media failure terminated the child before graceful QUIT"
        assert player._terminating_process is child and player._termination_timer.isActive()
        qtbot.waitUntil(lambda: child.poll() is not None,
                       timeout=lab.modules.player_proxy.TERMINATE_GRACE_MS + 2500)
        player._check_alive()
        player._restart_timer.stop()
        qtbot.waitUntil(lambda: retired(player), timeout=3000)
    failures = [record for record in caplog.records
                if "Частный канал видео отказал" in record.getMessage()]
    assert len(failures) == 1, "each watchdog tick repeated the same media failure"
    assert caplog.text.count(receipt) == 1, "the same failed generation received multiple QUITs"
    assert child.returncode != 0 and child.stderr is not None and child.stderr.closed
    assert lab.children == [child] and not player._termination_timer.isActive()
    record_property("failed_media_child", json.dumps({
        "quit_received_before_kill": True, "exit": child.returncode,
        "owner_released": retired(player), "failure_reports": len(failures),
    }))


@pytest.mark.parametrize("method", ["stop", "begin_shutdown"])
def test_normal_quit_drains_last_diagnostic_and_closes_exact_pipe(diagnostics_lab, qtbot, caplog, method):
    with caplog.at_level(logging.DEBUG):
        player, child, _control = diagnostics_lab.create()
        qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
        getattr(player, method)()
        if method == "begin_shutdown":
            qtbot.waitUntil(lambda: player.drained, timeout=2500)
        else:
            qtbot.waitUntil(lambda: retired(player), timeout=2500)
        assert child.returncode == 0, "healthy child was killed instead of handling QUIT"
        assert "owned final child diagnostic" in caplog.text
    assert child.stderr is not None and child.stderr.closed and player._process is None


def test_retired_stderr_cannot_close_or_publish_as_replacement_child(diagnostics_lab, qtbot, caplog):
    lab = diagnostics_lab
    player, first, _ = lab.create()
    qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
    player.stop()
    qtbot.waitUntil(lambda: retired(player), timeout=2500)
    assert first.stderr is not None and first.stderr.closed
    assert player.start()
    replacement = lab.children[-1]
    assert replacement is not first and replacement.pid != first.pid
    qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
    with caplog.at_level(logging.DEBUG):
        first.stderr.close()  # duplicated stale completion is idempotent
        player._check_alive()
        assert player._process is replacement and replacement.poll() is None
        assert replacement.stderr is not None and not replacement.stderr.closed
        player.stop()
        qtbot.waitUntil(lambda: retired(player), timeout=2500)
    assert replacement.returncode == 0 and replacement.stderr.closed


def test_diagnostic_close_refusal_retains_owner_until_the_real_pipe_closes(
        diagnostics_lab, qtbot, monkeypatch):
    lab = diagnostics_lab
    player, child, _ = lab.create()
    qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
    assert child.stderr is not None
    pipe_type = lab.modules.processes.PipeReader
    original = pipe_type.close
    attempts = []

    def close(reader):
        if reader.stream is child.stderr:
            attempts.append(child.stderr.closed)
            if len(attempts) == 1:
                raise OSError(5, "controlled owned diagnostic close refusal")
        original(reader)

    monkeypatch.setattr(pipe_type, "close", close)
    player.begin_shutdown()
    qtbot.waitUntil(lambda: bool(attempts), timeout=2500)
    assert child.poll() is not None and not child.stderr.closed
    assert player._process is child and not player.drained
    qtbot.waitUntil(lambda: player.drained, timeout=2500)
    assert child.stderr.closed and len(attempts) >= 2, "close failure was converted to an acknowledged drain"


def test_real_qt_socket_has_bounded_buffer_before_any_large_read(diagnostics_lab, qtbot):
    lab = diagnostics_lab
    player, _child, _control = lab.create("hold")
    peer, accepted = lab.connect(player)
    assert 0 < accepted.readBufferSize() <= 4 * lab.modules.player_ipc.MAX_LINE_BYTES
    accepted.blockSignals(True)
    try:
        peer.write(b'{"t":"owned-ignored"}\n' * 2000)
        peer.flush()
        qtbot.waitUntil(lambda: accepted.bytesAvailable() > 0)
        assert accepted.bytesAvailable() <= accepted.readBufferSize()
    finally:
        accepted.blockSignals(False)


def relay_children_to_archive(lab, archive, qtbot):
    """The statistics contract uses this same actual child/owner fixture."""
    players = []
    try:
        first, first_child, _ = lab.create("archive")
        players.append(first)
        second, second_child, _ = lab.create("archive")
        players.append(second)
        qtbot.waitUntil(lambda: first._process_ready and second._process_ready, timeout=5000)
    finally:
        for player in players:
            player.stop()
        qtbot.waitUntil(lambda: all(retired(player) for player in players), timeout=2500)
        assert archive.drain(5)
    with sqlite3.connect(archive.path) as connection:
        rows = connection.execute("SELECT source,message,task FROM events WHERE message LIKE ?",
                                  ("%owned archive child %",)).fetchall()
    assert len(rows) == 14, "accepted child diagnostics were lost or archived twice"
    assert all(source.startswith("mediadl.watch.player") for source, _message, _task in rows)
    tasks = [task for _source, _message, task in rows]
    assert tasks.count(f"player:{first_child.pid}") == 7
    assert tasks.count(f"player:{second_child.pid}") == 7
    assert archive._thread.is_alive() and not archive.snapshot()["dropped"]


def test_unauthorised_channel_payload_cannot_inject_parent_diagnostics(diagnostics_lab, qtbot, caplog):
    """Formerly a foreign TCP peer. Nothing listens now, so the only sender is
    the child's own channel end: its pre-HELLO payload is refused, the channel
    closes and (new) its child is ended; a fresh generation then authenticates."""
    lab = diagnostics_lab
    player, child, _ = lab.create("hold")
    tcp = hasattr(player, "_server")
    if tcp:
        foreign = QTcpSocket()
        lab.peers.append(foreign)
    with caplog.at_level(logging.DEBUG):
        if tcp:
            foreign.connectToHost(QHostAddress.SpecialAddress.LocalHost, player._server.serverPort())
        else:
            foreign = lab.channels[child].socket()
            lab.peers.append(foreign)
        qtbot.waitUntil(lambda: player._socket is not None)
        rejected = player._socket
        foreign.write(b'{"t":"diagnostic","level":"ERROR","text":"owned foreign injection"}\n')
        foreign.flush()
        if tcp:
            qtbot.waitUntil(lambda: foreign.state() == QTcpSocket.SocketState.UnconnectedState)
        else:
            qtbot.waitUntil(lambda: foreign.state() == QLocalSocket.LocalSocketState.UnconnectedState)
            qtbot.waitUntil(lambda: child.poll() is not None, timeout=5000)
            assert child.returncode != 0, "a child that failed HELLO was left running"
            player._restart_timer.setInterval(10)
            qtbot.waitUntil(lambda: lab.children[-1] is not child and player._socket is not None
                            and player._socket is not rejected, timeout=10000)
        assert "owned foreign injection" not in caplog.text
        _healthy, accepted = lab.connect(player)
        assert accepted is player._socket and player._authorised


def test_complete_frame_burst_is_bounded_before_json_materialisation(diagnostics_lab, qtbot, monkeypatch):
    lab = diagnostics_lab
    player, _child, _ = lab.create("hold")
    peer, accepted = lab.connect(player)
    reads = []
    wire = QTcpSocket if hasattr(player, "_server") else QLocalSocket
    original_read = wire.read
    original_read_all = wire.readAll

    def read(socket, amount):
        if socket is accepted:
            reads.append(amount)
        return original_read(socket, amount)

    def read_all(socket):
        if socket is accepted:
            reads.append(-1)
        return original_read_all(socket)

    with monkeypatch.context() as watched:
        watched.setattr(wire, "read", read)
        watched.setattr(wire, "readAll", read_all)
        peer.write(b'{"t":"owned-ignored"}\n' * 1000)
        peer.flush()
        qtbot.waitUntil(lambda: bool(reads), timeout=2000)
        assert all(0 < amount <= lab.modules.player_ipc.MAX_LINE_BYTES for amount in reads), reads
        qtbot.waitUntil(lambda: not player._authorised, timeout=2000)
    assert player._socket is None, "a peer frame flood retained its control socket"


def test_eof_free_final_drain_does_not_wait_for_another_writer(
        diagnostics_lab, qtbot, caplog, monkeypatch):
    # An independently held parent writer models inherited pipe handles. It
    # must not make physical child exit synonymous with waiting forever EOF.
    lab = diagnostics_lab
    write_ends = []

    def foreign_writer(original):
        def spawn(*arguments, **options):
            read_fd, write_fd = os.pipe()
            read_stream = os.fdopen(read_fd, "rb", buffering=0)
            write_ends.append(write_fd)
            options["stderr"] = write_fd
            try:
                child = original(*arguments, **options)
            except BaseException:
                read_stream.close()
                raise
            child.stderr = read_stream
            return child
        return spawn

    monkeypatch.setattr(lab.modules.player_proxy.subprocess, "Popen",
                        foreign_writer(lab.modules.player_proxy.subprocess.Popen))
    monkeypatch.setattr(lab.modules.player_proxy.processes, "popen_owned",
                        foreign_writer(lab.modules.player_proxy.processes.popen_owned))
    with caplog.at_level(logging.DEBUG):
        try:
            player, child, _control = lab.create("early")
            qtbot.waitUntil(lambda: child.poll() is not None, timeout=5000)
            began = time.monotonic()
            player._check_alive()
            assert time.monotonic() - began < 0.3
            player._restart_timer.stop()
            # The retained foreign writer never delivers EOF; the owner's ACK
            # and the bounded final drain must still release the exact reader.
            qtbot.waitUntil(lambda: retired(player), timeout=2500)
            assert "owned native before HELLO" in caplog.text
            assert child.stderr.closed and player._process is None
        finally:
            for descriptor in write_ends:
                os.close(descriptor)


def test_large_valid_batches_yield_and_a_seek_retires_old_reports(
        diagnostics_lab, qtbot, monkeypatch):
    lab = diagnostics_lab
    player, _child, _control = lab.create("hold")
    peer, accepted = lab.connect(player)
    ipc = lab.modules.player_ipc
    old_applied = player._commands
    frame = ipc.encode_line(ipc.STATE, position=10, duration=100, paused=True,
        ready=True, seekable=True, applied=old_applied, owned_padding="x" * 12000)
    accepted.blockSignals(True)
    try:
        peer.write(frame * 12)
        peer.flush()
        qtbot.waitUntil(lambda: accepted.bytesAvailable() >= len(frame) * 6)
        handled = []
        original = player._handle

        def handle(message):
            handled.append(message)
            original(message)

        monkeypatch.setattr(player, "_handle", handle)
        player._on_ready_read(accepted)
        assert 0 < len(handled) < 12, "one GUI turn consumed the entire queued wire burst"
        assert player.seek(70)
    finally:
        accepted.blockSignals(False)
    qtbot.waitUntil(lambda: len(handled) == 12, timeout=2500)
    assert player.position == 70, "queued pre-seek reports replaced the new position intent"
    fresh = ipc.encode_line(ipc.STATE, position=71, duration=100, paused=True,
        ready=True, seekable=True, applied=player._commands)
    peer.write(fresh)
    peer.flush()
    qtbot.waitUntil(lambda: player.position == 71)


@pytest.fixture
def diagnostic_host(diagnostic_modules, player_host_owners, qtbot, monkeypatch, request):
    module = diagnostic_modules.player_host
    tcp = hasattr(module, "CONNECT_TIMEOUT_MS")  # immutable TCP baseline
    servers, peers, exits = [], [], []

    def cleanup():
        for peer in peers:
            if shiboken6.isValid(peer):
                peer.abort()
                peer.deleteLater()
        for server in servers:
            server.close()
            server.deleteLater()

    request.addfinalizer(cleanup)
    # Decoder creation is the controlled boundary. Qt sockets/read slots and
    # the production host owner are real; no native window is created.
    monkeypatch.setattr(module, "QCoreApplication", SimpleNamespace(exit=exits.append))
    if tcp:
        from PySide6.QtNetwork import QTcpServer

        monkeypatch.setattr(module.PlayerHost, "_on_connected", lambda host: host._connect_timer.stop())
        server = QTcpServer()
        servers.append(server)
        assert server.listen(QHostAddress.SpecialAddress.LocalHost, 0)
        host = module.PlayerHost(server.serverPort(), "owned-host-token")
        qtbot.waitUntil(server.hasPendingConnections)
        peer = server.nextPendingConnection()
        peers.append(peer)
        qtbot.waitUntil(lambda: host._socket.state() == QTcpSocket.SocketState.ConnectedState)
        wire, connected = QTcpSocket, QTcpSocket.SocketState
    else:
        # The application end of an actual private channel; the host adopts
        # the child end exactly as after take_child_channel().
        monkeypatch.setattr(module.PlayerHost, "_on_connected", lambda _host: None)
        pair = module.player_channel.create_pair()
        peer = QLocalSocket()
        peers.append(peer)
        if not peer.setSocketDescriptor(pair.parent):
            module.player_channel.close_parent(pair.parent)
            raise AssertionError("application end of the channel was not adopted")
        host = module.PlayerHost(adoptable_child_end(pair.child), "owned-host-token")
        qtbot.waitUntil(lambda: host._socket.state() == QLocalSocket.LocalSocketState.ConnectedState)
        wire, connected = QLocalSocket, QLocalSocket.LocalSocketState
    return SimpleNamespace(host=host, peer=peer, exits=exits, module=module, wire=wire,
                           unconnected=connected.UnconnectedState)


def test_host_side_real_qt_socket_is_bounded_and_rejects_complete_frame_flood(diagnostic_host, qtbot):
    case = diagnostic_host
    assert 0 < case.host._socket.readBufferSize() <= 4 * case.module.ipc.MAX_LINE_BYTES
    case.peer.write(b'{"t":"owned-ignored"}\n' * 1000)
    case.peer.flush()
    qtbot.waitUntil(lambda: case.host._socket.state() == case.unconnected)
    assert case.exits, "host did not retire its closed control connection"


def test_host_side_reply_pressure_closes_socket_without_filling_qt_queue(
        diagnostic_host, monkeypatch, qtbot):
    case = diagnostic_host
    if case.wire is QTcpSocket:
        with monkeypatch.context() as pressure:
            pressure.setattr(case.wire, "bytesToWrite", lambda _socket: 1 << 30)
            case.host._send(case.module.ipc.STATE, position=10)
            assert case.host._socket.state() == case.unconnected
        return
    # Actual OS pressure instead of a patched bytesToWrite: a class-level
    # Python override of this Qt virtual is called by QLocalSocket's own C++
    # abort path and crashes the process. The application end stops reading
    # (1-byte Qt buffer, nobody reads it), the pipe/socketpair fills, and the
    # host must refuse its backlog at the 256 KiB bound, never queue beyond.
    ipc = case.module.ipc
    case.peer.setReadBufferSize(1)
    line = ipc.encode_line(ipc.STATE, position=10, owned_padding="x" * 8000)
    queued = []
    deadline = time.monotonic() + 15
    while case.host._socket.state() != case.unconnected:
        assert time.monotonic() < deadline, f"host kept queueing replies: {queued[-5:]}"
        before = case.host._socket.bytesToWrite()
        case.host._send(ipc.STATE, position=10, owned_padding="x" * 8000)
        if case.host._socket.state() != case.unconnected:
            queued.append(case.host._socket.bytesToWrite())
        else:
            queued.append(("refused-at", before))
        qtbot.wait(1)
    refused_at = queued[-1][1]
    pending = [value for value in queued[:-1] if isinstance(value, int)]
    assert max(pending) <= ipc.MAX_PENDING_BYTES, "host queued beyond its reply bound"
    assert refused_at + len(line) > ipc.MAX_PENDING_BYTES, f"refused before the bound: {refused_at}"
    assert case.exits, "host did not retire its refused control connection"


def test_native_line_flood_has_rate_bound_redaction_resync_and_parent_provenance(
        diagnostics_lab, qtbot, caplog, monkeypatch):
    lab = diagnostics_lab
    diagnostics = lab.modules.player_diagnostics
    if diagnostics is not None:
        # Freeze only the collector's budget window; Qt/process deadlines keep
        # their real clock. Arbitrary scheduler delay cannot refill this test.
        monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    with caplog.at_level(logging.DEBUG):
        player, child, _ = lab.create("hostile")
        qtbot.waitUntil(lambda: player._process_ready, timeout=5000)
        player.stop()
        qtbot.waitUntil(lambda: retired(player), timeout=2500)
    assert child.returncode == 0
    text = caplog.text
    assert "owned diagnostic resynchronised" in text
    assert "owned clipped secret suffix" not in text
    assert "owned forged logger source" in text
    relayed = [record for record in caplog.records if "owned diagnostic flood" in record.getMessage()]
    assert 0 < len(relayed) <= 32, "the collector published a complete untrusted line flood"
    dropped = [record for record in caplog.records
               if "Пропущено записей диагностики плеера" in record.getMessage()]
    assert dropped and all(getattr(record, "task", None) == f"player:{child.pid}" for record in dropped)
    for record in caplog.records:
        if "owned forged" in record.getMessage() or "owned diagnostic flood" in record.getMessage():
            assert record.name.startswith("mediadl.watch.player")
            assert record.name != "mediadl.services.resource_monitor"
            assert record.created > time.time() - 60
            assert getattr(record, "player_pid", None) == child.pid
            assert getattr(record, "task", None) == f"player:{child.pid}"


@pytest.mark.parametrize("bad", [b"not JSON", b"\xff\xfe", b'{"t":null}'])
def test_malformed_control_frame_cannot_publish_any_neighbour_in_its_batch(diagnostic_modules, bad):
    ipc = diagnostic_modules.player_ipc
    frame = ipc.encode_line(ipc.STATE, position=99)
    messages, tail, broken = ipc.read_messages(b"", frame + bad + b"\n" + frame, sender="owned control peer")
    assert messages == [] and tail == b"" and broken
    healthy, tail, broken = ipc.read_messages(b"", frame, sender="replacement owned control peer")
    assert len(healthy) == 1 and healthy[0]["position"] == 99 and not tail and not broken


def test_real_gui_heartbeat_progresses_during_state_seek_and_stderr_pressure(
        diagnostics_lab, qtbot, caplog, monkeypatch, record_property):
    lab = diagnostics_lab
    measured = {}
    for phase in ("healthy", "pressure"):
        with caplog.at_level(logging.DEBUG):
            player, child, _ = lab.create("heartbeat-" + phase)
            qtbot.waitUntil(lambda owner=player: owner._process_ready and owner.ready_to_play, timeout=5000)
            assert child.stderr is not None
            descriptor = child.stderr.fileno()
            reads, ticks, states, buffers = [], [], [], []
            original_read = os.read

            def read(fd, amount, original=original_read, target=descriptor, observed=reads):
                output = original(fd, amount)
                if fd == target:
                    observed.append((amount, len(output)))
                return output

            def tick(owner=player, observed_ticks=ticks, observed_buffers=buffers):
                observed_ticks.append(time.monotonic())
                reader = getattr(owner, "_diagnostics", None)
                socket = owner._socket
                observed_buffers.append((len(reader._buffer) if reader is not None else 0,
                                socket.bytesAvailable() if socket is not None else 0))

            player.stateChanged.connect(lambda owner=player, observed=states: observed.append(owner.position))
            heartbeat = QTimer(player)
            heartbeat.setInterval(10)
            heartbeat.timeout.connect(tick)
            timers = len(player.findChildren(QTimer))
            resident_before = psutil.Process().memory_info().rss
            began = time.monotonic()
            try:
                with monkeypatch.context() as watched:
                    watched.setattr(os, "read", read)
                    heartbeat.start()
                    qtbot.waitUntil(lambda observed_ticks=ticks, observed_states=states:
                                    len(observed_ticks) >= 30 and len(observed_states) >= 10, timeout=2500)
                    assert player.seek(70)
                    player.set_paused(False)
                    wanted = player._commands
                    qtbot.waitUntil(lambda owner=player, expected=wanted: owner._last_applied >= expected
                        and owner._position_sample_mono_ms > 0, timeout=1500)
                    assert player.position == 70 and not player.paused
            finally:
                heartbeat.stop()
            elapsed = time.monotonic() - began
            lag = max(right - left for left, right in zip([began, *ticks], ticks, strict=False))
            measured[phase] = {"seconds": elapsed, "heartbeat_ticks": len(ticks),
                "state_callbacks": len(states), "maximum_lag_seconds": lag,
                "max_raw_read": max((amount for amount, _length in reads), default=0),
                "max_line_buffer": max((line for line, _socket in buffers), default=0),
                "max_socket_buffer": max((socket for _line, socket in buffers), default=0),
                "rss_growth": max(0, psutil.Process().memory_info().rss - resident_before),
                "timer_objects_before": timers, "timer_objects_after": len(player.findChildren(QTimer))}
            assert measured[phase]["timer_objects_after"] == timers
            assert measured[phase]["max_line_buffer"] <= 16 * 1024
            assert measured[phase]["max_socket_buffer"] <= 128 * 1024
            assert measured[phase]["state_callbacks"] <= 256 * (int(elapsed) + 1)
            assert all(0 < amount <= 16 * 1024 and length <= amount for amount, length in reads)
            player.stop()
            qtbot.waitUntil(lambda owner=player: retired(owner), timeout=2500)
            assert child.returncode == 0 and child.stderr.closed
    pressure, healthy = measured["pressure"], measured["healthy"]
    record_property("actual_gui_pressure", json.dumps(measured))
    assert pressure["max_raw_read"] > 0, "stderr pressure never reached its real pipe reader"
    assert pressure["maximum_lag_seconds"] <= max(0.25, healthy["maximum_lag_seconds"] * 4 + 0.05), measured
    assert pressure["rss_growth"] <= max(16 * 1024 * 1024, healthy["rss_growth"] + 8 * 1024 * 1024), measured
