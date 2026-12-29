"""The Windows test run refuses the player process before it exists.

A test that starts ``--player-host`` from this copy opens mpv's native window
on the person's desktop. The guard (``tests/real_player_guard.py``, wired in
``tests/conftest.py``) refuses such a launch on Windows. The sample tests run
in an isolated child pytest and launch a harmless stub, a Python one-liner
that only leaves a marker file, with the flag as a separate argument: in the
list and string forms of ``Popen``, through the shell, through the player
module itself and with the refusal swallowed. On Windows the child fails with
the reason and the stub never starts; on Linux the child passes and the stub
runs. Nothing real is started.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from tests import real_player_guard
from tests.real_player_guard import (
    PLAYER_HOST_FLAG,
    REFUSAL,
    launched_command,
    separate_flag_in_line,
    split_command_line,
)
from tests.unit.isolated_child import run_isolated_child

WINDOWS = sys.platform == "win32"
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}
CHILD_FLAG = "MDA_PLAYER_GUARD_CHILD"
MARKER_ENV = "MDA_PLAYER_GUARD_MARKER"
CHILD_BOUND = 120.0
# The stub stands in for the player: it only writes its marker and exits.
STUB = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('started')"


def _stub_command(marker: Path) -> list[str]:
    return [sys.executable, "-c", STUB, str(marker), PLAYER_HOST_FLAG, "stdio", "stub-pass"]


def _shell_line(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if WINDOWS else shlex.join(command)


def _start_player_process(command: list[str]) -> None:
    """The player module's own launch, with the stub as the player command."""
    from PySide6.QtCore import QCoreApplication

    from mediadl.watch.player_proxy import PlayerProcess

    QCoreApplication.instance() or QCoreApplication([])
    player = PlayerProcess()
    player._build_command = lambda *_arguments: command  # (token) now, (port, token) before
    try:
        assert player.start()
        assert player._process is not None
        player._process.wait(timeout=60)
    finally:
        player.stop()


def _launch(form: str, marker: Path) -> None:
    """The sample: a test that simply starts the flag in one of the forms."""
    command = _stub_command(marker)
    if form == "list":
        subprocess.run(command, check=True, timeout=60, **NO_WINDOW)
    elif form == "string":
        if WINDOWS:
            subprocess.run(subprocess.list2cmdline(command), check=True, timeout=60, **NO_WINDOW)
        else:
            subprocess.run(shlex.join(command), shell=True, check=True, timeout=60)
    elif form == "shell":
        subprocess.run(_shell_line(command), shell=True, check=True, timeout=60, **NO_WINDOW)
    elif form == "player-process":
        _start_player_process(command)
    elif form == "swallowed":
        # The sample hides every failure of the launch on purpose.
        with contextlib.suppress(Exception):
            subprocess.run(command, check=True, timeout=60, **NO_WINDOW)
    else:
        raise AssertionError(form)


@pytest.mark.parametrize("form", ["list", "string", "shell", "player-process", "swallowed"])
def test_sample_test_starting_player_host(form, tmp_path, request) -> None:
    if os.environ.get(CHILD_FLAG) == request.node.name:
        _launch(form, Path(os.environ[MARKER_ENV]))
        return

    marker = tmp_path / "stub-started"
    env = {**os.environ, CHILD_FLAG: request.node.name, MARKER_ENV: str(marker)}
    if not WINDOWS:
        # Linux is untouched: the same sample passes and the stub runs.
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=CHILD_BOUND, env=env)
        assert marker.read_text() == "started"
        return
    try:
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=CHILD_BOUND, env=env)
    except pytest.fail.Exception as failure:
        message = str(failure)
    else:
        pytest.fail(
            f"the sample test started {PLAYER_HOST_FLAG} ({form}) and passed silently; "
            f"stub started: {marker.exists()}",
            pytrace=False,
        )
    assert REFUSAL in message, message
    assert f"{PLAYER_HOST_FLAG} <arguments hidden>" in message, message
    # The one-time pass of the command is not shown.
    assert "stub-pass" not in message, message
    assert not marker.exists(), "the guard refused only after the process had started"


def test_guard_is_installed_on_windows_only() -> None:
    assert real_player_guard.installed() == WINDOWS


def test_flag_is_the_one_of_its_owner() -> None:
    from mediadl.watch import player_ipc

    assert player_ipc.PLAYER_HOST_FLAG == PLAYER_HOST_FLAG


def test_flag_named_inside_code_starts_normally() -> None:
    """Code that names the flag is no launch: it really runs, in every form."""
    code = f"import sys; print({PLAYER_HOST_FLAG!r} in sys.argv, {PLAYER_HOST_FLAG!r})"
    forms = [
        ([sys.executable, "-c", code], False),
        (subprocess.list2cmdline([sys.executable, "-c", code]) if WINDOWS
         else shlex.join([sys.executable, "-c", code]), not WINDOWS),
        (_shell_line([sys.executable, "-c", code]), True),
    ]
    for args, shell in forms:
        result = subprocess.run(
            args, shell=shell, capture_output=True, text=True, timeout=60, check=False,
            **NO_WINDOW,
        )
        assert result.returncode == 0, (args, result.stderr)
        assert result.stdout.split() == ["False", PLAYER_HOST_FLAG], (args, result.stdout)
    assert real_player_guard.refused() == []


SEPARATE = [
    ["python.exe", "main.py", PLAYER_HOST_FLAG, "1", "pass"],
    ["C:\\Program Files\\MDA\\MDA.exe", PLAYER_HOST_FLAG, "1", "pass"],
    ["python.exe", "-c", "pass", PLAYER_HOST_FLAG],
    ["python.exe", "-c", 'print("--player-host")', PLAYER_HOST_FLAG, "1"],
]
AS_TEXT = [
    ["python.exe", "-c", f"print('{PLAYER_HOST_FLAG}')"],
    ["python.exe", "-c", f'command = ["x", "{PLAYER_HOST_FLAG}", "0"]\nprint(command)'],
    ["python.exe", "-c", f"print('a {PLAYER_HOST_FLAG} b')"],
    ["python.exe", "main.py", f"{PLAYER_HOST_FLAG}=1"],
    ["python.exe", "main.py", f"{PLAYER_HOST_FLAG}name"],
    ["python.exe", "main.py", f"x{PLAYER_HOST_FLAG}"],
    ["python.exe", "-m", "pytest", "-k", "player-host"],
]


@pytest.mark.parametrize("command", SEPARATE)
def test_separate_flag_is_a_launch_in_every_form(command) -> None:
    line = subprocess.list2cmdline(command)
    assert split_command_line(line) == command
    shell = f'C:\\WINDOWS\\system32\\cmd.exe /c "{line}"'
    assert launched_command("subprocess.Popen", (None, line, None, None)) == line
    assert launched_command("subprocess.Popen", (None, shell, None, None)) == shell
    assert launched_command("_winapi.CreateProcess", (command[0], line, None)) == line
    assert launched_command("_winapi.CreateProcess", (line, None, None)) == line
    assert launched_command("os.system", (line,)) is not None
    assert launched_command("os.system", (f'"{line}"',)) is not None
    assert launched_command("os.spawn", (0, command[0], command, None)) is not None
    assert launched_command("os.exec", (command[0], tuple(command), None)) is not None
    assert launched_command(
        "os.startfile/2", (command[0], "open", subprocess.list2cmdline(command[1:]), None, 0),
    ) is not None


@pytest.mark.parametrize("command", AS_TEXT)
def test_flag_inside_another_argument_is_not_a_launch(command) -> None:
    line = subprocess.list2cmdline(command)
    assert split_command_line(line) == command
    assert not separate_flag_in_line(line)
    assert launched_command("subprocess.Popen", (None, line, None, None)) is None
    assert launched_command(
        "subprocess.Popen", (None, f'C:\\WINDOWS\\system32\\cmd.exe /c "{line}"', None, None),
    ) is None
    assert launched_command("_winapi.CreateProcess", (command[0], line, None)) is None
    assert launched_command("os.system", (line,)) is None


SPLITS = [
    ('a "b c" d', ["a", "b c", "d"]),
    (r'a \\"b c\\" d', ["a", "\\b c\\", "d"]),
    (r'a \"b\" c', ["a", '"b"', "c"]),
    (r"a b\\c d\\", ["a", "b\\\\c", "d\\\\"]),
    ('a "b""c" d', ["a", 'b"c', "d"]),
    ('a "" b', ["a", "", "b"]),
    ("  a\t b  ", ["a", "b"]),
]


@pytest.mark.parametrize(("line", "arguments"), SPLITS)
def test_command_line_split_matches_the_c_runtime(line, arguments) -> None:
    assert split_command_line(line) == arguments


@pytest.mark.skipif(not WINDOWS, reason="the C runtime of Windows splits its own command line")
def test_command_line_split_matches_a_real_program() -> None:
    """The same lines given to a real Windows program: it reads the same arguments."""
    program = subprocess.list2cmdline(
        [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"],
    )
    for line, arguments in SPLITS:
        result = subprocess.run(
            f"{program} {line}", capture_output=True, text=True, timeout=60, check=True,
            **NO_WINDOW,
        )
        assert json.loads(result.stdout) == arguments, (line, result.stdout)


def test_non_process_events_are_ignored() -> None:
    assert launched_command("open", (PLAYER_HOST_FLAG, "r", 0)) is None
    assert launched_command("socket.connect", (None, ("127.0.0.1", 1))) is None
