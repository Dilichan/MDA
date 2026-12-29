"""Keep an owned Linux session leader alive until all check children exit."""

from __future__ import annotations

import contextlib
import ctypes
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

GRACE_SECONDS = 3.0


def _identity(pid: int) -> tuple[str, int, int, int] | None:
    try:
        path = Path(f"/proc/{pid}")
        if path.stat().st_uid != os.getuid():
            return None
        fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
        return fields[0], int(fields[3]), int(fields[19]), int(fields[1])
    except (OSError, ValueError, IndexError):
        return None


def _members(leader: int, birth: int) -> dict[int, int]:
    # The leader is still alive: another session cannot reuse its PID/SID.
    own = _identity(leader)
    if own is None or own[1:3] != (leader, birth):
        raise RuntimeError("Check session ownership was lost")
    identities: dict[int, tuple[str, int, int, int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal() or int(entry.name) == leader:
            continue
        pid = int(entry.name)
        identity = _identity(pid)
        if identity is not None and identity[2] >= birth:
            identities[pid] = identity
    # PR_SET_CHILD_SUBREAPER adopts daemonized grandchildren even after
    # their intermediate parent exits and even if they clear the run env.
    children: dict[int, list[int]] = {}
    for pid, identity in identities.items():
        children.setdefault(identity[3], []).append(pid)
    owned = {leader}
    pending = [leader]
    while pending:
        for pid in children.get(pending.pop(), ()):
            if pid not in owned:
                owned.add(pid)
                pending.append(pid)
    return {
        pid: identity[2] for pid, identity in identities.items()
        if identity[0] != "Z" and (identity[1] == leader or pid in owned)
    }


def _stop_children(leader: int, birth: int) -> bool:
    for number in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + GRACE_SECONDS
        signalled: set[tuple[int, int]] = set()
        while members := _members(leader, birth):
            for pid, started in members.items():
                if (pid, started) in signalled:
                    continue
                identity = _identity(pid)
                if identity is not None and identity[2] == started:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(pid, number)
                    signalled.add((pid, started))
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if not _members(leader, birth):
            return True
    return False


def main(arguments: list[str]) -> int:
    leader = os.getpid()
    identity = _identity(leader)
    if identity is None or identity[1] != leader or not arguments:
        print("Check supervisor requires its own setsid session and a command", file=sys.stderr)
        return 2
    birth = identity[2]
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), "Cannot own orphaned check descendants")
    child: subprocess.Popen[bytes] | None = None

    def interrupted(number: int, _frame: object) -> None:
        raise SystemExit(128 + number)

    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, interrupted)
    try:
        child = subprocess.Popen(arguments)
        return child.wait()
    finally:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, signal.SIG_IGN)
        if not _stop_children(leader, birth):
            raise RuntimeError("Check descendants did not stop; profile must remain intact")
        if child is not None:
            child.wait(timeout=GRACE_SECONDS)
        while True:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    break
            except ChildProcessError:
                break


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
