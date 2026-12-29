"""The player's private IPC channel on real Windows/Linux (isolation stage 1).

Production ``PlayerProcess.start`` creates the channel and launches a
disposable no-window Python actor: only ``_build_command`` is replaced (never
``--player-host``). The actor takes the channel from stdin with the real
``player_channel.take_child_channel()`` and speaks the real JSON lines of
``player_ipc`` (``tests/unit/player_channel_peer.py``). Qt sockets, the
common process owner (Job / marker+pidfd) and its retirement are real.
Identities are observer handles or pidfds checked against a nonce on argv;
nothing is killed by a bare PID.

``--security-baseline-revision=<rev>`` loads that revision's immutable
``processes.py``/``player_proxy.py``: the actor then reaches that revision's
loopback TCP port, and the scenarios the package changes (no listener,
foreign/stale/grandchild reach, stdin channel, bad HELLO ends the child) must
fail by assertion. Channel-primitive scenarios that have no baseline
counterpart are skipped there. Run via ``scripts/test.ps1`` /
``scripts/test_linux.ps1``.
"""
from __future__ import annotations

import contextlib
import ctypes
import importlib
import importlib.util
import itertools
import json
import logging
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtNetwork import QLocalSocket, QTcpServer, QTcpSocket

from tests.unit import player_channel_probe as probe

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"
PEER = ROOT / "tests" / "unit" / "player_channel_peer.py"
EVIDENCE = ROOT / "Windows/work/player-isolation-20261107/channel"
WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")
# A Windows venv python.exe is a launcher; the actor must be the exact root.
ACTOR_PYTHON = sys._base_executable if WINDOWS else sys.executable
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
pytestmark = pytest.mark.skipif(not (WINDOWS or LINUX), reason="the player channel exists on Windows and Linux")


ACTOR = r'''import json,os,subprocess,sys,time
from pathlib import Path
src,transport,token,scenario,control,mark=sys.argv[1:7]
sys.path.insert(0,src)
import player_channel_peer as channel
facts={'pid':os.getpid(),'transport':transport,'before':channel.stdin_facts()}
media=channel.MediaReader()  # Take/neutralise stdout before any descendant.
peer=None
if transport=='stdio' and scenario!='naive':
    peer=channel.Peer('stdio')  # first of all, like the real host
    facts['after']=channel.stdin_facts()
    facts['stdin_eof']=channel.stdin_reads_eof()
    from mediadl.watch import player_channel
    try:
        player_channel.take_child_channel();facts['retake_refused']=False
    except OSError:
        facts['retake_refused']=True
own=Path(control)/str(os.getpid())
own.mkdir(parents=True,exist_ok=True)
def put(name,value):
    temporary=own/(name+'.tmp')
    temporary.write_text(json.dumps(value),encoding='utf8');temporary.replace(own/name)
def grandchild():
    # Inherit everything inheritable (close_fds=False, stdin inherited).
    child=subprocess.Popen([sys.executable,str(Path(__file__).with_name('grandchild.py')),
        str(os.getppid()),str(own),mark],stdin=None,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        close_fds=False,**({'creationflags':0x08000000} if sys.platform=='win32' else {}))
    put('grandchild-spawned.json',{'pid':child.pid})
put('facts.json',facts)
if scenario=='naive':
    # Negative control: the channel stays untaken on stdin.
    while not (own/'do-grandchild').exists(): time.sleep(.005)
    grandchild()
    while True: time.sleep(1)
if peer is None:
    peer=channel.Peer(transport)  # immutable TCP baseline
peer.send_all((json.dumps({'t':'hello','token':'owned-wrong-token' if scenario=='wrong-token' else token})+'\n').encode())
peer.send_all(b'{"t":"ready","window":0}\n')
log=open(own/'ipc.jsonl','a',encoding='utf8')
pending=b'';applied=0;position=0.0;last=0.0;done=set()
def report(now):
    global last
    peer.send_all((json.dumps({'t':'state','ready':True,'paused':True,'position':position,'duration':100.0,
        'seekable':True,'applied':applied})+'\n').encode())
    last=now
def act(name):
    if name=='half':
        peer.send_all(('{"t":"state","position":55.5,"duration":100.0,"paused":true,"ready":true,'
                       '"seekable":true,"applied":%d'%applied).encode())
    elif name=='rest':
        peer.send_all(b'}\n')
    elif name=='oversize':
        peer.send_all(b'{"t":"state","position":77.0,"x":"'+b'y'*(70*1024)+b'"}\n')
    elif name=='badjson':
        good=lambda value:(json.dumps({'t':'state','ready':True,'paused':True,'position':value,
            'duration':100.0,'seekable':True,'applied':applied})+'\n').encode()
        peer.send_all(good(66.0)+b'not JSON\n'+good(67.0))
    elif name=='burst':
        peer.send_all(b'{"t":"owned-ignored"}\n'*1000)
    elif name=='backpressure':
        frame=(json.dumps({'t':'owned-pressure','x':'p'*4000})+'\n').encode()
        written,began=0,time.monotonic()
        while time.monotonic()-began<3:
            written+=peer.send(frame,timeout=.05)
        put('backpressure.json',{'written':written,'frame':len(frame),'seconds':time.monotonic()-began})
    elif name=='grandchild':
        grandchild()
while True:
    for name in ('half','rest','oversize','badjson','burst','backpressure','grandchild'):
        if name not in done and (own/('do-'+name)).exists():
            done.add(name);act(name)
    try: chunk=peer.recv(.02)
    except OSError: chunk=b''
    now=time.monotonic()
    quiet='half' in done and 'rest' not in done  # never split the half frame
    if chunk is None:
        if applied and now-last>=.05 and not quiet: report(now)
        continue
    if not chunk:
        put('eof.json',{'at':time.time()})
        os.write(2,b'owned actor saw end of channel\n')
        if scenario=='wrong-token':
            while True: time.sleep(1)  # a stuck child: only its parent can end it
        os._exit(0)  # like the real host: lost IPC ends the process
    pending+=chunk
    loaded=False
    while b'\n' in pending:
        line,pending=pending.split(b'\n',1)
        message=json.loads(line)
        applied=max(applied,int(message.get('n',0)))
        kind=message.get('t')
        if kind=='load': message['_source_prefix']=media.read_prefix(message).hex()
        log.write(json.dumps(message)+'\n');log.flush()
        if kind=='load':
            loaded=True
            position=float(message.get('start') or 0.0)
            if bytes.fromhex(message['_source_prefix']).startswith(b'fail'):
                for number in (applied-1,applied):
                    peer.send_all((json.dumps({'t':'failed','message':'owned failure %d'%number,
                        'load_n':number})+'\n').encode())
                loaded=False
        if kind=='seek': position=float(message.get('position') or 0.0)
        if kind=='quit':
            os.write(2,b'owned final actor diagnostic\n')
            os._exit(0)
    if (loaded or now-last>=.02) and not quiet: report(now)
'''

GRANDCHILD = r'''import json,os,sys,time
from pathlib import Path
gui,own,mark=int(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
sys.path.insert(0,str(Path(__file__).parent))
import player_channel_peer as channel
report={'pid':os.getpid(),'stdin':channel.stdin_facts(),'inherited':channel.inherited_channels(gui)}
while not (own/'endpoints.json').exists(): time.sleep(.005)
report['attempts']=channel.reach(json.loads((own/'endpoints.json').read_text(encoding='utf8')))
temporary=own/'grandchild.tmp'
temporary.write_text(json.dumps(report),encoding='utf8');temporary.replace(own/'grandchild.json')
while True: time.sleep(1)
'''

FOREIGN = r'''import json,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent))
import player_channel_peer as channel
endpoints=json.loads(Path(sys.argv[1]).read_text(encoding='utf8'))
print(json.dumps(channel.reach(endpoints)),flush=True)
'''

PARENT_DEATH = r'''import json,os,subprocess,sys
from pathlib import Path
src,actor,control,mark=sys.argv[1:5]
sys.path.insert(0,src)
from mediadl.watch import player_channel
pair=player_channel.create_pair()
child=subprocess.Popen([sys.executable,actor,src,'stdio','owned-token','serve',control,mark],
    stdin=pair.child,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
    **({'creationflags':0x08000000} if sys.platform=='win32' else {}))
os.close(pair.child)
print(json.dumps({'pid':child.pid}),flush=True)
sys.stdin.readline()
os._exit(73)  # abrupt GUI death: its channel end closes with the process
'''


class _Kernel:
    _instance = None

    @classmethod
    def get(cls):
        if cls._instance is None:
            from ctypes import wintypes

            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            for name, arguments, result in (
                ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
                ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
                ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
                ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
            ):
                function = getattr(kernel, name)
                function.argtypes, function.restype = arguments, result
            cls._instance = kernel
        return cls._instance


class Exact:
    """Observer-held identity (kernel handle / pidfd) of a nonce-marked process."""

    def __init__(self, pid: int, nonce: str, role: str) -> None:
        self.pid, self.role = int(pid), role
        if WINDOWS:
            self.handle = _Kernel.get().OpenProcess(0x00101001, False, self.pid)
            assert self.handle, ctypes.WinError(ctypes.get_last_error())
        else:
            self.handle = os.pidfd_open(self.pid)
        try:
            command = psutil.Process(self.pid).cmdline()
        except psutil.Error as error:
            self.close()
            raise AssertionError(f"{role} exited before its identity was captured") from error
        if not any(nonce in argument for argument in command):
            self.close()
            raise AssertionError(f"{role} PID does not belong to this test")

    @property
    def label(self) -> str:
        return f"{self.role}:{self.pid}"

    def exited(self, timeout: float = 0.0) -> bool:
        if WINDOWS:
            return _Kernel.get().WaitForSingleObject(self.handle, max(0, int(timeout * 1000))) == 0
        return bool(select.select([self.handle], [], [], timeout)[0])

    def alive(self) -> bool:
        return self.handle is not None and not self.exited(0)

    def kill(self) -> None:
        if WINDOWS:
            _Kernel.get().TerminateProcess(self.handle, 99)
        else:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(self.handle, signal.SIGKILL)

    def close(self) -> None:
        if self.handle is None:
            return
        if WINDOWS:
            _Kernel.get().CloseHandle(self.handle)
        else:
            os.close(self.handle)
        self.handle = None


def marked(mark: str) -> list[int]:
    found = []
    for candidate in psutil.process_iter(["cmdline", "status"]):
        with contextlib.suppress(psutil.Error):
            if candidate.info["status"] != psutil.STATUS_ZOMBIE and mark in (candidate.info["cmdline"] or []):
                found.append(candidate.pid)
    return found


def retire_marked(mark: str) -> list[str]:
    retired = []
    for pid in marked(mark):
        try:
            leftover = Exact(pid, mark, "leftover")
        except (AssertionError, OSError):
            continue
        try:
            with contextlib.suppress(psutil.Error):
                psutil.Process(pid).resume()  # a suspended leftover still dies by kill
            leftover.kill()
            leftover.exited(5)
            retired.append(leftover.label)
        finally:
            leftover.close()
    return retired


def _redacted(value):
    if isinstance(value, str):
        value = re.sub(r"[A-Za-z]:[\\/]Users[\\/][^\\/]+", "<user-profile>", value)
        return re.sub(r"/home/[^/]+", "<home>", value)
    if isinstance(value, dict):
        return {_redacted(key): _redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_redacted(item) for item in value]
    return value


def revision(request) -> str:
    return request.config.getoption("--security-baseline-revision", default="") or "current"


def evidence(request, name: str, data: dict) -> None:
    data = _redacted(json.loads(json.dumps(data, default=str)))
    text = json.dumps(data, sort_keys=True, default=str)
    request.node.user_properties.append((name, text))
    print(f"MDA-EVIDENCE {name} {text}")
    if WINDOWS:
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / f"{name}-{revision(request)}.json").write_text(
            json.dumps(data, indent=2, sort_keys=True, default=str), encoding="utf8")


@pytest.fixture
def channel_modules(request, tmp_path, monkeypatch):
    from mediadl.utils import processes
    from mediadl.watch import player_proxy

    rev = request.config.getoption("--security-baseline-revision", default="")
    if not rev:
        return SimpleNamespace(processes=processes, proxy=player_proxy, baseline=False)
    directory = tmp_path / "player-channel-baseline"
    directory.mkdir()
    loaded = {}
    for name, relative in (("mediadl.utils.processes", "utils/processes.py"),
                           ("mediadl.watch.player_proxy", "watch/player_proxy.py")):
        captured = subprocess.run(["git", "show", f"{rev}:src/mediadl/{relative}"], cwd=ROOT,
                                  capture_output=True, check=True)
        path = directory / Path(relative).name
        path.write_bytes(captured.stdout)
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent, _, short = name.rpartition(".")
        monkeypatch.setattr(importlib.import_module(parent), short, module)
        spec.loader.exec_module(module)
        loaded[short] = module
    return SimpleNamespace(processes=loaded["processes"], proxy=loaded["player_proxy"], baseline=True)


def needs_channel(lab, why: str) -> None:
    if lab.baseline:
        pytest.skip(f"no baseline counterpart: {why}")


@pytest.fixture
def lab(channel_modules, qtbot, tmp_path, monkeypatch, request):
    proxy = channel_modules.proxy
    state = SimpleNamespace(
        players=[], children=[], exact=[], others=[], ticks=[], failures=[], pipes=[],
        mark=f"mda-channel-mark-{uuid.uuid4().hex}", gui=threading.get_ident(), inventory={},
        retire_gate=threading.Event(), baseline=channel_modules.baseline, proxy=proxy,
    )
    state.retire_gate.set()
    heartbeat = QTimer()
    heartbeat.setInterval(5)
    heartbeat.timeout.connect(lambda: state.ticks.append(time.monotonic()))
    pipes_before = probe.listed_player_pipes()

    def cleanup():
        # Registered before any actor, handle or Qt owner exists.
        heartbeat.stop()
        state.retire_gate.set()
        for player in state.players:
            if shiboken6.isValid(player):
                player.begin_shutdown()
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and not all(
                not shiboken6.isValid(player) or player.drained for player in state.players):
            qtbot.wait(10)
        drained = [shiboken6.isValid(player) and player.drained for player in state.players]
        killed = []
        for exact in [*state.exact, *state.others]:
            if exact.alive():
                killed.append(exact.label)
                with contextlib.suppress(psutil.Error):
                    psutil.Process(exact.pid).resume()
                exact.kill()
            assert exact.exited(5), f"cleanup could not retire {exact.label}"
        for child in state.children:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)
            for module in {channel_modules.processes, sys.modules["mediadl.utils.processes"]}:
                module.release_owned(child)
            for stream in (child.stdin, child.stdout, child.stderr):
                if stream is not None:
                    stream.close()
        state.inventory["leftovers_killed_by_cleanup"] = retired = retire_marked(state.mark)
        left = marked(state.mark) if retired else []
        for exact in [*state.exact, *state.others]:
            exact.close()
        for player in state.players:
            if shiboken6.isValid(player):
                player.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        # Other independent runners can create their own channels concurrently.
        # Only handles returned by our actual create_pair calls confer ownership.
        listed = probe.listed_player_pipes()
        pipes_left = sorted(listed & set(state.pipes))
        state.inventory.update({"players_drained_at_cleanup": drained, "killed_by_cleanup": killed,
                                "children_reaped": [child.poll() is not None for child in state.children],
                                "marked_left": left, "player_pipes_left": pipes_left})
        evidence(request, f"cleanup-{request.node.name}", state.inventory)
        assert not left, "test left marked processes behind"
        assert not pipes_left, "test left player pipes behind"

    request.addfinalizer(cleanup)
    if WINDOWS and not state.baseline:
        real_pair = proxy.player_channel.create_pair

        def observed_pair():
            pair = real_pair()
            state.pipes.append(probe.pipe_name(pair.parent))
            return pair

        monkeypatch.setattr(proxy.player_channel, "create_pair", observed_pair)
    for name, text in (("channel_actor.py", ACTOR), ("grandchild.py", GRANDCHILD), ("foreign.py", FOREIGN),
                       ("parent_death.py", PARENT_DEATH)):
        (tmp_path / name).write_text(text, encoding="utf8")
    shutil.copyfile(PEER, tmp_path / PEER.name)
    actor = tmp_path / "channel_actor.py"

    real_owned = proxy.processes.popen_owned
    real_retire = proxy.processes.retire_owned

    def spawn(*arguments, **options):
        child = real_owned(*arguments, **options)
        state.children.append(child)
        return child

    def retire(process, *, timeout):
        assert threading.get_ident() != state.gui, "retirement ran on the Qt thread"
        state.retire_gate.wait(20)
        real_retire(process, timeout=timeout)

    scoped = SimpleNamespace(**vars(proxy.processes))
    scoped.popen_owned = spawn
    scoped.retire_owned = retire
    monkeypatch.setattr(proxy, "processes", scoped)

    class Lease:
        def __init__(self, source):
            self.source = source

        def close(self):
            pass

    def create(scenario="serve"):
        player = proxy.PlayerProcess()
        state.players.append(player)
        control = tmp_path / f"control-{len(state.players)}"
        control.mkdir()
        # (token) for the private channel; (port, token) for a TCP baseline.
        player._build_command = lambda *arguments: [
            ACTOR_PYTHON, str(actor), str(SRC), "stdio" if len(arguments) == 1 else str(arguments[0]),
            arguments[-1], scenario, str(control), state.mark]
        player._watchdog.setInterval(10)
        player._restart_timer.setInterval(30)
        player.source_leases.acquire = Lease
        player.failed.connect(state.failures.append)
        player.control = control
        return player

    def settle(predicate, timeout):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            qtbot.wait(5)
        return True

    def own(index=-1):
        child = state.children[index]
        for player in state.players:
            path = player.control / str(child.pid)
            if path.exists():
                return path
        return None

    def ready(player, timeout=20):
        settle(lambda: player._process_ready and player._authorised, timeout)
        assert player._process_ready and player._authorised, "actor never authenticated"
        child = state.children[-1]
        exact = Exact(child.pid, state.mark, "actor")
        state.exact.append(exact)
        if WINDOWS and not state.baseline:
            state.pipes.append(probe.pipe_name(int(player._socket.socketDescriptor())))
        settle(lambda: own() is not None and (own() / "facts.json").exists(), 10)
        return exact, own()

    def ipc(directory):
        path = directory / "ipc.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line]

    def gap(since, until=None):
        ticks = [since, *[tick for tick in state.ticks if tick >= since and (until is None or tick <= until)]]
        if until is not None:
            ticks.append(until)
        return max((right - left for left, right in itertools.pairwise(ticks)), default=None)

    def endpoints(token, before):
        """What a same-user process can discover: listed pipes, the GUI's new
        loopback listeners, its socket fd paths, and the token from argv."""
        listen = probe.tcp_endpoints()["listen"] - before["listen"]
        found = {"token": token, "pipes": sorted(set(state.pipes)),
                 "tcp": sorted([host, port] for host, port in listen if host.startswith("127.")), "paths": []}
        if LINUX:
            for player in state.players:
                if shiboken6.isValid(player) and player._socket is not None:
                    found["paths"].append(f"/proc/{os.getpid()}/fd/{int(player._socket.socketDescriptor())}")
        return found

    def foreign(found, name="foreign"):
        path = tmp_path / f"{name}-{uuid.uuid4().hex}.json"
        path.write_text(json.dumps(found), encoding="utf8")
        completed = subprocess.run([ACTOR_PYTHON, str(tmp_path / "foreign.py"), str(path), state.mark],
                                   capture_output=True, timeout=60, stdin=subprocess.DEVNULL, **NO_WINDOW)
        assert completed.returncode == 0, completed.stderr.decode(errors="replace")[-2000:]
        return json.loads(completed.stdout)

    heartbeat.start()
    state.__dict__.update(create=create, settle=settle, ready=ready, own=own, ipc=ipc, gap=gap,
                          endpoints=endpoints, foreign=foreign, actor=actor, tmp=tmp_path,
                          pipes_before=pipes_before)
    return state


def touch(directory: Path, name: str) -> None:
    (directory / f"do-{name}").touch()


def read_json(path: Path, lab, timeout=10):
    assert lab.settle(path.exists, timeout), f"{path.name} never appeared"
    return json.loads(path.read_text(encoding="utf8"))


# --------------------------------------------------------------- T1 / T2


def test_t1_hello_ready_load_state_failed_routing_and_resume_after_restart(lab, qtbot, tmp_path, request):
    player = lab.create()
    a, b = tmp_path / "A.mp4", tmp_path / "B.mp4"
    a.write_bytes(b"source A")
    b.write_bytes(b"source B")
    (tmp_path / "fail.mp4").write_bytes(b"fail selected source")
    player.load(str(a))
    exact, own = lab.ready(player)
    assert lab.settle(lambda: player._last_applied == player._commands, 10), "LOAD was never applied"
    player.set_volume(41)
    assert lab.settle(lambda: player._last_applied == player._commands, 10), "command was never applied"
    applied_after_volume = (player._last_applied, player._commands)
    player.load(str(tmp_path / "fail.mp4"))
    assert lab.settle(lambda: bool(lab.failures), 10), "current FAILED was not routed"
    qtbot.wait(150)
    failures = list(lab.failures)
    player.load(str(b))
    assert lab.settle(lambda: player._last_applied == player._commands and player.ready_to_play, 10)
    old_token, old_socket = player._token, player._socket
    exact.kill()
    assert lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20), "no restart"
    _new_exact, new_own = lab.ready(player)
    assert lab.settle(lambda: any(m["t"] == "load" for m in lab.ipc(new_own)), 10)
    loads = [message["url"] for message in lab.ipc(new_own) if message["t"] == "load"]
    observed = {"applied_after_volume": applied_after_volume, "failures": failures,
                "first_loads": [m.get("url") for m in lab.ipc(own) if m["t"] == "load"],
                "resumed_loads": loads, "token_changed": player._token != old_token,
                "socket_replaced": player._socket is not old_socket}
    evidence(request, "t1-exchange", observed)
    fail_numbers = [m["n"] for m in lab.ipc(own) if m["t"] == "load"
                    and bytes.fromhex(m.get("_source_prefix", "")).startswith(b"fail")]
    assert applied_after_volume[0] == applied_after_volume[1]
    # The actor answered the failing LOAD with a stale FAILED (load_n - 1) and
    # the current one: only the current one reaches the person, once.
    assert len(fail_numbers) == 1 and failures == [f"owned failure {fail_numbers[0]}"], failures
    assert len(loads) == 1, "restart did not resume exactly one current source"
    assert player._url == str(b)
    assert [bytes.fromhex(m["_source_prefix"]) for m in lab.ipc(new_own) if m["t"] == "load"] == [b"source B"]
    assert loads[0] == str(b) if lab.baseline else re.fullmatch(r"mda://[0-9a-f]{32}", loads[0])
    assert observed["token_changed"] and observed["socket_replaced"]


def test_t2_quit_exits_cleanly_and_shutdown_drains(lab, qtbot, request):
    first = lab.create()
    first.start()
    exact, _own = lab.ready(first)
    child = lab.children[-1]
    began = time.perf_counter()
    first.stop()
    stop_seconds = time.perf_counter() - began
    assert lab.settle(lambda: first._process is None and first._release_jobs.idle, 10)
    second = lab.create()
    second.start()
    lab.ready(second)
    other = lab.children[-1]
    began_shutdown = time.monotonic()
    precise = time.perf_counter()
    second.begin_shutdown()
    returned = time.perf_counter() - precise
    assert lab.settle(lambda: second.drained, 10), "begin_shutdown never drained"
    observed = {"stop_seconds": stop_seconds, "stop_exit": child.returncode, "begin_shutdown_return": returned,
                "shutdown_exit": other.returncode, "drained": second.drained,
                "max_gui_gap_seconds": lab.gap(began_shutdown)}
    evidence(request, "t2-quit", observed)
    assert child.returncode == 0, "QUIT did not end the child by itself"
    assert other.returncode == 0
    assert stop_seconds < lab.proxy.STOP_TIMEOUT_SECONDS + 0.4
    assert returned < 0.05 and observed["max_gui_gap_seconds"] < 0.3
    assert not exact.alive()


# --------------------------------------------------------------- T3


def test_t3_child_crash_gives_prompt_eof_and_a_new_channel(lab, qtbot, request):
    player = lab.create()
    player.start()
    exact, _own = lab.ready(player)
    first_socket, first_token = player._socket, player._token
    first_pipe = lab.pipes[-1] if lab.pipes else None
    eof = []
    first_socket.disconnected.connect(lambda: eof.append(time.perf_counter()))
    player._watchdog.setInterval(5000)  # the channel, not the PID poll, must tell first
    killed_at = time.perf_counter()
    exact.kill()
    lab.settle(lambda: bool(eof), 5)
    player._watchdog.setInterval(10)
    assert lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20), "no restart after crash"
    lab.ready(player)
    observed = {"eof_after_kill_seconds": eof[0] - killed_at if eof else None,
                "new_token": player._token != first_token, "new_socket": player._socket is not first_socket,
                "old_socket_deleted": not shiboken6.isValid(first_socket) or first_socket.state()
                == QLocalSocket.LocalSocketState.UnconnectedState,
                "pipes": lab.pipes, "failures": lab.failures}
    evidence(request, "t3-crash", observed)
    assert eof, "the parent saw no end of stream when its child died"
    assert observed["eof_after_kill_seconds"] < 1.0
    assert observed["new_token"] and observed["new_socket"] and observed["old_socket_deleted"]
    if first_pipe is not None:
        assert lab.pipes[-1] != first_pipe, "a restart reused the former pipe"


@pytest.mark.parametrize("closing", ["parent-end", "gui-death"])
def test_t3_parent_end_closing_ends_the_child(lab, tmp_path, request, closing):
    needs_channel(lab, "the channel primitive does not exist in the baseline")
    from mediadl.watch import player_channel

    control = tmp_path / "control-direct"
    control.mkdir()
    holder = None
    if closing == "parent-end":
        pair = player_channel.create_pair()
        try:
            child = subprocess.Popen([ACTOR_PYTHON, str(lab.actor), str(SRC), "stdio", "owned-token", "serve",
                                      str(control), lab.mark], stdin=pair.child, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, **NO_WINDOW)
        finally:
            os.close(pair.child)
        pid = child.pid
    else:
        holder = subprocess.Popen([ACTOR_PYTHON, str(tmp_path / "parent_death.py"), str(SRC), str(lab.actor),
                                   str(control), lab.mark], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, **NO_WINDOW)
        pid = json.loads(holder.stdout.readline())["pid"]
    exact = Exact(pid, lab.mark, "direct-actor")
    lab.others.append(exact)
    own = control / str(pid)
    read_json(own / "facts.json", lab)
    closed_at = time.perf_counter()
    if closing == "parent-end":
        player_channel.close_parent(pair.parent)
    else:
        holder.stdin.write(b"die\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
        holder.stdout.close()
        holder.stdin.close()
    ended = exact.exited(5)
    observed = {"closing": closing, "child_exited": ended, "seconds": time.perf_counter() - closed_at,
                "saw_eof": (own / "eof.json").exists(),
                "holder_exit": None if holder is None else holder.returncode}
    if closing == "parent-end":
        child.wait(timeout=5)
        observed["exit_code"] = child.returncode
    evidence(request, f"t3-parent-closing-{closing}", observed)
    assert ended and observed["saw_eof"], "the child did not end on its parent's end of stream"
    assert observed["seconds"] < 2.0
    if closing == "parent-end":
        assert observed["exit_code"] == 0


# --------------------------------------------------------------- T4


def test_t4_half_frame_publishes_nothing_until_complete(lab, qtbot, request):
    player = lab.create()
    player.start()
    _exact, own = lab.ready(player)
    lab.settle(lambda: player._last_applied == player._commands and player.ready_to_play, 10)
    positions = []
    player.stateChanged.connect(lambda: positions.append(player.position))
    touch(own, "half")
    qtbot.wait(400)
    during = {"position": player.position, "seen": list(positions), "buffer": len(player._buffer)}
    touch(own, "rest")
    assert lab.settle(lambda: player.position == 55.5, 5), "the completed frame was never published"
    observed = {"during_half": during, "after": player.position}
    evidence(request, "t4-half-frame", observed)
    assert 55.5 not in during["seen"] and during["position"] != 55.5, "a half frame was published"
    assert during["buffer"] > 0, "the half frame never reached the parent"


@pytest.mark.parametrize("bad", ["oversize", "badjson", "burst", "wrong-token"])
def test_t4_bad_frames_close_the_channel_and_end_the_child(lab, qtbot, request, caplog, bad):
    player = lab.create("wrong-token" if bad == "wrong-token" else "serve")
    positions = []
    player.stateChanged.connect(lambda: positions.append(player.position))
    with caplog.at_level(logging.DEBUG):
        player.start()
        child = lab.children[-1]
        first_socket = player._socket
        if bad == "wrong-token":
            exact = Exact(child.pid, lab.mark, "actor")
            lab.exact.append(exact)
        else:
            exact, own = lab.ready(player)
            touch(own, bad)
        ended = lab.settle(lambda: not exact.alive(), 10)  # the GUI loop keeps turning
        player._restart_timer.setInterval(30)
        restarted = lab.settle(lambda: len(lab.children) > 1, 15)
    observed = {"bad": bad, "child_ended": ended, "exit": child.poll(), "restarted": restarted,
                "authorised_with_wrong_token": bad == "wrong-token" and player._authorised
                and player._socket is first_socket,
                "published": sorted({p for p in positions if p in (66.0, 67.0, 77.0)}),
                "warnings": [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING][:6]}
    evidence(request, f"t4-bad-{bad}", observed)
    assert not observed["authorised_with_wrong_token"]
    assert observed["published"] == [], "a frame from a broken batch was published"
    assert ended, "the child of a refused channel was left running"
    assert restarted, "no new generation after the refused channel"


# --------------------------------------------------------------- T5


def test_t5_stalled_parent_read_bounds_buffer_and_child_writes(lab, qtbot, request):
    player = lab.create()
    player.start()
    _exact, own = lab.ready(player)
    accepted = player._socket
    ipc = lab.proxy.ipc
    accepted.blockSignals(True)  # the GUI stops reading this channel
    samples = []
    try:
        touch(own, "backpressure")
        deadline = time.monotonic() + 8
        while not (own / "backpressure.json").exists() and time.monotonic() < deadline:
            samples.append(accepted.bytesAvailable())
            qtbot.wait(5)
        pressure = read_json(own / "backpressure.json", lab)
    finally:
        accepted.blockSignals(False)
    observed = {"read_buffer": accepted.readBufferSize(), "max_buffered": max(samples, default=0),
                "child_written": pressure["written"], "frame": pressure["frame"],
                "seconds": pressure["seconds"]}
    evidence(request, "t5-stalled-parent", observed)
    assert 0 < accepted.readBufferSize() <= ipc.MAX_SOCKET_BYTES
    assert observed["max_buffered"] <= accepted.readBufferSize(), "Qt buffered beyond its cap"
    assert observed["max_buffered"] > 0, "the pressure never reached the parent"
    # Without kernel flow control a stalled reader would let the child write
    # ~1 GB in 3 s; the pipe/socketpair stops it near its own buffers.
    assert observed["child_written"] <= 2 * 1024 * 1024, observed


def test_t5_suspended_child_overflows_parent_send_and_recovers(lab, qtbot, request, caplog):
    player = lab.create()
    source = lab.tmp / "resume.mp4"
    source.write_bytes(b"source resumed after overflow")
    player.load(str(source))
    exact, _own = lab.ready(player)
    lab.settle(lambda: player._last_applied == player._commands, 10)
    socket = player._socket
    process = psutil.Process(exact.pid)
    process.suspend()  # a real OS stop of the exact child
    pending, sent = [], 0
    with caplog.at_level(logging.WARNING):
        deadline = time.monotonic() + 20
        while player._socket is socket and time.monotonic() < deadline:
            pending.append(socket.bytesToWrite())
            player.set_volume(sent % 100)
            sent += 1
            if sent % 50 == 0:
                qtbot.wait(1)
        overflowed = player._socket is not socket
        lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 30)
    with contextlib.suppress(psutil.Error):
        process.resume()
    replaced = len(lab.children) > 1 and player._process_ready
    loads = []
    if replaced:
        _new, new_own = lab.ready(player)
        lab.settle(lambda: any(m["t"] == "load" for m in lab.ipc(new_own)), 10)
        loads = [m["url"] for m in lab.ipc(new_own) if m["t"] == "load"]
    observed = {"overflowed": overflowed, "commands_sent": sent, "max_pending": max(pending, default=0),
                "replaced": replaced, "loads_after": loads,
                "overflow_logged": any("переполнен" in r.getMessage() for r in caplog.records)}
    evidence(request, "t5-suspended-child", observed)
    assert overflowed and observed["overflow_logged"], "the parent kept queueing to a stopped child"
    assert observed["max_pending"] <= lab.proxy.MAX_PENDING_BYTES
    assert replaced and len(loads) == 1, "no recovery after the overflow"
    assert player._url == str(source)
    assert [bytes.fromhex(m["_source_prefix"]) for m in lab.ipc(new_own) if m["t"] == "load"] == [source.read_bytes()]


# --------------------------------------------------------------- T6 / T7 / T8


def test_t6_stale_generation_cannot_reach_the_new_generation(lab, qtbot, request):
    before = probe.tcp_endpoints()
    player = lab.create()
    player.start()
    exact, _own = lab.ready(player)
    old_token = player._token
    old_endpoints = lab.endpoints(old_token, before)
    exact.kill()
    assert lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20)
    _new, _new_own = lab.ready(player)
    current_socket = player._socket
    found = lab.endpoints(old_token, before)
    found["pipes"] = sorted(set(found["pipes"]) | set(old_endpoints["pipes"]))
    found["tcp"] = sorted({tuple(item) for item in [*found["tcp"], *old_endpoints["tcp"]]})
    attempts = lab.foreign(found, "stale")
    qtbot.wait(300)
    still = player._socket is current_socket and player._authorised
    player.seek(12.0)
    applied = lab.settle(lambda: player._last_applied == player._commands, 10)
    observed = {"attempts": attempts, "current_kept": still, "position": player.position,
                "applied_after": applied, "endpoints_tried": {k: v for k, v in found.items() if k != "token"}}
    evidence(request, "t6-stale-generation", observed)
    assert not any(attempt["opened"] for attempt in attempts), "a stale holder reached a player endpoint"
    assert still and applied and player.position != 999.0


def test_t7_no_listener_and_foreign_open_fails(lab, qtbot, request):
    before = probe.tcp_endpoints()
    player = lab.create()
    player.start()
    _exact, _own = lab.ready(player)
    after = probe.tcp_endpoints()
    new_listen = sorted(after["listen"] - before["listen"])
    new_established = sorted(after["established"] - before["established"])
    found = lab.endpoints(player._token, before)
    attempts = lab.foreign(found)
    # Qt's Unix QLocalSocket keeps an internal QTcpSocket subclass as its child;
    # only a TCP socket outside a QLocalSocket would be a TCP transport.
    tcp_sockets = [s for s in player.findChildren(QTcpSocket) if not isinstance(s.parent(), QLocalSocket)]
    observed = {"new_listen": new_listen, "new_established": new_established, "foreign": attempts,
                "qt_servers": len(player.findChildren(QTcpServer)), "tcp_sockets": len(tcp_sockets)}
    if not lab.baseline:
        descriptor = int(player._socket.socketDescriptor())
        if WINDOWS:
            name = probe.pipe_name(descriptor)
            observed.update(pipe=name.rsplit("\\", 1)[-1], new_pipes=sorted(set(lab.pipes)),
                            self_open=probe.open_pipe(name), dacl=probe.pipe_dacl(descriptor),
                            instances=probe.pipe_instances(descriptor))
        else:
            observed.update(unnamed=probe.unnamed_local_stream(descriptor),
                            unix_paths=probe.unix_socket_paths(descriptor))
    evidence(request, "t7-no-listener", observed)
    assert new_listen == [], "the GUI opened a TCP listener for the player"
    assert new_established == [], "the GUI holds a TCP connection to the player"
    assert observed["qt_servers"] == 0 and observed["tcp_sockets"] == 0
    assert found["pipes"] or found["tcp"] or found["paths"], "nothing to attack was discovered"
    assert not any(attempt["opened"] for attempt in attempts), "a foreign process opened the player IPC"
    if WINDOWS:
        expected = 2 if hasattr(player, "_media") else 1
        assert len(observed["new_pipes"]) == expected
        assert any(name.endswith(observed["pipe"]) for name in observed["new_pipes"])
        assert not observed["self_open"]["opened"] and observed["self_open"]["error"] in (5, 231)
        assert observed["instances"] == {"max": 1, "current": 1}
        aces = re.findall(r"\(([^)]*)\)", observed["dacl"])
        assert observed["dacl"].startswith("D:P") and len(aces) == 1 and aces[0].endswith(";OW"), observed["dacl"]
    else:
        assert observed["unnamed"] and observed["unix_paths"] == [], observed
        # ENXIO: a socket cannot be opened through procfs (EACCES/EPERM: not even reached).
        assert all(attempt.get("error") in (6, 13, 1) for attempt in attempts if "path" in attempt), attempts


@pytest.mark.parametrize("actor", ["taken", "naive-control"])
def test_t8_grandchild_inherits_no_channel_and_parent_still_sees_eof(lab, qtbot, request, actor):
    if actor == "naive-control":
        needs_channel(lab, "the control leaves the stdin channel untaken")
    before = probe.tcp_endpoints()
    player = lab.create("naive" if actor == "naive-control" else "serve")
    player.start()
    child = lab.children[-1]
    if actor == "naive-control":
        exact = Exact(child.pid, lab.mark, "actor")
        lab.exact.append(exact)
        assert lab.settle(lambda: lab.own() is not None and (lab.own() / "facts.json").exists(), 15)
        own = lab.own()
        if WINDOWS:
            lab.pipes.append(probe.pipe_name(int(player._socket.socketDescriptor())))
    else:
        exact, own = lab.ready(player)
    (own / "endpoints.json").write_text(json.dumps(lab.endpoints(player._token, before)), encoding="utf8")
    touch(own, "grandchild")
    spawned = read_json(own / "grandchild-spawned.json", lab)
    grandchild = Exact(spawned["pid"], lab.mark, "grandchild")
    lab.others.append(grandchild)
    report = read_json(own / "grandchild.json", lab, 20)
    socket = player._socket
    eof = []
    socket.disconnected.connect(lambda: eof.append(time.perf_counter()))
    player._watchdog.setInterval(5000)  # the channel, not the PID poll, must tell first
    lab.retire_gate.clear()  # hold the owner: the grandchild outlives its parent meanwhile
    killed_at = time.perf_counter()
    exact.kill()
    assert lab.settle(lambda: not exact.alive(), 5)
    lab.settle(lambda: bool(eof), 2)
    eof_in_window = list(eof)
    grandchild_alive_at_eof = grandchild.alive()
    player._watchdog.setInterval(10)
    lab.retire_gate.set()
    lab.settle(lambda: not grandchild.alive(), 10)
    observed = {"actor": actor, "grandchild": report,
                "eof_seconds": eof_in_window[0] - killed_at if eof_in_window else None,
                "eof_after_owner_retired": eof[0] - killed_at if eof else None,
                "grandchild_alive_at_eof": grandchild_alive_at_eof, "grandchild_retired": not grandchild.alive()}
    evidence(request, f"t8-grandchild-{actor}", observed)
    if actor == "naive-control":
        # Sensitivity: the same probe sees an inherited channel and a missing EOF.
        assert report["inherited"], "the inheritance probe missed an untaken stdin channel"
        assert not eof_in_window, "EOF arrived although a grandchild held the channel"
        return
    assert report["inherited"] == [], "the grandchild inherited the player channel"
    assert not report["stdin"]["channel"], "the grandchild's stdin is the channel"
    assert not any(attempt["opened"] for attempt in report["attempts"]), "the grandchild reached the player IPC"
    assert eof_in_window and observed["eof_seconds"] < 1.0, "the parent saw no EOF while the grandchild lived"
    assert grandchild_alive_at_eof, "the grandchild died before the EOF was measured"
    assert observed["grandchild_retired"], "the owner did not retire the grandchild"


# --------------------------------------------------------------- T9 / T10 / T11


def test_t9_gui_heartbeat_through_start_flood_crash_restart_and_shutdown(lab, qtbot, request):
    began = time.monotonic()
    player = lab.create()
    player.start()
    exact, own = lab.ready(player)
    phases = {"ready": lab.gap(began)}
    mark = time.monotonic()
    touch(own, "burst")
    assert lab.settle(lambda: not exact.alive(), 10), "the flooding child was not ended"
    assert lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20)
    phases["flood_and_restart"] = lab.gap(mark)
    second, _own = lab.ready(player)
    mark = time.monotonic()
    second.kill()
    assert lab.settle(lambda: len(lab.children) > 2 and player._process_ready, 20)
    phases["crash_and_restart"] = lab.gap(mark)
    lab.ready(player)
    mark = time.monotonic()
    player.begin_shutdown()
    assert lab.settle(lambda: player.drained, 10)
    phases["shutdown"] = lab.gap(mark)
    other = lab.create()
    other.start()
    lab.ready(other)
    mark = time.monotonic()
    other.stop()
    stop_gap = lab.gap(mark, time.monotonic())
    observed = {"max_gap_by_phase": phases, "stop_bounded_gap": stop_gap, "ticks": len(lab.ticks)}
    evidence(request, "t9-heartbeat", observed)
    assert all(value is not None and value < 0.3 for value in phases.values()), phases
    assert stop_gap < lab.proxy.STOP_TIMEOUT_SECONDS + 0.3, stop_gap


def _resources() -> dict:
    process = psutil.Process()
    return {"handles": process.num_handles()} if WINDOWS else {"fds": process.num_fds()}


def test_t10_fifty_restart_cycles_keep_handles_and_pipes_flat(lab, qtbot, request):
    import gc

    player = lab.create()
    exit_codes, started = [], [0]

    def cycle():
        assert player.start()
        started[0] += 1
        assert lab.settle(lambda: player._process_ready and player._authorised, 20)
        player.stop()
        assert lab.settle(lambda: player._process is None and player._release_jobs.idle
                          and getattr(player, "_retirement", None) is None, 10)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        # The production owner dropped this child after its retirement ACK;
        # the lab drops its own record too, so only real retention remains.
        child = lab.children.pop()
        assert child.poll() is not None
        exit_codes.append(child.returncode)
        assert all(stream is None or stream.closed for stream in (child.stdin, child.stdout, child.stderr))

    def resources():
        qtbot.wait(200)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        return _resources()

    for _ in range(3):
        cycle()
    warm = resources()
    middle = None
    for number in range(50):
        cycle()
        if number == 24:
            middle = resources()
    final = resources()
    sockets = [s for s in player.findChildren(QLocalSocket) if shiboken6.isValid(s)]
    tcp_left = [s for s in player.findChildren(QTcpSocket) if not isinstance(s.parent(), QLocalSocket)]
    observed = {"warm": warm, "after_25": middle, "after_50": final, "starts": started[0],
                "exit_codes": sorted(set(exit_codes)),
                "local_sockets_left": len(sockets), "tcp_sockets_left": len(tcp_left),
                "pipes_left": sorted(probe.listed_player_pipes() - lab.pipes_before)}
    evidence(request, "t10-leaks", observed)
    key = "handles" if WINDOWS else "fds"
    assert started[0] == 53 and observed["exit_codes"] == [0]
    # A per-start leak of even one handle/fd would show as >= 25 here.
    assert final[key] - warm[key] <= (12 if WINDOWS else 2), observed
    assert final[key] - middle[key] <= (8 if WINDOWS else 2), observed
    assert observed["local_sockets_left"] == 0 and observed["tcp_sockets_left"] == 0
    assert observed["pipes_left"] == []


def test_t11_child_stdin_is_the_channel_until_taken_then_reads_eof(lab, request):
    player = lab.create()
    player.start()
    _exact, own = lab.ready(player)
    facts = read_json(own / "facts.json", lab)
    evidence(request, "t11-stdin", facts)
    assert facts["before"]["channel"], "the private channel is not delivered on the child's stdin"
    assert not facts["after"]["channel"], "stdin still refers to the channel after the take"
    if WINDOWS:
        assert facts["after"]["std_handle_type"] == 2 and facts["after"]["fd0_type"] == 2  # NUL device
    else:
        assert facts["after"]["fd0"] == "char"
    assert facts["stdin_eof"] and facts["retake_refused"]
