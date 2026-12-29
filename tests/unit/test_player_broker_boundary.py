"""The native player accepts only parent-authorised broker descriptions.

The reverse run selects the old player implementation with the existing
security baseline option. It fails because the old player actually forwards
the forbidden string to loadfile, not because a new class cannot be imported.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.test_player_runtime import FakeMpvHandle

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def native_player(request, tmp_path, monkeypatch, qapp):
    from mediadl.watch import player

    revision = request.config.getoption("--security-baseline-revision", default="")
    if revision:
        raw = subprocess.run(
            ["git", "-c", f"safe.directory={ROOT.as_posix()}", "show",
             f"{revision}:src/mediadl/watch/player.py"],
            cwd=ROOT, check=True, capture_output=True,
        ).stdout
        source = tmp_path / "baseline_player.py"
        source.write_bytes(raw)
        name = "mediadl.watch._media_baseline_player"
        spec = importlib.util.spec_from_file_location(name, source)
        assert spec is not None and spec.loader is not None
        player = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, player)
        spec.loader.exec_module(player)
    monkeypatch.setattr(player, "MpvHandle", FakeMpvHandle)
    # Real PlayerHost always supplies its private media client. A trusted
    # direct MpvPlayer is also used by standalone component checks and is
    # deliberately outside this child-only URI boundary.
    client = SimpleNamespace(accepts=lambda _url: False)
    instance = player.MpvPlayer(media_client=client)
    failures = []
    instance.failed.connect(failures.append)
    try:
        yield instance, failures
    finally:
        instance.shutdown()


@pytest.mark.parametrize("url", [
    "https://server.example.invalid/movie.mp4",
    "http://127.0.0.1:19001/owned-synthetic/media",
    "file:///C:/ungranted/movie.mp4",
    "C:\\ungranted\\movie.mp4",
    "\\\\example.invalid\\media\\movie.mp4",
    "/ungranted/movie.mp4",
    "av://lavfi:testsrc2",
    "edl://%13%/ungranted/x",
    "mda://not-an-id",
    "mda://" + "a" * 32,  # syntactically valid but never authorised
])
def test_unregistered_media_never_reaches_native_loadfile(native_player, url):
    instance, failures = native_player
    instance.load(url)
    assert not any(command[0] == "loadfile" for command in instance._mpv.commands), (
        "unregistered media was forwarded to the native decoder", instance._mpv.commands,
    )
    assert failures, "a forbidden source must report an explicit loading failure"
    assert not instance.ready

