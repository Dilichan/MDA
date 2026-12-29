"""Actual player trees under the common process owner, on real Windows/Linux.

Production ``PlayerProcess.start`` launches a disposable no-window Python
actor: only ``_build_command`` is replaced (never ``--player-host``). The
actor root spawns a descendant which inherits the stderr pipe and holds the
current source file. Exact identities are observer handles (Windows) or
pidfds (Linux) checked against creation time; nothing is killed by a bare
PID. Qt, sockets, the diagnostic reader, the Job/marker owner and its strict
retirement are real. Only the worker's file-release probe can be gated, and
one refusal can be injected before the owner acts.

``--security-baseline-revision=<rev>`` loads that revision's immutable
``processes.py``/``player_proxy.py`` (in-process and in the creator child):
the same scenarios must then fail by behaviour, not by import or signature.
The actor takes the private IPC channel from stdin with the real
``player_channel.take_child_channel()``; against a TCP baseline it reaches
that revision's loopback port instead (``player_channel_peer``).
Run via ``scripts/test.ps1`` / ``scripts/test_linux.ps1``.
"""
from __future__ import annotations

import contextlib
import ctypes
import importlib
import importlib.util
import itertools
import json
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
from PySide6.QtNetwork import QHostAddress, QTcpSocket

from tests.unit import player_channel_probe as channel_probe

ROOT = Path(__file__).resolve().parents[2]
PEER = ROOT / "tests" / "unit" / "player_channel_peer.py"
SRC = ROOT / "src"
EVIDENCE = ROOT / "Windows/work/player-isolation-20261107/owned-tree"
WINDOWS = sys.platform == "win32"
LINUX = sys.platform.startswith("linux")
# A Windows venv python.exe is a launcher whose child is the interpreter; the
# actor must itself be the exact Popen root (as the frozen player is).
ACTOR_PYTHON = sys._base_executable if WINDOWS else sys.executable
UNCONFIRMED = "Не удалось подтвердить завершение проигрывателя"
CLOSE_REFUSED = "Закрытие канала диагностики плеера не подтверждено"
pytestmark = pytest.mark.skipif(not (WINDOWS or LINUX), reason="owned player trees exist on Windows and Linux")


DESCENDANT = r'''import json,os,subprocess,sys,time
from pathlib import Path
source,own,mode,mark=sys.argv[1:5]
own=Path(own)
held=open(source,'rb')  # Windows CPython opens without FILE_SHARE_DELETE.
os.write(2,b'owned descendant diagnostic\n')
value={'role':'descendant','pid':os.getpid()}
temporary=own/'descendant.tmp'
temporary.write_text(json.dumps(value),encoding='utf8');temporary.replace(own/'descendant.json')
if mode=='spawner':
    flags={'creationflags':0x08000000} if sys.platform=='win32' else {}
    births=open(own/'births.jsonl','a',encoding='utf8')
    while True:
        try:
            child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(0.4)',mark],
                stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,**flags)
            births.write(json.dumps({'pid':child.pid,'at':time.monotonic()})+'\n')
        except OSError as error:
            births.write(json.dumps({'error':getattr(error,'winerror',None) or error.errno,
                                     'at':time.monotonic()})+'\n')
        births.flush()
        time.sleep(0.02)
while True:
    time.sleep(1)
'''

ACTOR = r'''import json,os,subprocess,sys,time
from pathlib import Path
descendant,src,transport,token,scenario,control,source,mark=sys.argv[1:9]
sys.path.insert(0,src)
import player_channel_peer
media=player_channel_peer.MediaReader()  # Neutralise both stdio channels before fork.
# Like the real host: the private channel is taken from stdin first of all.
peer=player_channel_peer.Peer(transport) if transport=='stdio' else None
own=Path(control)/str(os.getpid())
own.mkdir(parents=True,exist_ok=True)
def put(name,value):
    temporary=own/(name+'.tmp')
    temporary.write_text(json.dumps(value),encoding='utf8');temporary.replace(own/name)
os.write(2,b'owned early root diagnostic\n')
flags={'creationflags':0x08000000} if sys.platform=='win32' else {}
if scenario=='creator' and sys.platform.startswith('linux'):
    from mediadl.watch.player_host import _guard_linux_parent
    put('guard.json',{'installed':_guard_linux_parent()})
    flags['start_new_session']=True  # detached descendant without its own parent-death guard
mode='spawner' if scenario=='freeze' else 'hold'
subprocess.Popen([sys.executable,descendant,source,str(own),mode,mark],
    stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=2,**flags)
deadline=time.monotonic()+20
while not (own/'descendant.json').exists():
    if time.monotonic()>deadline: raise SystemExit(3)
    time.sleep(.005)
put('root.json',{'role':'root','pid':os.getpid()})
if scenario=='creator':
    while True: time.sleep(1)  # no IPC: only the owner or parent-death contract ends it
if peer is None:
    peer=player_channel_peer.Peer(transport)  # immutable TCP baseline
peer.send_all((json.dumps({'t':'hello','token':token})+'\n').encode())
peer.send_all(b'{"t":"ready","window":0}\n')
pending=b''
log=open(own/'ipc.jsonl','a',encoding='utf8')
while True:
    if (own/'exit').exists():
        raise SystemExit(0)  # root exits first; its descendant stays behind
    try: chunk=peer.recv(.02)
    except OSError: raise SystemExit(0)
    if chunk is None: continue
    if not chunk: raise SystemExit(0)  # like the real host: lost IPC ends the root only
    pending+=chunk
    while b'\n' in pending:
        line,pending=pending.split(b'\n',1)
        message=json.loads(line)
        if message.get('t')=='load': message['_source_prefix']=media.read_prefix(message).hex()
        log.write(json.dumps(message)+'\n');log.flush()
        if message.get('t')=='load':
            peer.send_all((json.dumps({'t':'state','ready':True,'paused':True,'position':0.0,
                'duration':10.0,'seekable':True,'applied':message.get('n',0)})+'\n').encode())
        if message.get('t')=='quit':
            os.write(2,b'owned final root diagnostic\n')
            raise SystemExit(0)
'''

CREATOR = r'''import ctypes,importlib.util,json,os,sys,time
from pathlib import Path
actor,descendant,src,baseline,control,source,mark=sys.argv[1:8]
sys.path.insert(0,src)
import mediadl.utils,mediadl.watch
def override(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    parent,_,short=name.rpartition('.');setattr(sys.modules[parent],short,module)
if baseline:
    override('mediadl.utils.processes',os.path.join(baseline,'processes.py'))
    override('mediadl.watch.player_proxy',os.path.join(baseline,'player_proxy.py'))
from PySide6.QtCore import QCoreApplication
from mediadl.utils import processes
from mediadl.watch import player_proxy
app=QCoreApplication(['mda-owned-player-creator'])
player=player_proxy.PlayerProcess()
player._build_command=lambda *a:[sys._base_executable if sys.platform=='win32' else sys.executable,actor,descendant,src,'stdio' if len(a)==1 else str(a[0]),a[-1],'creator',control,source,mark]
player._url=source
assert player.start()
own=Path(control)/str(player._process.pid)
deadline=time.monotonic()+20
while not ((own/'root.json').exists() and (own/'descendant.json').exists()):
    assert time.monotonic()<deadline,'player actor did not report its tree'
    time.sleep(.01)
report={'root':json.loads((own/'root.json').read_text()),'descendant':json.loads((own/'descendant.json').read_text()),
        'owned':player._process in getattr(processes,'_OWNED',{}),'guard':None}
if (own/'guard.json').exists(): report['guard']=json.loads((own/'guard.json').read_text())
if sys.platform=='win32':
    from ctypes import wintypes
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];k.OpenProcess.restype=wintypes.HANDLE
    k.IsProcessInJob.argtypes=[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)];k.IsProcessInJob.restype=wintypes.BOOL
    k.CloseHandle.argtypes=[wintypes.HANDLE]
    owner=getattr(processes,'_OWNED',{}).get(player._process)
    job=owner._job._handle if owner is not None and owner._job is not None else None
    for role in ('root','descendant'):
        handle=k.OpenProcess(0x1000,False,report[role]['pid']);inside=wintypes.BOOL()
        report[role+'_in_owner_job']=bool(job and handle and k.IsProcessInJob(handle,job,ctypes.byref(inside)) and inside.value)
        if handle: k.CloseHandle(handle)
print(json.dumps(report),flush=True)
sys.stdin.readline()
os._exit(73)  # abrupt GUI death: no stop, finaliser, atexit or Qt teardown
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
    """Observer-held exact identity: kernel handle or pidfd, never a bare PID.

    The receipt is self-reported by the live process; once the handle or
    pidfd is open its PID cannot be reused, and the command line must carry
    this test's unique nonce.
    """

    def __init__(self, receipt: dict, nonce: str, tree: int = 0) -> None:
        self.pid = int(receipt["pid"])
        self.role, self.tree = receipt.get("role", "process"), tree
        if WINDOWS:
            self.handle = _Kernel.get().OpenProcess(0x00101001, False, self.pid)  # SYNC|QUERY_LIMITED|TERMINATE
            assert self.handle, ctypes.WinError(ctypes.get_last_error())
        else:
            self.handle = os.pidfd_open(self.pid)
        try:
            process = psutil.Process(self.pid)
            command, self.created = process.cmdline(), process.create_time()
        except psutil.Error as error:
            self.close()
            raise AssertionError(f"{self.role} exited before its exact identity was captured") from error
        if not any(nonce in argument for argument in command):
            self.close()
            raise AssertionError(f"{self.role} PID does not belong to this test")

    @property
    def label(self) -> str:
        return f"{self.role}:{self.tree}:{self.pid}"

    def exited(self, timeout: float = 0.0) -> bool:
        if WINDOWS:
            return _Kernel.get().WaitForSingleObject(self.handle, max(0, int(timeout * 1000))) == 0
        return bool(select.select([self.handle], [], [], timeout)[0])

    def alive(self) -> bool:
        return not self.exited(0)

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
    """Live processes carrying this test's unique argv mark (zombies are dead)."""
    found = []
    for candidate in psutil.process_iter(["cmdline", "status"]):
        with contextlib.suppress(psutil.Error):
            if candidate.info["status"] != psutil.STATUS_ZOMBIE and mark in (candidate.info["cmdline"] or []):
                found.append(candidate.pid)
    return found


def retire_marked(mark: str) -> list[str]:
    """Cleanup only: exact handles of leftovers carrying this test's unique mark."""
    retired = []
    for pid in marked(mark):
        try:
            leftover = Exact({"pid": pid, "role": "leftover"}, mark)
        except (AssertionError, OSError):
            continue  # It exited meanwhile.
        try:
            leftover.kill()
            leftover.exited(5)
            retired.append(leftover.label)
        finally:
            leftover.close()
    return retired


def _redacted(value):
    if isinstance(value, str):
        return re.sub(r"[A-Za-z]:[\\/]Users[\\/][^\\/]+", "<user-profile>", value)
    if isinstance(value, dict):
        return {_redacted(key): _redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(item) for item in value]
    return value


def evidence(request, name: str, data: dict) -> None:
    data = _redacted(json.loads(json.dumps(data, default=str)))
    text = json.dumps(data, sort_keys=True, default=str)
    request.node.user_properties.append((name, text))
    print(f"MDA-EVIDENCE {name} {text}")
    if WINDOWS:
        revision = request.config.getoption("--security-baseline-revision", default="") or "current"
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        (EVIDENCE / f"{name}-{revision}.json").write_text(json.dumps(data, indent=2, sort_keys=True,
                                                                     default=str), encoding="utf8")


def baseline_files(request, directory: Path) -> Path | None:
    revision = request.config.getoption("--security-baseline-revision", default="")
    if not revision:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    for relative in ("utils/processes.py", "watch/player_proxy.py"):
        captured = subprocess.run(["git", "show", f"{revision}:src/mediadl/{relative}"], cwd=ROOT,
                                  capture_output=True, check=True)
        (directory / Path(relative).name).write_bytes(captured.stdout)
    return directory


@pytest.fixture
def owned_modules(request, tmp_path, monkeypatch):
    from mediadl.utils import processes
    from mediadl.watch import player_proxy

    directory = baseline_files(request, tmp_path / "player-owned-baseline")
    if directory is None:
        return SimpleNamespace(processes=processes, proxy=player_proxy, baseline=None)
    loaded = {}
    for name, filename in (("mediadl.utils.processes", "processes.py"),
                           ("mediadl.watch.player_proxy", "player_proxy.py")):
        spec = importlib.util.spec_from_file_location(name, directory / filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        parent, _, short = name.rpartition(".")
        monkeypatch.setattr(importlib.import_module(parent), short, module)
        spec.loader.exec_module(module)
        loaded[short] = module
    return SimpleNamespace(processes=loaded["processes"], proxy=loaded["player_proxy"], baseline=directory)


@pytest.fixture
def lab(owned_modules, qtbot, tmp_path, monkeypatch, request):
    proxy = owned_modules.proxy
    state = SimpleNamespace(
        players=[], children=[], exact=[], unrelated=[], peers=[], pipes=[], spawns=[], retire_calls=[],
        refusals=[], after_retire=None, probes=[], leases={}, ticks=[], failures=[],
        gui=threading.get_ident(), mark=f"mda-owned-mark-{uuid.uuid4().hex}", inventory={},
        probe_entered=threading.Event(), probe_gate=threading.Event(),
    )
    state.probe_gate.set()
    heartbeat = QTimer()
    heartbeat.setInterval(5)
    heartbeat.timeout.connect(lambda: state.ticks.append(time.monotonic()))

    def cleanup():
        # Registered before any actor, handle or Qt owner exists. Assertions
        # already ran; exact identities authorise cleanup of the leftovers.
        heartbeat.stop()
        state.probe_gate.set()
        for player in state.players:
            if shiboken6.isValid(player):
                player.begin_shutdown()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline and not all(
                not shiboken6.isValid(player) or player.drained for player in state.players):
            qtbot.wait(10)
        drained = [shiboken6.isValid(player) and player.drained for player in state.players]
        killed = []
        for exact in [*state.exact, *state.unrelated]:
            if exact.alive():
                killed.append(exact.label)
                exact.kill()
            assert exact.exited(5), f"cleanup could not retire {exact.label}"
        for exact in state.unrelated:
            exact.popen.wait(timeout=5)
        for child in state.children:
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=5)
            for module in {owned_modules.processes, sys.modules["mediadl.utils.processes"]}:
                module.release_owned(child)
            if child.stderr is not None:
                child.stderr.close()
        for peer in state.peers:
            if shiboken6.isValid(peer):
                peer.abort()
                peer.deleteLater()
        # A baseline leaves untracked descendants of later trees behind.
        state.inventory["leftovers_killed_by_cleanup"] = retire_marked(state.mark)
        settle_until = time.monotonic() + 3
        while marked(state.mark) and time.monotonic() < settle_until:
            time.sleep(0.05)  # spawner children end themselves 0.4 s after birth
        left = marked(state.mark)
        for exact in [*state.exact, *state.unrelated]:
            exact.close()
        for player in state.players:
            if shiboken6.isValid(player):
                player.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        state.inventory.update({"players_drained_at_cleanup": drained, "killed_by_cleanup": killed,
                                "children_reaped": [child.poll() is not None for child in state.children],
                                "marked_left": left})
        evidence(request, f"cleanup-{request.node.name}", state.inventory)
        assert not left, "test left marked processes behind"

    request.addfinalizer(cleanup)
    actor, descendant = tmp_path / "owned_actor.py", tmp_path / "owned_descendant.py"
    actor.write_text(ACTOR, encoding="utf8")
    descendant.write_text(DESCENDANT, encoding="utf8")
    shutil.copyfile(PEER, tmp_path / PEER.name)

    real_owned = proxy.processes.popen_owned
    real_retire = getattr(proxy.processes, "retire_owned", None)

    def record_spawn(launch, *arguments, **options):
        record = {"alive_before": [exact.label for exact in state.exact if exact.alive()],
                  "thread_is_gui": threading.get_ident() == state.gui}
        child = launch(*arguments, **options)
        record["pid"] = child.pid
        state.children.append(child)
        state.spawns.append(record)
        return child

    def retire(process, *, timeout):
        call = {"pid": process.pid, "thread_is_gui": threading.get_ident() == state.gui}
        state.retire_calls.append(call)
        if state.refusals:
            call["refused"] = True
            raise state.refusals.pop(0)  # Before any physical action: the owner stays.
        real_retire(process, timeout=timeout)
        call["alive_after"] = [exact.label for exact in state.exact
                               if exact.tree == process.pid and exact.alive()]
        if state.after_retire is not None:
            call.update(state.after_retire(process))

    scoped = SimpleNamespace(**vars(proxy.processes))
    scoped.popen_owned = lambda *a, **k: record_spawn(real_owned, *a, **k)
    if real_retire is not None:
        scoped.retire_owned = retire
    monkeypatch.setattr(proxy, "processes", scoped)
    monkeypatch.setattr(proxy, "subprocess", SimpleNamespace(**{
        **vars(subprocess), "Popen": lambda *a, **k: record_spawn(subprocess.Popen, *a, **k)}))
    original_probe = proxy._wait_for_windows_file_release

    def probe(source):
        state.probes.append({"source": source, "thread_is_gui": threading.get_ident() == state.gui,
                             "alive": [exact.label for exact in state.exact if exact.alive()]})
        state.probe_entered.set()
        if threading.get_ident() != state.gui:
            state.probe_gate.wait(10)
        original_probe(source)

    monkeypatch.setattr(proxy, "_wait_for_windows_file_release", probe)

    class Lease:
        def __init__(self, source):
            self.source = source
            state.leases[source] = {"closed": False, "alive_at_close": None}

        def close(self):
            state.leases[self.source].update(closed=True, alive_at_close=[
                exact.label for exact in state.exact if exact.alive()])

    def create(scenario="hold"):
        player = proxy.PlayerProcess()
        state.players.append(player)
        control = tmp_path / f"control-{len(state.players)}"
        control.mkdir()
        # (token) for the private channel; (port, token) for a TCP baseline.
        player._build_command = lambda *arguments: [
            ACTOR_PYTHON, str(actor), str(descendant), str(SRC),
            "stdio" if len(arguments) == 1 else str(arguments[0]), arguments[-1], scenario,
            str(control), player._url, state.mark]
        player._watchdog.setInterval(10)
        player._restart_timer.setInterval(30)
        player.source_leases.acquire = Lease
        player.failed.connect(state.failures.append)
        player.control = control
        return player

    def source(name):
        path = tmp_path / f"source-{name}.mp4"
        path.write_bytes(b"owned disposable media " + name.encode())
        return path

    def identities(player, index=-1, timeout=20):
        child = state.children[index]
        own = player.control / str(child.pid)
        qtbot.waitUntil(lambda: (own / "root.json").exists() and (own / "descendant.json").exists(),
                        timeout=timeout * 1000)
        root = Exact(json.loads((own / "root.json").read_text()), str(player.control), tree=child.pid)
        state.exact.append(root)
        tail = Exact(json.loads((own / "descendant.json").read_text()), str(own), tree=child.pid)
        state.exact.append(tail)
        assert root.pid == child.pid
        return root, tail, own

    def positive_control():
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
        nonce = f"mda-unrelated-{uuid.uuid4().hex}"
        control = subprocess.Popen([ACTOR_PYTHON, "-c", "import time; time.sleep(120)", nonce],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, **flags)
        try:
            exact = Exact({"pid": control.pid, "role": "unrelated"}, nonce)
        finally:
            state.inventory.setdefault("unrelated_popen", []).append(control.pid)
        state.unrelated.append(exact)
        exact.popen = control
        return exact

    def ipc(own):
        path = own / "ipc.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line]

    def settle(predicate, timeout):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            qtbot.wait(5)
        return True

    def gap(since):
        ticks = [since, *[tick for tick in state.ticks if tick >= since]]
        return max((right - left for left, right in itertools.pairwise(ticks)), default=None)

    def retired(player):
        return getattr(player, "_retirement", None) is None and player._process is None

    heartbeat.start()
    state.__dict__.update(create=create, source=source, identities=identities, positive_control=positive_control,
                          ipc=ipc, settle=settle, gap=gap, retired=retired, proxy=proxy,
                          modules=owned_modules, current=real_retire is not None)
    return state


def ready(lab, player, timeout=20):
    lab.settle(lambda: player._process_ready and player._authorised, timeout)
    assert player._process_ready and player._authorised, "actor root never authenticated"
    if WINDOWS and not hasattr(player, "_server"):
        lab.pipes.append(channel_probe.pipe_name(int(player._socket.socketDescriptor())))


def stale_peer(lab, qtbot, player, token):
    if hasattr(player, "_server"):  # immutable TCP baseline: the former loopback peer
        peer = QTcpSocket()
        lab.peers.append(peer)
        peer.connectToHost(QHostAddress.SpecialAddress.LocalHost, player._server.serverPort())
        lab.settle(lambda: peer.state() == QTcpSocket.SocketState.ConnectedState
                   or peer.state() == QTcpSocket.SocketState.UnconnectedState, 2)
        peer.write((json.dumps({"t": "hello", "token": token}) + "\n").encode())
        peer.flush()
        qtbot.wait(100)
        return {"authorised": player._authorised and player._socket is not None,
                "peer_connected": peer.state() == QTcpSocket.SocketState.ConnectedState}
    # Replaces the TCP stale peer: nothing listens. A stale holder of the old
    # token can only try the former generation's pipe name and any player
    # pipe it can list (Windows); a Linux socketpair has no name to open.
    names = sorted({*lab.pipes, *channel_probe.listed_player_pipes()})
    attempts = [channel_probe.open_pipe(name) for name in names]
    qtbot.wait(100)
    return {"authorised": player._authorised and player._socket is not None,
            "peer_connected": any(attempt["opened"] for attempt in attempts), "attempts": attempts}


def test_root_exit_before_descendant_retires_tree_before_replacement_and_restores_only_C(
        lab, qtbot, request):
    """Crash path with LOAD B, LOAD C and a stale peer while retirement is pending."""
    player = lab.create()
    a, b, c = lab.source("A"), lab.source("B"), lab.source("C")
    player.load(str(a))
    ready(lab, player)
    root, tail, own = lab.identities(player)
    old_token = player._token
    control = lab.positive_control()
    lab.probe_gate.clear()
    began = time.monotonic()
    (own / "exit").touch()
    assert root.exited(5), "actor root did not exit on request"
    lab.settle(lambda: lab.probe_entered.is_set() or len(lab.children) > 1, 5)
    tail_alive_during_hold = tail.alive()
    stale = stale_peer(lab, qtbot, player, old_token)
    player.load(str(b))
    player.load(str(c))
    qtbot.wait(120)  # the 30 ms restart timer has fired meanwhile
    launched_during_hold = len(lab.children)
    a_held_during_hold = not lab.leases[str(a)]["closed"]
    lab.probe_gate.set()
    lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20)
    replaced = len(lab.children) > 1
    if replaced:
        _new_root, _new_tail, new_own = lab.identities(player, index=1)
        lab.settle(lambda: lab.leases.get(str(a), {}).get("closed"), 5)
        loads = [message["url"] for message in lab.ipc(new_own) if message["t"] == "load"]
    else:
        loads = []
    released = None
    if WINDOWS:
        moved = a.with_name("source-A-moved.mp4")
        try:
            a.replace(moved)
            released = True
        except PermissionError:
            released = False
    observed = {
        "tail_alive_during_hold": tail_alive_during_hold, "tail_alive_after": tail.alive(),
        "spawns": lab.spawns, "launched_during_hold": launched_during_hold,
        "retire_calls": lab.retire_calls, "probes": lab.probes, "stale_peer": stale,
        "a_held_during_hold": a_held_during_hold, "leases": lab.leases, "loads_after": loads,
        "unrelated_alive": control.alive(), "source_a_released": released,
        "max_gui_gap_seconds": lab.gap(began), "failures": lab.failures,
    }
    evidence(request, "root-before-descendant", observed)
    assert not tail.alive(), "descendant survived its exited root; the owner never retired the tree"
    assert replaced, "replacement backend never started after the owner's ACK"
    assert lab.spawns[1]["alive_before"] == [], "replacement backend started while the old tree was alive"
    assert launched_during_hold == 1, "a new backend started before the retirement ACK"
    assert not stale["authorised"], "stale IPC peer was accepted during retirement"
    if not hasattr(player, "_server"):
        assert not stale["peer_connected"], "a stale opener attached to a player channel"
    assert a_held_during_hold, "source A lease ended before the old tree's retirement ACK"
    assert lab.leases[str(a)]["closed"] and lab.leases[str(b)]["closed"]
    assert not any(label.split(":")[1] == str(root.pid) for label in lab.leases[str(a)]["alive_at_close"])
    assert not lab.leases[str(c)]["closed"], "current source C lost its lease"
    assert len(loads) == 1, "restored an intermediate or stale LOAD"
    assert player._url == str(c)
    assert [bytes.fromhex(message["_source_prefix"]) for message in lab.ipc(new_own)
            if message["t"] == "load"] == [c.read_bytes()]
    assert control.alive(), "unrelated positive-control process was terminated"
    assert released in (None, True), "Windows still held source A after retirement"
    assert all(not call["thread_is_gui"] for call in lab.retire_calls)
    assert all(not probe["thread_is_gui"] for probe in lab.probes)
    assert observed["max_gui_gap_seconds"] < 0.3, observed["max_gui_gap_seconds"]


def test_resume_retires_stale_tree_before_restoring_current_source(lab, qtbot, request):
    player = lab.create()
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    root, tail, _own = lab.identities(player)
    began = time.monotonic()
    player.system_suspend()
    player.system_resume()
    lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20)
    replaced = len(lab.children) > 1
    loads = []
    if replaced:
        _new_root, _new_tail, new_own = lab.identities(player, index=1)
        lab.settle(lambda: any(m["t"] == "load" for m in lab.ipc(new_own)), 5)
        loads = [message["url"] for message in lab.ipc(new_own) if message["t"] == "load"]
    observed = {"root_alive": root.alive(), "tail_alive": tail.alive(), "spawns": lab.spawns,
                "retire_calls": lab.retire_calls, "loads": loads, "max_gui_gap_seconds": lab.gap(began)}
    evidence(request, "resume-retirement", observed)
    assert not tail.alive(), "resume replaced the root but left its descendant alive"
    assert replaced, "resume never restored a backend"
    assert lab.spawns[1]["alive_before"] == [], "resume started a new backend before the old tree exited"
    assert len(loads) == 1
    assert player._url == str(a)
    assert [bytes.fromhex(message["_source_prefix"]) for message in lab.ipc(new_own)
            if message["t"] == "load"] == [a.read_bytes()]
    assert observed["max_gui_gap_seconds"] < 0.3, observed["max_gui_gap_seconds"]


def test_repeated_stop_and_quit_share_one_receipt_and_hold_source_until_ack(lab, qtbot, request):
    player = lab.create()
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    _root, tail, _own = lab.identities(player)
    lab.probe_gate.clear()
    began = time.monotonic()
    player.stop()
    player.stop()
    player.begin_shutdown()
    player.begin_shutdown()
    restarted = player.start()
    lab.settle(lambda: lab.probe_entered.is_set() or player.drained, 5)
    during = {"drained": player.drained, "a_closed": lab.leases[str(a)]["closed"],
              "tail_alive": tail.alive(), "children": len(lab.children)}
    lab.probe_gate.set()
    lab.settle(lambda: player.drained, 5)
    qtbot.wait(100)
    observed = {"during_hold": during, "drained": player.drained, "restart_accepted": restarted,
                "tail_alive": tail.alive(), "retire_calls": lab.retire_calls, "leases": lab.leases,
                "children": len(lab.children), "failures": lab.failures, "max_gui_gap_seconds": lab.gap(began)}
    evidence(request, "repeated-stop-quit", observed)
    assert not tail.alive(), "stop/quit acknowledged while the descendant was alive"
    assert not during["drained"] and not during["a_closed"], "drain or source release preceded the ACK"
    assert player.drained and lab.leases[str(a)]["closed"]
    assert not any(label.split(":")[1] == str(lab.children[0].pid)
                   for label in lab.leases[str(a)]["alive_at_close"])
    assert restarted is False and len(lab.children) == 1, "stop/quit resurrected a backend"
    assert len(lab.retire_calls) == 1, "repeated stop/quit submitted more than one receipt"
    assert lab.failures == []
    assert observed["max_gui_gap_seconds"] < 0.5 + 0.3, observed["max_gui_gap_seconds"]


def test_stop_during_pending_restart_cancels_the_cached_start(lab, qtbot, request):
    """Cancel: restart intent cached during retirement must not survive stop()."""
    player = lab.create()
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    root, tail, own = lab.identities(player)
    lab.probe_gate.clear()
    (own / "exit").touch()
    assert root.exited(5)
    lab.settle(lambda: lab.probe_entered.is_set() or len(lab.children) > 1, 5)
    qtbot.wait(120)  # crash restart timer fired: its start() is cached behind the receipt
    player.stop()
    lab.probe_gate.set()
    lab.settle(lambda: lab.retired(player) and player._release_jobs.idle, 5)
    qtbot.wait(200)
    observed = {"children": len(lab.children), "process_alive": player._process is not None,
                "tail_alive": tail.alive(), "drained": player.drained, "leases": lab.leases,
                "retire_calls": lab.retire_calls}
    evidence(request, "stop-cancels-cached-restart", observed)
    assert not tail.alive(), "stop left the exited root's descendant alive"
    assert len(lab.children) == 1, "stop() did not cancel the restart cached during retirement"
    assert player.drained and lab.leases[str(a)]["closed"]


def _refuse_then(lab, qtbot, request, follow_up):
    player = lab.create()
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    first = lab.children[0]
    _root, tail, _own = lab.identities(player)
    lab.refusals.append(OSError("controlled owner refusal"))
    player.stop()
    lab.settle(lambda: lab.failures or player.drained, 5)
    qtbot.wait(300)  # no automatic tight retry
    after_refusal = {
        "drained": player.drained, "failures": list(lab.failures), "calls": len(lab.retire_calls),
        "process_retained": player._process is first, "a_closed": lab.leases[str(a)]["closed"],
        "owner_retained": first in getattr(lab.modules.processes, "_OWNED", {}),
        "tail_alive": tail.alive(),
    }
    follow_up(player)
    lab.settle(lambda: player.drained, 5)
    qtbot.wait(100)
    observed = {"after_refusal": after_refusal, "drained": player.drained, "tail_alive": tail.alive(),
                "failures": lab.failures, "retire_calls": lab.retire_calls, "leases": lab.leases,
                "owner_left": first in getattr(lab.modules.processes, "_OWNED", {})}
    return player, first, tail, a, after_refusal, observed


def test_refused_retirement_keeps_owner_reports_once_and_explicit_stop_retries_once(lab, qtbot, request):
    player, first, _tail, a, refused, observed = _refuse_then(lab, qtbot, request, lambda p: p.stop())
    following = None
    if player.drained:
        assert player.start()
        lab.settle(lambda: len(lab.children) > 1 and player._process_ready, 20)
        following = lab.children[-1] if len(lab.children) > 1 else None
        if following is not None:
            # Late callbacks of the retired child cannot touch its successor.
            player._drain_diagnostics(first)
            if hasattr(player, "_poll_retirement"):
                player._poll_retirement()
            player._check_alive()
            qtbot.wait(100)
    observed["successor_kept"] = following is not None and player._process is following \
        and following.poll() is None
    evidence(request, "refused-retirement-stop", observed)
    assert not refused["drained"], "drained without the owner's physical receipt"
    assert refused["failures"] == [UNCONFIRMED], "refusal must be reported exactly once"
    assert refused["calls"] == 1, "refusal was retried automatically"
    assert refused["process_retained"] and refused["owner_retained"] and not refused["a_closed"]
    assert observed["drained"] and not observed["tail_alive"], "explicit stop did not retry the retirement"
    assert len(lab.retire_calls) == 2 and lab.failures == [UNCONFIRMED]
    assert lab.leases[str(a)]["closed"] and not observed["owner_left"]
    assert observed["successor_kept"], "late callbacks of the old child disturbed the successor"


def test_quit_after_refused_retirement_retries_once_and_drains(lab, qtbot, request):
    _player, _first, _tail, a, refused, observed = _refuse_then(
        lab, qtbot, request, lambda p: p.begin_shutdown())
    evidence(request, "refused-retirement-quit", observed)
    assert not refused["drained"], "drained without the owner's physical receipt"
    assert refused["failures"] == [UNCONFIRMED]
    assert observed["drained"] and not observed["tail_alive"], "quit after a refused retirement never retried it"
    assert len(lab.retire_calls) == 2 and lab.failures == [UNCONFIRMED]
    assert lab.leases[str(a)]["closed"]


def test_diagnostic_close_waits_for_tree_ack_and_refusal_keeps_owner(lab, qtbot, request, monkeypatch, caplog):
    import logging

    from mediadl.watch import player_diagnostics

    player = lab.create()
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    child = lab.children[0]
    _root, tail, _own = lab.identities(player)
    pipe_type = player_diagnostics.processes.PipeReader
    original = pipe_type.close
    attempts = []

    def close(reader):
        if reader.stream is child.stderr:
            attempts.append({"tail_alive": tail.alive(), "process_retained": player._process is child})
            if len(attempts) == 1:
                raise OSError(5, "controlled diagnostic close refusal")
        original(reader)

    monkeypatch.setattr(pipe_type, "close", close)
    with caplog.at_level(logging.DEBUG):
        player.stop()
        lab.settle(lambda: bool(attempts), 5)
        first_drained = player.drained
        lab.settle(lambda: player.drained, 5)
    warnings = [record for record in caplog.records if CLOSE_REFUSED in record.getMessage()]
    observed = {"attempts": attempts, "drained_after_refusal": first_drained, "drained": player.drained,
                "warnings": len(warnings), "failures": lab.failures, "tail_alive": tail.alive(),
                "descendant_diagnostic": "owned descendant diagnostic" in caplog.text}
    evidence(request, "diagnostic-close-order", observed)
    assert attempts and not attempts[0]["tail_alive"], "reader closed while an owned writer was alive"
    assert attempts[0]["process_retained"] and not first_drained, "close refusal acknowledged a drain"
    assert len(attempts) >= 2 and player.drained and child.stderr.closed
    assert len(warnings) == 1 and lab.failures == []
    assert observed["descendant_diagnostic"], "inherited descendant diagnostics were lost"


def test_births_during_retirement_never_escape_the_owner(lab, qtbot, request):
    player = lab.create("freeze")
    a = lab.source("A")
    player.load(str(a))
    ready(lab, player)
    _root, tail, own = lab.identities(player)
    births = own / "births.jsonl"
    lab.settle(lambda: births.exists() and births.read_text().count('"pid"') >= 10, 10)
    lab.after_retire = lambda _process: {"marked_at_ack": marked(lab.mark)}
    window = {}
    owner = getattr(lab.modules.processes, "_OWNED", {}).get(lab.children[0])
    if WINDOWS and lab.current and owner is not None and owner._job is not None:
        # Widen the real freeze-to-terminate window inside the actual owner:
        # births attempted meanwhile must be refused by the kernel limit.
        kernel = owner._job._kernel
        terminate, configure = kernel.TerminateJobObject, kernel.SetInformationJobObject

        def observed_configure(job, kind, value, size):
            window.setdefault("configured_at", []).append(time.monotonic())
            return configure(job, kind, value, size)

        def delayed_terminate(job, code):
            if "terminate_at" in window:
                # The later owner close after a successful retire terminates
                # the already empty Job again; only the retire call is timed.
                window["later_terminations"] = window.get("later_terminations", 0) + 1
                return terminate(job, code)
            window["refused_before"] = births.read_text().count('"error"')
            window["terminate_at"] = time.monotonic()
            time.sleep(0.3)
            window["refused_after"] = births.read_text().count('"error"')
            return terminate(job, code)

        kernel.TerminateJobObject = delayed_terminate
        kernel.SetInformationJobObject = observed_configure
    began = time.monotonic()
    player.stop()
    lab.settle(lambda: player.drained, 10)
    left_at_drained = marked(lab.mark)
    records = [json.loads(line) for line in births.read_text().splitlines() if line]
    observed = {"births": sum("pid" in record for record in records),
                "refused_births": [record["error"] for record in records if "error" in record],
                "records": records, "stop_at": began,
                "frozen_window": window, "retire_calls": lab.retire_calls, "drained": player.drained,
                "tail_alive": tail.alive(), "marked_at_drained": left_at_drained,
                "max_gui_gap_seconds": lab.gap(began)}
    if not player.drained and lab.current:
        receipt = player._retirement
        observed["pending_drain"] = {
            "process": player._process is not None, "socket": player._socket is not None,
            "retirement": None if receipt is None else [receipt.done.is_set(), receipt.ok],
            "retirement_timer": player._retirement_timer.isActive(),
            "shutdown_timer": player._shutdown_timer.isActive(),
            "release_job": not player._release_jobs.idle,
            "diagnostics": player._diagnostics is not None,
            "read_timer": player._read_timer.isActive(), "read_socket": player._read_socket is not None,
        }
        broker = getattr(player, "_media", None)
        if broker is not None:
            with broker._lock:
                observed["pending_drain"].update(
                    media_job=not player._media_jobs.idle, media_stopped=broker._stopped.is_set(),
                    media_receiver=broker._receiver.is_alive(), media_retirer=broker._retirer.is_alive(),
                    media_workers=sum(thread.is_alive() for thread, _stream in broker._threads),
                    media_sources=[(item.users, item.retired, item.closing, item.close_failed)
                                   for item in broker._sources.values()],
                    media_channel=not broker._channel.drained,
                )
    evidence(request, "births-during-retirement", observed)
    assert not tail.alive(), "spawning descendant survived the player's retirement"
    assert left_at_drained == [], "a descendant born during retirement escaped the owner"
    assert player.drained
    assert all(call.get("marked_at_ack") == [] for call in lab.retire_calls if "refused" not in call)
    if window:
        assert window["refused_after"] > window["refused_before"], "no birth was attempted in the frozen window"
        assert set(observed["refused_births"]) == {1816}, "frozen Job refused births with an unexpected error"


def _creator_run(request, tmp_path, observer_checks):
    from mediadl.utils import processes

    held = {"creator": None, "exact": [], "unrelated": None, "popen": None}
    mark = f"mda-owned-creator-{uuid.uuid4().hex}"

    def cleanup():
        killed = []
        for exact in held["exact"]:
            if exact.alive():
                killed.append(exact.label)
                exact.kill()
            assert exact.exited(5)
            exact.close()
        if held["unrelated"] is not None:
            held["unrelated"].kill()
            assert held["unrelated"].exited(5)
            held["unrelated"].close()
            held["popen"].wait(timeout=5)
        creator = held["creator"]
        if creator is not None:
            processes.stop_tree(creator)
            with contextlib.suppress(subprocess.TimeoutExpired):
                creator.wait(timeout=5)
            processes.release_owned(creator)
            for stream in (creator.stdin, creator.stdout, creator.stderr):
                if stream is not None:
                    stream.close()
        leftovers = retire_marked(mark)
        left = marked(mark)
        evidence(request, f"cleanup-{request.node.name}", {
            "killed_by_cleanup": killed, "leftovers_killed_by_cleanup": leftovers,
            "creator_reaped": creator is None or creator.poll() is not None, "marked_left": left})
        assert not left, "test left marked processes behind"

    request.addfinalizer(cleanup)
    for name, text in (("owned_actor.py", ACTOR), ("owned_descendant.py", DESCENDANT),
                       ("owned_creator.py", CREATOR)):
        (tmp_path / name).write_text(text, encoding="utf8")
    shutil.copyfile(PEER, tmp_path / PEER.name)
    control = tmp_path / "creator-control"
    control.mkdir()
    source = tmp_path / "source-A.mp4"
    source.write_bytes(b"owned disposable creator media")
    baseline = baseline_files(request, tmp_path / "creator-baseline")
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
    nonce = f"mda-unrelated-{uuid.uuid4().hex}"
    held["popen"] = subprocess.Popen([ACTOR_PYTHON, "-c", "import time; time.sleep(120)", nonce],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, **flags)
    held["unrelated"] = Exact({"pid": held["popen"].pid, "role": "unrelated"}, nonce)
    creator = processes.popen_owned([sys.executable, str(tmp_path / "owned_creator.py"),
        str(tmp_path / "owned_actor.py"), str(tmp_path / "owned_descendant.py"), str(SRC),
        str(baseline or ""), str(control), str(source), mark],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **flags)
    held["creator"] = creator
    reader = processes.PipeReader(creator.stdout)
    output = bytearray()
    deadline = time.monotonic() + 30
    while b"\n" not in output:
        assert creator.poll() is None, creator.stderr.read().decode(errors="replace")[-2000:]
        assert time.monotonic() < deadline, "creator never reported its player tree"
        chunk = reader.read(4096)
        if chunk:
            output.extend(chunk)
        time.sleep(0.005)
    report = json.loads(bytes(output).split(b"\n", 1)[0])
    root = Exact(report["root"], str(control), tree=report["root"]["pid"])
    held["exact"].append(root)
    tail = Exact(report["descendant"], str(control), tree=report["root"]["pid"])
    held["exact"].append(tail)
    creator.stdin.write(b"crash\n")
    creator.stdin.flush()
    creator.wait(timeout=10)
    observed = {"creator_exit": creator.returncode, "report": report,
                "root_exited_before_cleanup": root.exited(3), "descendant_exited_before_cleanup": tail.exited(3),
                "unrelated_alive": held["unrelated"].alive(), "cleanup_executed": False,
                "revision": request.config.getoption("--security-baseline-revision", default="") or "current"}
    observer_checks(observed, source)
    return observed


@pytest.mark.skipif(not WINDOWS, reason="Windows Job kill-on-close")
def test_windows_creator_death_kills_real_player_root_and_descendant(request, tmp_path):
    def file_release(observed, source):
        observed["source_released"] = False
        until = time.monotonic() + 1
        while time.monotonic() < until:
            try:
                source.replace(source.with_name("source-A-moved.mp4"))
                observed["source_released"] = True
                break
            except PermissionError:
                time.sleep(0.02)

    observed = _creator_run(request, tmp_path, file_release)
    evidence(request, "windows-creator-death", observed)
    assert observed["creator_exit"] == 73
    assert observed["root_exited_before_cleanup"], "player root survived abrupt GUI creator death"
    assert observed["descendant_exited_before_cleanup"], "player descendant survived abrupt GUI creator death"
    assert observed["unrelated_alive"], "unrelated positive-control process was terminated"
    assert observed["source_released"], "the dead tree still held the source file"
    assert observed["report"]["owned"] and observed["report"]["root_in_owner_job"]
    assert observed["report"]["descendant_in_owner_job"]


@pytest.mark.skipif(not LINUX, reason="Linux parent-death guard and marker owner")
def test_linux_creator_death_root_guard_and_descendant_limit(request, tmp_path):
    observed = _creator_run(request, tmp_path, lambda _observed, _source: None)
    evidence(request, "linux-creator-death", observed)
    assert observed["creator_exit"] == 73
    assert observed["report"]["guard"] == {"installed": True}
    assert observed["root_exited_before_cleanup"], "PDEATHSIG did not end the player root"
    assert observed["unrelated_alive"]
    if not observed["descendant_exited_before_cleanup"]:
        pytest.xfail("Known Linux limit: a detached descendant without PDEATHSIG survives abrupt "
                     "GUI death; the marker owner cannot scan after its process died")
