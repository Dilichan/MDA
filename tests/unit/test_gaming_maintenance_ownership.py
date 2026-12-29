"""Real installer/uninstaller owners race the real Decky recovery owner.

Only command peers are controlled. The service uses real main/SingleInstance,
Qt LocalApiBridge and Unix sockets from the existing recovery stand. Each run
owns HOME/XDG, all helper PIDs and every gate before starting work.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE = ROOT / "Windows/work/gaming-maintenance-evidence"
POSIX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="real flock/.run/Unix service")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    assert Path(module.__file__).resolve() == path.resolve()
    return module


@pytest.fixture(scope="module")
def gaming_sources(request, tmp_path_factory):
    revision = request.config.getoption("--decky-baseline-revision")
    if not revision:
        return ROOT
    assert revision == "d01c684"
    archive = EVIDENCE / "baseline-d01c684.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == (
        EVIDENCE / "baseline-d01c684.sha256"
    ).read_text().strip()
    source = tmp_path_factory.mktemp("gaming-immutable-d01c684")
    with tarfile.open(archive) as snapshot:
        assert snapshot.pax_headers["comment"].startswith("d01c684")
        snapshot.extractall(source, filter="data")
    return source


class Lab:
    def __init__(self, root, source, monkeypatch):
        self.root, self.source = root, source
        self.helper = load("gaming_service_stand", source / "tests/regression/test_decky_service_regression_r3.py")
        self.backend = self.helper._load_backend(monkeypatch)
        assert Path(self.backend.__file__).resolve() == source / "linux/decky/main.py"
        self.deck = self.helper._Deck(root, monkeypatch, backend=self.backend)
        self.record = self.deck.record
        self.procs = []
        self.gates = ["release-close", "release-commit", "release-boot", "release-updater"]
        self.plugin = self.helper._plugin(self.backend)
        self.home = Path(os.environ["HOME"])
        self.target = self.home / ".local/opt/MDA/MDA.AppImage"
        self.target.parent.mkdir(parents=True)
        old = self.deck.appimage.read_text().replace("exec ", 'export APPIMAGE="$0"\nexec ', 1)
        self.target.write_text(old.replace("#!/bin/sh\n", "#!/bin/sh\n# generation=old\n"))
        self.target.chmod(0o755)
        self.deck.appimage = self.target
        (self.deck.data / "MDA/launcher.json").write_text(json.dumps({"appimage": str(self.target)}))
        monkeypatch.setenv("MDA_TEST_UNIT_EXEC", str(self.target))
        monkeypatch.setenv("MDA_TEST_START_DELAY", "0")
        monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config"))
        monkeypatch.delenv("MDA_INSTALL_ROOT", raising=False)
        monkeypatch.setenv("MDA_ALLOW_ROOT", "1")
        # Extend the existing service stand only at the native exit boundary.
        # Real main, its profile flock, bridge, transport and Qt loop remain.
        stand = root / "mda.py"
        text = stand.read_text()
        text = text.replace(
            'record = Path(os.environ["MDA_TEST_RECORD"])',
            f'assert Path(app_main.__file__).resolve() == Path({str(source / "src/mediadl/app/main.py")!r}).resolve()\n'
            'record = Path(os.environ["MDA_TEST_RECORD"])',
        )
        text = text.replace(
            '    time.sleep(delay)\n    return object()',
            '    while os.environ.get("MDA_TEST_HOLD_BOOT") == "1" and not '
            '(record / "release-boot").exists(): time.sleep(.01)\n'
            '    time.sleep(delay)\n    return object()',
        )
        text = text.replace(
            "class StandApplication:",
            "def held_close():\n"
            "    note('close-held')\n"
            "    while not (record / 'release-close').exists(): time.sleep(.01)\n\n"
            "class StandApplication:",
        ).replace("lambda: time.sleep(quit_delay)", "held_close")
        text = text.replace(
            "    def run_service(self, _arguments):\n",
            "    def run_service(self, _arguments):\n"
            "        from mediadl.app.application import _wake_qt_on_signals\n"
            "        signal.signal(signal.SIGTERM, lambda *_args: QTimer.singleShot(0, self.qt_app.quit))\n"
            "        _wake_qt_on_signals(self.qt_app)\n",
        )
        stand.write_text(text)
        systemctl = root / "bin/systemctl"
        stop_case = '''
    "--user stop mda.service")
        touch "$MDA_TEST_RECORD/stop-entered"
        if alive; then
            kill -TERM "$pid"
            while alive; do
                if [ -f "$MDA_TEST_RECORD/stop-cancelled" ]; then
                    echo 'Job canceled' >&2
                    exit 1
                fi
                sleep .02
            done
        fi
        touch "$MDA_TEST_RECORD/stop-complete"
        exit 0
        ;;
    "--user disable mda.service"|"--user daemon-reload") exit 0 ;;
'''
        text = self.helper._SYSTEMCTL.replace('case "$*" in\n', 'case "$*" in\n' + stop_case)
        text = text.replace(
            '    "--user start mda.service")\n',
            '    "--user start mda.service")\n'
            '        if [ -f "$MDA_TEST_RECORD/stop-entered" ] && '
            '[ ! -f "$MDA_TEST_RECORD/stop-complete" ]; then\n'
            '            touch "$MDA_TEST_RECORD/start-during-stop" "$MDA_TEST_RECORD/stop-cancelled"\n'
            '        fi\n',
        )
        systemctl.write_text(text)
        systemctl.chmod(0o755)
        for command in ("mv", "rm"):
            real = shutil.which(command)
            assert real
            peer = root / "bin" / command
            peer.write_text(
                '#!/bin/sh\nheld=0\nfor arg do\n'
                '    [ "$arg" = "$MDA_TEST_INSTALL_TARGET" ] && held=1\n'
                'done\n'
                'if [ "$held" = 1 ]; then\n'
                '    touch "$MDA_TEST_RECORD/commit-entered"\n'
                '    while [ ! -f "$MDA_TEST_RECORD/release-commit" ]; do sleep .01; done\n'
                '    [ "${MDA_TEST_FAIL_COMMIT:-0}" = 1 ] && exit 23\n'
                'fi\n'
                f'exec "{real}" "$@"\n',
            )
            peer.chmod(0o755)
        monkeypatch.setenv("MDA_TEST_INSTALL_TARGET", str(self.target))
        self.appdir = root / "AppDir"
        self.appdir.mkdir()
        (self.appdir / "mda.png").write_bytes(b"owned installer icon")
        shutil.copyfile(source / "linux/installer/uninstall.sh", self.appdir / "uninstall.sh")
        self.setup = root / "MDA.run"
        self.setup.write_text(old.replace("#!/bin/sh\n", "#!/bin/sh\n# generation=new\n"))
        self.setup.chmod(0o755)
        monkeypatch.setenv("APPIMAGE", str(self.setup))
        monkeypatch.setenv("APPDIR", str(self.appdir))
        self.old = self.deck.launch("--service", by="initial", cold_start=0)
        self.procs.append(self.old)
        self.deck.wait_for("ready", self.old, timeout=15)
        # A unit that was already running before Decky loaded.
        (self.record / "unit.pid").write_text(str(self.old.pid))

    def begin(self, kind):
        name = "mda-installer.sh" if kind == "install" else "uninstall.sh"
        args = ["--update", "--no-launch"] if kind == "install" else ["--yes", "--purge-data"]
        process = subprocess.Popen(
            ["sh", str(self.source / "linux/installer" / name), *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        )
        self.procs.append(process)
        return process

    async def fact(self, condition, guard=8):
        deadline = time.monotonic() + guard
        while not condition():
            assert time.monotonic() < deadline, "native maintenance boundary did not progress"
            await asyncio.sleep(.01)

    def commands(self):
        path = self.record / "systemctl.log"
        return path.read_text().splitlines() if path.exists() else []

    def cleanup(self):
        for gate in self.gates:
            (self.record / gate).touch()
        self.deck.cleanup()
        for process in self.procs:
            if process.poll() is None:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.communicate(timeout=5)
        waiter = self.record / "waiter.pid"
        if waiter.exists():
            pid = int(waiter.read_text())
            deadline = time.monotonic() + 5
            while self.deck.alive(pid) and time.monotonic() < deadline:
                time.sleep(.01)
            if self.deck.alive(pid):
                command = Path(f"/proc/{pid}/cmdline").read_bytes()
                assert str(self.root).encode() in command
                os.kill(pid, signal.SIGKILL)

    def lease_available(self):
        import fcntl

        path = self.deck.data / "MDA/.mda-maintenance.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True


@pytest.fixture
def gaming_lab(tmp_path, gaming_sources, monkeypatch):
    # Cleanup is registered before any constructor can launch a helper.
    holder = SimpleNamespace(lab=None)
    try:
        holder.lab = Lab.__new__(Lab)
        Lab.__init__(holder.lab, tmp_path, gaming_sources, monkeypatch)
        yield holder.lab
    finally:
        if holder.lab is not None and hasattr(holder.lab, "deck"):
            holder.lab.cleanup()


@POSIX
@pytest.mark.parametrize("kind", ["uninstall", "install"])
def test_intentional_installer_stop_excludes_concurrent_decky_status_and_call(gaming_lab, kind):
    lab = gaming_lab

    async def scenario():
        await lab.plugin._main()
        assert "error" not in await lab.plugin.status()
        process = lab.begin(kind)
        questions = []
        try:
            await lab.fact(lambda: (lab.record / "stop-entered").exists() or process.poll() is not None)
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                pytest.fail(f"intentional {kind} refused a live service before coordinated stop: {stdout}{stderr}")
            await lab.fact(lambda: (lab.record / f"close-held-{lab.old.pid}").exists())
            # The true service has closed its true API, while its actual
            # profile lock and native process remain held in cleanup.
            assert lab.old.poll() is None
            questions = [asyncio.create_task(lab.plugin.status()),
                         asyncio.create_task(lab.plugin.call("hello", {}))]
            await lab.fact(lambda: (lab.record / "start-during-stop").exists()
                           or all(question.done() for question in questions), guard=3)
            assert not (lab.record / "start-during-stop").exists(), (
                f"Decky recovery started the old core during {kind}: {lab.commands()}"
            )
            await asyncio.gather(*questions, return_exceptions=True)
            assert lab.deck.by() == ["initial"], "maintenance admitted a fallback core"
            maintenance = lab.deck.data / "MDA/.mda-maintenance.lock"
            inode = maintenance.stat().st_ino
            assert not lab.lease_available()
            (lab.record / "release-close").touch()
            await lab.fact(lambda: (lab.record / "commit-entered").exists())
            before = lab.commands()
            answers = await asyncio.wait_for(asyncio.gather(
                lab.plugin.status(), lab.plugin.call("hello", {}), return_exceptions=True,
            ), timeout=3)
            assert lab.commands() == before, f"maintenance commit ran recovery commands: {answers}"
            assert lab.deck.by() == ["initial"]
            assert not lab.lease_available(), "maintenance lease ended before file commit"
            (lab.record / "release-commit").touch()
            await lab.fact(lambda: process.poll() is not None)
            stdout, stderr = process.communicate()
            assert process.returncode == 0, stdout + stderr
            if kind == "install":
                assert lab.target.read_bytes() == lab.setup.read_bytes()
            else:
                assert not lab.target.exists()
            assert maintenance.stat().st_ino == inode, "purge/reinstall replaced the maintenance lock inode"
            assert lab.lease_available()
        finally:
            (lab.record / "release-close").touch()
            for question in questions:
                question.cancel()
            await asyncio.gather(*questions, return_exceptions=True)
            await lab.plugin._unload()

    asyncio.run(scenario())


@POSIX
@pytest.mark.parametrize("ending", ["ready", "unload"])
def test_recovery_already_starting_owns_shared_lease_until_ready(gaming_lab, monkeypatch, ending):
    lab = gaming_lab

    async def scenario():
        await lab.plugin._main()
        lab.old.kill()
        lab.old.wait(timeout=3)
        monkeypatch.setenv("MDA_TEST_HOLD_BOOT", "1")
        question = asyncio.create_task(lab.plugin.status())
        try:
            await lab.fact(lambda: len(lab.deck.started()) == 2)
            new_pid = lab.deck.started()[1][1]
            await lab.fact(lambda: (lab.record / f"booting-{new_pid}").exists())
            assert not lab.lease_available(), "admitted recovery had no shared maintenance ownership"
            process = lab.begin("install")
            await lab.fact(lambda: process.poll() is not None, guard=20)
            stdout, stderr = process.communicate()
            assert process.returncode != 0, "installer entered an already owned recovery"
            assert "generation=old" in lab.target.read_text()
            assert not (lab.record / "stop-entered").exists(), stdout + stderr
            (lab.record / "release-boot").touch()
            if ending == "unload":
                await lab.plugin._unload()
                await asyncio.gather(question, return_exceptions=True)
                assert lab.deck.alive(new_pid), "plugin cancellation killed the shared service"
            else:
                state = await asyncio.wait_for(question, timeout=8)
                assert "error" not in state
            assert lab.lease_available(), "ready recovery leaked its shared lease"
        finally:
            (lab.record / "release-boot").touch()
            question.cancel()
            await asyncio.gather(question, return_exceptions=True)
            await lab.plugin._unload()

    asyncio.run(scenario())


@POSIX
@pytest.mark.parametrize("ending", ["failure", "death"])
def test_failed_or_killed_installer_releases_kernel_maintenance_ownership(gaming_lab, monkeypatch, ending):
    lab = gaming_lab
    if ending == "failure":
        monkeypatch.setenv("MDA_TEST_FAIL_COMMIT", "1")

    async def scenario():
        process = lab.begin("install")
        await lab.fact(lambda: (lab.record / "stop-entered").exists() or process.poll() is not None)
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            pytest.fail(f"installer never owned intentional maintenance: {stdout}{stderr}")
        await lab.fact(lambda: (lab.record / f"close-held-{lab.old.pid}").exists())
        assert not lab.lease_available()
        (lab.record / "release-close").touch()
        await lab.fact(lambda: (lab.record / "commit-entered").exists())
        if ending == "death":
            # Kill only the session created by Lab.begin, including its native
            # command peer; the real old service belongs to another session.
            assert os.getpgid(process.pid) == process.pid
            os.killpg(process.pid, signal.SIGKILL)
        else:
            (lab.record / "release-commit").touch()
        await lab.fact(lambda: process.poll() is not None)
        process.communicate()
        await lab.fact(lab.lease_available)
        assert process.returncode != 0
        assert "generation=old" in lab.target.read_text()

    asyncio.run(scenario())


@POSIX
def test_raw_appimage_update_retains_lease_until_parent_exit_and_closes_high_fd_before_exec(gaming_lab):
    lab = gaming_lab
    lab.old.kill()
    lab.old.wait(timeout=3)
    target = lab.root / "app space ' $() ;" / "MDA.AppImage"
    target.parent.mkdir()
    target.write_bytes(lab.target.read_bytes())
    target.chmod(0o755)
    downloaded = lab.root / "new image ' $() ;.AppImage"
    downloaded.write_text(
        f"#!{sys.executable}\n"
        "import fcntl,json,os,sys\nfrom pathlib import Path\n"
        f"record=Path({str(lab.record)!r})\n"
        f"lock=Path({str(lab.deck.data / 'MDA/.mda-maintenance.lock')!r})\n"
        "inherited=[]\n"
        "for entry in Path('/proc/self/fd').iterdir():\n"
        " try:\n"
        "  if os.readlink(entry)==str(lock): inherited.append(entry.name)\n"
        " except OSError: pass\n"
        "with lock.open('a+b') as probe:\n"
        " try: fcntl.flock(probe,fcntl.LOCK_EX|fcntl.LOCK_NB); free=True\n"
        " except BlockingIOError: free=False\n"
        "(record/'restarted.json').write_text(json.dumps({'lockFree':free,'inherited':inherited,'argv':sys.argv}))\n",
    )
    updater = lab.root / "updater-owner.py"
    updater.write_text(
        "import json,os,subprocess,time,types\nfrom pathlib import Path\n"
        "from PySide6.QtCore import QCoreApplication\n"
        "import mediadl\nfrom mediadl.app.single_instance import SingleInstance\n"
        "from mediadl.services import app_update\nfrom mediadl.utils import processes\n"
        f"assert Path(app_update.__file__).resolve()==Path({str(lab.source / 'src/mediadl/services/app_update.py')!r}).resolve()\n"
        f"record=Path({str(lab.record)!r})\n"
        "app=QCoreApplication([])\nguard=SingleInstance()\nassert guard.acquire()\n"
        "app_update.paths.is_frozen=lambda:True\nmediadl.LINUX_VERSION='0.4.0'\nmediadl.LINUX_BUILD='7'\n"
        "blockers=[os.open(os.devnull,os.O_RDONLY) for _ in range(80)]\n"
        "native=subprocess.Popen\n"
        "def launch(args,**kwargs):\n"
        " child=native(args,**kwargs)\n"
        " (record/'waiter.pid').write_text(str(child.pid))\n"
        " (record/'waiter-fds.json').write_text(json.dumps(list(kwargs.get('pass_fds',()))))\n"
        " return child\n"
        "processes.subprocess=types.SimpleNamespace(**{**vars(subprocess),'Popen':launch})\n"
        f"result=app_update.start_installer(Path({str(downloaded)!r}))\n"
        "(record/'updater-result.json').write_text(json.dumps({'result':result}))\n"
        "while not (record/'release-updater').exists(): time.sleep(.01)\n",
    )
    process = subprocess.Popen(
        [sys.executable, str(updater), "--service"],
        env={**os.environ, "APPIMAGE": str(target), "PYTHONPATH": str(lab.source / "src")},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    lab.procs.append(process)

    async def scenario():
        questions = []
        try:
            await lab.fact(lambda: (lab.record / "updater-result.json").exists() or process.poll() is not None)
            assert process.poll() is None, process.communicate()
            assert json.loads((lab.record / "updater-result.json").read_text())["result"]
            assert target.read_bytes() == downloaded.read_bytes()
            assert not lab.lease_available(), "replacement/restart waiter lost maintenance before old core exited"
            inherited = json.loads((lab.record / "waiter-fds.json").read_text())
            assert len(inherited) == 1 and inherited[0] >= 64
            before = lab.commands()
            questions = [asyncio.create_task(lab.plugin.status()), asyncio.create_task(lab.plugin.call("hello", {}))]
            await lab.fact(lambda: all(question.done() for question in questions)
                           or lab.commands() != before, guard=3)
            assert lab.commands() == before, "Decky restarted old core under raw update lease"
            await asyncio.gather(*questions, return_exceptions=True)
            (lab.record / "release-updater").touch()
            await lab.fact(lambda: process.poll() is not None)
            process.communicate()
            await lab.fact(lambda: (lab.record / "restarted.json").exists())
            restarted = json.loads((lab.record / "restarted.json").read_text())
            assert restarted["lockFree"] and restarted["inherited"] == [], "new AppImage inherited maintenance fd"
            assert restarted["argv"] == [str(target)], "shell split or expanded the AppImage path"
            assert lab.lease_available()
        finally:
            (lab.record / "release-updater").touch()
            for question in questions:
                question.cancel()
            await asyncio.gather(*questions, return_exceptions=True)
            await lab.plugin._unload()

    asyncio.run(scenario())
