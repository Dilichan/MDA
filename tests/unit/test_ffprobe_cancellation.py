"""Отмена FFprobe при очистке плейлиста и смене папки."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mediadl.media import ffprobe_service
from mediadl.media.ffprobe_service import FFprobeService


class HangingProcess:
    """Процесс, который отвечает только после принудительной остановки."""

    def __init__(self) -> None:
        self.args = ["ffprobe"]
        self.returncode: int | None = None
        self.started = threading.Event()
        self.killed = threading.Event()
        self.reaped = threading.Event()
        output, self.output_writer = os.pipe()
        error, self.error_writer = os.pipe()
        self.stdout = os.fdopen(output, "rb")
        self.stderr = os.fdopen(error, "rb")
        self.communicate_calls = 0

    def communicate(self, timeout: float | None = None):
        self.communicate_calls += 1
        raise AssertionError("probe cancellation must not restart unbounded pipe capture")

    def wait(self, timeout: float | None = None) -> int:
        if not self.killed.is_set():
            raise subprocess.TimeoutExpired("ffprobe", timeout)
        self.reaped.set()
        return self.returncode

    def poll(self) -> int | None:
        self.started.set()
        return self.returncode

    def kill(self) -> None:
        if self.killed.is_set():
            return
        self.returncode = -9
        self.killed.set()
        os.close(self.output_writer)
        os.close(self.error_writer)


def test_cancelled_probe_is_killed_and_reaped(monkeypatch, tmp_path: Path):
    """Отмена не оставляет процесс, который продолжает держать медиафайл."""
    media = tmp_path / "старый ролик.mkv"
    media.write_bytes(b"video")
    process = HangingProcess()
    capture = ffprobe_service.processes.capture_bounded

    def began_capture(child, **options):
        process.started.set()
        return capture(child, **options)

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", lambda *_a, **_kw: process)
    monkeypatch.setattr(ffprobe_service.processes, "capture_bounded", began_capture)
    monkeypatch.setattr(ffprobe_service.processes, "stop_tree", lambda child: child.kill())
    service = FFprobeService(tmp_path / "ffprobe.exe")
    stop = threading.Event()
    answers: list[object | None] = []

    worker = threading.Thread(
        target=lambda: answers.append(service.probe(media, stop=stop)),
        daemon=True,
    )
    worker.start()
    try:
        assert process.started.wait(2), "FFprobe не запустился"
    finally:
        stop.set()
        worker.join(2)
        process.kill()
        process.stdout.close()
        process.stderr.close()

    assert not worker.is_alive(), "отменённый FFprobe не завершился"
    assert answers == [None]
    assert process.killed.is_set()
    assert process.reaped.is_set()
    assert process.communicate_calls == 0


@pytest.mark.skipif(sys.platform != "win32", reason="проверяется блокировка Windows")
def test_cancelled_real_probe_process_releases_its_file(monkeypatch, tmp_path: Path):
    """После очистки старый файл можно удалить сразу, даже если probe завис."""
    media = tmp_path / "старый ролик.mkv"
    marker = tmp_path / "opened"
    media.write_bytes(b"video")
    original_owned = ffprobe_service.processes.popen_owned
    children = []
    child_code = (
        "import pathlib,sys,time; "
        "f=open(sys.argv[1],'rb'); pathlib.Path(sys.argv[2]).write_text('1'); "
        "time.sleep(60)"
    )

    def child(*_args, **_kwargs):
        process = original_owned(
            [sys.executable, "-c", child_code, str(media), str(marker)],
            **_kwargs,
        )
        children.append(process)
        return process

    monkeypatch.setattr(ffprobe_service.processes, "popen_owned", child)
    service = FFprobeService(tmp_path / "ffprobe.exe")
    stop = threading.Event()
    worker = threading.Thread(target=lambda: service.probe(media, stop=stop), daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists(), "дочерний FFprobe не успел открыть файл"
        stop.set()
        worker.join(3)
        assert not worker.is_alive()
        assert children and all(process.returncode is not None for process in children)
        assert all(process.stdout.closed and process.stderr.closed for process in children)
    finally:
        stop.set()
        worker.join(3)
        for process in children:
            if process.poll() is None:
                ffprobe_service.processes.stop_tree(process)
            process.wait(timeout=2)
            ffprobe_service.processes.release_owned(process)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
    media.unlink()

    assert not worker.is_alive()
    assert not media.exists()
    assert children and all(process.returncode is not None for process in children)
