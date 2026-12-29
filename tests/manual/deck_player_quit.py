"""Explicit AppImage check: five real Deck players exit after QUIT in 0.5 s.

Run only through scripts/deck_remote.ps1 -Action Check -Gui -AppImagePath ...
-TestFiles tests/manual/deck_player_quit.py. The filename deliberately stays
outside ordinary pytest discovery; importing it does not start any process.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from mediadl.utils.processes import PipeReader

_VIDEO = Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4"
_EXIT_LIMIT_SECONDS = 0.5


def _receive_until(connection: socket.socket, predicate, process: subprocess.Popen,
                   incoming: bytearray, drain_diagnostics, timeout=15):
    deadline = time.monotonic() + timeout
    connection.settimeout(0.1)
    last_state = None
    while time.monotonic() < deadline:
        drain_diagnostics()
        while b"\n" in incoming:
            boundary = incoming.index(b"\n")
            line = bytes(incoming[:boundary])
            del incoming[:boundary + 1]
            message = json.loads(line)
            assert message.get("t") != "failed", "packaged player reported a failure"
            if message.get("t") == "state":
                last_state = message
            if predicate(message):
                return message
        assert process.poll() is None, f"player exited early: code={process.returncode}"
        try:
            data = connection.recv(65536)
        except TimeoutError:
            continue
        assert data, "player disconnected before the requested state"
        incoming.extend(data)
        assert len(incoming) < 65536, "oversized player IPC message"
    raise AssertionError(f"packaged player did not reach requested state; last_state={last_state}")


def _drain_stderr(reader: PipeReader | None, path: Path) -> None:
    """Keep direct packaged-child diagnostics bounded in this test parent."""
    if reader is None:
        return
    remaining = max(0, 64 * 1024 - (path.stat().st_size if path.exists() else 0))
    for _ in range(4):
        data = reader.read(16 * 1024)
        if not data:
            break
        if remaining:
            with path.open("ab") as output:
                output.write(data[:remaining])
            remaining = max(0, remaining - len(data))


def _send(connection: socket.socket, kind: str, number: int, **fields) -> None:
    connection.sendall(json.dumps({"t": kind, "n": number, **fields}).encode() + b"\n")


@pytest.fixture(scope="module")
def packaged_image() -> Path:
    if sys.platform != "linux" or os.environ.get("MDA_DECK_GUI_CHECK") != "1":
        pytest.skip("requires the isolated Deck GUI runner and an explicit AppImage")
    run_root = Path(os.environ["MDA_TEST_RUN_ROOT"]).resolve(strict=True)
    for name in ("HOME", "XDG_RUNTIME_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
                 "XDG_CACHE_HOME", "TMPDIR", "MDA_INSTALL_ROOT"):
        assert Path(os.environ[name]).resolve(strict=True).is_relative_to(run_root), name
    assert os.environ.get("QT_QPA_PLATFORM") == "xcb"
    image_name = os.environ.get("MDA_TEST_APPIMAGE")
    if not image_name:
        pytest.skip("pass the built AppImage using -AppImagePath")
    image = Path(image_name).resolve(strict=True)
    assert image.is_file() and os.access(image, os.X_OK)
    assert _VIDEO.is_file()
    assert subprocess.run(["pgrep", "-x", "kwin_wayland"], capture_output=True,
                          check=False).returncode == 0, "requires real Plasma Wayland"
    with image.open("rb") as image_file:
        digest = hashlib.file_digest(image_file, "sha256").hexdigest()
    print(f"appimage={image.name} sha256={digest}")
    return image


@pytest.mark.parametrize("case", range(5))
def test_packaged_player_exits_after_quit(packaged_image: Path, tmp_path: Path, case: int):
    environment = os.environ.copy()
    # Each packaged process gets its own profile below the runner's owned root.
    for name, folder in (("HOME", "home"), ("XDG_RUNTIME_DIR", "runtime"),
                         ("XDG_DATA_HOME", "data"), ("XDG_CONFIG_HOME", "config"),
                         ("XDG_CACHE_HOME", "cache"), ("TMPDIR", "temp")):
        target = tmp_path / folder
        target.mkdir(mode=0o700)
        environment[name] = str(target)
    environment["MDA_PLAYER_PARENT_PID"] = str(os.getpid())
    environment["MDA_TEST_CASE_ROOT"] = str(tmp_path)
    environment.pop("PYTHONPATH", None)
    stderr_path = tmp_path / "player.stderr"
    # The player's private IPC channel is a socketpair on its stdin (no port).
    connection, child_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    process = None
    stderr_reader = None
    incoming = bytearray()
    old_term = signal.getsignal(signal.SIGTERM)

    def interrupted(_number, _frame):
        raise RuntimeError("Deck AppImage check interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        token = f"isolated-deck-check-{case}"
        try:
            process = subprocess.Popen(
                [str(packaged_image), "--player-host", "stdio", token],
                env=environment, stdin=child_end.fileno(), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            )
        finally:
            child_end.close()  # Only the child holds its end: its exit is our EOF.
        assert process.stderr is not None
        stderr_reader = PipeReader(process.stderr)

        def drain_diagnostics():
            _drain_stderr(stderr_reader, stderr_path)

        hello = _receive_until(connection, lambda message: message.get("t") == "hello", process, incoming,
                               drain_diagnostics)
        assert hello.get("token") == token
        ready = _receive_until(connection, lambda message: message.get("t") == "ready", process, incoming,
                               drain_diagnostics)
        assert ready.get("window", 0) > 0
        _send(connection, "volume", 1, volume=0)
        _send(connection, "geometry", 2, x=25, y=25, width=360, height=270)
        _send(connection, "visible", 3, visible=True)
        _send(connection, "load", 4, url=str(_VIDEO), start=0)
        _send(connection, "pause", 5, paused=False)
        state = _receive_until(
            connection,
            lambda message: message.get("t") == "state" and message.get("ready")
            and not message.get("paused") and message.get("position", 0) > 0.3,
            process, incoming, drain_diagnostics,
        )
        paused = case % 2 == 0
        if paused:
            _send(connection, "pause", 6, paused=True)
            _receive_until(connection, lambda message: message.get("t") == "state"
                           and message.get("paused") and message.get("applied", 0) >= 6,
                           process, incoming, drain_diagnostics)
        sent_at = time.monotonic()
        _send(connection, "quit", 7)
        # Keep IPC open: disconnect/PDEATHSIG must not rescue a broken QUIT.
        try:
            code = process.wait(timeout=_EXIT_LIMIT_SECONDS)
        except subprocess.TimeoutExpired:
            pytest.fail(f"case={case} paused={paused}: QUIT did not exit within 0.5 s", pytrace=False)
        elapsed = time.monotonic() - sent_at
        print(f"case={case} pid={process.pid} window={ready['window']} "
              f"position={state['position']:.3f} paused={paused} quit_exit_s={elapsed:.4f} code={code}")
        assert code == 0, f"QUIT exit code was {code}"
        assert elapsed <= _EXIT_LIMIT_SECONDS, f"QUIT exit took {elapsed:.4f} s"
    except BaseException:
        _drain_stderr(stderr_reader, stderr_path)
        diagnostics = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
        # The packaged child has no file logger. Decode its bounded stderr
        # records for the same terminal milestones, retaining native lines.
        decoded = []
        for line in diagnostics.splitlines():
            if line.startswith("MDA_PLAYER_LOG "):
                with suppress(ValueError, KeyError, TypeError):
                    line = json.loads(line[len("MDA_PLAYER_LOG "):])["text"]
            decoded.append(line)
        text = "\n".join(decoded)
        milestones = {
            "process_exit_logged": "Процесс проигрывателя завершается" in text,
            "gl_close_error": "Не удалось активировать OpenGL при закрытии" in text,
        }
        print(f"case={case} failure_milestones={milestones} stderr={diagnostics[-1000:]!r}")
        raise
    finally:
        # First stop only our MDA PID; the AppImage FUSE daemon must stay alive
        # until the executable has finished using its mapped image pages.
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=3)
            print(f"case={case} cleanup_pid_reaped={process.poll() is not None}")
        if stderr_reader is not None:
            _drain_stderr(stderr_reader, stderr_path)
            stderr_reader.close()
        connection.close()
        child_end.close()
        signal.signal(signal.SIGTERM, old_term)
