"""Independent crash actors exercise the real owners and the next bootstrap.

MDA_CLEANUP_BASELINE_REVISION=d02bfb8 (or --execution-baseline-revision)
exports immutable sources into the
platform runner's temporary directory. Actors never load a user's profile.
Only the media engine and expensive startup probes are controlled.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CRASH_EXIT = 23


@pytest.fixture(scope="module")
def recovery_sources(tmp_path_factory, request):
    revision = os.environ.get("MDA_CLEANUP_BASELINE_REVISION", "") or request.config.getoption(
        "--execution-baseline-revision", default="",
    )
    if not revision:
        return ROOT
    assert re.fullmatch(r"[0-9a-f]{7,40}", revision), "use an immutable source revision"
    exported = tmp_path_factory.mktemp("cleanup-baseline")
    archive = subprocess.run(
        ["git", "-c", f"safe.directory={ROOT}", "archive", revision,
         "src/mediadl", "linux/installer", "packaging/uninstall_wait.iss"],
        cwd=ROOT, check=True, capture_output=True, timeout=30,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as bundle:
        for member in bundle.getmembers():
            target = exported / member.name
            assert target.resolve().is_relative_to(exported.resolve())
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                stream = bundle.extractfile(member)
                assert stream is not None
                target.write_bytes(stream.read())
    return exported


# These are application actors, not nested pytest runners. Abrupt termination
# bypasses Python finally/atexit exactly where a native crash would do so.
ACTOR = r'''
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

source_root, profile, folder, mode = map(Path, sys.argv[1:5])
mode = str(mode)
profile.mkdir(parents=True, exist_ok=True)
folder.mkdir(parents=True, exist_ok=True)
from mediadl.utils import paths
assert Path(paths.__file__).resolve().is_relative_to((source_root / "src").resolve())
paths.app_data_dir = lambda: profile
paths.is_portable = lambda: False
from PySide6.QtCore import QCoreApplication
from mediadl.app.single_instance import SingleInstance
application = QCoreApplication([])
lease = SingleInstance()
if not lease.acquire():
    sys.exit(24)
checkpoint = profile / "checkpoint.json"

def stopped(**details):
    checkpoint.write_text(json.dumps(details), encoding="utf-8")
    os._exit(23)

if mode.startswith("bootstrap"):
    if mode == "bootstrap-interrupted":
        from mediadl.utils import publication as recovery_owner
        perform_rename = recovery_owner._rename_without_replace
        def interrupted_recovery(source, target):
            perform_rename(source, target)
            if (source.name.startswith(".mda-publication-")
                    and target.name.startswith(".mda-publication-")):
                stopped(parked=str(target))
        recovery_owner._rename_without_replace = interrupted_recovery
    from mediadl.app import bootstrap as boot
    from mediadl.config.settings import AppSettings
    settings = AppSettings()
    settings.general.download_directory = str(folder / "downloads")
    boot.AppSettings.load = classmethod(lambda cls: settings)
    boot.setup_logging = lambda **kwargs: profile / "logs" / "test.log"
    boot.crash_reports.keep_fault_log = lambda *args: None
    boot.crash_reports.report_previous_crashes_async = lambda: None
    boot.hardening.log_report = lambda *args: None
    boot.machine.describe = lambda: []
    boot.get_database = lambda: SimpleNamespace(close=lambda: True)
    boot.paths.find_binary = lambda *args: None
    boot.ytdlp_cli.version = lambda **kwargs: "controlled-test-version"
    boot.bootstrap()
elif mode.startswith("conversion"):
    from mediadl.core.conversion import ConversionTask
    from mediadl.media import conversion_worker as worker
    from mediadl.media.converter import ConvertResult
    if mode.startswith("conversion-register-"):
        from mediadl.media import conversion_recovery
        native_dump = conversion_recovery.json.dump
        native_fsync = conversion_recovery.os.fsync
        registration = {}
        def dump(value, stream, *args, **kwargs):
            registration.update(partial=value["path"], record=str(stream.name))
            if mode == "conversion-register-torn":
                stream.write("{")
                stream.flush()
                stopped(**registration)
            return native_dump(value, stream, *args, **kwargs)
        def fsync(fd):
            native_fsync(fd)
            if registration:
                stopped(**registration)
        conversion_recovery.json.dump = dump
        conversion_recovery.os.fsync = fsync
    class Engine:
        def __init__(self, *args):
            pass
        def extract_audio(self, source, target, **kwargs):
            target.write_bytes(b"unfinished conversion bytes")
            if mode == "conversion-hold":
                checkpoint.write_text(json.dumps({"partial": str(target)}), encoding="utf-8")
                assert sys.stdin.read(1) == "x"
                return ConvertResult(False, cancelled=True)
            stopped(partial=str(target))
    worker.Converter = Engine
    task = ConversionTask(source_path=str(folder / "input.mp4"),
                          output_path=str(folder / "result.mp3"))
    worker.ConversionWorker(task, None, None).run()
elif mode.startswith("publication"):
    from mediadl.utils import publication as owner
    from mediadl.utils.filename import ConflictPolicy
    final = folder / "result.mp4"
    original_rename = owner._rename_without_replace
    original_discard = owner._discard_file
    def rename(source, target):
        original_rename(source, target)
        if mode == "publication-precommit" and source == final:
            stopped(parked=str(target))
        if mode == "publication-set" and source == folder / "second.mp4":
            stopped(parked=str(target))
        if (mode == "publication-cleanup" and source.name.startswith(".mda-publication-")
                and target.name.startswith(".mda-publication-")):
            stopped(parked=str(target))
    def discard(source, identity):
        if mode == "publication-committed":
            stopped(parked=str(source))
        original_discard(source, identity)
    owner._rename_without_replace = rename
    owner._discard_file = discard
    entries = [(folder / "staged.mp4", final)]
    if mode == "publication-set":
        entries.append((folder / "staged-second.mp4", folder / "second.mp4"))
    owner.publish_ready_many(entries, ConflictPolicy.OVERWRITE)
else:
    raise AssertionError(mode)
lease.release()
'''


@pytest.fixture
def actors(tmp_path, recovery_sources):
    profile = tmp_path / "profile"
    folder = tmp_path / "chosen output"
    profile.mkdir()
    folder.mkdir()
    environment = {
        **os.environ,
        "PYTHONPATH": str(recovery_sources / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "QT_QPA_PLATFORM": "offscreen",
    }
    children = []

    def start(mode, *, hold=False, blocked=False, profile_override=None):
        actor_profile = profile if profile_override is None else profile_override
        command = [sys.executable, "-c", ACTOR, str(recovery_sources),
                   str(actor_profile), str(folder), mode]
        window = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = subprocess.Popen(
            command, cwd=tmp_path, env=environment,
            stdin=subprocess.PIPE if hold else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", **window,
        )
        children.append(process)
        if hold:
            return process
        stdout, stderr = process.communicate(timeout=20)
        normal = mode in {"bootstrap", "publication-normal"}
        expected = 24 if blocked else (0 if normal else CRASH_EXIT)
        assert process.returncode == expected, stdout + stderr
        return json.loads((actor_profile / "checkpoint.json").read_text()) if expected == CRASH_EXIT else None

    yield start, profile, folder
    for process in children:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)
        assert process.poll() is not None


def test_conversion_crash_is_recovered_at_next_bootstrap_without_another_conversion(actors):
    start, _profile, folder = actors
    final = folder / "result.mp3"
    final.write_bytes(b"user's completed download")
    foreign = folder / ".deadbeefdead.abcdef123456.part.mp3"
    foreign.write_bytes(b"unregistered file belongs to somebody else")
    detail = start("conversion-crash")
    partial = Path(detail["partial"])
    assert partial.read_bytes() == b"unfinished conversion bytes"

    start("bootstrap")

    assert not partial.exists(), "crashed conversion bytes remain outside the app profile"
    assert final.read_bytes() == b"user's completed download"
    assert foreign.read_bytes() == b"unregistered file belongs to somebody else"


def test_conversion_recovery_preserves_an_actual_live_writer_and_its_final(actors):
    start, profile, folder = actors
    final = folder / "result.mp3"
    final.write_bytes(b"existing final")
    process = start("conversion-hold", hold=True)
    checkpoint = profile / "checkpoint.json"
    deadline = time.monotonic() + 10
    while not checkpoint.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert checkpoint.exists(), "conversion actor never entered its real media operation"
    partial = Path(json.loads(checkpoint.read_text())["partial"])
    try:
        start("bootstrap", blocked=True)
        assert partial.read_bytes() == b"unfinished conversion bytes"
        assert final.read_bytes() == b"existing final"
    finally:
        stdout, stderr = process.communicate("x", timeout=10)
        assert process.returncode == 0, stdout + stderr
    assert not partial.exists(), "normal owner cancellation did not clean its exact partial"


def test_conversion_recovery_preserves_a_replacement_at_the_recorded_path(actors):
    start, _profile, folder = actors
    partial = Path(start("conversion-crash")["partial"])
    replacement = folder / "another-writer"
    replacement.write_bytes(b"another writer's replacement")
    replacement.replace(partial)

    start("bootstrap")

    assert partial.read_bytes() == b"another writer's replacement"


@pytest.mark.parametrize("mode", ["precommit", "committed", "cleanup"])
def test_publication_crash_recovers_its_original_or_removes_committed_backups(actors, mode):
    start, _profile, folder = actors
    final = folder / "result.mp4"
    staged = folder / "staged.mp4"
    final.write_bytes(b"old user original")
    staged.write_bytes(b"new completed result")
    unknown = folder / (".mda-publication-" + "a" * 32)
    unknown.write_bytes(b"unknown file without a durable ownership record")
    detail = start("publication-" + mode)
    parked = Path(detail["parked"])
    assert parked.read_bytes() == b"old user original"

    start("bootstrap")

    expected = b"old user original" if mode == "precommit" else b"new completed result"
    assert final.exists(), "crash hid the user's original without restoring its final name"
    assert final.read_bytes() == expected
    assert not parked.exists(), "journal-owned publication recovery bytes were stranded"
    assert unknown.read_bytes() == b"unknown file without a durable ownership record"
    assert set(folder.glob(".mda-publication-*")) == {unknown}


def test_precommit_recovery_preserves_a_competing_final_and_restores_original_visibly(actors):
    start, _profile, folder = actors
    final = folder / "result.mp4"
    final.write_bytes(b"old user original")
    (folder / "staged.mp4").write_bytes(b"new result")
    detail = start("publication-precommit")
    parked = Path(detail["parked"])
    final.write_bytes(b"another program's final")

    start("bootstrap")

    assert final.read_bytes() == b"another program's final"
    recovered = [path for path in folder.iterdir()
                 if path.is_file() and not path.name.startswith(".")
                 and path.read_bytes() == b"old user original"]
    assert len(recovered) == 1, "the old original must be recovered to a visible unique name"
    assert not parked.exists()


def test_committed_recovery_does_not_delete_a_replaced_parked_file(actors):
    start, _profile, folder = actors
    final = folder / "result.mp4"
    final.write_bytes(b"old user original")
    (folder / "staged.mp4").write_bytes(b"new completed result")
    detail = start("publication-committed")
    parked = Path(detail["parked"])
    parked.unlink()
    parked.write_bytes(b"replacement from an unrelated writer")

    start("bootstrap")

    assert final.read_bytes() == b"new completed result"
    assert parked.read_bytes() == b"replacement from an unrelated writer"


def test_publication_set_crash_rolls_back_every_precommit_member(actors):
    start, _profile, folder = actors
    originals = {"result.mp4": b"first original", "second.mp4": b"second original"}
    for name, content in originals.items():
        (folder / name).write_bytes(content)
    (folder / "staged.mp4").write_bytes(b"first new result")
    (folder / "staged-second.mp4").write_bytes(b"second new result")
    start("publication-set")

    start("bootstrap")

    assert all((folder / name).exists() for name in originals)
    assert {name: (folder / name).read_bytes() for name in originals} == originals
    assert not list(folder.glob(".mda-publication-*"))


def test_normal_publication_finishes_its_backup_cleanup_and_keeps_final_after_bootstrap(actors):
    start, _profile, folder = actors
    final = folder / "result.mp4"
    final.write_bytes(b"original")
    (folder / "staged.mp4").write_bytes(b"completed result")
    start("publication-normal")
    start("bootstrap")

    assert final.read_bytes() == b"completed result"
    assert not (folder / "staged.mp4").exists()
    assert not list(folder.glob(".mda-publication-*"))


@pytest.mark.parametrize("initial", ["precommit", "committed"])
def test_a_second_crash_during_publication_recovery_remains_recoverable(actors, initial):
    start, _profile, folder = actors
    final = folder / "result.mp4"
    final.write_bytes(b"old original")
    (folder / "staged.mp4").write_bytes(b"new completed result")
    start("publication-" + initial)
    interrupted = start("bootstrap-interrupted")
    assert Path(interrupted["parked"]).read_bytes() == b"old original"

    start("bootstrap")

    assert final.exists(), "a second crash lost the publication's recovery chain"
    expected = b"old original" if initial == "precommit" else b"new completed result"
    assert final.read_bytes() == expected
    assert not list(folder.glob(".mda-publication-*"))


HEADLESS_ACTOR = r'''
import sys
from pathlib import Path
source_root, profile, blocked_file = map(Path, sys.argv[1:4])
from mediadl.utils import paths
assert Path(paths.__file__).resolve().is_relative_to((source_root / "src").resolve())
paths.app_data_dir = lambda: profile
paths.is_portable = lambda: False
from mediadl.app import main
def forbidden(*args, **kwargs):
    raise AssertionError("file recovery attempted full application bootstrap or GUI")
main.Application = forbidden
main.bootstrap = forbidden
if str(blocked_file) != ".":
    native_unlink = Path.unlink
    def unlink(path, *args, **kwargs):
        if path == blocked_file:
            raise PermissionError("controlled refusal to remove the owned partial")
        return native_unlink(path, *args, **kwargs)
    Path.unlink = unlink
sys.exit(main.main(["MDA", "--recover-files"]))
'''


@pytest.fixture
def headless_recovery(tmp_path, recovery_sources):
    def recover(profile, *, blocked_file=None):
        environment = {
            **os.environ,
            "PYTHONPATH": str(recovery_sources / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
            "QT_QPA_PLATFORM": "offscreen",
        }
        window = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        return subprocess.run(
            [sys.executable, "-c", HEADLESS_ACTOR, str(recovery_sources), str(profile),
             str(blocked_file) if blocked_file is not None else "."],
            cwd=tmp_path, env=environment, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=20, **window,
        )
    return recover


@pytest.mark.parametrize("mode", ["conversion", "precommit", "committed", "cleanup"])
def test_headless_recovery_restores_real_crash_files_without_full_application(
    actors, headless_recovery, mode,
):
    start, profile, folder = actors
    extension = "mp3" if mode == "conversion" else "mp4"
    final = folder / f"result.{extension}"
    final.write_bytes(b"old user original")
    (folder / "staged.mp4").write_bytes(b"new completed result")
    crash_mode = "conversion-crash" if mode == "conversion" else "publication-" + mode
    detail = start(crash_mode)
    remnant = Path(detail["partial" if mode == "conversion" else "parked"])

    result = headless_recovery(profile)

    assert result.returncode == 0, result.stdout + result.stderr
    expected = b"new completed result" if mode in {"committed", "cleanup"} else b"old user original"
    assert final.is_file(), "headless recovery did not restore the precommit user original"
    assert final.read_bytes() == expected
    assert not remnant.exists(), "headless recovery stranded its owned external crash file"
    assert not list((profile / "recovery").rglob("*.json"))


def test_headless_recovery_refuses_a_real_live_profile_owner(actors, headless_recovery):
    start, profile, _folder = actors
    process = start("conversion-hold", hold=True)
    checkpoint = profile / "checkpoint.json"
    deadline = time.monotonic() + 10
    while not checkpoint.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert checkpoint.exists(), "live actor did not enter its media write"
    partial = Path(json.loads(checkpoint.read_text())["partial"])
    try:
        result = headless_recovery(profile)
        assert result.returncode != 0, "maintenance reported success while another writer owned the profile"
        assert "file recovery attempted full application bootstrap or GUI" not in result.stdout + result.stderr
        assert partial.read_bytes() == b"unfinished conversion bytes"
        assert list((profile / "recovery/conversion").glob("*.json"))
    finally:
        stdout, stderr = process.communicate("x", timeout=10)
        assert process.returncode == 0, stdout + stderr


def test_headless_recovery_reports_failed_cleanup_and_keeps_its_durable_record(
    actors, headless_recovery,
):
    start, profile, _folder = actors
    partial = Path(start("conversion-crash")["partial"])
    result = headless_recovery(profile, blocked_file=partial)
    assert result.returncode != 0, "failed recovery would allow uninstall to erase its durable ownership record"
    assert "file recovery attempted full application bootstrap or GUI" not in result.stdout + result.stderr
    assert partial.read_bytes() == b"unfinished conversion bytes"
    assert list((profile / "recovery/conversion").glob("*.json"))


@pytest.mark.parametrize("checkpoint", ["torn", "durable"])
def test_a_crash_while_registering_conversion_cannot_start_media_or_block_recovery(
    actors, headless_recovery, checkpoint,
):
    start, profile, folder = actors
    final = folder / "result.mp3"
    final.write_bytes(b"user's existing media")
    detail = start("conversion-register-" + checkpoint)
    partial, record = Path(detail["partial"]), Path(detail["record"])
    assert record.suffix == ".tmp", "incomplete ownership was published as a durable JSON record"
    assert record.is_file()
    assert partial.stat().st_size == 0, "media engine started before its ownership record became durable"

    result = headless_recovery(profile)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not list((profile / "recovery").rglob("*.json"))
    assert not list((profile / "recovery").rglob("*.tmp"))
    assert final.read_bytes() == b"user's existing media"
    if checkpoint == "durable":
        assert not partial.exists(), "valid fsynced temp intent did not recover the reserved inode"
    elif partial.exists():
        # The torn intent cannot safely identify an external path. It can
        # only leave an empty reservation because FFmpeg has not begun.
        assert partial.stat().st_size == 0


@pytest.mark.skipif(sys.platform != "win32", reason="native Inno uninstall callback needs Windows")
@pytest.mark.parametrize("recovery_exit", [0, 73])
def test_windows_native_uninstall_runs_recovery_and_honors_its_result(
    tmp_path, recovery_sources, recovery_exit,
):
    compiler_candidates = [Path(sys.base_prefix).parent.parent / "Inno Setup 6/ISCC.exe"]
    compiler_candidates.extend(
        Path(os.environ.get(name, "")) / "Inno Setup 6/ISCC.exe"
        for name in ("PROGRAMFILES", "PROGRAMFILES(X86)")
    )
    inno = next((path for path in compiler_candidates if path.is_file()), None)
    assert inno is not None, "the native Inno compiler is required for this release boundary"
    framework = Path(os.environ["SYSTEMROOT"]) / "Microsoft.NET"
    csc = next((framework / name / "v4.0.30319/csc.exe" for name in ("Framework64", "Framework")
                if (framework / name / "v4.0.30319/csc.exe").is_file()), None)
    assert csc is not None, "a real executable is required to exercise Inno process launch and exit"
    marker = tmp_path / "outside-install-recovery-marker.txt"
    program = tmp_path / "RecoveryProbe.cs"
    program.write_text(
        'using System; using System.IO; class RecoveryProbe { static int Main(string[] args) { '
        'if (args.Length != 1 || args[0] != "--recover-files") return 89; '
        f'File.WriteAllText({json.dumps(str(marker))}, args[0]); return {recovery_exit}; }} }}',
        encoding="utf-8",
    )
    app = tmp_path / "MDA.exe"
    window = {"creationflags": subprocess.CREATE_NO_WINDOW}
    compiled = subprocess.run(
        [str(csc), "/nologo", "/target:exe", f"/out:{app}", str(program)],
        capture_output=True, text=True, timeout=30, **window,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    script = tmp_path / "recovery-probe.iss"
    include = recovery_sources / "packaging/uninstall_wait.iss"
    script.write_text(
        '[Setup]\nAppId={{' + str(uuid.uuid4()).upper() + '}\n'
        'AppName=MDA independent recovery probe\nAppVersion=1\n'
        f'DefaultDirName={tmp_path / "unused-default"}\n'
        'PrivilegesRequired=lowest\nDisableProgramGroupPage=yes\nDisableDirPage=yes\n'
        'CreateUninstallRegKey=no\nOutputDir=.\nOutputBaseFilename=recovery-probe\nCompression=none\n'
        '[Files]\nSource: "MDA.exe"; DestDir: "{app}"\n[Code]\n'
        f'#include "{include}"\n', encoding="utf-8-sig",
    )
    compiled = subprocess.run(
        [str(inno), "/Q", str(script)], cwd=tmp_path,
        capture_output=True, text=True, timeout=30, **window,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    target = tmp_path / "installed"
    silent = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-"]
    installed = subprocess.run(
        [str(tmp_path / "recovery-probe.exe"), *silent, f"/DIR={target}"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, **window,
    )
    assert installed.returncode == 0, installed.stdout + installed.stderr
    assert (target / "MDA.exe").is_file()
    result = subprocess.run(
        [str(target / "unins000.exe"), *silent, f"/LOG={tmp_path / 'uninstall.log'}"],
        cwd=tmp_path, capture_output=True, text=True, timeout=30, **window,
    )

    assert marker.is_file(), "actual Inno uninstall never called file recovery before removing the program"
    assert marker.read_text() == "--recover-files"
    if recovery_exit == 0:
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (target / "MDA.exe").exists(), "successful recovery prevented the authorized uninstall"
    else:
        assert result.returncode != 0, "Inno ignored a failed recovery and removed the only retry executable"
        assert (target / "MDA.exe").is_file()
        assert (target / "unins000.exe").is_file()


def _installer_environment(tmp_path, sources):
    home = tmp_path / "home"
    staging = tmp_path / "temp"
    appdir = tmp_path / "AppDir"
    root = tmp_path / "install root"
    for directory in (home, staging, appdir):
        directory.mkdir()
    payload = tmp_path / "payload.AppImage"
    payload.write_text(
        '#!/bin/sh\n[ "$1" = --recover-files ] || exit 89\nexit 0\n',
        encoding="utf-8",
    )
    (appdir / "mda.png").write_bytes(b"inert icon")
    shutil.copyfile(sources / "linux/installer/uninstall.sh", appdir / "uninstall.sh")
    template = sources / "linux/installer/mda-installer.sh"
    environment = {
        **os.environ, "HOME": str(home), "TMPDIR": str(staging),
        "MDA_INSTALL_ROOT": str(root), "MDA_ALLOW_ROOT": "1",
        "APPIMAGE": str(payload), "APPDIR": str(appdir),
        "DISPLAY": "", "WAYLAND_DISPLAY": "",
    }
    return ["sh", str(template), "--yes", "--no-launch"], environment, root


def _installer_fragments(root):
    return sorted(path for path in root.rglob("*")
                  if re.fullmatch(r"(?:MDA\.AppImage|uninstall\.sh|mda\.png|mda\.desktop)\.new\.[0-9]+", path.name)
                  or path.name.startswith(".mda-install."))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real uninstall lifecycle needs Linux")
@pytest.mark.parametrize("mode", ["conversion", "precommit", "committed", "cleanup"])
def test_linux_purge_recovers_external_crash_files_before_destroying_the_profile(
    tmp_path, recovery_sources, actors, mode,
):
    start, _profile, folder = actors
    command, environment, root = _installer_environment(tmp_path, recovery_sources)
    # The synthetic AppImage enters the real current CLI when the uninstaller
    # requests recovery. It never runs application bootstrap before uninstall.
    Path(environment["APPIMAGE"]).write_text(
        '#!/bin/sh\n[ "$1" = --recover-files ] || exit 88\n'
        f'exec {shlex.quote(sys.executable)} -m mediadl.app.main "$@"\n',
        encoding="utf-8",
    )
    environment.update({
        "PYTHONPATH": str(recovery_sources / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "XDG_DATA_HOME": str(root / "share"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "QT_QPA_PLATFORM": "offscreen",
    })
    subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
    profile = root / "share/MDA"
    settings = profile / "settings.json"
    settings.write_text('{"test_sentinel": "purge this profile"}', encoding="utf-8")
    extension = "mp3" if mode == "conversion" else "mp4"
    final = folder / f"result.{extension}"
    final.write_bytes(b"old user original")
    (folder / "staged.mp4").write_bytes(b"new completed result")
    unknown = folder / (".mda-publication-" + "a" * 32)
    unknown.write_bytes(b"unowned user's file")
    crash_mode = "conversion-crash" if mode == "conversion" else "publication-" + mode
    detail = start(crash_mode, profile_override=profile)
    remnant = Path(detail["partial" if mode == "conversion" else "parked"])
    assert remnant.is_file(), "the crash actor did not leave the real owned external file"
    kind = "conversion" if mode == "conversion" else "publication"
    assert list((profile / "recovery" / kind).glob("*.json")), "crash lost its durable record"

    result = subprocess.run(
        ["sh", str(root / "app/uninstall.sh"), "--yes", "--purge-data"],
        env=environment, capture_output=True, text=True, timeout=20,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    expected = b"new completed result" if mode in {"committed", "cleanup"} else b"old user original"
    assert final.exists(), "purge erased the only recovery record while the user's original was hidden"
    assert final.read_bytes() == expected
    assert not remnant.exists(), "purge erased ownership records and stranded an external crash file"
    assert unknown.read_bytes() == b"unowned user's file"
    assert not settings.exists(), "--purge-data did not purge its disposable profile"
    assert not (root / "app/MDA.AppImage").exists()
    assert {path.name for path in profile.iterdir()} <= {
        ".mda-single-instance.lock", ".mda-maintenance.lock",
    }


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real uninstall lifecycle needs Linux")
def test_linux_purge_refuses_to_destroy_recovery_records_after_a_failed_recovery(
    tmp_path, recovery_sources, actors,
):
    start, _profile, _folder = actors
    command, environment, root = _installer_environment(tmp_path, recovery_sources)
    subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
    profile = root / "share/MDA"
    settings = profile / "settings.json"
    settings.write_bytes(b"must survive the refused uninstall")
    detail = start("conversion-crash", profile_override=profile)
    partial = Path(detail["partial"])
    appimage = root / "app/MDA.AppImage"
    appimage.write_text("#!/bin/sh\nexit 73\n", encoding="utf-8")

    result = subprocess.run(
        ["sh", str(root / "app/uninstall.sh"), "--yes", "--purge-data"],
        env=environment, capture_output=True, text=True, timeout=20,
    )

    assert result.returncode != 0, "uninstall ignored failed recovery and purged the only ownership record"
    assert partial.read_bytes() == b"unfinished conversion bytes"
    assert settings.read_bytes() == b"must survive the refused uninstall"
    assert appimage.is_file(), "failed recovery removed the executable needed to retry it"
    assert list((profile / "recovery/conversion").glob("*.json"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real flock/install lifecycle needs Linux")
@pytest.mark.parametrize("failure", ["error", "kill"])
@pytest.mark.parametrize("recovery", ["install", "uninstall"])
def test_linux_installer_failure_fragments_are_owned_and_recovered(
    tmp_path, recovery_sources, failure, recovery,
):
    command, environment, root = _installer_environment(tmp_path, recovery_sources)
    subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
    final = root / "app/MDA.AppImage"
    original = final.read_bytes()
    settings = root / "share/MDA/settings.json"
    settings.write_bytes(b"keep durable settings")
    download = tmp_path / "user-download.mp4"
    download.write_bytes(b"keep user download")
    foreign = final.with_name("MDA.AppImage.new.foreign")
    foreign.write_bytes(b"unowned file")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    shim = bindir / "mv"
    shim.write_text(
        '#!/bin/sh\nlast=""\nfor value do last=$value; done\n'
        'if [ "$last" = "$MDA_INSTALL_ROOT/app/MDA.AppImage" ]; then\n'
        '  if [ "$MDA_FAILURE_MODE" = kill ]; then kill -KILL "$PPID"; fi\n'
        '  exit 87\nfi\nexec /bin/mv "$@"\n', encoding="utf-8",
    )
    shim.chmod(0o755)
    failed_env = {**environment, "MDA_FAILURE_MODE": failure,
                  "PATH": str(bindir) + os.pathsep + environment.get("PATH", os.defpath)}
    result = subprocess.run(command, env=failed_env, capture_output=True, timeout=20)
    assert result.returncode != 0
    assert final.read_bytes() == original
    if failure == "error":
        assert not _installer_fragments(root), "ordinary installation failure stranded a full copy"
    if recovery == "install":
        subprocess.run(command, env=environment, check=True, capture_output=True, timeout=20)
        assert final.read_bytes() == original
    else:
        subprocess.run(
            ["sh", str(root / "app/uninstall.sh"), "--yes", "--keep-data"],
            env=environment, check=True, capture_output=True, timeout=20,
        )
        assert not final.exists()
    assert not _installer_fragments(root), "owned fragments survived the next install/uninstall"
    assert foreign.read_bytes() == b"unowned file"
    assert settings.read_bytes() == b"keep durable settings"
    assert download.read_bytes() == b"keep user download"
