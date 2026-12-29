"""A real XWayland/libmpv player must exit when its GUI parent gets SIGTERM."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
_VIDEO = _REPO / "tests" / "media" / "mda_room_sample.mp4"
_EXIT_LIMIT_SECONDS = 6.0

_CHILD_PHASES = textwrap.dedent(
    """\
    import os
    import faulthandler
    import signal
    import sys
    import time

    def phase(name):
        line = f"{os.getpid()} {time.monotonic_ns()} {name}\\n".encode()
        fd = os.open(os.environ["MDA_PLAYER_PHASE_LOG"],
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)

    phase("sitecustomize.loaded")
    stack_file = open(os.environ["MDA_PLAYER_STACK_LOG"], "a", encoding="utf-8")
    faulthandler.register(signal.SIGUSR1, file=stack_file, all_threads=True)
    from mediadl.watch import player_host

    def trace_method(cls, name, label):
        original = getattr(cls, name)

        def traced(self, *args, **kwargs):
            phase(label + ".enter")
            result = original(self, *args, **kwargs)
            phase(label + ".return")
            return result

        setattr(cls, name, traced)

    trace_method(player_host.PlayerHost, "shutdown", "about_to_quit")
    trace_method(player_host.PlayerHost, "_on_disconnected", "disconnect_handler")
    trace_method(player_host.LinuxOverlayWindow, "detach_player", "detach")
    trace_method(player_host.MpvPlayer, "shutdown", "mpv_shutdown")
    """
)

_PARENT = textwrap.dedent(
    """\
    import json
    import os
    import sys
    from pathlib import Path

    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication
    from mediadl.utils.logging import setup_logging
    from mediadl.watch.player_proxy import PlayerProcess

    mode, action, video, status_name, control_name = sys.argv[1:]
    status = Path(status_name)
    control = Path(control_name)
    setup_logging("DEBUG", to_console=False)
    app = QGuiApplication([])
    player = PlayerProcess()
    player.set_volume(0)
    player.set_click_through(False)
    player.set_geometry(22, 23, 383, 203)
    player.set_visible(True)
    player.load(video)
    if player._process is None:
        raise RuntimeError("player-host did not start")
    child_pid = player._process.pid
    configured = False
    disconnected = False

    def publish(phase):
        payload = {
            "phase": phase,
            "parent_pid": os.getpid(),
            "child_pid": child_pid,
            "position": player.position,
            "paused": player.paused,
            "window": player.window_handle,
            "process_ready": player._process_ready,
            "child_returncode": player._process.poll() if player._process else None,
        }
        temporary = status.with_suffix(".new")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.replace(status)

    publish("starting")

    def tick():
        global configured, disconnected
        if player._process is not None and player._process.poll() is not None:
            publish("child_exited")
            return
        if not configured and player.ready_to_play and player.window_handle:
            configured = True
            if mode != "paused":
                player.set_paused(False)
            if mode == "fullscreen":
                rect = app.primaryScreen().geometry()
                player.set_geometry(rect.x(), rect.y(), rect.width(), rect.height())
            publish("ready")
        elif configured and mode == "playing" and player.position > 0.3:
            publish("moving")
        if configured and action == "disconnect" and control.exists() and not disconnected:
            disconnected = True
            # Keep the parent alive and suppress its normal lost-IPC kill.
            # This isolates the child Qt exit path from the parent-death guard.
            player._stopping = True
            if player._socket is None:
                raise RuntimeError("player IPC socket was not connected")
            player._socket.abort()
            publish("ipc_closed")
        QTimer.singleShot(100, tick)

    QTimer.singleShot(100, tick)
    QTimer.singleShot(40000, app.quit)
    sys.exit(app.exec())
    """
)


def _state(pid: int, started: int | None = None) -> tuple[str, int] | None:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    except (OSError, IndexError):
        return None
    state, actual = fields[0], int(fields[19])
    if started is not None and actual != started:
        return None
    return state, actual


def _wait_for_status(path: Path, phases: set[str], parent: subprocess.Popen[bytes]) -> dict:
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if path.exists():
            try:
                status = json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                status = {}
            if status.get("phase") in phases:
                return status
            if status.get("phase") == "child_exited":
                raise AssertionError(f"player-host exited before ready: {status}")
        if parent.poll() is not None:
            raise AssertionError(f"GUI parent exited before player was ready: {parent.returncode}")
        time.sleep(0.05)
    status = path.read_text(encoding="utf-8") if path.exists() else "missing"
    raise AssertionError(f"GUI parent/player-host did not reach the requested state: {status}")


def _window_fullscreen(window: int) -> bool:
    if not shutil.which("xprop"):
        pytest.skip("xprop is required to verify the real KWin fullscreen state")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = subprocess.run(
            ["xprop", "-id", str(window), "_NET_WM_STATE"],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if result.returncode == 0 and "_NET_WM_STATE_FULLSCREEN" in result.stdout:
            return True
        time.sleep(0.1)
    return False


def _child_diagnostics(pid: int, started: int, stack_path: Path) -> str:
    state = _state(pid, started)
    if state is None:
        return "child gone"
    channels = []
    for task in Path(f"/proc/{pid}/task").glob("*/wchan"):
        try:
            channels.append(task.read_text().strip())
        except OSError:
            continue
    try:
        parent_pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        parent_pid = -1
    details = f"child_ppid={parent_pid}, child_state={state[0]}, thread_wchan={sorted(channels)}"
    try:
        os.kill(pid, signal.SIGUSR1)
        time.sleep(0.2)
        stack = stack_path.read_text(encoding="utf-8", errors="replace") if stack_path.exists() else ""
        frames = [line.strip() for line in stack.splitlines()
                  if any(word in line for word in ("player_host.py", "linux_window.py", "player.py", "_on_disconnected", "app.exec"))]
        details += f", python_frames={frames[-16:]}"
    except (OSError, ValueError):
        details += ", python_stack=unavailable"
    if shutil.which("gdb"):
        try:
            result = subprocess.run(
                ["gdb", "--batch", "-q", "-ex", "set pagination off", "-ex",
                 f"attach {pid}", "-ex", "thread apply all bt 6", "-ex", "detach"],
                capture_output=True, text=True, timeout=8, check=False,
            )
            frames = [line.strip() for line in result.stdout.splitlines()
                      if line.startswith("#") or line.startswith("Thread ")]
            details += f", gdb_rc={result.returncode}, frames={frames[:32]}"
        except subprocess.TimeoutExpired:
            details += ", gdb_timeout=yes"
    return details


def _safe_stop(pid: int, started: int | None) -> None:
    if started is None:
        return
    for number, seconds in ((signal.SIGTERM, 1.0), (signal.SIGKILL, 2.0)):
        state = _state(pid, started)
        if state is None or state[0] == "Z":
            return
        try:
            os.kill(pid, number)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            state = _state(pid, started)
            if state is None or state[0] == "Z":
                return
            time.sleep(0.05)


def _startup_diagnostics(stderr_path: Path) -> str:
    stderr = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
    log_path = Path(os.environ["XDG_DATA_HOME"]) / "MDA" / "logs" / "mda.log"
    parent_log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    selected = [line for line in parent_log.splitlines()
                if any(word in line for word in ("ERROR", "WARNING", "запущен", "завершаюсь"))]
    return f"parent_stderr={stderr[-700:]!r}; parent_log={selected[-8:]}"


@pytest.mark.integration
@pytest.mark.parametrize(("mode", "action"), [
    ("paused", "sigterm"),
    ("playing", "sigterm"),
    ("fullscreen", "sigterm"),
    ("paused", "disconnect"),
])
def test_player_host_exits_after_gui_parent_loss(
    mode: str, action: str, tmp_path: Path,
) -> None:
    if sys.platform != "linux" or os.environ.get("MDA_DECK_GUI_CHECK") != "1":
        pytest.skip("requires the isolated Deck GUI runner")
    run_root = Path(os.environ["MDA_TEST_RUN_ROOT"])
    for name in ("HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "MDA_INSTALL_ROOT"):
        assert Path(os.environ[name]).is_relative_to(run_root)
    assert os.environ.get("QT_QPA_PLATFORM") == "xcb"
    assert _VIDEO.is_file()
    bundled_lib = Path(os.environ.get("MDA_TEST_LIBMPV_DIR", ""))
    if not bundled_lib.is_dir():
        pytest.skip("a readable mounted AppImage libmpv is required")
    assert str(bundled_lib).startswith("/tmp/.mount_MDA.")
    assert (bundled_lib / "libmpv.so.2").is_file()

    # Only this isolated profile sees the bundled library. The AppImage is
    # read-only and the live service/installed profile is never changed.
    isolated_bin = Path(os.environ["XDG_DATA_HOME"]) / "MDA" / "bin"
    isolated_bin.mkdir(parents=True, exist_ok=True)
    isolated_lib = isolated_bin / "libmpv.so.2"
    if not isolated_lib.exists():
        isolated_lib.symlink_to(bundled_lib / "libmpv.so.2")

    status_path = tmp_path / "player-status.json"
    control_path = tmp_path / "disconnect-control"
    phase_path = tmp_path / "player-phases.log"
    stack_path = tmp_path / "player-stack.log"
    (tmp_path / "sitecustomize.py").write_text(_CHILD_PHASES, encoding="utf-8")
    environment = os.environ.copy()
    environment["MDA_PLAYER_PHASE_LOG"] = str(phase_path)
    environment["MDA_PLAYER_STACK_LOG"] = str(stack_path)
    environment["LD_LIBRARY_PATH"] = os.pathsep.join((
        str(bundled_lib), environment.get("LD_LIBRARY_PATH", ""),
    ))
    environment["PYTHONPATH"] = os.pathsep.join((str(tmp_path), str(_REPO / "src"),
                                                   environment.get("PYTHONPATH", "")))
    stderr_path = tmp_path / "parent.err"
    stderr_file = stderr_path.open("wb")
    parent = subprocess.Popen(
        [sys.executable, "-c", _PARENT, mode, action, str(_VIDEO),
         str(status_path), str(control_path)],
        env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=stderr_file,
    )
    stderr_file.close()
    child_pid = 0
    child_start: int | None = None
    old_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda _signal, _frame: (_ for _ in ()).throw(
        RuntimeError("Deck test interrupted")))
    try:
        try:
            initial = _wait_for_status(status_path, {"starting", "ready", "moving"}, parent)
        except AssertionError as exc:
            pytest.fail(f"{exc}; {_startup_diagnostics(stderr_path)}")
        child_pid = int(initial["child_pid"])
        identity = _state(child_pid)
        assert identity is not None, "player-host exited during startup"
        child_start = identity[1]
        try:
            ready = _wait_for_status(
                status_path, {"moving"} if mode == "playing" else {"ready"}, parent,
            )
        except AssertionError as exc:
            pytest.fail(f"{exc}; {_startup_diagnostics(stderr_path)}")
        assert ready["parent_pid"] == parent.pid
        assert ready["child_pid"] == child_pid
        assert ready["window"] > 0
        if mode == "paused":
            assert ready["paused"]
        elif mode == "playing":
            assert not ready["paused"] and ready["position"] > 0.3
        else:
            assert _window_fullscreen(int(ready["window"])), "KWin did not enter fullscreen"

        sent_at = time.monotonic()
        if action == "sigterm":
            os.kill(parent.pid, signal.SIGTERM)
            parent.wait(timeout=2)
            assert parent.returncode == -signal.SIGTERM
        else:
            control_path.touch()
            _wait_for_status(status_path, {"ipc_closed"}, parent)
            assert parent.poll() is None, "GUI parent exited during live IPC check"
        deadline = sent_at + _EXIT_LIMIT_SECONDS
        elapsed = 0.0
        while time.monotonic() < deadline:
            state = _state(child_pid, child_start)
            if state is None or state[0] == "Z":
                elapsed = time.monotonic() - sent_at
                break
            time.sleep(0.05)
        else:
            details = _child_diagnostics(child_pid, child_start, stack_path)
            log_path = Path(os.environ["XDG_DATA_HOME"]) / "MDA" / "logs" / "mda.log"
            log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
            milestones = {
                "disconnect": "Приложение отключилось, завершаюсь" in log_text,
                "process_exit": "Процесс проигрывателя завершается" in log_text,
                "gl_close_error": "Не удалось активировать OpenGL при закрытии" in log_text,
            }
            phases = phase_path.read_text(encoding="utf-8").splitlines() if phase_path.exists() else []
            pytest.fail(f"{mode}/{action}: player-host {child_pid} lived "
                        f">{_EXIT_LIMIT_SECONDS}s after parent {parent.pid} event; {milestones}; "
                        f"phases={phases[-12:]}; {details}")
        phases = phase_path.read_text(encoding="utf-8").splitlines() if phase_path.exists() else []
        returned = any("about_to_quit.return" in line for line in phases)
        if action == "disconnect":
            assert parent.poll() is None, "parent died before child during live IPC check"
            assert any("about_to_quit.enter" in line for line in phases), phases
            assert returned, phases
        print(f"mode={mode} action={action} parent={parent.pid} child={child_pid} exit_s={elapsed:.2f} "
              f"about_to_quit_returned={returned}")
    finally:
        signal.signal(signal.SIGTERM, old_term)
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=2)
        if child_pid:
            _safe_stop(child_pid, child_start)
