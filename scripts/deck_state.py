"""Безопасный снимок локального API MDA на Steam Deck без действий над службой."""

from __future__ import annotations

import json
import os
import socket
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

MAX_REPLY = 1024 * 1024


def _clock() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def main() -> int:
    path = Path(f"/run/user/{os.getuid()}/mda/control.sock")
    try:
        entry = path.stat()
    except FileNotFoundError:
        print(json.dumps({"at": _clock(), "api": "unavailable"}))
        return 0
    if entry.st_uid != os.getuid() or not stat.S_ISSOCK(entry.st_mode):
        print(json.dumps({"at": _clock(), "api": "unexpected_socket"}))
        return 1

    request = {"version": 4, "id": "deck_state", "method": "state", "params": {}}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(str(path))
            client.sendall(json.dumps(request).encode("utf-8") + b"\n")
            with client.makefile("rb") as response:
                line = response.readline(MAX_REPLY + 1)
        if not line or len(line) > MAX_REPLY:
            raise ValueError("invalid_reply_size")
        payload = json.loads(line)
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise ValueError("invalid_reply")
        state = payload.get("result")
        if not isinstance(state, dict):
            raise ValueError("invalid_state")
        room = state.get("room")
        downloads = state.get("downloads")
        if not isinstance(room, dict) or not isinstance(downloads, dict):
            raise ValueError("missing_state")
    except (OSError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"at": _clock(), "api": "error", "kind": type(exc).__name__}))
        return 1

    members: Any = room.get("members")
    output = {
        "at": _clock(),
        "api": "ready",
        "version": state.get("version"),
        "connected": bool(room.get("connected")),
        "inRoom": bool(room.get("inRoom")),
        "reserved": bool(room.get("reserved") or room.get("code")),
        "isHost": bool(room.get("isHost")),
        "canControl": bool(room.get("canControl")),
        "canStartAnyway": bool(room.get("canStartAnyway")),
        "members": len(members) if isinstance(members, list) else None,
        "playing": bool(room.get("playing")),
        "ready": bool(room.get("ready")),
        "visible": bool(room.get("visible")),
        "downloading": bool(room.get("downloading")),
        "activeDownloads": downloads.get("active"),
    }
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
