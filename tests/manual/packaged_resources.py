"""Check actual frozen resource samples, explicitly through platform runners.

Windows: MDA_TEST_WINDOWS_EXE points to the new dist/MDA/MDA.exe.
Deck: pass the built AppImage through deck_remote.ps1 -AppImagePath.
No installed application or real profile is modified.
"""

from __future__ import annotations

import contextlib
import dis
import hashlib
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import uuid
import zipfile
from pathlib import Path

import pytest

ANALYTICS_MODULES = {
    "mediadl",
    "mediadl.core.achievements", "mediadl.core.coverage", "mediadl.database.achievements",
    "mediadl.database.viewing", "mediadl.database.local_progress", "mediadl.database.migrations",
    "mediadl.services.local_progress", "mediadl.ui.controllers.playback_controller",
    "mediadl.ui.controllers.player_controller", "mediadl.ui.controllers.watch_controller",
    "mediadl.watch.local_copy", "mediadl.release_notes",
    "mediadl.watch.analytics", "mediadl.services.statistics", "mediadl.services.server_owner",
    "mediadl.ui.controllers.statistics_controller",
}


def _owned_root(tmp_path: Path) -> Path:
    if sys.platform == "win32":
        root = Path(os.environ["TMP"]).resolve(strict=True).parent
        assert (root / ".mda-test-owner.json").is_file()
    else:
        root_name = os.environ.get("MDA_TEST_RUN_ROOT")
        if not root_name:
            if not Path("/.dockerenv").is_file():
                pytest.skip("requires the isolated Deck or Linux Docker runner")
            root = Path("/tmp/mda-test").resolve(strict=True)
            assert root == Path("/tmp/mda-test")
            mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
            assert any(line.split()[4] == "/tmp" and " - tmpfs " in line for line in mounts)
            for name, folder in (
                ("HOME", "home"), ("XDG_RUNTIME_DIR", "runtime"),
                ("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"),
                ("XDG_CACHE_HOME", "cache"), ("TMPDIR", "temp"),
            ):
                assert Path(os.environ[name]).resolve(strict=True) == root / folder
        else:
            root = Path(root_name).resolve(strict=True)
            assert (root / ".owner").is_file()
    assert tmp_path.resolve(strict=True).is_relative_to(root)
    return root


def _samples(log: Path) -> list[dict]:
    if not log.exists():
        return []
    values = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if "resource_sample {" in line:
            values.append(json.loads(line.split("resource_sample ", 1)[1]))
    return values


@contextlib.contextmanager
def _packaged_desktop():
    if sys.platform != "win32":
        yield None, {}
        return
    from tests.unit.private_desktop import GENERIC_ALL, _user32

    user32 = _user32()
    name = f"mda-packaged-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    desktop = user32.CreateDesktopW(name, None, None, 0, GENERIC_ALL, None)
    assert desktop, "could not create a private desktop for the packaged application"
    try:
        # CPython STARTUPINFO does not expose lpDesktop. Prove the native
        # child's explicit desktop before allowing an actual GUI launch.
        with tempfile.TemporaryFile() as output:
            probe = _packaged_popen(
                [sys.executable, "-c", _DESKTOP_PROBE], env=os.environ.copy(),
                cwd=Path.cwd(), stdout=output, stderr=output, desktop_name=name,
            )
            try:
                probe.wait(timeout=10)
                output.seek(0)
                detail = output.read().decode("utf-8", errors="replace").strip()
            finally:
                probe.close()
        assert probe.returncode == 0 and detail == name, ("child did not enter the private desktop", detail)
        yield desktop, {"desktop_name": name}
    finally:
        assert user32.CloseDesktop(desktop), "packaged test desktop was not released"


_DESKTOP_PROBE = r'''
import ctypes
from ctypes import wintypes
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
user32.GetThreadDesktop.restype = wintypes.HANDLE
user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
desktop = user32.GetThreadDesktop(ctypes.windll.kernel32.GetCurrentThreadId())
name = ctypes.create_unicode_buffer(256)
needed = wintypes.DWORD()
assert user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed))
print(name.value)
'''


def _packaged_popen(arguments, *, env, cwd, stdout, stderr, desktop_name=None):
    if sys.platform != "win32":
        return subprocess.Popen(arguments, env=env, cwd=cwd, stdout=stdout, stderr=stderr)
    import ctypes
    import msvcrt
    from ctypes import wintypes as w

    from mediadl.utils.processes import _WindowsJob

    class Startup(ctypes.Structure):
        _fields_ = [
            ("cb", w.DWORD), ("lpReserved", w.LPWSTR), ("lpDesktop", w.LPWSTR), ("lpTitle", w.LPWSTR),
            ("dwX", w.DWORD), ("dwY", w.DWORD), ("dwXSize", w.DWORD), ("dwYSize", w.DWORD),
            ("dwXCountChars", w.DWORD), ("dwYCountChars", w.DWORD), ("dwFillAttribute", w.DWORD),
            ("dwFlags", w.DWORD), ("wShowWindow", w.WORD), ("cbReserved2", w.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)), ("hStdInput", w.HANDLE),
            ("hStdOutput", w.HANDLE), ("hStdError", w.HANDLE),
        ]

    class Information(ctypes.Structure):
        _fields_ = [("hProcess", w.HANDLE), ("hThread", w.HANDLE),
                    ("dwProcessId", w.DWORD), ("dwThreadId", w.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                      w.BOOL, w.DWORD, ctypes.c_void_p, w.LPCWSTR,
                                      ctypes.POINTER(Startup), ctypes.POINTER(Information)]
    kernel.CreateProcessW.restype = w.BOOL
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    startup = Startup(cb=ctypes.sizeof(Startup), lpDesktop=f"WinSta0\\{desktop_name}", dwFlags=0x100)
    information = Information()
    command = ctypes.create_unicode_buffer(subprocess.list2cmdline(arguments))
    environment = ctypes.create_unicode_buffer("\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0")
    with Path(os.devnull).open("rb") as input_stream:
        handles = [msvcrt.get_osfhandle(stream.fileno()) for stream in (input_stream, stdout, stderr)]
        inherited = {handle: os.get_handle_inheritable(handle) for handle in handles}
        startup.hStdInput, startup.hStdOutput, startup.hStdError = handles
        try:
            for handle in inherited:
                os.set_handle_inheritable(handle, True)
            assert kernel.CreateProcessW(arguments[0], command, None, None, True,
                                         subprocess.CREATE_NO_WINDOW | 0x4 | 0x400, environment,
                                         str(cwd), ctypes.byref(startup), ctypes.byref(information)), (
                "native private desktop launch failed", ctypes.get_last_error(),
            )
        finally:
            for handle, original in inherited.items():
                os.set_handle_inheritable(handle, original)
    kernel.CloseHandle(information.hThread)

    class Process:
        pid = information.dwProcessId
        returncode = None
        _handle = information.hProcess

        def poll(self):
            if self.returncode is None:
                code = w.DWORD()
                assert kernel.GetExitCodeProcess(self._handle, ctypes.byref(code))
                if code.value != 259:
                    self.returncode = code.value
                    kernel.CloseHandle(self._handle)
                    self._handle = None
            return self.returncode

        def wait(self, timeout):
            if self.poll() is None:
                verdict = kernel.WaitForSingleObject(self._handle, int(timeout * 1000))
                if verdict == 258:
                    raise subprocess.TimeoutExpired(arguments, timeout)
                assert verdict == 0, "native packaged process wait failed"
            return self.poll()

        def terminate(self):
            if self.poll() is None:
                job.stop()

        kill = terminate

        def close(self):
            job.close()
            if self._handle is not None:
                self.wait(timeout=3)

    process = Process()
    try:
        job = _WindowsJob()
    except BaseException:
        kernel.TerminateProcess(process._handle, 1)
        kernel.CloseHandle(process._handle)
        raise
    try:
        job.assign_and_resume(process)
    except BaseException:
        kernel.TerminateProcess(process._handle, 1)
        process.close()
        raise
    return process


def _windows_windows(pid: int, desktop: int) -> list[int]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumDesktopWindows.argtypes = [wintypes.HANDLE, callback_type, wintypes.LPARAM]
    user32.EnumDesktopWindows.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    found = []

    @callback_type
    def visit(window, _unused):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(window):
            found.append(window)
        return True

    ctypes.set_last_error(0)
    enumerated = user32.EnumDesktopWindows(desktop, visit, 0)
    error = ctypes.get_last_error()
    # The owned headless desktop can have no top-level windows. Reject a
    # real API failure; a zero result without an error means an empty set.
    assert enumerated or error == 0, f"EnumDesktopWindows failed: {error}"
    return found


def _close_windows_window(pid: int, desktop: int) -> bool:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    found = _windows_windows(pid, desktop)
    posted = [user32.PostMessageW(window, 0x0010, 0, 0) for window in found]
    return any(posted)


def _assert_processes_closed(identities: dict[int, float]) -> None:
    import psutil

    remaining = []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        remaining = []
        for pid, created in identities.items():
            try:
                process = psutil.Process(pid)
                if process.create_time() == created and process.status() != psutil.STATUS_ZOMBIE:
                    remaining.append(pid)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
        if not remaining:
            return
        time.sleep(0.05)
    assert not remaining, f"packaged application left owned processes alive: {remaining}"


def _quit_deck_service(runtime: Path) -> None:
    from mediadl.ui.bridge import API_VERSION

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(runtime / "mda" / "control.sock"))
        client.sendall(json.dumps({"id": 1, "version": API_VERSION, "method": "app.quit", "params": {}}).encode()
                       + b"\n")
        reply = b""
        deadline = time.monotonic() + 3
        while b"\n" not in reply:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "packaged app.quit acknowledgement timed out"
            client.settimeout(remaining)
            chunk = client.recv(65536)
            assert chunk, "packaged app.quit socket closed before acknowledgement"
            reply += chunk
            assert len(reply) < 65536
        response = json.loads(reply.split(b"\n", 1)[0])
        assert response["id"] == 1 and response["ok"] is True


def _check_windows_modules(executable: Path) -> None:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(executable))
    pyz = archive.open_embedded_archive("PYZ.pyz")
    assert {"psutil", "psutil._pswindows", "mediadl.utils.bounded_logging",
            "mediadl.services.resource_monitor"} <= set(pyz.toc)
    assert list((executable.parent / "_internal" / "psutil").glob("_psutil_windows*.pyd"))


def _packaged_raw_limit(executable: Path) -> int:
    from PyInstaller.archive.readers import CArchiveReader

    pyz = CArchiveReader(str(executable)).open_embedded_archive("PYZ.pyz")
    assert set(pyz.toc) >= ANALYTICS_MODULES
    module = pyz.extract("mediadl.services.statistics")
    previous = None
    for instruction in dis.get_instructions(module):
        if instruction.opname in {"STORE_NAME", "STORE_GLOBAL"} and instruction.argval == "RAW_ROWS":
            assert previous is not None and previous.opname == "LOAD_CONST"
            assert previous.argval == 100_000, "frozen application has the previous archive row limit"
            return previous.argval
        previous = instruction
    pytest.fail("frozen application has no declared raw archive limit", pytrace=False)


def _without_filenames(code):
    return code.replace(co_filename="<candidate>", co_consts=tuple(
        _without_filenames(value) if isinstance(value, types.CodeType) else value
        for value in code.co_consts))


def _check_frozen_analytics(executable: Path) -> dict[str, str | int]:
    """Execute the extracted pure payload, not an editable source substitute."""
    from PyInstaller.archive.readers import CArchiveReader

    pyz = CArchiveReader(str(executable)).open_embedded_archive("PYZ.pyz")
    root = Path(__file__).resolve().parents[2]
    extracted = {}
    for name in sorted(ANALYTICS_MODULES):
        assert name in pyz.toc, f"missing frozen analytics module: {name}"
        frozen = pyz.extract(name)
        source = root / "src" / ("mediadl/__init__.py" if name == "mediadl" else name.replace(".", "/") + ".py")
        candidate = compile(source.read_bytes(), str(source), "exec", dont_inherit=True, optimize=0)
        assert _without_filenames(frozen) == _without_filenames(candidate), (
            f"frozen analytics code differs from candidate: {name}")
        extracted[name] = frozen
    build = {}
    exec(pyz.extract("mediadl._build"), build)
    expected_build = (root / "packaging/build_number.txt").read_text(encoding="utf-8").strip()
    assert build["BUILD_NUMBER"] == expected_build, "frozen build differs from release metadata"
    if sys.platform != "win32":
        properties = dict(line.split("=", 1) for line in (root / "linux/version.properties").read_text(
            encoding="utf-8").splitlines() if "=" in line and not line.lstrip().startswith("#"))
        assert build["LINUX_VERSION"] == properties["linuxVersion"]
        assert build["LINUX_BUILD"] == properties["linuxBuild"]
    with pytest.MonkeyPatch.context() as namespace:
        # No editable MDA import may supply the four pure implementations.
        for name in ("mediadl", "mediadl.core", "mediadl.database"):
            package = types.ModuleType(name)
            package.__path__ = []
            namespace.setitem(sys.modules, name, package)
            if "." in name:
                parent, member = name.rsplit(".", 1)
                setattr(sys.modules[parent], member, package)
        loaded = {}
        for name in ("mediadl.core.coverage", "mediadl.core.achievements",
                     "mediadl.database.achievements", "mediadl.database.viewing"):
            module = types.ModuleType(name)
            module.__file__ = "<actual-frozen-payload>"
            namespace.setitem(sys.modules, name, module)
            parent, member = name.rsplit(".", 1)
            setattr(sys.modules[parent], member, module)
            exec(extracted[name], module.__dict__)
            loaded[name] = module
        coverage = loaded["mediadl.core.coverage"]
        assert coverage.union_intervals([[0, 10]], [[20, 30]]) == [[0, 10], [20, 30]]
        assert coverage.union_intervals([[0, 60]], [[40, 95]]) == [[0, 95]]
        viewing = loaded["mediadl.database.viewing"]
        ledger = loaded["mediadl.database.achievements"]
        with contextlib.closing(sqlite3.connect(":memory:")) as database:
            viewing.create_viewing_schema(database)
            ledger.create_schema(database)
            for number in range(10):
                identity = f"{number + 1:064x}"
                for intervals, final in (([[0, 60]], False), ([[60, 95]], True)):
                    viewing.apply_viewing(database, {
                        "started": 1, "watched": intervals[0][1] - intervals[0][0],
                        "media": intervals[0][1] - intervals[0][0],
                        "duration": 100, "intervals": intervals, "coverage_limited": False,
                        "content_id": identity, "final": final,
                    }, {})
            assert viewing.viewing_snapshot(database) == {
                "sources": 10, "covered": 950, "repeated": 0, "completions": 10,
                "returned": 10, "unknown_media": 0, "limited_sources": 0,
            }
            counters = viewing.viewing_achievement_counters(database)
            ledger.sync_achievements(database, "playback", counters, event_id="frozen-split-final")
            awards = {row["id"]: row for row in ledger.read_achievements(database)}
            assert len(awards) == 21
            assert awards["A05"]["earned"] and awards["A05"]["condition_version"] == 2
            assert awards["A01"]["earned"] and awards["A06"]["earned"] and not awards["A07"]["earned"]
            assert database.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    return {"candidate_python_modules_verified": len(extracted),
            "frozen_unique_completions": 10, "frozen_playback_awards": 21,
            "frozen_build": str(build["BUILD_NUMBER"])}


def _check_packaged_ytdlp(executable: Path) -> str:
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "packaging/components.json").read_text(encoding="utf-8"))
    section = "components" if sys.platform == "win32" else "linux"
    item = next(value for value in manifest[section] if value["name"] == "yt-dlp")
    assert item["archive"] == "file" and len(item["files"]) == 1
    component = executable.parent / "_internal" / item["files"][0]["target"]
    assert component.is_file(), "frozen application lacks the shipping yt-dlp component"
    digest = hashlib.sha256()
    with component.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    actual = digest.hexdigest()
    assert actual == item["sha256"], "frozen application contains a different yt-dlp than the shipping manifest"
    return actual


def _check_packaged_qml(executable: Path) -> int:
    """Bind the actual frozen QML to the candidate being independently checked."""
    source = Path(__file__).resolve().parents[2] / "src/mediadl/ui/qml"
    packaged = executable.parent / "_internal/mediadl/ui/qml"
    expected = {path.relative_to(source): path for path in source.rglob("*.qml")}
    actual = {path.relative_to(packaged): path for path in packaged.rglob("*.qml")}
    assert expected and set(actual) == set(expected), "packaged QML tree differs from candidate"
    for name, path in expected.items():
        assert hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(
            actual[name].read_bytes(),
        ).digest(), f"packaged QML differs from candidate: {name}"
    return len(expected)


def _check_decky_payload(pid: int) -> dict[str, str | int]:
    # The AppImage process execs AppRun and then its frozen MDA executable.
    installed_binary = Path(f"/proc/{pid}/exe").resolve(strict=True)
    plugin = installed_binary.parent / "_internal" / "mediadl" / "MDA.zip"
    expected_helper = Path(__file__).with_name("_bounded_logging_under_test.py")
    expected_backend = Path(__file__).with_name("_decky_main_under_test.py")
    root = Path(__file__).resolve().parents[2]
    if not expected_helper.is_file():
        expected_helper = root / "src/mediadl/utils/bounded_logging.py"
    if not expected_backend.is_file():
        expected_backend = root / "linux/decky/main.py"
    with zipfile.ZipFile(plugin) as archive:
        helper = archive.read("MDA/bounded_logging.py")
        backend = archive.read("MDA/main.py")
        assert helper == expected_helper.read_bytes(), "packaged Decky helper differs from shared source"
        assert backend == expected_backend.read_bytes(), "packaged Decky backend differs from checked source"
    result = {
        "raw_limit": _packaged_raw_limit(installed_binary),
        "packaged_ytdlp_sha256": _check_packaged_ytdlp(installed_binary),
        "decky_shared_helper_sha256": hashlib.sha256(helper).hexdigest(),
        "decky_backend_sha256": hashlib.sha256(backend).hexdigest(),
        **_check_frozen_analytics(installed_binary),
    }
    if Path("/.dockerenv").is_file():
        result["candidate_qml_files_verified"] = _check_packaged_qml(installed_binary)
    return result


def _packaged_executable(tmp_path: Path) -> Path:
    _owned_root(tmp_path)
    if sys.platform == "win32":
        target_name = os.environ.get("MDA_TEST_WINDOWS_EXE")
    else:
        target_name = os.environ.get("MDA_TEST_APPIMAGE")
    if not target_name:
        pytest.skip("explicit newly built package is required")
    executable = Path(target_name).resolve(strict=True)
    assert executable.is_file()
    if sys.platform == "win32":
        assert not (executable.parent / "portable.txt").exists()
    return executable


def _packaged_environment(tmp_path: Path) -> tuple[dict[str, str], Path]:
    environment = os.environ.copy()
    environment.pop("MEDIADL_PORTABLE", None)
    environment.pop("PYTHONPATH", None)
    if sys.platform == "win32":
        environment.pop("QT_QPA_PLATFORM", None)
    else:
        environment["QT_QPA_PLATFORM"] = "offscreen"
    for name, directory in (("HOME", "home"), ("USERPROFILE", "home"),
                            ("LOCALAPPDATA", "local"), ("APPDATA", "config"),
                            ("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"),
                            ("XDG_CACHE_HOME", "cache"), ("XDG_RUNTIME_DIR", "runtime"),
                            ("TEMP", "temp"), ("TMP", "temp"), ("TMPDIR", "temp")):
        folder = tmp_path / directory
        folder.mkdir(mode=0o700, exist_ok=True)
        environment[name] = str(folder)
    profile = Path(environment["LOCALAPPDATA" if sys.platform == "win32" else "XDG_DATA_HOME"]) / "MDA"
    profile.mkdir()
    return environment, profile


def test_packaged_resource_monitor(tmp_path: Path) -> None:
    executable = _packaged_executable(tmp_path)
    if sys.platform == "win32":
        _check_windows_modules(executable)
    packaged_ytdlp = _check_packaged_ytdlp(executable) if sys.platform == "win32" else None
    raw_limit = _packaged_raw_limit(executable) if sys.platform == "win32" else None
    environment, profile = _packaged_environment(tmp_path)
    (profile / "settings.json").write_text(json.dumps({
        "version": 16,
        "advanced": {"log_level": "DEBUG"},
        "general": {"close_action": "exit", "release_notes_seen_version": "1.29.0"},
    }), encoding="utf-8")
    archive_path = profile / "statistics.sqlite3"
    assert not archive_path.exists()
    with contextlib.closing(sqlite3.connect(archive_path)) as archive:
        # A published v1 archive, deliberately older than the previous expiry.
        archive.executescript("""CREATE TABLE events(id INTEGER PRIMARY KEY,
            created REAL NOT NULL, day TEXT NOT NULL, level TEXT NOT NULL,
            source TEXT NOT NULL, task TEXT NOT NULL, stage TEXT NOT NULL,
            message TEXT NOT NULL, size INTEGER NOT NULL);
            CREATE INDEX event_created ON events(created);
            CREATE TABLE levels(day TEXT,level TEXT,count INTEGER NOT NULL,PRIMARY KEY(day,level));
            CREATE TABLE activity(day TEXT PRIMARY KEY,uptime REAL NOT NULL DEFAULT 0,
                cpu_sum REAL NOT NULL DEFAULT 0,cpu_count INTEGER NOT NULL DEFAULT 0,
                rss_sum REAL NOT NULL DEFAULT 0,rss_count INTEGER NOT NULL DEFAULT 0);
            PRAGMA user_version=1;""")
        marker = "packaged legacy event from year 2000"
        archive.execute("INSERT INTO events VALUES(1,946684800,'2000-01-01','INFO',?,'-','-',?,?)",
                        ("packaged.fixture", marker, len(marker + "packaged.fixture--")))
        archive.execute("INSERT INTO levels VALUES('2000-01-01','INFO',1)")
        archive.commit()
    with _packaged_desktop() as (desktop, process_options):
        _exercise_resource_monitor(tmp_path, executable, environment, profile,
                                   packaged_ytdlp, raw_limit, desktop, process_options)


def _exercise_resource_monitor(tmp_path, executable, environment, profile,
                               packaged_ytdlp, raw_limit, desktop, process_options):
    import psutil

    process = None
    old_term = signal.getsignal(signal.SIGTERM)

    def interrupted(_number, _frame):
        raise RuntimeError("packaged resource check interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        arguments = [str(executable)]
        if sys.platform != "win32":
            arguments.append("--service")
        with (tmp_path / "stderr.txt").open("wb") as error_stream:
            process = _packaged_popen(arguments, env=environment, cwd=tmp_path,
                                      stdout=error_stream, stderr=error_stream, **process_options)
            launched_at = time.monotonic()
            # Docker reads this cold AppImage through the host NTFS bind.
            # Extraction readiness and the monitor's own 30s interval are
            # distinct phases; a late first sample must not consume the latter.
            deadline = launched_at + (65 if sys.platform == "win32" else 90)
            first_sample_at = None
            log = profile / "logs" / "mda.log"
            samples = []
            while time.monotonic() < deadline:
                assert process.poll() is None, f"frozen application exited early: {process.returncode}"
                samples = _samples(log)
                if samples and first_sample_at is None:
                    first_sample_at = time.monotonic()
                    if sys.platform != "win32":
                        deadline = first_sample_at + 45
                if len(samples) >= 2:
                    break
                time.sleep(0.1)
            assert len(samples) == 2, "frozen application did not produce two resource samples"
            first, second = samples
            assert first["elapsed_seconds"] is None
            assert 29 <= second["elapsed_seconds"] <= 40
            assert not first["tree_unavailable"] and not second["tree_unavailable"]
            rows = {row["pid"]: row for row in second["processes"]}
            launcher = psutil.Process(process.pid)
            identities = {process.pid: launcher.create_time()}
            application_pid = process.pid
            if application_pid not in rows:
                assert sys.platform != "win32", "frozen Windows sampling lost its own process"
                # Extract-and-run AppImages keep a runtime parent. Locate
                # the actual frozen process only among that owner's children.
                children = {child.pid: child for child in launcher.children(recursive=True)}
                candidates = [pid for pid, row in rows.items()
                              if pid in children and row.get("create_time") == children[pid].create_time()
                              and Path(f"/proc/{pid}/exe").resolve(strict=True).name == "MDA"]
                assert len(candidates) == 1, "samples do not identify the owned frozen AppImage child"
                application_pid = candidates[0]
            assert first["processes"][0]["pid"] == application_pid
            assert second["processes"][0]["pid"] == application_pid
            owned_tree = {application_pid, *(child.pid for child in psutil.Process(application_pid).children(recursive=True))}
            assert set(rows) <= owned_tree, "resource sampling escaped the frozen application's process tree"
            own = rows[application_pid]
            assert own["status"] == "ok" and own["cpu_percent"] is not None
            assert own["rss_bytes"] > 0 and own["threads"] > 0
            assert own["handles" if sys.platform == "win32" else "fds"] > 0
            decky_hashes = {
                "packaged_ytdlp_sha256": packaged_ytdlp, "raw_limit": raw_limit,
                "candidate_qml_files_verified": _check_packaged_qml(executable),
                **_check_frozen_analytics(executable),
            } if packaged_ytdlp else {}
            if sys.platform == "win32":
                assert _close_windows_window(process.pid, desktop), "packaged main window was not created"
            else:
                decky_hashes = _check_decky_payload(application_pid)
                _quit_deck_service(Path(environment["XDG_RUNTIME_DIR"]))
            process.wait(timeout=15)
            assert process.returncode == 0, "packaged application failed while closing"
            archive_path = profile / "statistics.sqlite3"
            assert archive_path.is_file(), "frozen application did not create its statistics archive"
            with contextlib.closing(sqlite3.connect(archive_path.as_uri() + "?mode=ro", uri=True)) as archive:
                archived_events = archive.execute("SELECT count(*) FROM events").fetchone()[0]
                archived_levels = archive.execute("SELECT coalesce(sum(count),0) FROM levels").fetchone()[0]
                archived_samples = archive.execute("SELECT coalesce(sum(cpu_count),0) FROM activity").fetchone()[0]
                assert archived_events > 1 and archived_levels > 1, "accepted frozen logs were not persisted"
                assert archived_samples >= 1, "actual DEBUG resource samples were not aggregated"
                tables = {row[0] for row in archive.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                assert {"playback_runs", "playback_days", "feature_events", "log_rollups",
                        "statistics_achievements", "viewing_content", "viewing_totals"} <= tables
                assert archive.execute("PRAGMA user_version").fetchone()[0] == 5
                assert archive.execute("SELECT count(*) FROM statistics_achievements WHERE scope='playback'").fetchone()[0] == 21
                old_raw_events = archive.execute(
                    "SELECT count(*) FROM events WHERE id=1 AND created=946684800 AND source='packaged.fixture'",
                ).fetchone()[0]
                assert old_raw_events == 1, "frozen writer expired the accepted year-2000 event"
                assert decky_hashes["raw_limit"] == 100_000
                assert archived_events <= decky_hashes["raw_limit"]
                assert archive.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            from mediadl.utils import paths

            history_path = profile / paths.database_path().name
            assert history_path.is_file(), "frozen application did not create its main database"
            with contextlib.closing(sqlite3.connect(history_path.as_uri() + "?mode=ro", uri=True)) as history:
                assert history.execute("PRAGMA user_version").fetchone()[0] == 6
                tables = {row[0] for row in history.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                assert {"local_progress_files", "local_progress_folders", "local_progress_state",
                        "statistics_achievements"} <= tables
                assert history.execute("SELECT count(*) FROM statistics_achievements WHERE scope='downloads'").fetchone()[0] == 6
                assert history.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            identities.update({pid: row["create_time"] for pid, row in rows.items()
                               if row.get("create_time") is not None})
            _assert_processes_closed(identities)
            assert "Завершение работы приложения" in log.read_text(encoding="utf-8")
            print("PACKAGED_RESOURCE_RESULT " + json.dumps({
                "platform": sys.platform, "samples": len(samples), "processes": len(rows),
                "launch_pid": process.pid, "application_pid": application_pid,
                "interval_seconds": round(second["elapsed_seconds"], 3),
                "first_sample_after_launch_seconds": round(first_sample_at - launched_at, 3),
                "sampler_ms": second["sample_duration_ms"],
                "own_cpu_percent": own["cpu_percent"], "own_rss_bytes": own["rss_bytes"],
                "archived_events": archived_events, "archived_levels": archived_levels,
                "archived_cpu_samples": archived_samples,
                "archive_schema": 5, "main_schema": 6, "persisted_award_definitions": 27,
                "old_raw_events": old_raw_events,
                **decky_hashes,
                "exit_code": process.returncode,
                "owned_processes_remaining": 0,
            }, sort_keys=True))
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=8)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
        if process is not None and sys.platform == "win32":
            process.close()
        signal.signal(signal.SIGTERM, old_term)


_PRECOMMIT_CRASH = r'''
import json, os, sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication
from mediadl.app.single_instance import SingleInstance
from mediadl.utils import paths, publication
from mediadl.utils.filename import ConflictPolicy
profile, final = map(Path, sys.argv[1:3])
assert paths.app_data_dir().resolve() == profile.resolve()
application = QCoreApplication([])
guard = SingleInstance()
assert guard.acquire() and guard.owns_profile
native_rename = publication._rename_without_replace
def crash(source, target):
    native_rename(source, target)
    if source == final:
        print(json.dumps({"parked": str(target)}), flush=True)
        os._exit(23)
publication._rename_without_replace = crash
publication.publish_ready(final.with_name("staged.mp4"), final, ConflictPolicy.OVERWRITE)
raise AssertionError("publication missed its precommit crash checkpoint")
'''


def test_packaged_headless_recovery_restores_a_precommit_original(tmp_path: Path) -> None:
    """A real frozen entry branch must read the preceding owner's durable intent."""
    import psutil

    executable = _packaged_executable(tmp_path)
    environment, profile = _packaged_environment(tmp_path)
    chosen_output = tmp_path / "chosen output"
    chosen_output.mkdir()
    final = chosen_output / "result.mp4"
    final.write_bytes(b"user's original before interrupted publication")
    final.with_name("staged.mp4").write_bytes(b"uncommitted new media")
    unknown = chosen_output / (".mda-publication-" + "a" * 32)
    unknown.write_bytes(b"unowned user file")
    source_environment = {**environment, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}
    with _packaged_desktop() as (desktop, process_options):
        crashed = subprocess.run(
            [sys.executable, "-c", _PRECOMMIT_CRASH, str(profile), str(final)],
            cwd=tmp_path, env=source_environment, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20,
            **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}),
        )
        assert crashed.returncode == 23, crashed.stdout + crashed.stderr
        parked = Path(json.loads(crashed.stdout.splitlines()[-1])["parked"])
        assert parked.read_bytes() == b"user's original before interrupted publication"
        assert not final.exists()
        assert list((profile / "recovery/publication").glob("*.json"))
        identities = {}
        process = None
        with (tmp_path / "recovery-stderr.txt").open("wb") as output:
            try:
                process = _packaged_popen(
                    [str(executable), "--recover-files"], env=environment, cwd=tmp_path,
                    stdout=output, stderr=output, **process_options,
                )
                # A Linux extract-and-run launch includes cold squashfs
                # extraction. Physical exit and recovered data remain the
                # outcome; this is only the bounded outer startup guard.
                recovery_started = time.monotonic()
                deadline = recovery_started + (30 if sys.platform == "win32" else 90)
                while process.poll() is None and time.monotonic() < deadline:
                    try:
                        owner = psutil.Process(process.pid)
                        for child in (owner, *owner.children(recursive=True)):
                            with contextlib.suppress(psutil.NoSuchProcess, psutil.ZombieProcess):
                                identities[child.pid] = child.create_time()
                    except (psutil.NoSuchProcess, psutil.ZombieProcess):
                        pass
                    if sys.platform == "win32":
                        assert not _windows_windows(process.pid, desktop), "headless recovery opened a GUI window"
                    time.sleep(0.02)
                assert process.poll() is not None, "frozen recovery entered normal application startup or hung"
                assert process.returncode == 0, (tmp_path / "recovery-stderr.txt").read_text(
                    encoding="utf-8", errors="replace",
                )
                _assert_processes_closed(identities)
            finally:
                if process is not None and process.poll() is None:
                    process.terminate()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(timeout=8)
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=3)
                if process is not None and sys.platform == "win32":
                    # Close the job after observing success/failure; its
                    # kill-on-close lease also cleans an interrupted child.
                    process.close()
    assert final.read_bytes() == b"user's original before interrupted publication"
    assert not parked.exists()
    assert unknown.read_bytes() == b"unowned user file"
    assert not list((profile / "recovery").rglob("*.json"))
    assert not list((profile / "recovery").rglob("*.tmp"))
    assert not (Path(environment["XDG_RUNTIME_DIR"]) / "mda/control.sock").exists()
    log = profile / "logs/mda.log"
    assert "запускается (от запуска процесса:" not in log.read_text(encoding="utf-8")
    print("PACKAGED_RECOVERY_RESULT " + json.dumps({
        "platform": sys.platform, "exit_code": process.returncode,
        "original_restored": True, "journal_removed": True,
        "launch_to_exit_seconds": round(time.monotonic() - recovery_started, 3),
        "visible_windows": 0, "owned_processes_remaining": 0,
    }, sort_keys=True))
