"""Зависший FFmpeg не должен держать задачу вечно.

Настоящий FFmpeg сюда не нужен и не годится: воспроизвести зависание на нём
можно только случайно. Процесс подменён подделкой, которая умеет ровно то, что
умеет зависший FFmpeg, — писать прогресс, замолкать и не завершаться.
"""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from mediadl.media import ffmpeg_service
from mediadl.media.ffmpeg_service import FFmpegService

PROGRESS_BLOCK = "frame=120\nout_time_ms=1000000\nprogress=continue\n"

# Сколько «зависшая» подделка изображает зависание, прежде чем сдаться сама.
SAFETY_LIMIT = 10.0


class FakeFFmpeg:
    """Подделка процесса FFmpeg.

    ``beats`` — сколько блоков прогресса написать, ``interval`` — пауза между
    ними, ``ending`` — что сделать после:

    * ``silence`` — молчать, не закрывая вывод и не завершаясь (зависание);
    * ``eof`` — закрыть вывод, но не завершиться (умер на выходе);
    * ``exit`` — закрыть вывод и завершиться с кодом 0 (честная работа).
    """

    def __init__(self, *, beats: int = 1, interval: float = 0.0, ending: str = "silence") -> None:
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "r", encoding="utf-8")
        self.stderr = io.StringIO("")
        self.returncode: int | None = None
        self.terminated = threading.Event()
        self.killed = False

        self._sink = os.fdopen(write_fd, "w", encoding="utf-8")
        self._lock = threading.Lock()
        self._ending = ending
        self._writer = threading.Thread(
            target=self._pulse, args=(beats, interval), daemon=True, name="fake-ffmpeg"
        )
        self._writer.start()

    # ------------------------------------------------------------ поведение

    def _pulse(self, beats: int, interval: float) -> None:
        for _ in range(beats):
            with self._lock:
                if self._sink.closed:
                    return
                self._sink.write(PROGRESS_BLOCK)
                self._sink.flush()
            if self.terminated.wait(interval):
                return

        if self._ending == "eof":
            self._close_output()
        elif self._ending == "exit":
            self._finish(0)
        else:
            # Страховка: сломанный сторож должен уронить тест, а не подвесить
            # весь прогон — «зависший» процесс сдаётся сам через десять секунд.
            self.terminated.wait(SAFETY_LIMIT)
            self._finish(0)

    def _close_output(self) -> None:
        with self._lock, contextlib.suppress(ValueError, OSError):
            self._sink.close()

    def _finish(self, code: int) -> None:
        if self.terminated.is_set():
            return
        self.returncode = code
        self._close_output()
        self.terminated.set()

    # ------------------------------------------------------------ API Popen

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        if not self.terminated.wait(timeout):
            raise subprocess.TimeoutExpired("ffmpeg", timeout or 0.0)
        return self.returncode

    def terminate(self) -> None:
        self._finish(-15)

    def kill(self) -> None:
        self.killed = True
        self._finish(-9)


@pytest.fixture
def service(tmp_path: Path) -> FFmpegService:
    return FFmpegService(tmp_path / "ffmpeg.exe")


def _run_with(monkeypatch: pytest.MonkeyPatch, process: FakeFFmpeg, service: FFmpegService, **kwargs):
    monkeypatch.setattr(ffmpeg_service.processes, "popen_owned", lambda *_a, **_kw: process)
    return service.run(["-i", "источник.mp4", "выход.mp4"], **kwargs)


def _living_ffmpeg_threads() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("ffmpeg-")]


def test_ffmpeg_without_progress_is_stopped_by_the_watchdog(monkeypatch, service):
    """Ключевое требование: зависший FFmpeg не держит поток пула вечно.

    Пока сторожа не было, задача показывала «Объединение» до перезапуска
    приложения, и «Отмена» ничего не меняла: поток стоял на чтении вывода.
    """
    monkeypatch.setattr(ffmpeg_service, "_STALL_TIMEOUT", 0.3)
    process = FakeFFmpeg(beats=1, ending="silence")

    result = _run_with(monkeypatch, process, service, duration=10.0, on_progress=lambda *_: None)

    assert not result.success
    assert process.terminated.is_set()
    assert "перестал отвечать" in result.stderr


def test_watchdog_does_not_call_a_stalled_process_a_user_cancellation(monkeypatch, service):
    """Отмену нажимает пользователь. Сторож снял процесс сам — и обязан сказать
    об этом своими словами, иначе в очереди появится «Операция отменена»,
    которую никто не запрашивал. Флаг отмены у сервиса терминален: подними его
    сторож, и следующая попытка не запустилась бы вовсе."""
    monkeypatch.setattr(ffmpeg_service, "_STALL_TIMEOUT", 0.3)
    process = FakeFFmpeg(beats=1, ending="silence")

    result = _run_with(monkeypatch, process, service, duration=10.0, on_progress=lambda *_: None)

    assert not result.cancelled
    assert not service.cancelled


def test_stopped_process_leaves_neither_threads_nor_a_process_behind(monkeypatch, service):
    """Ключевое требование: после снятия сервис чист и готов к новому запуску.

    Прежняя ветка таймаута возвращала управление, не сбросив ``_process`` и не
    дождавшись потока чтения stderr: сервис считал бы себя занятым, а поток
    продолжал бы писать в список уже никому не нужные строки.
    """
    monkeypatch.setattr(ffmpeg_service, "_STALL_TIMEOUT", 0.3)
    process = FakeFFmpeg(beats=1, ending="silence")

    _run_with(monkeypatch, process, service, duration=10.0, on_progress=lambda *_: None)

    assert service._process is None
    assert _living_ffmpeg_threads() == []


def test_long_work_with_steady_progress_is_not_interrupted(monkeypatch, service):
    """Ключевое требование: сторож считает паузы, а не общее время.

    Перекодировать полнометражный фильм — законные часы работы. Здесь работа
    идёт вдвое дольше предела простоя, но прогресс приходит регулярно, поэтому
    трогать процесс нельзя.
    """
    monkeypatch.setattr(ffmpeg_service, "_STALL_TIMEOUT", 0.3)
    process = FakeFFmpeg(beats=12, interval=0.05, ending="exit")

    result = _run_with(monkeypatch, process, service, duration=10.0, on_progress=lambda *_: None)

    assert result.success
    assert not process.terminated.is_set() or process.returncode == 0
    assert not process.killed


def test_exceeded_timeout_stops_the_process_and_frees_the_service(monkeypatch, service):
    """Ключевое требование: общий предел времени тоже снимает процесс.

    Ветка была недостижима — ``timeout`` не передавал никто, а вывод читался
    до конца файла, — и, будь она достижима, оставила бы после себя живой
    FFmpeg и «отменённый» навсегда сервис: она звала ``cancel()``.
    """
    process = FakeFFmpeg(beats=1, ending="eof")

    result = _run_with(monkeypatch, process, service, timeout=0.3, on_progress=lambda *_: None)

    assert not result.success
    assert "Превышено время" in result.stderr
    assert process.terminated.is_set()
    assert service._process is None
    assert not service.cancelled
    assert _living_ffmpeg_threads() == []


def test_user_cancellation_still_wins_over_the_watchdog(monkeypatch, service):
    """Ключевое требование: «Отмена» по-прежнему останавливает работу.

    Сторож простоя не должен ни мешать отмене, ни подменять её причину: задача
    обязана сообщить именно об отмене, иначе пользователь получит ошибку в
    ответ на собственное нажатие.
    """
    process = FakeFFmpeg(beats=1, ending="silence")
    timer = threading.Timer(0.1, service.cancel)
    timer.start()
    try:
        result = _run_with(monkeypatch, process, service, duration=10.0, on_progress=lambda *_: None)
    finally:
        timer.cancel()

    assert result.cancelled
    assert not result.success
    assert service._process is None


def test_progress_is_requested_even_without_a_callback(monkeypatch, service):
    """Ключевое требование: сторож охраняет любой запуск FFmpeg.

    Половина вызовов (запись метаданных, перепаковка) прогресс не показывает.
    Раньше им не добавляли ``-progress``, а вывод читали одним ``read()`` — на
    зависшем процессе он не возвращался никогда.
    """
    seen: list[list[str]] = []
    process = FakeFFmpeg(beats=1, ending="exit")

    def popen(command, **_kwargs):
        seen.append(list(command))
        return process

    monkeypatch.setattr(ffmpeg_service.processes, "popen_owned", popen)
    result = service.run(["-i", "источник.mp4", "выход.mp4"])

    assert result.success
    assert "-progress" in seen[0]


@pytest.mark.parametrize("with_callback", [False, True])
def test_combined_stderr_retains_unknown_equals_diagnostics(with_callback):
    unknown = ["ERROR=owned diagnostic", "future_progress_key=retained", "stream_x_y_q=invalid stream",
               "out_time_us_extra=not a progress key"]
    known = ["frame=1", "fps=25", "stream_0_0_q=-1.0", "bitrate=12kbits/s", "total_size=42",
             "out_time_us=250000", "out_time_ms=250000", "out_time=00:00:00.250000",
             "dup_frames=0", "drop_frames=0", "speed=1x", "progress=end"]
    process = SimpleNamespace(stderr=io.StringIO("\n".join([*unknown, *known]) + "\n"))
    diagnostics, updates = [], []
    callback = (lambda *value: updates.append(value)) if with_callback else None
    FFmpegService(Path("trusted-ffmpeg"))._read_progress(process, 1, "owned stage", callback,
        ffmpeg_service._Heartbeat(0), diagnostics=diagnostics)
    assert diagnostics == unknown
    if with_callback:
        assert updates == [(0.25, "owned stage"), (0.25, "Завершение обработки файла")]
    else:
        assert not updates
