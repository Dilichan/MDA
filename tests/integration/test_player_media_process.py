"""Real parent/child media separation, without loading a decoder or window.

The production PlayerProcess owns the real child and FileSource. The child
uses production MediaClient and the independently declared C callback ABI.
Own file/TCP inventories are observed before and after media reads. This is
transport/descriptor proof, not OS decoder isolation or a libmpv render test.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import sysconfig
import threading
import types
from pathlib import Path

import psutil

from mediadl.watch import player_proxy, player_sources
from tests.integration.test_player_channel import Exact

ROOT = Path(__file__).resolve().parents[2]


def transmitted_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from transmitted_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from transmitted_strings(item)


ACTOR = r'''import ctypes,hashlib,json,os,stat,sys,time
from pathlib import Path
repo,site,control,token,mark=sys.argv[1:6]
baseline=sys.argv[6]=='1'
sys.path[:0]=[str(Path(repo)/'src'),repo,site]
from tests.unit.player_channel_peer import Peer,stdin_facts
from tests.unit.mpv_stream_abi import Library
from mediadl.watch import player_channel
from mediadl.watch.player_media import MediaClient
import psutil
peer=Peer('stdio')
media=None if baseline else MediaClient(player_channel.Duplex(player_channel.take_child_channel(1)))
library=Library()
if media is not None:media.install(library,0x123456789)
raw_files=[]
directory=Path(control);directory.mkdir(exist_ok=True)
def put(name,value):
    path=directory/(name+'.tmp');path.write_text(json.dumps(value),encoding='utf8');path.replace(directory/(name+'.json'))
def facts():
    own=psutil.Process()
    if sys.platform=='win32':
        from ctypes import wintypes
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.GetStdHandle.argtypes=[wintypes.DWORD];kernel.GetStdHandle.restype=wintypes.HANDLE
        kernel.GetFileType.argtypes=[wintypes.HANDLE];kernel.GetFileType.restype=wintypes.DWORD
        stdout_null=kernel.GetFileType(kernel.GetStdHandle(0xfffffff5))==2
    else:stdout_null=stat.S_ISCHR(os.fstat(1).st_mode)
    return {'pid':os.getpid(),'files':[item.path for item in own.open_files()],
            'tcp':[(item.laddr.ip,item.laddr.port,item.status) for item in own.net_connections(kind='tcp')],
            'stdin':stdin_facts(),'stdout_null':stdout_null}
put('before',facts())
peer.send_all((json.dumps({'t':'hello','token':token})+'\n').encode())
peer.send_all(b'{"t":"ready","window":0}\n')
applied=0;loaded=False;pending=b'';last=0
def report():
    global last
    peer.send_all((json.dumps({'t':'state','ready':loaded,'paused':True,'seekable':loaded,
                              'duration':100,'position':0,'applied':applied})+'\n').encode())
    last=time.monotonic()
while True:
    chunk=peer.recv(.05)
    if chunk is None:
        if time.monotonic()-last>.1:report()
        continue
    if not chunk:break
    pending+=chunk
    while b'\n' in pending:
        line,pending=pending.split(b'\n',1)
        message=json.loads(line);applied=max(applied,message.get('n',0))
        if message.get('t')=='load':
            digest=hashlib.sha256();total=0
            if baseline:
                # The old host opens the raw LOAD path. Keep that exact
                # ordinary file open for the descriptor observation.
                source=open(message['url'],'rb');raw_files.append(source)
                while True:
                    block=source.read(1024*1024)
                    if not block:break
                    digest.update(block);total+=len(block)
                eof=0
            else:
                media.configure(message['sources'])
                code,info=library.open(message['url'])
                assert code==0
                buf=ctypes.create_string_buffer(1024*1024)
                while total<info.size(info.cookie):
                    count=info.read(info.cookie,buf,len(buf))
                    assert count>0
                    digest.update(buf.raw[:count]);total+=count
                eof=info.read(info.cookie,buf,1)
                info.close(info.cookie)
            put('read',{'load':message,'bytes':total,'sha256':digest.hexdigest(),'eof':eof,'facts':facts()})
            loaded=True
        elif message.get('t')=='quit':
            if media is not None:media.close()
            for source in raw_files:source.close()
            peer.close()
            end=time.monotonic()+2
            while media is not None and not media.drained and time.monotonic()<end:time.sleep(.005)
            drained=media is None or media.drained
            put('exit',{'drained':drained})
            os._exit(0 if drained else 4)
    report()
if media is not None:media.close()
for source in raw_files:source.close()
peer.close()
os._exit(5)
'''


def test_real_child_only_receives_opaque_media_and_has_no_selected_file_descriptor(
    request, qtbot, monkeypatch, tmp_path,
):
    player, exact, child = None, None, None
    module = player_proxy
    revision = request.config.getoption("--security-baseline-revision", default="")
    if revision:
        raw = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT.as_posix()}", "show",
             f"{revision}:src/mediadl/watch/player_proxy.py"],
            cwd=ROOT, capture_output=True, check=True,
        ).stdout
        saved = tmp_path / "baseline_player_proxy.py"
        saved.write_bytes(raw)
        name = "mediadl.watch._media_process_baseline"
        spec = importlib.util.spec_from_file_location(name, saved)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    control = tmp_path / "actor-control"
    control.mkdir()
    script = tmp_path / "media_actor.py"
    script.write_text(ACTOR, encoding="utf-8")
    mark = "mda-media-process-" + tmp_path.name

    def cleanup():
        if player is not None:
            player.begin_shutdown()
            qtbot.waitUntil(lambda: player.drained, timeout=6000)
        if child is not None:
            child.wait(timeout=3)
            if sys.platform == "win32":
                child._handle.Close()
        if exact is not None:
            exact.close()
        if player is not None:
            player.deleteLater()

    request.addfinalizer(cleanup)  # before the first player/channel/actor
    sources, source_threads = [], []
    source_module = types.SimpleNamespace(**vars(player_sources))
    real_open = source_module.open_source

    def open_source(source):
        assert child is not None, "selected bytes were opened before the child was spawned"
        assert (control / "before.json").exists(), "selected bytes opened before child HELLO"
        sources.append(source)
        source_threads.append(threading.get_ident())
        return real_open(source)

    source_module.open_source = open_source
    monkeypatch.setattr(module, "player_sources", source_module, raising=False)
    player = module.PlayerProcess()
    original_spawn = module.processes.popen_owned
    scoped = types.SimpleNamespace(**vars(module.processes))

    def spawn(*args, **kwargs):
        nonlocal child
        child = original_spawn(*args, **kwargs)
        return child

    scoped.popen_owned = spawn
    monkeypatch.setattr(module, "processes", scoped)
    player._build_command = lambda token: [
        sys._base_executable if sys.platform == "win32" else sys.executable,
        str(script), str(ROOT), sysconfig.get_path("purelib"), str(control), token, mark,
        "1" if revision else "0",
    ]
    path = tmp_path / "selected-video.bin"
    data = b"selected parent-owned bytes" * 1024
    path.write_bytes(data)
    failed = []
    player.failed.connect(failed.append)
    player.load(str(path))
    assert child is not None
    exact = Exact(child.pid, mark, "media-actor")
    qtbot.waitUntil(lambda: (control / "read.json").exists(), timeout=10000)
    receipt = json.loads((control / "read.json").read_text(encoding="utf-8"))
    before = json.loads((control / "before.json").read_text(encoding="utf-8"))
    path_transmitted = any(str(path) in item for item in transmitted_strings(receipt["load"]))
    print("MEDIA_PROCESS_FACTS " + json.dumps({
        "baseline": bool(revision), "bytes": receipt["bytes"],
        "selected_path_in_load": path_transmitted,
        "selected_file_open_in_child": str(path) in receipt["facts"]["files"],
        "selected_file_open_in_parent": str(path) in [item.path for item in psutil.Process().open_files()],
        "child_tcp_count": len(receipt["facts"]["tcp"]),
        "parent_opened_after_spawn": bool(sources),
        "stdin_neutralised": not receipt["facts"]["stdin"]["channel"],
        "stdout_neutralised": receipt["facts"]["stdout_null"],
    }))
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest() and receipt["bytes"] == len(data)
    assert receipt["eof"] == 0
    assert receipt["load"]["url"].startswith("mda://") and not path_transmitted
    assert receipt["load"]["sources"] == [{"url": receipt["load"]["url"], "size": len(data)}]
    assert sources == [str(path)]
    assert source_threads and all(item != threading.get_ident() for item in source_threads)
    for inventory in (before, receipt["facts"]):
        assert str(path) not in inventory["files"], "the decoder inherited/opened the selected local file"
        assert inventory["tcp"] == [], "the decoder still uses a loopback media connection"
        assert not inventory["stdin"]["channel"] and inventory["stdout_null"]
    assert str(path) in [item.path for item in psutil.Process().open_files()]
    qtbot.waitUntil(lambda: player.ready_to_play and player._last_applied == player._commands)
    player.begin_shutdown()
    qtbot.waitUntil(lambda: player.drained, timeout=5000)
    assert exact.exited(2) and child.returncode == 0
    assert str(path) not in [item.path for item in psutil.Process().open_files()]
    assert not failed
    assert json.loads((control / "exit.json").read_text(encoding="utf-8"))["drained"]
