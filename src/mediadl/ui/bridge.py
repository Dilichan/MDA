"""Закрытый локальный API между службой MDA и плагином Decky."""

from __future__ import annotations

import json
import logging
import math
import sys
import time
from pathlib import Path
from typing import Any

from PySide6.QtCore import QCoreApplication, QObject, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from mediadl import full_version
from mediadl.utils import paths
from mediadl.watch import protocol

log = logging.getLogger(__name__)

API_VERSION = 4
# Уведомление в панели живёт столько же, сколько всплывающее сообщение на ПК
# (`ToastArea.defaultTimeout`): иначе последнее из них висело бы в Decky вечно.
NOTICE_SECONDS = 5.0
MAX_MESSAGE = 256 * 1024
MAX_REPLY = 1024 * 1024
PAGE_LIMITS = {"downloads": 6, "servers": 10, "rooms": 20}
SOCKET_FILE = "control.sock"


def socket_name() -> str:
    """Имя API; на Linux — закрытый каталог текущего пользователя."""
    if sys.platform == "win32":
        return "mda-decky-control"
    runtime = paths.runtime_dir()
    folder = runtime / "mda" if runtime is not None else Path.home() / ".cache" / "mda"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    return str(folder / SOCKET_FILE)


def _plain(value: Any) -> Any:
    """Оставить только значения, которые можно отдать как JSON."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return str(value)


def _text(value: Any, limit: int) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _number(value: Any) -> int | float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return max(-(2**53 - 1), min(2**53 - 1, value))


def _row(
    value: dict[str, Any], strings: dict[str, int],
    *, numbers: tuple[str, ...] = (), flags: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Whitelist DTO: никакие вложенные модели/пути/ошибки сюда не попадают."""
    return {
        **{key: _text(value.get(key), limit) for key, limit in strings.items()},
        **{key: _number(value.get(key)) for key in numbers},
        **{key: bool(value.get(key)) for key in flags},
    }


def _page(
    items: list[dict[str, Any]], name: str, params: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    requested = params.get(f"{name}Offset", 0)
    offset = requested if type(requested) is int and requested >= 0 else 0
    limit = PAGE_LIMITS[name]
    offset = min(offset, max(0, ((len(items) - 1) // limit) * limit))
    return items[offset:offset + limit], {"offset": offset, "limit": limit, "total": len(items)}


class LocalApiBridge(QObject):
    """Небольшой разрешительный API, без доступа к произвольным слотам Qt."""

    def __init__(self, controllers: dict[str, QObject], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._controllers = controllers
        self._server = QLocalServer(self)
        self._bound_name: str | None = None
        self._sockets: set[QLocalSocket] = set()
        self._buffers: dict[QLocalSocket, bytes] = {}
        self._last_notice: dict[str, str] = {}
        self._notice_at = 0.0
        self._quit_timer: QTimer | None = None
        self._server.newConnection.connect(self._accept)
        for name in ("queue", "watch"):
            controller = controllers[name]
            signal = getattr(controller, "notice", None)
            if signal is not None:
                signal.connect(self._remember_notice)

    @property
    def name(self) -> str:
        return socket_name()

    def start(self) -> bool:
        name = self.name
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if sys.platform == "win32":
            QLocalServer.removeServer(name)
        elif Path(name).exists():
            # Qt может занять уже существующий Unix-путь; проверяем владельца до listen().
            if not Path(name).is_socket():
                log.error("Путь локального API занят другим файлом: %s", name)
                return False
            probe = QLocalSocket()
            probe.connectToServer(name)
            connected = probe.waitForConnected(200)
            error = probe.error()
            probe.abort()
            if connected or error != QLocalSocket.LocalSocketError.ConnectionRefusedError:
                log.error("Локальный API уже занят или недоступен: %s", name)
                return False
            if not QLocalServer.removeServer(name):
                log.error("Осиротевший сокет локального API не удалён: %s", name)
                return False
        if not self._server.listen(name):
            log.error("Локальный API не открыт: %s", self._server.errorString())
            return False
        self._bound_name = name
        if sys.platform != "win32":
            try:
                Path(name).chmod(0o600)
            except OSError as exc:
                log.warning("Не удалось ограничить права API %s: %s", name, exc)
        log.info("Локальный API Decky: %s", name)
        return True

    def close(self) -> None:
        self.reset_clients()
        if self._bound_name is not None:
            self._server.close()
            self._bound_name = None

    def reset_clients(self) -> None:
        """Убрать старые соединения Decky, сохранив слушающий сокет."""
        for socket in tuple(self._sockets):
            # abort() может синхронно вызвать disconnected. При закрытии
            # самой службы родитель QLocalServer тоже удаляет сокеты; один
            # владелец удаляет их здесь после возврата в цикл Qt.
            socket.readyRead.disconnect()
            socket.disconnected.disconnect()
            socket.abort()
            socket.deleteLater()
        self._sockets.clear()
        self._buffers.clear()

    def _remember_notice(self, text: str, kind: str) -> None:
        self._last_notice = {"text": str(text), "kind": str(kind)}
        self._notice_at = time.monotonic()

    def _accept(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            self._sockets.add(socket)
            self._buffers[socket] = b""
            socket.readyRead.connect(lambda current=socket: self._read(current))
            socket.disconnected.connect(lambda current=socket: self._drop(current))

    def _drop(self, socket: QLocalSocket) -> None:
        self._sockets.discard(socket)
        self._buffers.pop(socket, None)
        socket.deleteLater()

    def _read(self, socket: QLocalSocket) -> None:
        data = self._buffers.get(socket, b"") + bytes(socket.readAll().data())
        if len(data) > MAX_MESSAGE:
            self._send(socket, {"ok": False, "error": "message_too_large"})
            socket.disconnectFromServer()
            return
        lines = data.split(b"\n")
        self._buffers[socket] = lines.pop()
        for line in lines:
            if not line.strip():
                continue
            self._handle(socket, line)

    def _handle(self, socket: QLocalSocket, raw: bytes) -> None:
        request_id: Any = None
        try:
            request = json.loads(raw.decode("utf-8"))
            if not isinstance(request, dict):
                raise ValueError("request_not_object")
            request_id = request.get("id")
            if int(request.get("version", -1)) != API_VERSION:
                raise ValueError("unsupported_api")
            method = str(request.get("method") or "")
            params = request.get("params") or {}
            if not isinstance(params, dict):
                raise ValueError("params_not_object")
            # Завершение требует ответа транспорта; остальные команды
            # можно выполнять независимо от конкретного соединения.
            result = True if method == "app.quit" else self.call(method, params)
            self._send(socket, {"id": request_id, "ok": True, "result": _plain(result)})
            if method == "app.quit":
                self._quit_after_reply(socket)
        except (ValueError, TypeError, KeyError) as exc:
            self._send(socket, {"id": request_id, "ok": False, "error": str(exc)})
        except Exception as exc:  # API не имеет права уронить службу
            log.exception("Ошибка локального API")
            self._send(socket, {"id": request_id, "ok": False, "error": type(exc).__name__})

    @staticmethod
    def _send(socket: QLocalSocket, value: dict[str, Any]) -> None:
        payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) + 1 > MAX_REPLY:
            # Полная граница ответа включает room, discovery, notice и id.
            request_id = value.get("id")
            payload = json.dumps({
                "id": (_text(request_id, 128) if isinstance(request_id, str)
                       else _number(request_id)),
                "ok": False, "error": "reply_too_large",
            }, separators=(",", ":")).encode("utf-8")
        socket.write(payload + b"\n")
        socket.flush()

    def _quit_after_reply(self, socket: QLocalSocket) -> None:
        if self._quit_timer is not None:
            return
        timer = QTimer(self)
        timer.setSingleShot(True)
        self._quit_timer = timer

        def finish() -> None:
            if self._quit_timer is not timer:
                return
            self._quit_timer = None
            timer.stop()
            timer.deleteLater()
            QTimer.singleShot(0, QCoreApplication.quit)

        def failed() -> None:
            log.warning("Локальный API не завершил отправку ответа на app.quit")
            # Сокет мог уже уйти в deleteLater; завершение не требует
            # обращения к нему после предельного ожидания.
            finish()

        socket.disconnected.connect(finish)
        timer.timeout.connect(failed)
        timer.start(2000)
        # Qt сначала дописывает очередь и лишь затем испускает disconnected.
        # flush() и singleShot(0) этого не гарантируют на Windows named pipe.
        socket.disconnectFromServer()
        if socket.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            finish()

    def call(self, method: str, params: dict[str, Any]) -> Any:
        queue: Any = self._controllers["queue"]
        watch: Any = self._controllers["watch"]

        if method == "hello":
            return {"api": API_VERSION, "version": full_version()}
        if method == "state":
            return self.snapshot(params)
        if method == "download.add":
            return {"task": queue.addUrl(str(params.get("url") or ""))}  # type: ignore[attr-defined]
        if method == "download.action":
            task = str(params.get("task") or "")
            action = str(params.get("action") or "")
            functions = {
                "pause": queue.pauseTask,
                "resume": queue.resumeTask,
                "cancel": queue.cancel,
                "retry": queue.retry,
                "remove": queue.remove,
            }
            if action not in functions:
                raise ValueError("unknown_download_action")
            return {"changed": bool(functions[action](task))}
        if method == "download.pause_all":
            queue.togglePauseAll()  # type: ignore[attr-defined]
            return True
        if method == "server.add":
            return bool(watch.addServer(str(params.get("link") or "")))  # type: ignore[attr-defined]
        if method == "server.select":
            watch.selectServer(str(params.get("id") or ""))  # type: ignore[attr-defined]
            return True
        if method == "server.remove":
            server_id = str(params.get("id") or "")
            if not server_id:
                raise ValueError("server_id_required")
            watch.forgetServer(server_id)  # type: ignore[attr-defined]
            return True
        if method == "room.create":
            if watch.roomReserved:
                raise ValueError("already_in_room")
            private = params.get("private")
            if type(private) is not bool:
                raise ValueError("private_not_boolean")
            watch.setRoomPrivate(private)  # type: ignore[attr-defined]
            return bool(watch.createRoom())  # type: ignore[attr-defined]
        if method == "room.join_public":
            if watch.roomReserved:
                raise ValueError("already_in_room")
            watch.joinPublicRoom(  # type: ignore[attr-defined]
                str(params.get("server") or ""), str(params.get("code") or "")
            )
            return True
        if method == "room.join":
            if watch.roomReserved:
                raise ValueError("already_in_room")
            watch.joinRoom(str(params.get("code") or ""))  # type: ignore[attr-defined]
            return True
        if method == "room.leave":
            watch.leaveRoom()  # type: ignore[attr-defined]
            return True
        if method == "room.add":
            return bool(watch.queueLink(str(params.get("url") or "")))  # type: ignore[attr-defined]
        if method == "room.toggle":
            watch.togglePlayback()  # type: ignore[attr-defined]
            return True
        if method == "room.start_anyway":
            if not watch.startAnyway():  # type: ignore[attr-defined]
                raise ValueError("continue_unavailable")
            return True
        if method == "room.seek":
            watch.seekTo(float(params.get("position") or 0.0))  # type: ignore[attr-defined]
            return True
        if method == "room.volume":
            watch.setVolume(int(params.get("volume") or 0))  # type: ignore[attr-defined]
            return True
        if method == "room.private":
            private = params.get("private")
            if type(private) is not bool:
                raise ValueError("private_not_boolean")
            watch.setRoomPrivate(private)  # type: ignore[attr-defined]
            return True
        if method == "rooms.refresh":
            watch.refreshServerLoad()  # type: ignore[attr-defined]
            return True
        if method == "room.cancel_download":
            watch.cancelDownload()  # type: ignore[attr-defined]
            return True
        if method == "room.retry_download":
            watch.retryDownload()  # type: ignore[attr-defined]
            return True
        raise ValueError("unknown_method")

    def snapshot(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        queue: Any = self._controllers["queue"]
        watch: Any = self._controllers["watch"]
        params = params or {}
        downloads, download_page = _page(queue.model.items, "downloads", params)
        all_servers = watch.servers
        servers, server_page = _page(all_servers, "servers", params)
        rooms, room_page = _page(getattr(watch, "publicRooms", []), "rooms", params)
        server_fields = {"id": 128, "name": 256, "url": 2048}
        selected: dict[str, Any] = next((entry for entry in all_servers if entry.get("current")), {})
        return {
            "api": API_VERSION,
            "version": full_version(),
            "notice": (
                _row(self._last_notice, {"text": 512, "kind": 32})
                if time.monotonic() - self._notice_at < NOTICE_SECONDS
                else {}
            ),
            "paging": {"downloads": download_page, "servers": server_page, "rooms": room_page},
            "selectedServer": _row(selected, server_fields, flags=("current",)) if selected else {},
            "downloads": {
                "active": _number(queue.activeCount),
                "paused": bool(queue.paused),
                "speed": _text(queue.totalSpeedText, 64),
                "items": [_row(entry, {
                    "id": 128, "title": 512, "statusLabel": 128, "stageLabel": 128,
                    "speedText": 64, "etaText": 64,
                }, numbers=("progress",)) for entry in downloads],
            },
            "servers": [_row(entry, server_fields, flags=("current",)) for entry in servers],
            "rooms": [_row(entry, {
                "key": 256, "serverId": 128, "code": 64, "name": 256,
                "serverName": 256, "title": 512, "participantText": 128, "storageText": 256,
            }, flags=("full",)) for entry in rooms],
            "room": {
                "connected": bool(watch.connected),
                "status": _text(watch.status, 512),
                "code": _text(watch.roomCode, 64),
                "inRoom": bool(watch.inRoom),
                "reserved": bool(watch.roomReserved),
                "isHost": bool(watch.isHost),
                "private": bool(getattr(watch, "roomPrivate", False)),
                "canControl": bool(watch.canControl),
                "canStartAnyway": bool(watch.canStartAnyway),
                "members": [_row(entry, {
                    "id": 128, "name": 256, "statusText": 256, "statusTone": 32,
                }) for entry in watch.members[:protocol.MAX_ROOM_MEMBERS]],
                "queue": [_row(entry, {
                    "id": 128, "title": 256, "detailText": 256,
                    "ownerName": 128, "kind": 32, "state": 32,
                }, flags=("isLink",)) for entry in watch.queue[:protocol.MAX_QUEUE_ITEMS]],
                "playing": bool(watch.roomRunning),
                "ready": bool(watch.playbackReady),
                "position": _number(watch.position),
                "duration": _number(watch.duration),
                "volume": _number(watch.volume),
                "downloading": bool(watch.downloading),
                "downloadProgress": _number(watch.downloadProgress),
                "downloadText": _text(watch.downloadText, 512),
                "playerUrl": _text(watch.browserPlayerUrl, 4096),
                "visible": bool(watch.overlayVisible),
                "fullscreenExitRevision": _number(watch.fullscreenExitRevision),
            },
        }
