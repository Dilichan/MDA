"""Native creation-to-Job ownership, including abrupt creator death.

The observer keeps an exact duplicated kernel process handle, not a recycled
PID. The crash occurs after the real CreateProcessW succeeds but before the
factory returns or any primary-thread resume. Run via scripts/test.ps1.
"""
from __future__ import annotations

import ctypes
import importlib.util
import inspect
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import pytest

from mediadl.utils import paths, processes
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_media_sandbox import probe_args
from tests.integration.test_windows_probe_limits import Extended

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/windows-atomic-job-20261104"
ORDINARY_EVIDENCE = ROOT / "Windows/work/windows-owned-creation-20261105"
pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="native Windows atomic Job creation")


class KernelOracle:
    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        for name, arguments, result in (
            ("IsProcessInJob", [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
            ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
            ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
            ("GetProcessId", [wintypes.HANDLE], wintypes.DWORD),
            ("GetProcessTimes", [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)], wintypes.BOOL),
            ("GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
            ("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                            wintypes.DWORD, wintypes.LPVOID], wintypes.BOOL),
            ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ):
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result

    def in_job(self, process, job):
        result = wintypes.BOOL()
        assert self.kernel.IsProcessInJob(process, job, ctypes.byref(result)), ctypes.WinError(ctypes.get_last_error())
        return bool(result.value)

    def created(self, handle):
        values = [wintypes.FILETIME() for _ in range(4)]
        assert self.kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in values))
        return (values[0].dwHighDateTime << 32) | values[0].dwLowDateTime

    def budget(self, job):
        result = Extended()
        assert self.kernel.QueryInformationJobObject(job, 9, ctypes.byref(result), ctypes.sizeof(result), None)
        return {"flags": result.basic.flags, "memory": result.job_memory,
                "cpu": result.basic.process_time, "job_cpu": result.basic.job_time}


@pytest.fixture(scope="module")
def selected_sources(request, tmp_path_factory):
    revision = request.config.getoption("--security-baseline-revision", default="")
    if not revision:
        return processes, ROOT / "src/mediadl/utils/processes.py", ROOT / "src/mediadl/utils/windows_media_sandbox.py"
    directory = tmp_path_factory.mktemp("atomic-immutable-baseline")
    for name in ("processes.py", "windows_media_sandbox.py"):
        captured = subprocess.run(["git", "show", f"{revision}:src/mediadl/utils/{name}"], cwd=ROOT,
                                  capture_output=True, check=True)
        (directory / name).write_bytes(captured.stdout)
    spec = importlib.util.spec_from_file_location("mediadl.utils._atomic_job_baseline", directory / "processes.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    request.addfinalizer(lambda: sys.modules.pop(spec.name, None))
    spec.loader.exec_module(module)
    return module, directory / "processes.py", directory / "windows_media_sandbox.py"


def spawn(api, factory, binary, stream, **options):
    # Baseline uses its supported API: RED must be real surviving ownership or
    # missing native membership, never a missing new keyword/signature error.
    if "atomic_job" in inspect.signature(api.popen_owned).parameters:
        options["atomic_job"] = True
    return api.popen_owned([str(binary), *probe_args(["-fd", "0", "fd:"])], popen_factory=factory,
        stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
        resource_limits=api.ProcessLimits(memory_bytes=512 * 1024 * 1024, cpu_seconds=60),
        creationflags=subprocess.CREATE_NO_WINDOW, **options)


def drain(api, child):
    api.stop_tree(child)
    child.wait(timeout=5)
    api.release_owned(child)
    for stream in (child.stdout, child.stderr):
        if stream is not None:
            stream.close()
    child._handle.Close()


CREATOR = r'''import ctypes,importlib.util,inspect,json,os,subprocess,sys
from ctypes import wintypes
from pathlib import Path
sys.path.insert(0,sys.argv[1])
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module;spec.loader.exec_module(module)
    return module
api=load('mediadl.utils._atomic_creator_owner',sys.argv[2])
sandbox=load('mediadl.utils._atomic_creator_sandbox',sys.argv[3])
binary,media,profile,observer,data=sys.argv[4:]
from mediadl.utils import paths
paths.app_data_dir=lambda:Path(data)
sandbox.PROFILE_NAME=profile
k=ctypes.WinDLL('kernel32',use_last_error=True)
bindings=(
 ('OpenProcess',[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD],wintypes.HANDLE),
 ('GetCurrentProcess',[],wintypes.HANDLE),
 ('DuplicateHandle',[wintypes.HANDLE,wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.HANDLE),wintypes.DWORD,wintypes.BOOL,wintypes.DWORD],wintypes.BOOL),
 ('IsProcessInJob',[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)],wintypes.BOOL),
 ('GetProcessTimes',[wintypes.HANDLE,*([ctypes.POINTER(wintypes.FILETIME)]*4)],wintypes.BOOL),
 ('CloseHandle',[wintypes.HANDLE],wintypes.BOOL))
for name,args,result in bindings:
 f=getattr(k,name);f.argtypes=args;f.restype=result
target=k.OpenProcess(0x40,False,int(observer));assert target,ctypes.WinError(ctypes.get_last_error())
job_holder={}
original_windows=sandbox._Windows
def windows():
 actual=original_windows();real_create=actual.kernel.CreateProcessW
 def create(*args):
  result=real_create(*args)
  if not result:return result
  child=ctypes.cast(args[-1],ctypes.POINTER(sandbox._ProcessInfo)).contents
  duplicate=wintypes.HANDLE()
  assert k.DuplicateHandle(k.GetCurrentProcess(),child.process,target,ctypes.byref(duplicate),0x101001,False,0),ctypes.WinError(ctypes.get_last_error())
  dates=[wintypes.FILETIME() for _ in range(4)]
  assert k.GetProcessTimes(child.process,*(ctypes.byref(date) for date in dates))
  membership=wintypes.BOOL()
  job=job_holder.get('handle')
  if job: assert k.IsProcessInJob(child.process,job,ctypes.byref(membership))
  print(json.dumps({'handle':duplicate.value,'pid':child.pid,'created':(dates[0].dwHighDateTime<<32)|dates[0].dwLowDateTime,'member_before_factory_return':bool(membership.value),'atomic_requested':bool(job)}),flush=True)
  os._exit(73)
 actual.kernel.CreateProcessW=create
 return actual
sandbox._Windows=windows
real_factory=sandbox.popen_factory(Path(binary))
def factory(*args,**kwargs):
 job_holder['handle']=kwargs.get('_owned_job')
 return real_factory(*args,**kwargs)
options={}
if 'atomic_job' in inspect.signature(api.popen_owned).parameters:options['atomic_job']=True
with open(media,'rb') as source:
 api.popen_owned([binary,'-v','error','-show_entries','format=duration','-of','json','-fd','0','fd:'],popen_factory=factory,resource_limits=api.ProcessLimits(memory_bytes=512*1024*1024,cpu_seconds=60),stdin=source,stdout=subprocess.PIPE,stderr=subprocess.PIPE,close_fds=True,creationflags=subprocess.CREATE_NO_WINDOW,**options)
raise AssertionError('CreateProcessW crash checkpoint was not reached')
'''


def test_creator_death_after_real_native_creation_cannot_orphan_suspended_child(
        selected_sources, pilot, media, tmp_path, request):
    _api, owner_source, sandbox_source = selected_sources
    oracle, holder = KernelOracle(), {"parent": None, "handle": None}

    def cleanup():
        # The observer's exact duplicate authorizes cleanup even for the old
        # suspended orphan. Cleanup is deliberately AFTER the death assertion.
        if holder["handle"] is not None:
            handle = holder["handle"]
            if oracle.kernel.WaitForSingleObject(handle, 0) == 258:
                assert oracle.kernel.TerminateProcess(handle, 99)
            assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
            oracle.kernel.CloseHandle(handle)
        if holder["parent"] is not None:
            drain(processes, holder["parent"])
        recover = getattr(pilot.candidate, "recover_profiles", None)
        if recover is not None:
            assert recover(), "crashed creator left a recoverable native profile"
    request.addfinalizer(cleanup)
    helper = tmp_path / "creator.py"
    helper.write_text(CREATOR, encoding="utf8")
    parent = processes.popen_owned([sys.executable, str(helper), str(ROOT / "src"), str(owner_source),
        str(sandbox_source), str(pilot.directory / "ffprobe.exe"), str(media),
        pilot.candidate.PROFILE_NAME, str(os.getpid()), str(paths.app_data_dir())], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
    holder["parent"] = parent
    output, error = parent.communicate(timeout=20)
    assert parent.returncode == 73, error
    observed = json.loads(output)
    holder["handle"] = observed["handle"]
    assert oracle.kernel.GetProcessId(holder["handle"]) == observed["pid"]
    assert oracle.created(holder["handle"]) == observed["created"]
    # The outer parent's Job is still open. Test cleanup has not run, no
    # child instructions resumed, and no watchdog termination was requested.
    result = oracle.kernel.WaitForSingleObject(holder["handle"], 3000)
    observed["wait_before_cleanup"] = result
    observed["parent_exit"] = parent.returncode
    observed["cleanup_executed"] = False
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    suffix = "baseline" if not observed["atomic_requested"] else "current"
    (EVIDENCE / f"abrupt-creator-{suffix}.json").write_text(json.dumps(observed, indent=2), encoding="utf8")
    assert result == 0, "real native suspended child survived creator death before factory return/Job assignment"
    assert observed["member_before_factory_return"]
    recover = getattr(pilot.candidate, "recover_profiles", None)
    if recover is not None:
        root = pilot.candidate.profile_records_root()
        assert len(list(root.glob("*.json"))) == 1, "crash did not preserve its durable allocation intent"
        value = json.loads(next(root.glob("*.json")).read_text())
        # Inspect real Windows storage before and after recovery, independently
        # of its HRESULT and the application's journal removal.
        from tests.integration.test_windows_profile_lifecycle import profile_directory
        api, sid = pilot.candidate._Windows(), wintypes.LPVOID()
        api.status(api.userenv.DeriveAppContainerSidFromAppContainerName(value["profile"], ctypes.byref(sid)))
        try:
            directory = profile_directory(api, sid).parent
        finally:
            api.security.FreeSid(sid)
        assert directory.is_dir()
        assert recover()
        assert not directory.exists() and not list(root.iterdir())


def test_real_membership_and_kernel_limits_exist_at_createprocess_return(
        selected_sources, pilot, media, request, monkeypatch):
    api, _owner_source, sandbox_source = selected_sources
    oracle, observed, children = KernelOracle(), [], []
    if sandbox_source == ROOT / "src/mediadl/utils/windows_media_sandbox.py":
        candidate = pilot.candidate
    else:
        spec = importlib.util.spec_from_file_location("mediadl.utils._atomic_membership_baseline", sandbox_source)
        candidate = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = candidate
        request.addfinalizer(lambda: sys.modules.pop(spec.name, None))
        spec.loader.exec_module(candidate)
        candidate.PROFILE_NAME = pilot.candidate.PROFILE_NAME
    holder = {}
    original_windows = candidate._Windows
    def windows():
        actual = original_windows()
        real_create = actual.kernel.CreateProcessW
        def create(*args):
            result = real_create(*args)
            if result:
                info = ctypes.cast(args[-1], ctypes.POINTER(candidate._ProcessInfo)).contents
                job = holder.get("job")
                observed.append({"member": bool(job) and oracle.in_job(info.process, job),
                                 "budget": oracle.budget(job) if job else None,
                                 "pid": info.pid, "created": oracle.created(info.process)})
            return result
        actual.kernel.CreateProcessW = create
        return actual
    monkeypatch.setattr(candidate, "_Windows", windows)
    factory = candidate.popen_factory(pilot.directory / "ffprobe.exe")
    def wrapped(*args, **kwargs):
        holder["job"] = kwargs.get("_owned_job")
        return factory(*args, **kwargs)
    request.addfinalizer(lambda: [drain(api, child) for child in reversed(children)])
    with media.open("rb") as source:
        child = spawn(api, wrapped, pilot.directory / "ffprobe.exe", source)
        children.append(child)
        output, error = child.communicate(timeout=15)
    assert child.returncode == 0 and float(json.loads(output)["format"]["duration"]) > 0, error
    assert len(observed) == 1 and observed[0]["pid"] == child.pid
    assert observed[0]["created"] == oracle.created(int(child._handle))
    assert observed[0]["member"], "kernel Job membership was absent when real CreateProcessW returned"
    assert observed[0]["budget"] == {"flags": 0x2202, "memory": 512 * 1024 * 1024,
                                      "cpu": 600_000_000, "job_cpu": 0}


def test_job_attribute_failure_is_fail_closed_before_native_create(pilot, media, request, monkeypatch):
    candidate, oracle, children = pilot.candidate, KernelOracle(), []
    original_windows, created, refused = candidate._Windows, [], []
    def windows():
        actual = original_windows()
        update, create = actual.kernel.UpdateProcThreadAttribute, actual.kernel.CreateProcessW
        def update_attribute(*args):
            if args[2] == 0x0002000D:
                refused.append(True)
                ctypes.set_last_error(50)
                return 0
            return update(*args)
        def create_process(*args):
            created.append(True)
            return create(*args)
        actual.kernel.UpdateProcThreadAttribute = update_attribute
        actual.kernel.CreateProcessW = create_process
        return actual
    monkeypatch.setattr(candidate, "_Windows", windows)
    request.addfinalizer(lambda: [drain(processes, child) for child in reversed(children)])
    # Real OS setup surrounds the injected native API refusal. A failed
    # fourth attribute cannot authorize a retry with the old three attributes.
    before = pilot.native.handle_count()
    with media.open("rb") as source:
        for _ in range(4):
            with pytest.raises(OSError):
                child = spawn(processes, candidate.popen_factory(pilot.directory / "ffprobe.exe"),
                              pilot.directory / "ffprobe.exe", source)
                children.append(child)
    assert len(refused) == 4 and not created
    assert pilot.native.handle_count() <= before + 1
    assert not processes._OWNED
    assert oracle.kernel.GetProcessId(-1) == os.getpid()


def test_factory_cannot_ignore_atomic_job_and_run_unassigned_child(pilot, media, request):
    children = []
    request.addfinalizer(lambda: [drain(processes, child) for child in reversed(children)])
    actual_factory = pilot.candidate.popen_factory(pilot.directory / "ffprobe.exe")
    def ignore_job(*args, **kwargs):
        kwargs.pop("_owned_job", None)
        child = actual_factory(*args, **kwargs)
        children.append(child)
        return child
    with media.open("rb") as source, pytest.raises(OSError, match="Job"):
        spawn(processes, ignore_job, pilot.directory / "ffprobe.exe", source)
    assert len(children) == 1 and children[0].poll() is not None
    assert children[0] not in processes._OWNED


def test_actual_probe_service_uses_atomic_job_for_metadata_sample_cancel_and_next(
        pilot, media, tmp_path, monkeypatch):
    from mediadl.media.ffprobe_service import FFprobeService
    from tests.integration.test_windows_media_sandbox import (
        test_actual_probe_cancellation_reaps_old_process_before_next_selection as cancel_and_next,
    )
    original, observed = processes.popen_owned, []
    def owned(*args, **kwargs):
        observed.append(kwargs.get("atomic_job", False))
        return original(*args, **kwargs)
    with monkeypatch.context() as boundary:
        boundary.setattr(processes, "popen_owned", owned)
        service = FFprobeService(pilot.directory / "ffprobe.exe", flat_media=True)
        assert service.probe(media, timeout=15).duration > 0
        assert service.sample_bitrates(media, seconds=1, timeout=15)
        cancel_and_next(pilot, media, tmp_path, boundary)
    assert observed == [True] * 4
    assert not processes._OWNED


def test_default_ordinary_owned_launch_remains_compatible(selected_sources, request):
    api, _owner_source, _sandbox_source = selected_sources
    children = []
    request.addfinalizer(lambda: [drain(api, child) for child in reversed(children)])
    child = api.popen_owned([sys._base_executable, "-c", "print('ordinary-owned-ready')"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(child)
    output, error = child.communicate(timeout=15)
    assert child.returncode == 0 and output.strip() == b"ordinary-owned-ready", error
    oracle = KernelOracle()
    assert oracle.in_job(int(child._handle), api._OWNED[child]._job._handle)
    actual = oracle.budget(api._OWNED[child]._job._handle)
    assert actual["flags"] == 0x2000 and actual["memory"] == actual["cpu"] == 0


ORDINARY_CREATOR = r'''import _winapi,ctypes,importlib.util,json,os,subprocess,sys
from ctypes import wintypes
sys.path.insert(0,sys.argv[1])
spec=importlib.util.spec_from_file_location('mediadl.utils._ordinary_crash_owner',sys.argv[2])
api=importlib.util.module_from_spec(spec);sys.modules[spec.name]=api;spec.loader.exec_module(api)
observer,mode,binary=sys.argv[3:]
k=ctypes.WinDLL('kernel32',use_last_error=True)
for name,args,result in (
 ('OpenProcess',[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD],wintypes.HANDLE),
 ('GetCurrentProcess',[],wintypes.HANDLE),
 ('DuplicateHandle',[wintypes.HANDLE,wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.HANDLE),wintypes.DWORD,wintypes.BOOL,wintypes.DWORD],wintypes.BOOL),
 ('GetProcessTimes',[wintypes.HANDLE,*([ctypes.POINTER(wintypes.FILETIME)]*4)],wintypes.BOOL),
 ('IsProcessInJob',[wintypes.HANDLE,wintypes.HANDLE,ctypes.POINTER(wintypes.BOOL)],wintypes.BOOL),
 ('CloseHandle',[wintypes.HANDLE],wintypes.BOOL)):
 function=getattr(k,name);function.argtypes=args;function.restype=result
target=k.OpenProcess(0x40,False,int(observer));assert target,ctypes.WinError(ctypes.get_last_error())
holder={}
real_job_init=api._WindowsJob.__init__
def job_init(self,*args,**kwargs):
 real_job_init(self,*args,**kwargs);holder['job']=self._handle
api._WindowsJob.__init__=job_init
def receipt(handle,pid,phase,flags):
 duplicate=wintypes.HANDLE()
 assert k.DuplicateHandle(k.GetCurrentProcess(),handle,target,ctypes.byref(duplicate),0x101001,False,0),ctypes.WinError(ctypes.get_last_error())
 dates=[wintypes.FILETIME() for _ in range(4)]
 assert k.GetProcessTimes(handle,*(ctypes.byref(value) for value in dates))
 member=wintypes.BOOL();assert k.IsProcessInJob(handle,holder['job'],ctypes.byref(member))
 print(json.dumps({'handle':duplicate.value,'pid':pid,'created':(dates[0].dwHighDateTime<<32)|dates[0].dwLowDateTime,'member':bool(member.value),'phase':phase,'flags':flags}),flush=True)
real_create=_winapi.CreateProcess
def create(*args,**kwargs):
 result=real_create(*args,**kwargs)
 if mode=='after-create':
  receipt(result[0],result[2],'after-real-create',args[5]);os._exit(73)
 return result
_winapi.CreateProcess=create
try:
 from mediadl.utils import windows_process_creation as common
except ImportError:
 common=None
if common is not None:
 real_init=common.WindowsCreation.__init__
 def native_init(self,*args,**kwargs):
  real_init(self,*args,**kwargs);real_native=self.kernel.CreateProcessW
  def native_create(*values):
   result=real_native(*values)
   if result and mode=='after-create':
    process=ctypes.cast(values[-1],ctypes.POINTER(common.ProcessInfo)).contents
    receipt(process.process,process.pid,'after-real-CreateProcessW',values[5]);os._exit(73)
   return result
  self.kernel.CreateProcessW=native_create
 common.WindowsCreation.__init__=native_init
child=api.popen_owned([binary,'-c','import time; time.sleep(120)'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW)
receipt(int(child._handle),child.pid,'after-owned-return',0)
os._exit(74)
'''


@pytest.mark.parametrize("mode", ["after-create", "after-owned-return"])
def test_ordinary_creator_death_never_leaves_exact_child_alive(selected_sources, tmp_path, request, mode):
    _api, owner_source, _sandbox_source = selected_sources
    oracle, holder = KernelOracle(), {"parent": None, "child": None}
    revision = request.config.getoption("--security-baseline-revision", default="") or "current"

    def cleanup():
        if holder["child"] is not None:
            handle = holder["child"]
            if oracle.kernel.WaitForSingleObject(handle, 0) == 258:
                assert oracle.kernel.TerminateProcess(handle, 99)
            assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
            oracle.kernel.CloseHandle(handle)
            holder["child"] = None
        if holder["parent"] is not None:
            drain(processes, holder["parent"])
        (ORDINARY_EVIDENCE / f"cleanup-{revision}-{mode}.json").write_text(json.dumps({
            "exact_child_reaped": holder["child"] is None,
            "creator_reaped": holder["parent"] is None or holder["parent"].poll() is not None,
            "os_profiles_created": 0,
        }, indent=2), encoding="utf8")

    request.addfinalizer(cleanup)  # before helper or OS process allocation
    ORDINARY_EVIDENCE.mkdir(parents=True, exist_ok=True)
    helper = tmp_path / "ordinary_creator.py"
    helper.write_text(ORDINARY_CREATOR, encoding="utf8")
    parent = processes.popen_owned([sys.executable, str(helper), str(ROOT / "src"),
        str(owner_source), str(os.getpid()), mode, sys._base_executable],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **processes.quiet_kwargs())
    holder["parent"] = parent
    output, error = parent.communicate(timeout=15)
    assert parent.returncode == (73 if mode == "after-create" else 74), error
    observed = json.loads(output)
    holder["child"] = observed["handle"]
    assert oracle.kernel.GetProcessId(holder["child"]) == observed["pid"]
    assert oracle.created(holder["child"]) == observed["created"]
    if mode == "after-create":
        assert observed["flags"] & 4, "crash oracle did not capture a suspended child"
    observed["wait_before_cleanup"] = oracle.kernel.WaitForSingleObject(holder["child"], 2000)
    observed["cleanup_executed"] = False
    observed["creator_exit"] = parent.returncode
    (ORDINARY_EVIDENCE / f"observed-{revision}-{mode}.json").write_text(
        json.dumps(observed, indent=2), encoding="utf8")
    assert observed["wait_before_cleanup"] == 0, "ordinary suspended child survived real creator death"
    assert observed["member"], "child was outside its exact owner's Job at the captured boundary"


@pytest.mark.parametrize("input_mode,merged", [(None, False), ("null", False), ("pipe", False), ("pipe", True)])
def test_ordinary_atomic_launch_preserves_quoting_environment_cwd_and_stdio(
        selected_sources, tmp_path, request, input_mode, merged):
    api, _owner_source, _sandbox_source = selected_sources
    children = []
    request.addfinalizer(lambda: [drain(api, child) for child in reversed(children)])
    working = tmp_path / "owned рабочая папка"
    working.mkdir()
    arguments = ["plain", "two words", 'quoted"argument', "trailing\\", "", "кириллица"]
    program = r'''import ctypes,json,os,sys
from ctypes import wintypes
k=ctypes.WinDLL('kernel32');k.GetCurrentProcess.restype=wintypes.HANDLE;k.GetPriorityClass.argtypes=[wintypes.HANDLE]
value={'argv':sys.argv[2:],'cwd':os.getcwd(),'env':os.environ['MDA_OWNED_TEST_VALUE']}
value['priority']=k.GetPriorityClass(k.GetCurrentProcess())
value['stdin']=sys.stdin.buffer.read().decode('utf8') if sys.argv[1]!='inherit' else 'not-read'
sys.stdout.buffer.write((json.dumps(value,ensure_ascii=False)+'\n').encode('utf8'));sys.stdout.buffer.flush()
sys.stderr.buffer.write(b'owned stderr marker\n');sys.stderr.buffer.flush()
'''
    incoming = subprocess.PIPE if input_mode == "pipe" else subprocess.DEVNULL if input_mode == "null" else None
    child = api.popen_owned([sys._base_executable, "-c", program,
        "inherit" if input_mode is None else "read", *arguments], stdin=incoming,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merged else subprocess.PIPE,
        env={**os.environ, "MDA_OWNED_TEST_VALUE": "owned env значение"}, cwd=working,
        text=True, encoding="utf8", errors="replace", bufsize=1,
        **processes.quiet_kwargs(low_priority=True))
    children.append(child)
    data = "owned input кириллица" if input_mode == "pipe" else None
    output, error = child.communicate(input=data, timeout=10)
    assert child.returncode == 0, error
    actual = json.loads(output.splitlines()[0])
    assert actual == {"argv": arguments, "cwd": str(working), "env": "owned env значение", "priority": 0x4000,
        "stdin": data if input_mode == "pipe" else "" if input_mode == "null" else "not-read"}
    assert "owned stderr marker" in (output if merged else error)
    assert (error is None) == merged
    assert KernelOracle().in_job(int(child._handle), api._OWNED[child]._job._handle)


def test_ordinary_cancel_reaps_exact_descendant_before_next_launch(selected_sources, request):
    api, _owner_source, _sandbox_source = selected_sources
    oracle, children, handles = KernelOracle(), [], []
    oracle.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    oracle.kernel.OpenProcess.restype = wintypes.HANDLE

    def cleanup():
        for child in reversed(children):
            drain(api, child)
        for handle in handles:
            assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
            oracle.kernel.CloseHandle(handle)

    request.addfinalizer(cleanup)
    actor = r'''import ctypes,json,subprocess,sys,time
from ctypes import wintypes
child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
k=ctypes.WinDLL('kernel32');k.GetProcessTimes.argtypes=[wintypes.HANDLE,*([ctypes.POINTER(wintypes.FILETIME)]*4)]
dates=[wintypes.FILETIME() for _ in range(4)];assert k.GetProcessTimes(int(child._handle),*(ctypes.byref(value) for value in dates))
print(json.dumps({'pid':child.pid,'created':(dates[0].dwHighDateTime<<32)|dates[0].dwLowDateTime}),flush=True)
time.sleep(120)
'''
    child = api.popen_owned([sys._base_executable, "-c", actor], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(child)
    reader = processes.PipeReader(child.stdout)
    output = bytearray()
    deadline = time.monotonic() + 10
    while b"\n" not in output:
        assert child.poll() is None, "ordinary tree actor exited before native identity receipt"
        assert time.monotonic() < deadline, "ordinary descendant was not created"
        chunk = reader.read(4096)
        if chunk:
            output.extend(chunk)
        assert len(output) <= 4096
        time.sleep(.005)
    receipt = json.loads(bytes(output))
    handle = oracle.kernel.OpenProcess(0x101000, False, receipt["pid"])
    assert handle, ctypes.WinError(ctypes.get_last_error())
    handles.append(handle)
    assert oracle.created(handle) == receipt["created"]
    assert oracle.in_job(handle, api._OWNED[child]._job._handle)
    api.stop_tree(child)
    child.wait(timeout=5)
    assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
    api.release_owned(child)
    assert child not in api._OWNED
    following = api.popen_owned([sys._base_executable, "-c", "print('owned next ready')"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(following)
    output, error = following.communicate(timeout=10)
    assert following.returncode == 0 and output.strip() == b"owned next ready", error


@pytest.mark.parametrize("refusal", ["initialize", "attribute", "create", "membership", "transfer"])
def test_ordinary_atomic_setup_refusal_never_falls_back_and_next_works(request, monkeypatch, refusal):
    import _winapi

    from mediadl.utils import windows_process_creation as common

    oracle, handles, children = KernelOracle(), [], []
    observed = {"initializes": 0, "updates": 0, "creates": 0, "members": [],
                "resumes": 0, "fallbacks": 0, "owner_waits": []}
    oracle.kernel.GetCurrentProcess.restype = wintypes.HANDLE
    oracle.kernel.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
        ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    oracle.kernel.DuplicateHandle.restype = wintypes.BOOL
    oracle.kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    oracle.kernel.GetProcessHandleCount.restype = wintypes.BOOL

    def handle_count():
        count = wintypes.DWORD()
        assert oracle.kernel.GetProcessHandleCount(oracle.kernel.GetCurrentProcess(), ctypes.byref(count))
        return count.value

    def cleanup():
        for child in reversed(children):
            drain(processes, child)
        for handle in handles:
            if oracle.kernel.WaitForSingleObject(handle, 0) == 258:
                assert oracle.kernel.TerminateProcess(handle, 99)
            assert oracle.kernel.WaitForSingleObject(handle, 5000) == 0
            assert oracle.kernel.CloseHandle(handle)
        (ORDINARY_EVIDENCE / f"cleanup-setup-{refusal}.json").write_text(json.dumps({
            "children_reaped": all(child.poll() is not None for child in children),
            "pipes_closed": all(stream is None or stream.closed for child in children
                                for stream in (child.stdout, child.stderr)),
            "observer_handle_count_closed": len(handles),
        }, indent=2), encoding="utf8")

    request.addfinalizer(cleanup)
    real_creation_init = common.WindowsCreation.__init__
    real_job_init = processes._WindowsJob.__init__
    real_transfer = common.WindowsCreation.transfer
    native_exit_code = _winapi.GetExitCodeProcess
    native_wait = _winapi.WaitForSingleObject
    calls = {"exit_code": [], "wait": []}

    def retained_transfer(info, target):
        real_transfer(info, target)
        children.append(target)

    def exit_code(handle):
        code = native_exit_code(handle)
        calls["exit_code"].append({"code": code, "native_wait0": oracle.kernel.WaitForSingleObject(handle, 0)})
        return code

    def wait(handle, timeout):
        result = native_wait(handle, timeout)
        calls["wait"].append({"timeout": timeout, "result": result})
        return result

    def creation_init(api, *args, **kwargs):
        real_creation_init(api, *args, **kwargs)
        update, create = api.kernel.UpdateProcThreadAttribute, api.kernel.CreateProcessW
        initialize = api.kernel.InitializeProcThreadAttributeList

        def initialize_attributes(*values):
            observed["initializes"] += 1
            if refusal == "initialize":
                ctypes.set_last_error(50)
                return 0
            return initialize(*values)

        def update_attribute(*values):
            if values[2] == common.JOB_LIST:
                observed["updates"] += 1
                if refusal == "attribute":
                    ctypes.set_last_error(50)
                    return 0
            return update(*values)

        def create_process(*values):
            observed["creates"] += 1
            if refusal == "create":
                ctypes.set_last_error(5)
                return 0
            result = create(*values)
            if result:
                process = ctypes.cast(values[-1], ctypes.POINTER(common.ProcessInfo)).contents
                duplicate = wintypes.HANDLE()
                own = oracle.kernel.GetCurrentProcess()
                assert oracle.kernel.DuplicateHandle(own, process.process, own,
                    ctypes.byref(duplicate), 0x101001, False, 0)
                handles.append(duplicate.value)
            return result

        api.kernel.UpdateProcThreadAttribute = update_attribute
        api.kernel.CreateProcessW = create_process
        api.kernel.InitializeProcThreadAttributeList = initialize_attributes

    def job_init(job, *args, **kwargs):
        real_job_init(job, *args, **kwargs)
        member, resume = job._kernel.IsProcessInJob, job._kernel.ResumeThread
        native_owner_wait = job._kernel.WaitForSingleObject

        def membership(handle, selected_job, result):
            success = member(handle, selected_job, result)
            value = ctypes.cast(result, ctypes.POINTER(wintypes.BOOL))
            observed["members"].append(bool(value.contents.value))
            if refusal == "membership":
                value.contents.value = False
            return success

        def resume_thread(handle):
            observed["resumes"] += 1
            return resume(handle)

        def owner_wait(handle, timeout):
            result = native_owner_wait(handle, timeout)
            observed["owner_waits"].append({"timeout": timeout, "result": result})
            return result

        job._kernel.IsProcessInJob = membership
        job._kernel.ResumeThread = resume_thread
        job._kernel.WaitForSingleObject = owner_wait

    def fallback(*_args, **_kwargs):
        observed["fallbacks"] += 1
        pytest.fail("atomic setup refusal retried through CPython's post-hoc creation")

    def transfer(*_args, **_kwargs):
        raise OSError(5, "controlled native transfer refusal")

    count_before, owners_before = handle_count(), set(processes._OWNED)
    with monkeypatch.context() as fault:
        fault.setattr(common.WindowsCreation, "__init__", creation_init)
        fault.setattr(processes._WindowsJob, "__init__", job_init)
        fault.setattr(_winapi, "CreateProcess", fallback)
        fault.setattr(_winapi, "GetExitCodeProcess", exit_code)
        fault.setattr(_winapi, "WaitForSingleObject", wait)
        fault.setattr(common.WindowsCreation, "transfer", staticmethod(retained_transfer))
        if refusal == "transfer":
            fault.setattr(common.WindowsCreation, "transfer", staticmethod(transfer))
        with pytest.raises(OSError):
            child = processes.popen_owned([sys._base_executable, "-c", "raise RuntimeError('must not run')"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                **processes.quiet_kwargs())
            children.append(child)
    assert observed["initializes"] == (1 if refusal == "initialize" else 2)
    assert observed["updates"] == (0 if refusal == "initialize" else 1)
    assert observed["fallbacks"] == 0
    assert observed["creates"] == (0 if refusal in {"initialize", "attribute"} else 1)
    assert observed["resumes"] == 0
    if refusal == "membership":
        assert observed["members"] == [True], "membership oracle never observed a real Job-owned child"
    assert len(handles) == (1 if refusal in {"membership", "transfer"} else 0)
    retirement = []
    for handle in handles:
        code = wintypes.DWORD()
        assert oracle.kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        immediate = oracle.kernel.WaitForSingleObject(handle, 0)
        began = time.monotonic()
        eventual = oracle.kernel.WaitForSingleObject(handle, 5000)
        retirement.append({"immediate": immediate, "exit_code_at_return": code.value,
                           "eventual": eventual, "seconds": time.monotonic() - began})
    ORDINARY_EVIDENCE.mkdir(parents=True, exist_ok=True)
    (ORDINARY_EVIDENCE / f"setup-retirement-{refusal}.json").write_text(
        json.dumps({"observed": observed, "retirement": retirement, "native_calls": calls,
            "targets": [{"returncode": target.returncode,
                         "stdout_closed": target.stdout.closed, "stderr_closed": target.stderr.closed,
                         "stdout_reader_alive": getattr(target, "stdout_thread", None) is not None and target.stdout_thread.is_alive(),
                         "stderr_reader_alive": getattr(target, "stderr_thread", None) is not None and target.stderr_thread.is_alive()}
                        for target in children], "handles_before": count_before, "handles_after": handle_count(),
            "cleanup_executed": False}, indent=2),
        encoding="utf8")
    assert all(item["immediate"] == 0 for item in retirement), retirement
    assert set(processes._OWNED) == owners_before
    if refusal == "membership":
        # transfer observer intentionally retains a completed Popen plus its
        # reader Thread objects; global handle count is not comparable to a
        # pre-Popen baseline until their diagnostic lifetime ends. Check the
        # exact owned resources here, and close the observer in finalization.
        assert len(children) == 1 and children[0].poll() is not None
        assert children[0]._handle.closed, "failed adopted Popen retained its native handle until GC"
        assert children[0].stdout.closed and children[0].stderr.closed
        assert not children[0].stdout_thread.is_alive() and not children[0].stderr_thread.is_alive()
    else:
        assert handle_count() <= count_before + len(handles) + 1
    following = processes.popen_owned([sys._base_executable, "-c", "print('healthy after refusal')"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(following)
    output, error = following.communicate(timeout=10)
    assert following.returncode == 0 and output.strip() == b"healthy after refusal", error


def test_custom_windows_factory_without_atomic_contract_is_refused_before_allocation(monkeypatch):
    attempted = []

    def forbidden(*_args, **_kwargs):
        attempted.append(True)
        pytest.fail("unsupported custom factory or Job allocation was reached")

    monkeypatch.setattr(processes, "_WindowsJob", forbidden)
    with pytest.raises(OSError, match="atomic Job"):
        processes.popen_owned([sys._base_executable, "-c", "raise RuntimeError('must not run')"],
            popen_factory=forbidden, atomic_job=False)
    assert attempted == []


@pytest.mark.parametrize("entries", [
    [("Path", "earlier-path"), ("PATH", "later-path")],
    [("PATH", "earlier-path"), ("Path", "later-path")],
    [("MDA_ПУТЬ", "earlier-unicode"), ("mda_путь", "later-unicode")],
    [("MDA_ß", "sharp-s"), ("MDA_ss", "double-s")],
], ids=["path-upper-last", "path-title-last", "unicode-case-last", "sharp-s-distinct"])
def test_ordinary_environment_matches_native_last_insertion_case_rules(request, entries):
    """Use actual legacy CreateProcess as oracle, not Python upper/casefold."""
    children = []
    request.addfinalizer(lambda: [drain(processes, child) for child in reversed(children)])
    selected = [key for key, _value in entries]
    environment = {key: value for key, value in os.environ.items() if key.upper() != "PATH"}
    environment.update(entries)
    unchanged = list(environment.items())
    actor = r'''import ctypes,json,sys
from ctypes import wintypes
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.GetEnvironmentVariableW.argtypes=[wintypes.LPCWSTR,wintypes.LPWSTR,wintypes.DWORD];k.GetEnvironmentVariableW.restype=wintypes.DWORD
k.GetEnvironmentStringsW.restype=wintypes.LPVOID;k.FreeEnvironmentStringsW.argtypes=[wintypes.LPVOID]
k.CompareStringOrdinal.argtypes=[wintypes.LPCWSTR,ctypes.c_int,wintypes.LPCWSTR,ctypes.c_int,wintypes.BOOL]
keys=json.loads(sys.argv[1]);values={}
for key in keys:
 value=ctypes.create_unicode_buffer(32768);count=k.GetEnvironmentVariableW(key,value,len(value));assert 0<count<len(value);values[key]=value.value
raw=k.GetEnvironmentStringsW();assert raw
found=[];offset=0
try:
 while offset<1048576:
  value=ctypes.wstring_at(raw+offset*ctypes.sizeof(wintypes.WCHAR))
  if not value:break
  offset+=len(value)+1;name=value.split('=',1)[0]
  if any(k.CompareStringOrdinal(name,-1,key,-1,True)==2 for key in keys):found.append(name)
 else:raise AssertionError('native environment iteration bound')
finally:assert k.FreeEnvironmentStringsW(raw)
print(json.dumps({'values':values,'entries':sorted(found)},ensure_ascii=True))
'''
    command = [sys._base_executable, "-c", actor, json.dumps(selected)]
    control = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(control)
    output, error = control.communicate(timeout=10)
    assert control.returncode == 0, error
    expected = json.loads(output)
    if "MDA_ß" in selected:
        assert expected["values"] == {"MDA_ß": "sharp-s", "MDA_ss": "double-s"}
        assert len(expected["entries"]) == 2
    else:
        assert set(expected["values"].values()) == {entries[-1][1]}
        assert len(expected["entries"]) == 1
    owned = processes.popen_owned(command, env=environment, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, **processes.quiet_kwargs())
    children.append(owned)
    output, error = owned.communicate(timeout=10)
    assert owned.returncode == 0, error
    assert json.loads(output) == expected
    assert list(environment.items()) == unchanged, "creation mutated the caller's mapping"
    assert KernelOracle().in_job(int(owned._handle), processes._OWNED[owned]._job._handle)
