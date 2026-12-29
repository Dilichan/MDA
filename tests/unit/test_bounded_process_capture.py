"""Real anonymous pipes stay bounded before an untrusted probe is parsed.

Children are ordinary Python tools, never nested pytest or the real player.
The fixture registers physical cleanup before any child can be created.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil
import pytest

from mediadl.media import ffprobe_service
from mediadl.utils import processes
from tests.unit.test_remote_media_boundaries import immutable_module


@pytest.fixture
def owned_children(request):
    children = []

    def cleanup():
        for child in reversed(children):
            try:
                if child.poll() is None:
                    processes.stop_tree(child)
                child.wait(timeout=3)
            finally:
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
                processes.release_owned(child)

    request.addfinalizer(cleanup)
    original = processes.popen_owned

    def spawn(code, *arguments, **options):
        options = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE,
                   **processes.quiet_kwargs(), **options}
        child = original([sys.executable, "-c", code, *map(str, arguments)], **options)
        children.append(child)
        return child

    spawn.children = children
    return spawn


@pytest.fixture
def probe_module(request, monkeypatch, tmp_path):
    revision = request.config.getoption("--egress-baseline-revision", default="")
    if revision:
        monkeypatch.setenv("MDA_TEST_HOSTILE_MEDIA_REVISION", revision)
    module = immutable_module("mediadl.media._bounded_capture_baseline_probe",
                              "media/ffprobe_service.py", ffprobe_service, tmp_path, monkeypatch)
    if revision:
        from mediadl.utils import numbers

        baseline_numbers = immutable_module("mediadl.utils._bounded_capture_baseline_numbers",
                                            "utils/numbers.py", numbers, tmp_path, monkeypatch)
        monkeypatch.setattr(module, "numbers", baseline_numbers)
    return module


def capture(child, *, stdout_limit=4096, stderr_limit=4096, timeout=5, cancelled=None):
    return processes.capture_bounded(child, stdout_limit=stdout_limit,
                                     stderr_limit=stderr_limit, timeout=timeout,
                                     cancelled=cancelled)


def assert_closed_and_reaped(child):
    assert child.stdout.closed and child.stderr.closed
    assert child.returncode is not None
    assert not psutil.pid_exists(child.pid), "the direct child must have been physically reaped"
    assert child not in processes._OWNED


@pytest.mark.skipif(sys.platform != "linux", reason="shared Linux creation-failure cleanup")
def test_failed_owned_creation_reaps_real_child_before_returning_contract_error(owned_children):
    def invalid_resources(*arguments, **options):
        child = subprocess.Popen(*arguments, **options)
        owned_children.children.append(child)  # existing fixture registered cleanup first
        assert child.poll() is None, "the actual OS child did not survive until contract validation"
        child._owned_resources = object()  # a custom factory violates the existing resource contract
        return child

    began = time.monotonic()
    with pytest.raises(TypeError, match="Owned native resources must be an ExitStack"):
        processes.popen_owned([sys.executable, "-c", "import time; time.sleep(30)"],
            popen_factory=invalid_resources, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert time.monotonic() - began < 2.5, "creation failure exceeded its shared cleanup deadline"
    assert len(owned_children.children) == 1
    assert_closed_and_reaped(owned_children.children[0])


@pytest.mark.parametrize("limit", [0, 1, 4096, 65536, 65537])
def test_exact_binary_limits_are_accepted_without_reader_threads(owned_children, limit):
    child = owned_children(
        "import os,sys; n=int(sys.argv[1]); "
        "os.write(1,b'\\xff'*n); os.write(2,b'\\xfe'*n)", limit,
    )
    threads = {thread.ident for thread in threading.enumerate()}
    output, error = capture(child, stdout_limit=limit, stderr_limit=limit)
    assert output == b"\xff" * limit
    assert error == b"\xfe" * limit
    assert child.stdout.closed and child.stderr.closed
    assert child.poll() == 0
    assert {thread.ident for thread in threading.enumerate()} == threads


@pytest.mark.parametrize("descriptor,name", [(1, "stdout"), (2, "stderr")])
@pytest.mark.parametrize("limit", [0, 4096, 65536])
def test_first_excess_byte_rejects_live_flood_without_unbounded_read(
    owned_children, monkeypatch, descriptor, name, limit,
):
    child = owned_children(
        "import os,sys,time; fd=int(sys.argv[1]); "
        "chunk=b'x'*65536\n"
        "while True: os.write(fd,chunk)\n", descriptor,
    )
    watched = {child.stdout.fileno(): [], child.stderr.fileno(): []}
    original_read = os.read

    def read(fd, count):
        data = original_read(fd, count)
        if fd in watched:
            watched[fd].append((count, len(data)))
        return data

    monkeypatch.setattr(processes.os, "read", read)
    began = time.monotonic()
    with pytest.raises(processes.OutputLimitError, match=name) as caught:
        capture(child, stdout_limit=limit, stderr_limit=limit)
    assert time.monotonic() - began < 3, "a flood is rejected before the capture deadline"
    assert len(str(caught.value)) < 200
    # The read descriptors are already closed; select the recorded stream by order.
    reads = list(watched.values())[descriptor - 1]
    assert sum(length for _, length in reads) == limit + 1
    assert all(count <= min(65536, limit + 1) for count, _ in reads)
    assert child.stdout.closed and child.stderr.closed


def test_interleaved_large_streams_and_stderr_without_newline_do_not_deadlock(owned_children):
    child = owned_children(
        "import os\nfor _ in range(96):\n"
        " os.write(2,b'E'*4096)\n os.write(1,b'O'*4096)\n",
    )
    output, error = capture(child, stdout_limit=96 * 4096, stderr_limit=96 * 4096)
    assert output == b"O" * (96 * 4096)
    assert error == b"E" * (96 * 4096)
    assert b"\n" not in error
    assert child.poll() == 0
    assert child.stdout.closed and child.stderr.closed


@pytest.mark.parametrize("write_before_sleep", [False, True])
def test_no_output_or_closed_pipes_still_obeys_process_deadline(owned_children, write_before_sleep):
    child = owned_children(
        "import os,sys,time\n"
        "if int(sys.argv[1]): os.write(1,b'ok'); os.close(1); os.close(2)\n"
        "time.sleep(60)", int(write_before_sleep),
    )
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        capture(child, timeout=0.25)
    assert time.monotonic() - began < 2
    assert child.stdout.closed and child.stderr.closed


def test_cancellation_is_observed_during_continuous_output(owned_children):
    child = owned_children("import os\nwhile True: os.write(1,b'x'*1024)\n")
    checks = []

    def cancelled():
        checks.append(True)
        return len(checks) >= 8

    with pytest.raises(InterruptedError):
        capture(child, stdout_limit=16 * 1024 * 1024, cancelled=cancelled)
    assert len(checks) == 8
    assert child.stdout.closed and child.stderr.closed


def test_delayed_stderr_after_stdout_eof_is_not_lost(owned_children):
    child = owned_children(
        "import os,time; os.write(1,b'first'); os.close(1); "
        "time.sleep(.15); os.write(2,b'late-without-newline')",
    )
    assert capture(child) == (b"first", b"late-without-newline")
    assert child.poll() == 0


@pytest.mark.parametrize("deadline", [0, -1, float("inf"), float("nan")])
def test_invalid_deadline_still_closes_the_owned_output_pipes(owned_children, deadline):
    child = owned_children("import time; time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired):
        capture(child, timeout=deadline)
    assert child.stdout.closed and child.stderr.closed


@pytest.mark.parametrize("budget", [-1, 1.5, True, None])
def test_invalid_byte_budget_does_not_leave_the_owned_pipes_open(owned_children, budget):
    child = owned_children("import time; time.sleep(60)")
    with pytest.raises(ValueError):
        capture(child, stdout_limit=budget)
    assert child.stdout.closed and child.stderr.closed


JSON_TOOL = (
    "import os,sys,time; out=int(sys.argv[1]); err=int(sys.argv[2]); "
    "prefix=b'{\"format\":{\"duration\":\"1\"},\"streams\":[],\"padding\":\"'; "
    "suffix=b'\"}'; payload=prefix+b'x'*(out-len(prefix)-len(suffix))+suffix; "
    "sys.stdout.buffer.write(payload); sys.stdout.buffer.flush(); "
    "sys.stderr.buffer.write(b'E'*err); sys.stderr.buffer.flush(); "
    "time.sleep(float(sys.argv[3]))"
)


def install_probe_tool(monkeypatch, probe_module, owned_children, out, err, sleep=0):
    launched = []

    def launch(_arguments, **options):
        child = owned_children(JSON_TOOL, out, err, sleep, **options)
        launched.append(child)
        return child

    monkeypatch.setattr(probe_module.processes, "popen_owned", launch)
    return launched


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_service_rejects_finite_oversized_output_before_parsing(
    probe_module, owned_children, monkeypatch, tmp_path, caplog, stream,
):
    """Real behavioral RED on b59ffd2: communicate accepted these whole bodies."""
    out = 16 * 1024 * 1024 + 1 if stream == "stdout" else 128
    err = 64 * 1024 + 1 if stream == "stderr" else 0
    launched = install_probe_tool(monkeypatch, probe_module, owned_children, out, err)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    result = probe_module.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=8)
    assert result is None, f"{stream} exceeding the probe byte budget must not be accepted"
    assert_closed_and_reaped(launched[0])
    assert sum(len(record.getMessage()) for record in caplog.records) < 2048


def test_service_accepts_exact_json_and_diagnostic_byte_budgets(
    probe_module, owned_children, monkeypatch, tmp_path,
):
    launched = install_probe_tool(monkeypatch, probe_module, owned_children,
                                  16 * 1024 * 1024, 64 * 1024)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    result = probe_module.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=8)
    assert result is not None and result.duration == 1
    assert_closed_and_reaped(launched[0])


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_service_kills_reaps_and_releases_live_flood_after_overflow(
    owned_children, monkeypatch, tmp_path, stream, caplog,
):
    children = []
    stopped = []
    stop_tree = processes.stop_tree

    def stop_child(child):
        stopped.append(child)
        stop_tree(child)

    monkeypatch.setattr(ffprobe_service.processes, "stop_tree", stop_child)
    marker = tmp_path / "child-opened"
    media = tmp_path / "held-media.mp4"
    media.write_bytes(b"selected")

    def launch(_arguments, **options):
        child = owned_children(
            "import os,sys,pathlib; held=open(sys.argv[1],'rb'); "
            "pathlib.Path(sys.argv[2]).write_text('opened'); fd=int(sys.argv[3])\n"
            "while True: os.write(fd,b'X'*65536)\n",
            media, marker, 1 if stream == "stdout" else 2, **options,
        )
        children.append(child)
        return child

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", launch)
    began = time.monotonic()
    result = ffprobe_service.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=8)
    assert result is None
    assert marker.read_text() == "opened"
    assert time.monotonic() - began < 5
    assert stopped == children
    assert_closed_and_reaped(children[0])
    media.unlink()
    assert not media.exists()
    assert sum(len(record.getMessage()) for record in caplog.records) < 2048


def test_service_no_output_deadline_kills_and_reaps_the_real_process(
    owned_children, monkeypatch, tmp_path,
):
    launched = []

    def launch(_arguments, **options):
        child = owned_children("import time; time.sleep(60)", **options)
        launched.append(child)
        return child

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", launch)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    began = time.monotonic()
    assert ffprobe_service.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=.25) is None
    assert time.monotonic() - began < 3
    assert_closed_and_reaped(launched[0])


def test_service_nonzero_exit_keeps_parent_diagnostics_bounded(
    owned_children, monkeypatch, tmp_path, caplog,
):
    launched = []

    def launch(_arguments, **options):
        child = owned_children(
            "import sys; sys.stderr.buffer.write(b'E'*65536); sys.exit(7)", **options,
        )
        launched.append(child)
        return child

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", launch)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    assert ffprobe_service.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=5) is None
    messages = [record.getMessage() for record in caplog.records]
    assert any("7" in message and "E" * 100 in message for message in messages)
    assert sum(map(len, messages)) < 1024
    assert_closed_and_reaped(launched[0])


def test_service_real_probe_and_packet_sample_still_work():
    from mediadl.utils.paths import find_binary

    binary = find_binary("ffprobe")
    if binary is None:
        pytest.skip("FFprobe is unavailable")
    media = Path(__file__).resolve().parents[1] / "media" / "mda_room_sample.mp4"
    service = ffprobe_service.FFprobeService(binary)
    result = service.probe(media, timeout=15)
    assert result is not None and result.video is not None
    assert (result.video.width, result.video.height) == (480, 360)
    assert 218 < result.duration < 220
    packets = service.sample_bitrates(media, seconds=1, timeout=15)
    assert len(packets) >= 2 and all(value > 0 for value in packets.values())


HEALTHY_PROBE = {
    "format": {"duration": "2"},
    "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264",
                 "width": 480, "height": 360}],
}
HEALTHY_PACKETS = {
    "packets": [{"stream_index": 0, "size": "500", "pts_time": "0", "duration_time": "1"}],
}


def install_probe_replies(monkeypatch, probe_module, owned_children, *replies):
    pending = list(replies)
    launched = []

    def launch(_arguments, **options):
        payload = pending.pop(0)
        if not isinstance(payload, str):
            payload = json.dumps(payload)
        child = owned_children(
            "import sys; sys.stdout.buffer.write(sys.argv[1].encode('utf-8'))", payload, **options,
        )
        launched.append(child)
        return child

    monkeypatch.setattr(probe_module.processes, "popen_owned", launch)
    return launched


@pytest.mark.parametrize("payload", [
    pytest.param({"format": []}, id="empty-format-list"),
    pytest.param({"format": [1]}, id="format-list"),
    pytest.param({"format": {"tags": ["bad"]}}, id="format-tags-list"),
    pytest.param({"format": {"duration": {"bad": 1}}}, id="format-nested-scalar"),
    pytest.param({"streams": 42}, id="streams-number"),
    pytest.param({"streams": [42]}, id="stream-number"),
    pytest.param({"streams": [{"index": "oops", "codec_type": "video"}]}, id="bad-index"),
    pytest.param({"streams": [{"index": -1, "codec_type": "video"}]}, id="negative-index"),
    pytest.param({"streams": [{"index": 0, "codec_type": "video", "tags": ["bad"]}]},
                 id="stream-tags-list"),
    pytest.param({"streams": [{"index": 0, "codec_type": "video", "disposition": 42}]},
                 id="disposition-number"),
    pytest.param('{"format":' + "[" * 1500 + "0" + "]" * 1500 + "}", id="deep-json"),
    pytest.param('{"format":{"size":' + "9" * 5000 + "}}", id="excessive-json-integer"),
])
def test_malformed_probe_structure_is_rejected_and_next_probe_recovers(
    payload, probe_module, owned_children, monkeypatch, tmp_path, caplog,
):
    launched = install_probe_replies(monkeypatch, probe_module, owned_children, payload, HEALTHY_PROBE)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    service = probe_module.FFprobeService(tmp_path / "ffprobe")
    assert service.probe(media, timeout=5) is None
    assert_closed_and_reaped(launched[0])
    recovered = service.probe(media, timeout=5)
    assert recovered is not None and recovered.video is not None
    assert recovered.duration == 2
    assert (recovered.video.width, recovered.video.height) == (480, 360)
    assert_closed_and_reaped(launched[1])
    assert len(launched) == 2
    assert sum(len(record.getMessage()) for record in caplog.records) < 2048


@pytest.mark.parametrize("payload", [
    pytest.param({"packets": 42}, id="packets-number"),
    pytest.param({"packets": [42]}, id="packet-number"),
    pytest.param({"packets": [{"stream_index": "oops", "size": "500"}]}, id="bad-index"),
    pytest.param({"packets": [{"stream_index": -1, "size": "500"}]}, id="negative-index"),
    pytest.param({"packets": [{"stream_index": 0, "size": 2**4096}]}, id="oversized-packet-size"),
    pytest.param({"packets": [{"stream_index": 0, "size": {"bad": 1}}]}, id="nested-packet-size"),
])
def test_malformed_packet_structure_is_rejected_and_next_sample_recovers(
    payload, probe_module, owned_children, monkeypatch, tmp_path,
):
    launched = install_probe_replies(monkeypatch, probe_module, owned_children, payload, HEALTHY_PACKETS)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    service = probe_module.FFprobeService(tmp_path / "ffprobe")
    assert service.sample_bitrates(media, seconds=1, timeout=5) == {}
    assert_closed_and_reaped(launched[0])
    assert service.sample_bitrates(media, seconds=1, timeout=5) == {0: 4000}
    assert_closed_and_reaped(launched[1])


@pytest.mark.parametrize("rate", ["1e999/1", "NaN/1"])
def test_nonfinite_probe_frame_rate_is_not_exposed_to_player(
    rate, probe_module, owned_children, monkeypatch, tmp_path,
):
    payload = json.loads(json.dumps(HEALTHY_PROBE))
    payload["streams"][0]["avg_frame_rate"] = rate
    launched = install_probe_replies(monkeypatch, probe_module, owned_children, payload)
    media = tmp_path / "selected.mp4"
    media.write_bytes(b"selected")
    result = probe_module.FFprobeService(tmp_path / "ffprobe").probe(media, timeout=5)
    assert result is not None and result.video is not None
    assert result.video.fps is None
    assert_closed_and_reaped(launched[0])
