"""Проигрыватель комнаты для SteamOS Gaming Mode.

Служба MDA не имеет окна. Видео показывает Chromium внутри Steam, поэтому
этот порт проигрывателя отдаёт локальную HTML-страницу и текущий файл только
на loopback. Остальная логика комнаты работает с ним как с ``PlayerProcess``.
"""

from __future__ import annotations

import json
import logging
import math
import secrets
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QObject, Signal, Slot

from mediadl.services.background_jobs import LatestJob
from mediadl.watch import protocol
from mediadl.watch.analytics import PlaybackSample
from mediadl.watch.loopback_http import IDLE_TIMEOUT_SEC, BoundedHTTPServer, IdleLimitedHandler
from mediadl.watch.player_lifetime import SourceLeases
from mediadl.watch.sync import BufferSample

log = logging.getLogger(__name__)

REPORT_LIMIT = 64 * 1024


def loopback_stream(url: str) -> str:
    """Адрес на этой машине, который страница может открыть сама, или ""."""
    parsed = urlparse(url)
    if parsed.scheme == "http" and parsed.hostname == "127.0.0.1" and parsed.port:
        return url
    return ""


class BrowserPlayer(QObject):
    """PlayerPort поверх локальной страницы HTML5 video."""

    ready = Signal()
    crashed = Signal(bool)
    failed = Signal(str)
    volumeStep = Signal(int)
    stateChanged = Signal()
    finished = Signal()
    subtitlesFound = Signal()
    geometryChanged = Signal(int, int, int, int)
    fullScreenRequested = Signal()
    fullScreenLeft = Signal()
    chaptersChanged = Signal()
    audioDevicesChanged = Signal(list)
    _reportAvailable = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._lock = threading.RLock()
        # HTTP admits one latest report; only the QObject thread may apply
        # it or publish source notifications. A stalled GUI cannot grow a
        # queue of reports, and delivery rechecks the original command.
        self._pending_report: dict[str, Any] | None = None
        self._report_scheduled = False
        self._reportAvailable.connect(self._deliver_pending_report)
        self._token = secrets.token_urlsafe(24)
        self._server: BoundedHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._close_jobs = LatestJob(self)
        self._closing = False
        self._start_deferred = False
        self._start_requested = False
        self.source_leases = SourceLeases()
        self._shutdown_started = False
        self._close_complete = False
        self._path: Path | None = None
        # Ролик, который ещё качается: шлюз фрагментов LocalCopy отдаёт его
        # по loopback, и страница открывает этот адрес сама.
        self._stream = ""
        self._source_revision = 0
        self._analytics_generation = 0
        # Номер последней перемотки. Страница меняет место, только когда он
        # сменился: прежде она перематывала при любой команде, если место
        # расходилось больше чем на 0,75 с, а место службы застывало, пока
        # шли команды громкости, — ползунок отбрасывал видео назад.
        self._seek_revision = 0
        self._command = 0
        self._exit_seen: dict[str, int] = {}
        self._fullscreen_exit_revision = 0
        self._position = 0.0
        self._position_sample_mono_ms = 0
        self._buffer_sample: BufferSample | None = None
        self._suspended = False
        self._effective_speed = 1.0
        self._play_confirmed_at_mono_ms = 0
        self._play_request_command = -1
        self._duration = 0.0
        self._paused = True
        self._speed = 1.0
        self._volume = 60
        self._ready = False
        self._buffering = False
        self._seeking = False
        self._visible = False
        self._finished = False
        self._page_url = ""

    # ------------------------------------------------------------ PlayerPort

    @property
    def page_url(self) -> str:
        return self._page_url

    @property
    def fullscreen_exit_revision(self) -> int:
        with self._lock:
            return self._fullscreen_exit_revision

    @property
    def position(self) -> float:
        return self._position

    @property
    def position_age_ms(self) -> float:
        with self._lock:
            sampled_at = self._position_sample_mono_ms
        if not sampled_at:
            return 0.0
        return max(0.0, time.monotonic_ns() / 1_000_000 - sampled_at)

    @property
    def effective_speed(self) -> float:
        return self._effective_speed

    @property
    def play_confirmed_at_mono_ms(self) -> int:
        return self._play_confirmed_at_mono_ms

    @property
    def play_confirmation_pending(self) -> bool:
        return self._play_request_command >= 0 and not self._play_confirmed_at_mono_ms

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def volume(self) -> int:
        # Его читают контроллер и снимок API для панели Decky, как у
        # `PlayerProcess`. Без него снимок падал пять раз в секунду, и
        # панель MDA в Gaming Mode не работала вовсе.
        return self._volume

    @property
    def ready_to_play(self) -> bool:
        return self._ready

    @property
    def has_source(self) -> bool:
        return self._path is not None or bool(self._stream)

    @property
    def analytics_sample(self) -> PlaybackSample:
        with self._lock:
            return PlaybackSample(
                str(self._path) if self._path is not None else self._stream,
                self._analytics_generation, self._position, self._duration,
                self._position_sample_mono_ms, self._ready, self._paused,
                self._buffering, self._seeking, self._finished,
                self._effective_speed, self.play_confirmation_pending, "browser",
            )

    @property
    def duration(self) -> float:
        return self._duration

    @property
    def buffering(self) -> bool:
        return self._buffering

    @property
    def seeking(self) -> bool:
        return self._seeking

    @property
    def seekable(self) -> bool:
        return self._ready and self._duration > 0

    @property
    def cache_duration(self) -> float:
        sample = self.buffer_sample
        return sample.ahead_seconds if sample is not None else 0.0

    @property
    def buffer_sample(self) -> BufferSample | None:
        with self._lock:
            if (
                not self._ready or self._seeking or self._paused or self._suspended
                or not self._position_sample_mono_ms
            ):
                return None
            return self._buffer_sample

    @property
    def cache_speed(self) -> float:
        return 0.0

    @property
    def subtitle_tracks(self) -> int:
        return 0

    @property
    def subtitle_track(self) -> None:
        return None

    @property
    def audio_track(self) -> None:
        return None

    def chapters(self) -> list:
        return []

    def defer_start(self) -> None:
        """Keep source/control intent without creating another HTTP backend."""
        self._start_deferred = True

    def resume_start(self) -> bool:
        self._start_deferred = False
        return not self._start_requested or self.start()

    def start(self) -> bool:
        if self._closing:
            return False
        if self._start_deferred:
            self._start_requested = True
            return True
        self._start_requested = False
        if self._server is not None:
            return True
        owner = self

        class Handler(_BrowserHandler):
            player = owner

        try:
            server = BoundedHTTPServer(("127.0.0.1", 0), Handler)
        except OSError as exc:
            log.error("Локальный веб-плеер не запущен: %s", exc)
            return False
        self._server = server
        port = int(server.server_address[1])
        self._page_url = f"http://127.0.0.1:{port}/room/{self._token}/"
        self._thread = threading.Thread(
            target=server.serve_forever, name="mda-browser-player", daemon=True
        )
        self._thread.start()
        self.ready.emit()
        return True

    def stop(self) -> None:
        if self._closing:
            return
        server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if ((thread is None or not thread.is_alive())
                and (server is None or server.drained)):
            self._server = None
            self._thread = None
        self.unload()
        self._page_url = ""
        if self.drained:
            self.source_leases.clear()

    @property
    def drained(self) -> bool:
        closed = (
            (not self._closing or self._close_complete) and self._close_jobs.idle
            and (self._thread is None or not self._thread.is_alive())
            and (self._server is None or self._server.drained)
        )
        if closed and self._closing:
            self.source_leases.clear()
        return closed

    def seal_shutdown(self) -> None:
        with self._lock:
            self._closing = True
            self._pending_report = None

    def begin_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self.seal_shutdown()
        self._shutdown_started = True
        server, thread = self._server, self._thread
        self._page_url = ""
        if server is not None:
            server.begin_shutdown()
        # The job and server remain children/resources of this same owner.
        # LatestJob.idle includes physical runnable exit after the Qt ACK.
        def close_server(_stop: threading.Event) -> None:
            try:
                if server is not None:
                    server.shutdown()
                    server.server_close()
                if thread is not None:
                    thread.join()
            except Exception:
                log.exception("Веб-плеер не подтвердил закрытие HTTP-сервера")
                return
            self._close_complete = True
        self._close_jobs.submit(close_server)
        self.unload()

    def system_suspend(self) -> None:
        """Старый доклад браузера после сна больше не подтверждает готовность."""
        with self._lock:
            self._suspended = True
            self._buffer_sample = None
            self._source_revision += 1
            self._ready = False
            self._buffering = True
        self.stateChanged.emit()

    def system_resume(self) -> None:
        """Выдать Decky новый адрес страницы для пересоздания BrowserView."""
        if self._closing:
            return
        with self._lock:
            self._suspended = False
            if self._server is None:
                return
            self._token = secrets.token_urlsafe(24)
            port = int(self._server.server_address[1])
            self._page_url = f"http://127.0.0.1:{port}/room/{self._token}/"
            self._source_revision += 1
            self._ready = False
            self._buffering = True
            self._finished = False
            self._bump()
        self.stateChanged.emit()

    def load(self, url: str, _audio_url: str = "") -> None:
        if self._closing:
            return
        stream = loopback_stream(url)
        path = None if stream else Path(url)
        if path is not None and not path.is_file():
            self.failed.emit("Локальная копия ролика не найдена")
            return
        if self._start_deferred:
            self.source_leases.confirmed(url)
        self.source_leases.hold(url)
        with self._lock:
            self._path = path
            self._stream = stream
            self._analytics_generation += 1
            self._source_revision += 1
            self._position = 0.0
            self._position_sample_mono_ms = 0
            self._play_request_command = -1
            self._play_confirmed_at_mono_ms = 0
            self._duration = 0.0
            self._ready = False
            self._finished = False
            self._paused = True
            self._bump()
        self.stateChanged.emit()

    def unload(self) -> None:
        if self._start_deferred:
            self.source_leases.clear()
        with self._lock:
            self._path = None
            self._stream = ""
            self._source_revision += 1
            self._position = 0.0
            self._position_sample_mono_ms = 0
            self._play_request_command = -1
            self._play_confirmed_at_mono_ms = 0
            self._duration = 0.0
            self._ready = False
            self._paused = True
            self._buffering = False
            self._seeking = False
            self._bump()
        self.stateChanged.emit()

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._paused = bool(paused)
            self._bump()
            if not paused:
                self._play_request_command = self._command
                self._play_confirmed_at_mono_ms = 0
            else:
                self._play_request_command = -1

    def seek(self, position: float, *, exact: bool = False) -> bool:
        del exact
        if not self.seekable:
            return False
        with self._lock:
            self._position = protocol.clean_position(position)
            self._seeking = True
            self._finished = False
            self._buffer_sample = None
            self._seek_revision += 1
            self._bump()
        return True

    def set_speed(self, speed: float) -> None:
        with self._lock:
            if self._speed == float(speed):
                return
            self._speed = float(speed)
            self._bump()

    def set_volume(self, volume: int) -> None:
        with self._lock:
            self._volume = max(0, min(100, int(volume)))
            self._bump()

    def set_visible(self, visible: bool) -> None:
        with self._lock:
            self._visible = bool(visible)

    def set_geometry(
        self, _x: int, _y: int, _width: int, _height: int,
        *, auto_size: bool = False,
    ) -> None:
        # Геометрией BrowserView владеет Decky, но вызов должен принимать
        # тот же контракт, что и PlayerProcess: контроллер общий для них.
        del auto_size
        return

    def set_click_through(self, _enabled: bool) -> None:
        return

    def set_opacity(self, _opacity: float) -> None:
        return

    def set_audio_device(self, _device: str) -> None:
        return

    def request_audio_devices(self) -> None:
        self.audioDevicesChanged.emit([])

    def set_subtitle_track(self, _ordinal: int | None) -> None:
        return

    def set_audio_track(self, _ordinal: int | None) -> None:
        return

    # ------------------------------------------------------------ HTTP state

    def _bump(self) -> None:
        self._command += 1

    def _web_state_locked(self) -> dict[str, Any]:
        port = int(self._server.server_address[1]) if self._server else 0
        source = self._stream or (
            f"http://127.0.0.1:{port}/media/{self._token}/{self._source_revision}"
            if self._path is not None and port
            else ""
        )
        return {
            "bufferProbeMs": time.monotonic_ns() // 1_000_000,
            "command": self._command,
            "sourceRevision": self._source_revision,
            "seekRevision": self._seek_revision,
            "source": source,
            "position": self._position,
            "paused": self._paused,
            "speed": self._speed,
            "volume": self._volume / 100.0,
            "visible": self._visible,
        }

    def web_state(self) -> dict[str, Any]:
        with self._lock:
            return self._web_state_locked()

    def media_path(self) -> Path | None:
        with self._lock:
            return self._path

    def _report_matches_locked(self, report: dict[str, Any]) -> bool:
        if self._closing:
            return False
        try:
            source_revision = int(report.get("sourceRevision", -1))
            acknowledged_command = int(report.get("command", -1))
        except (TypeError, ValueError):
            return False
        return (
            not self._suspended and source_revision == self._source_revision
            and acknowledged_command == self._command
        )

    def _accept_report_locked(self, report: dict[str, Any]) -> tuple[bool, bool, bool]:
        if not self._report_matches_locked(report):
            return False, False, False
        acknowledged_command = int(report.get("command", -1))
        exit_session = report.get("exitSession")
        exit_request = report.get("exitRequest")
        if (
            isinstance(exit_session, str) and 0 < len(exit_session) <= 64
            and type(exit_request) is int and 0 <= exit_request <= 1_000_000_000
        ):
            seen = self._exit_seen.get(exit_session, 0)
            if exit_request > seen:
                self._exit_seen[exit_session] = exit_request
                if len(self._exit_seen) > 16:
                    self._exit_seen.pop(next(iter(self._exit_seen)))
                self._fullscreen_exit_revision += 1
        was_ready = self._ready
        was_finished = self._finished
        self._position = protocol.clean_position(report.get("position"))
        self._position_sample_mono_ms = time.monotonic_ns() // 1_000_000
        ahead = report.get("bufferedAhead")
        after = protocol.clean_timestamp(report.get("bufferedAfterMs"))
        self._buffer_sample = None
        if (
            isinstance(ahead, (int, float)) and not isinstance(ahead, bool)
            and 0 <= ahead <= protocol.MAX_POSITION_SECONDS and math.isfinite(ahead)
            and 0 < after <= self._position_sample_mono_ms
        ):
            self._buffer_sample = BufferSample(
                protocol.clean_position(ahead), after / 1_000,
            )
        self._effective_speed = max(
            0.5, min(2.0, protocol.clean_number(report.get("playbackRate"), 1.0))
        )
        self._duration = max(0.0, float(report.get("duration") or 0.0))
        self._paused = bool(report.get("paused", True))
        self._ready = bool(report.get("ready", False))
        if self._ready:
            self.source_leases.confirmed(self._stream or str(self._path or ""))
        self._buffering = bool(report.get("buffering", False))
        self._seeking = bool(report.get("seeking", False))
        self._finished = bool(report.get("ended", False))
        if (
            self._play_request_command >= 0
            and acknowledged_command >= self._play_request_command
            and not self._play_confirmed_at_mono_ms
            and not self._paused and self._ready
            and not self._buffering and not self._seeking
        ):
            self._play_confirmed_at_mono_ms = self._position_sample_mono_ms
        return True, self._ready and not was_ready, self._finished and not was_finished

    def _report_is_current(self, identity: tuple[int, int]) -> bool:
        with self._lock:
            return (
                not self._closing and not self._suspended
                and identity == (self._source_revision, self._seek_revision)
            )

    def _emit_report(
        self, identity: tuple[int, int], accepted: bool,
        became_ready: bool, became_finished: bool,
    ) -> None:
        if not accepted or not self._report_is_current(identity):
            return
        self.stateChanged.emit()
        if became_ready and self._report_is_current(identity):
            self.ready.emit()
        if became_finished and self._report_is_current(identity):
            self.finished.emit()

    def accept_report(self, report: dict[str, Any]) -> None:
        """Apply a report in the QObject thread, after the HTTP handoff."""
        with self._lock:
            result = self._accept_report_locked(report)
            identity = self._source_revision, self._seek_revision
        self._emit_report(identity, *result)

    @Slot()
    def _deliver_pending_report(self) -> None:
        with self._lock:
            report, self._pending_report = self._pending_report, None
            self._report_scheduled = False
        if report is not None:
            self.accept_report(report)

    def exchange_report(self, report: dict[str, Any]) -> dict[str, Any]:
        """Передать доклад в Qt и вернуть странице актуальную команду."""
        schedule = False
        with self._lock:
            if self._report_matches_locked(report):
                self._pending_report = dict(report)
                if not self._report_scheduled:
                    self._report_scheduled = True
                    schedule = True
            state = self._web_state_locked()
        if schedule:
            self._reportAvailable.emit()
        return state


class _BrowserHandler(IdleLimitedHandler):
    player: BrowserPlayer
    # Chromium повторяет синхронизацию несколько раз в секунду. HTTP/1.1
    # сохраняет loopback-соединение вместо нового TCP handshake на каждый
    # тик; у каждого ответа ниже задан Content-Length.
    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        token = self.player._token
        if path == f"/room/{token}/":
            self._send_bytes(_PLAYER_HTML, "text/html; charset=utf-8")
            return
        if path == f"/state/{token}":
            self._send_json(self.player.web_state())
            return
        if path.startswith(f"/media/{token}/"):
            media = self.player.media_path()
            if media is None or not media.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_media(media)
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if urlparse(self.path).path != f"/report/{self.player._token}":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not 0 < length <= REPORT_LIMIT:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        try:
            self.connection.settimeout(IDLE_TIMEOUT_SEC)
            body = self.rfile.read(length)
        except OSError:
            # Частичный POST не должен навсегда держать обработчик.
            self.close_connection = True
            return
        finally:
            self.connection.settimeout(None)
        try:
            report = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        if not isinstance(report, dict):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        # Один обмен одновременно отправляет телеметрию и возвращает новую
        # команду. Проверка command и снимок ответа идут под одним lock:
        # запоздалый отчёт больше не может затереть свежий seek/play/pause.
        self._send_json(self.player.exchange_report(report))

    def _send_json(self, value: dict[str, Any]) -> None:
        self._send_bytes(
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _send_bytes(self, data: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _send_media(self, path: Path) -> None:
        size = path.stat().st_size
        if size == 0:
            self._send_bytes(b"", "video/mp4")
            return
        start, end = 0, max(0, size - 1)
        ranged = False
        header = self.headers.get("Range", "")
        if header.startswith("bytes="):
            try:
                left, right = header[6:].split("-", 1)
                if left:
                    start = int(left)
                    end = int(right) if right else end
                elif right:
                    length = int(right)
                    start = max(0, size - length)
                end = min(end, size - 1)
                if start < 0 or start > end:
                    raise ValueError
                ranged = True
            except (ValueError, TypeError):
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        length = end - start + 1
        self.send_response(HTTPStatus.PARTIAL_CONTENT if ranged else HTTPStatus.OK)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if ranged:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with path.open("rb") as source:
            source.seek(start)
            remaining = length
            while remaining > 0:
                chunk = source.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)


_PLAYER_HTML = b"""<!doctype html>
<html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<style>html,body,video{margin:0;width:100%;height:100%;background:#000;overflow:hidden}video{object-fit:contain}</style>
</head><body><video id=v playsinline></video><script>
const parts=location.pathname.split('/'); const token=parts[2]; const v=document.getElementById('v');
v.preservesPitch=true;
let sourceRevision=-1, seekRevision=-1, command=-1, syncing=false, hasSource=false, idleTicks=0, bufferProbe=0;
const exitSession=String(Date.now())+'-'+String(Math.random());
let exitRequest=0, gamepadB=false;
document.addEventListener?.('dblclick',()=>{exitRequest++});
document.addEventListener?.('keydown',e=>{
 if(['Escape','Backspace','BrowserBack'].includes(e.key)){exitRequest++;e.preventDefault()}
});
function pollGamepad(){
 const pressed=Array.from(globalThis.navigator?.getGamepads?.()||[]).some(p=>p?.mapping==='standard'&&p.buttons[1]?.pressed);
 if(pressed&&!gamepadB)exitRequest++;
 gamepadB=pressed;
}
async function sync(){
 if(syncing)return; syncing=true;
 try{
  let bufferedAhead=null;
  try{if(v.buffered){
   bufferedAhead=0;
   for(let i=0;i<v.buffered.length;i++){
    if(v.buffered.start(i)<=v.currentTime&&v.currentTime<v.buffered.end(i)){
     bufferedAhead=Math.max(0,v.buffered.end(i)-v.currentTime);break;
    }
   }
  }}catch(_bufferError){bufferedAhead=null}
  const body={sourceRevision,command,exitSession,exitRequest,position:v.currentTime||0,playbackRate:v.playbackRate,
   bufferedAhead,bufferedAfterMs:bufferProbe,
   duration:Number.isFinite(v.duration)?v.duration:0,
   paused:v.paused,ready:v.readyState>=2,buffering:v.readyState<3&&!v.paused,seeking:v.seeking,ended:v.ended};
  const s=await (await fetch('/report/'+token,{method:'POST',cache:'no-store',
   headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  bufferProbe=s.bufferProbeMs||0;
  if(s.sourceRevision!==sourceRevision){ sourceRevision=s.sourceRevision; hasSource=Boolean(s.source); v.src=s.source||''; v.load(); command=-1; }
  if(s.command!==command){
   command=s.command; v.volume=Math.max(0,Math.min(1,s.volume)); v.playbackRate=s.speed||1;
   if(s.seekRevision!==seekRevision){ seekRevision=s.seekRevision; if(Number.isFinite(s.position)) v.currentTime=s.position; }
   // play() at the edge of the downloaded part resolves only on "playing":
   // awaiting it here froze every next sync, report and source change.
   if(s.paused){v.pause()}else{v.play().catch(()=>{})}
  }
 }catch(_e){}finally{syncing=false}
}
// Without a clip the page only waits for one: once a second is enough.
setInterval(()=>{ pollGamepad(); if(!hasSource&&(++idleTicks)%5)return; idleTicks=0; sync(); },200); sync();
</script></body></html>"""
