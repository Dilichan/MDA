"""The regular test run on Windows never starts the player process.

The player process is the application started with ``--player-host``. Run
from this copy with libmpv in ``vendor/mpv``, it opens a native mpv window on
the person's desktop. Tests replace the process instead (a fake ``Popen`` of
the player module) or carry ``real_player_off_windows``: real libmpv runs in
Linux Docker.

An audit hook refuses every process creation whose arguments contain the flag
as a separate argument, before the process exists. The refusal is an
exception the player module does not catch (it only expects ``OSError``) and
is also kept for the autouse fixture in ``tests/conftest.py``, so a test that
swallows the exception fails all the same. The flag merely mentioned inside
another argument (``python -c "...--player-host..."``) is not a launch.

Linux and other platforms are untouched: the hook is installed on Windows only.
Not covered: processes started without Python's audited calls (``QProcess``,
``CreateProcessW`` through ``ctypes``) and grandchildren that are not pytest.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "mediadl" / "watch" / "player_ipc.py"
REFUSAL = "real player launch refused in a Windows test run"


def _owner_flag() -> str:
    """The flag as its owner, ``mediadl.watch.player_ipc``, defines it.

    Read from the source, not imported: the conftest must not import the
    application before the tests arrange their environment.
    """
    for node in ast.parse(SOURCE.read_text(encoding="utf-8")).body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "PLAYER_HOST_FLAG"
                    for target in node.targets)
            and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
        ):
            return node.value.value
    raise RuntimeError(f"PLAYER_HOST_FLAG is not defined in {SOURCE}")


PLAYER_HOST_FLAG = _owner_flag()


class RealPlayerLaunchRefusedError(RuntimeError):
    """A test tried to start the player process on Windows."""


def split_command_line(line: str) -> list[str]:
    """Arguments as the C runtime of the started program reads ``line``.

    The inverse of ``subprocess.list2cmdline``: backslashes are literal
    unless they precede a quote, ``\\"`` is a quote, ``""`` inside quotes
    is one quote, and whitespace outside quotes separates arguments.
    """
    arguments: list[str] = []
    current: list[str] = []
    in_argument = False
    quoted = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == "\\":
            end = index
            while end < len(line) and line[end] == "\\":
                end += 1
            count = end - index
            if end < len(line) and line[end] == '"':
                current.append("\\" * (count // 2))
                if count % 2:
                    current.append('"')
                    end += 1
            else:
                current.append("\\" * count)
            index = end
            in_argument = True
        elif char == '"':
            if quoted and line[index + 1:index + 2] == '"':
                current.append('"')
                index += 2
            else:
                quoted = not quoted
                index += 1
            in_argument = True
        elif char in " \t" and not quoted:
            if in_argument:
                arguments.append("".join(current))
                current = []
                in_argument = False
            index += 1
        else:
            current.append(char)
            in_argument = True
            index += 1
    if in_argument:
        arguments.append("".join(current))
    return arguments


_SHELL_COMMAND = re.compile(r"(?:^|[ \t])/[ckCK](?:[ \t]+|$)")


def _shell_command(line: str) -> str:
    """What ``cmd.exe /c`` runs (``cmd /?``): a leading quote and the last quote go."""
    line = line.strip()
    if line.startswith('"'):
        last = line.rfind('"')
        return line[1:last] + line[last + 1:] if last > 0 else line[1:]
    return line


def separate_flag_in_line(line: str) -> bool:
    """``line`` starts a program with the flag as an argument of its own."""
    arguments = split_command_line(line)
    if arguments and Path(arguments[0].replace("\\", "/")).name.lower() in {"cmd", "cmd.exe"}:
        # ``shell=True`` and ``os.system``: cmd.exe hands the rest of the line
        # after /c (/k) to the program; the C runtime split of the whole line
        # would cut the quoted command in the wrong places.
        found = _SHELL_COMMAND.search(line)
        if found is not None:
            return separate_flag_in_line(_shell_command(line[found.end():]))
    return PLAYER_HOST_FLAG in arguments


def _text(value: object) -> str:
    if isinstance(value, bytes | os.PathLike):
        return os.fsdecode(value)
    return "" if value is None else str(value)


def _separate_flag_in_list(arguments: Sequence[object]) -> bool:
    texts = [_text(item) for item in arguments]
    # ``os.spawn*``/``os.exec*`` on Windows join arguments with spaces
    # without quoting; the program then splits them again.
    return PLAYER_HOST_FLAG in texts or separate_flag_in_line(" ".join(texts))


def launched_command(event: str, args: tuple[object, ...]) -> str | None:
    """The command of a process creation with the flag, else ``None``."""
    if event in {"subprocess.Popen", "_winapi.CreateProcess"}:
        command = args[1] if args[1] is not None else args[0]
    elif event == "os.system":
        command = _shell_command(_text(args[0]))
    elif event == "os.startfile/2":
        command = f'"{_text(args[0])}" {_text(args[2])}'
    elif event in {"os.spawn", "os.exec"}:
        arguments = args[2] if event == "os.spawn" else args[1]
        if isinstance(arguments, list | tuple) and _separate_flag_in_list(arguments):
            return " ".join(_text(item) for item in arguments)
        return None
    else:
        return None
    if isinstance(command, list | tuple):
        return " ".join(_text(item) for item in command) if _separate_flag_in_list(command) else None
    line = _text(command)
    return line if separate_flag_in_line(line) else None


_EVENTS = frozenset({
    "subprocess.Popen", "_winapi.CreateProcess", "os.system", "os.startfile/2",
    "os.spawn", "os.exec",
})
_refused: list[str] = []
_installed = False


def _visible(command: str) -> str:
    """The command up to the flag; its arguments (port, one-time pass) are hidden."""
    position = command.find(PLAYER_HOST_FLAG)
    if position < 0:
        return command
    return command[:position + len(PLAYER_HOST_FLAG)] + " <arguments hidden>"


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event not in _EVENTS:
        return
    command = launched_command(event, args)
    if command is None:
        return
    message = (
        f"{REFUSAL}: {event} with a separate {PLAYER_HOST_FLAG} argument would start "
        f"the player and its mpv window on the person's desktop. Replace the player "
        f"process (a fake Popen of mediadl.watch.player_proxy) or mark the test "
        f"real_player_off_windows; real libmpv runs in Linux Docker. Command: {_visible(command)}"
    )
    _refused.append(message)
    raise RealPlayerLaunchRefusedError(message)


def install() -> None:
    """Refuse the player process from now on in this process; Windows only."""
    global _installed
    if sys.platform != "win32" or _installed:
        return
    sys.addaudithook(_audit)
    _installed = True


def installed() -> bool:
    return _installed


def refused() -> list[str]:
    """Refusals not yet reported, without taking them."""
    return list(_refused)


def take_refused() -> list[str]:
    """Refusals since the last call; the caller reports them."""
    taken = list(_refused)
    del _refused[:len(taken)]
    return taken


def caused_by_refusal(error: BaseException | None) -> bool:
    """``error`` is the refusal or was raised while handling it."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if isinstance(error, RealPlayerLaunchRefusedError):
            return True
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return False
