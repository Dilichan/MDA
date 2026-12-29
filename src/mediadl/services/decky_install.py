"""Обнаружение Decky Loader и установка встроенного плагина на SteamOS.

MDA показывает собственное подтверждение, затем на короткое время подключается
к локальному API Decky. Архив отдаётся копией в каталоге данных пользователя,
а Decky дополнительно сверяет SHA-256. Так приложению не нужны права root и
отдельная ручная загрузка ``MDA.zip``.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import struct
import sys
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

import mediadl
from mediadl.utils import paths
from mediadl.utils.network import HttpTransfer, ResponseTooLargeError

log = logging.getLogger(__name__)

_DECKY_HOST = "127.0.0.1"
_DECKY_PORT = 1337
_MAX_TOKEN = 4096
_MAX_HTTP_HEADER = 16 * 1024
_MAX_WS_MESSAGE = 1024 * 1024
_INSTALL_TIMEOUT = 180.0
_UNINSTALL_TIMEOUT = 15.0
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class DeckyInstallError(RuntimeError):
    """Понятный отказ локального API Decky."""


class _DeckyConnectionLostError(DeckyInstallError):
    """Decky сменил единственного WebSocket-клиента во время установки."""


@dataclass(frozen=True, slots=True)
class DeckyOffer:
    archive: Path
    homebrew: Path
    version: str
    installed_version: str

    @property
    def update(self) -> bool:
        return bool(self.installed_version)


def _os_release_id(path: Path) -> str:
    try:
        if path.stat().st_size > 64 * 1024:
            return ""
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            name, separator, value = line.partition("=")
            if separator and name.strip() == "ID":
                return value.strip().strip("\"'").casefold()
    except OSError:
        return ""
    return ""


def loader_installed(homebrew: Path) -> bool:
    """Decky установлен, даже если его служба сейчас не запущена."""
    services = homebrew / "services"
    return any(
        candidate.is_file()
        for candidate in (
            services / "PluginLoader",
            services / "plugin_loader-release.service",
            services / "plugin_loader-prerelease.service",
        )
    )


def _our_plugin(homebrew: Path) -> Path | None:
    """Каталог плагина, если его manifest называет MDA и автора проекта."""
    plugin = homebrew / "plugins" / "MDA"
    manifest = plugin / "plugin.json"
    try:
        if manifest.stat().st_size > 64 * 1024:
            return None
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if isinstance(value, dict) and value.get("name") == "MDA" and value.get("author") == "Dilichan":
        return plugin
    return None


def managed_plugin(homebrew: Path) -> bool:
    """Есть именно плагин MDA, а не чужой каталог с тем же именем."""
    return _our_plugin(homebrew) is not None


def installed_plugin_version(homebrew: Path) -> str:
    package = homebrew / "plugins" / "MDA" / "package.json"
    try:
        if package.stat().st_size > 64 * 1024:
            return ""
        value = json.loads(package.read_text(encoding="utf-8"))
        return str(value.get("version") or "") if isinstance(value, dict) else ""
    except (OSError, ValueError, TypeError):
        return ""


def _version_key(text: str) -> tuple[int, ...] | None:
    parts = text.split(".")
    if not text or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def needs_plugin(installed: str, desired: str) -> bool:
    """Предлагать ли встроенный плагин: его нет или он старше встроенного.

    Плагин новее встроенного поставила более новая MDA; предложить его
    «обновить» значило бы откатить под видом обновления — и так при каждом
    запуске старой копии. Нечитаемый номер считаем устаревшим, как прежде.
    """
    if installed == desired:
        return False
    have, want = _version_key(installed), _version_key(desired)
    if have is None or want is None:
        return True
    return have < want


def detect_offer(
    *,
    platform: str | None = None,
    os_release: Path = Path("/etc/os-release"),
    homebrew: Path | None = None,
    archive: Path | None = None,
    version: str | None = None,
    include_current: bool = False,
) -> DeckyOffer | None:
    """Предложение доступно только SteamOS с Decky; текущий — для управления."""
    current_platform = sys.platform if platform is None else platform
    if not current_platform.startswith("linux") or _os_release_id(os_release) != "steamos":
        return None
    decky_home = Path.home() / "homebrew" if homebrew is None else homebrew
    if not loader_installed(decky_home):
        return None
    bundled = paths.decky_plugin_archive() if archive is None else archive
    desired = (
        f"{mediadl.LINUX_VERSION}.{mediadl.LINUX_BUILD}"
        if version is None and mediadl.LINUX_VERSION and mediadl.LINUX_BUILD
        else (version or "")
    )
    if bundled is None or not bundled.is_file() or not desired:
        return None
    installed = installed_plugin_version(decky_home)
    if not include_current and not needs_plugin(installed, desired):
        return None
    return DeckyOffer(bundled, decky_home, desired, installed)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _local_archive_url(archive: Path) -> str:
    """Путь к архиву в форме, которую Decky открывает сам.

    Decky официально принимает ``file://`` и читает такой архив напрямую.
    Прежний временный HTTP-сервер был лишней точкой отказа: на SteamOS Loader
    подтверждал запрос, но не мог забрать loopback-URL из процесса AppImage,
    после чего MDA три минуты ждала каталог, который так и не появлялся.

    Проценты намеренно не кодируются. Текущий Decky не разбирает URI, а просто
    убирает первые семь символов и передаёт остаток в ``open()``; обычный
    ``Path.as_uri()`` поэтому ломал бы путь с пробелом или ``%``.
    """
    resolved = archive.resolve(strict=True)
    return "file://" + resolved.as_posix()


def _archive_for_decky(archive: Path) -> Path:
    """Копия встроенного архива там, где Decky сможет её открыть.

    Встроенный архив лежит внутри FUSE-монтирования AppImage, а оно закрыто
    для всех, кроме смонтировавшего, — в том числе для root, от которого
    работает Decky. Копия публикуется целиком: Decky не должен застать
    недописанный файл.
    """
    folder = paths.app_data_dir() / "decky"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "MDA.zip"
    partial = folder / f".MDA.zip.{secrets.token_hex(4)}.part"
    try:
        shutil.copyfile(archive, partial)
        partial.replace(target)
    except OSError as exc:
        raise DeckyInstallError(f"Не удалось подготовить архив плагина: {exc}") from exc
    finally:
        partial.unlink(missing_ok=True)
    return target


def _read_auth_token() -> str:
    transfer = HttpTransfer(lambda: False)
    try:
        with transfer.open_response(
            f"http://{_DECKY_HOST}:{_DECKY_PORT}/auth/token", timeout=3,
            redirects=False, use_proxy=False,
        ) as response:
            if response.status != 200:
                raise OSError("Decky token unavailable")
            token = transfer.read_bytes(response, maximum=_MAX_TOKEN)
    except ResponseTooLargeError as exc:
        raise DeckyInstallError("Decky Loader вернул слишком длинный токен") from exc
    except (OSError, ValueError) as exc:
        raise DeckyInstallError(
            "Decky Loader установлен, но сейчас не отвечает. Запустите Steam и повторите."
        ) from exc
    try:
        value = token.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError as exc:
        raise DeckyInstallError("Decky Loader вернул повреждённый токен") from exc
    if not value:
        raise DeckyInstallError("Decky Loader не выдал токен подключения")
    return value


class _DeckySocket:
    """Минимальный RFC 6455-клиент для единственного локального RPC.

    Отдельная зависимость websocket ради одного сообщения увеличила бы все
    три сборки. Здесь поддержаны фрагментация, ping/pong и маскирование,
    необходимые для корректного клиента; размер ответа жёстко ограничен.
    """

    def __init__(self, token: str, *, stop: Event | None = None) -> None:
        self._stop = stop
        _check_cancelled(stop)
        self._deadline = time.monotonic() + 3.0
        self._socket = socket.create_connection((_DECKY_HOST, _DECKY_PORT), timeout=3)
        self._buffer = bytearray()
        try:
            self._handshake(token)
        except BaseException:
            self._socket.close()
            raise

    def _remaining(self) -> None:
        """Общий срок, а не новый timeout для каждого байта или ping."""
        _check_cancelled(self._stop)
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise DeckyInstallError("Decky Loader не ответил вовремя")
        self._socket.settimeout(remaining)

    def _recv(self, size: int) -> bytes:
        while True:
            self._remaining()
            self._socket.settimeout(min(0.1, self._deadline - time.monotonic()))
            try:
                return self._socket.recv(size)
            except TimeoutError:
                continue

    def _handshake(self, token: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        target = "/ws?auth=" + urllib.parse.quote(token, safe="")
        request = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: {_DECKY_HOST}:{_DECKY_PORT}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._remaining()
        self._socket.sendall(request)
        while b"\r\n\r\n" not in self._buffer:
            self._remaining()
            if len(self._buffer) >= _MAX_HTTP_HEADER:
                raise DeckyInstallError("Decky Loader вернул повреждённый HTTP-заголовок")
            block = self._recv(4096)
            if not block:
                raise DeckyInstallError("Decky Loader закрыл подключение")
            self._buffer.extend(block)
        header, remainder = bytes(self._buffer).split(b"\r\n\r\n", 1)
        self._buffer[:] = remainder
        lines = header.decode("latin-1").split("\r\n")
        if not lines or " 101 " not in f" {lines[0]} ":
            raise DeckyInstallError("Decky Loader отказал в локальном подключении")
        headers = {
            name.strip().casefold(): value.strip()
            for line in lines[1:]
            if ":" in line
            for name, value in (line.split(":", 1),)
        }
        expected = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
        if headers.get("sec-websocket-accept") != expected:
            raise DeckyInstallError("Decky Loader вернул неверное подтверждение WebSocket")

    def close(self) -> None:
        self._deadline = min(self._deadline, time.monotonic() + 0.1)
        with contextlib.suppress(OSError, DeckyInstallError):
            self._send_frame(0x8, struct.pack("!H", 1000))
        self._socket.close()

    def send_json(self, value: dict[str, Any]) -> None:
        data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self._send_frame(0x1, data)
        except InterruptedError:
            raise
        except OSError as exc:
            raise _DeckyConnectionLostError("Decky Loader закрыл подключение") from exc

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        self._remaining()
        size = len(payload)
        if size < 126:
            header = bytes((0x80 | opcode, 0x80 | size))
        elif size <= 0xFFFF:
            header = bytes((0x80 | opcode, 0xFE)) + struct.pack("!H", size)
        else:
            header = bytes((0x80 | opcode, 0xFF)) + struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytearray(payload)
        for index in range(size):
            masked[index] ^= mask[index & 3]
        self._remaining()
        self._socket.sendall(header + mask + masked)

    def _read_exact(self, size: int) -> bytes:
        self._remaining()
        while len(self._buffer) < size:
            self._remaining()
            block = self._recv(min(64 * 1024, size - len(self._buffer)))
            if not block:
                raise _DeckyConnectionLostError("Decky Loader прервал подключение")
            self._buffer.extend(block)
        value = bytes(self._buffer[:size])
        del self._buffer[:size]
        return value

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        final = bool(first & 0x80)
        opcode = first & 0x0F
        size = second & 0x7F
        if size == 126:
            size = struct.unpack("!H", self._read_exact(2))[0]
        elif size == 127:
            size = struct.unpack("!Q", self._read_exact(8))[0]
        if size > _MAX_WS_MESSAGE:
            raise DeckyInstallError("Decky Loader прислал слишком большое сообщение")
        mask = self._read_exact(4) if second & 0x80 else b""
        payload = bytearray(self._read_exact(size))
        if mask:
            for index in range(size):
                payload[index] ^= mask[index & 3]
        return final, opcode, bytes(payload)

    def receive_json(self, timeout: float) -> dict[str, Any]:
        self._deadline = time.monotonic() + max(0.0, timeout)
        fragments = bytearray()
        text_started = False
        while True:
            try:
                final, opcode, payload = self._read_frame()
                self._remaining()
            except InterruptedError:
                raise
            except (TimeoutError, OSError) as exc:
                raise _DeckyConnectionLostError(
                    "Decky Loader прервал подключение во время установки"
                ) from exc
            if opcode == 0x8:
                raise _DeckyConnectionLostError("Decky Loader закрыл подключение")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0x1:
                fragments = bytearray(payload)
                text_started = True
            elif opcode == 0x0 and text_started:
                fragments.extend(payload)
            else:
                continue
            if len(fragments) > _MAX_WS_MESSAGE:
                raise DeckyInstallError("Decky Loader прислал слишком большое сообщение")
            if not final:
                continue
            try:
                value = json.loads(fragments.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise DeckyInstallError("Decky Loader прислал повреждённый ответ") from exc
            if not isinstance(value, dict):
                raise DeckyInstallError("Decky Loader прислал ответ неизвестного вида")
            return value


def _error_text(message: dict[str, Any]) -> str:
    value = message.get("error")
    if isinstance(value, dict):
        return str(value.get("message") or value.get("error") or value.get("name") or "")
    return str(value or "")


def _rpc_ids() -> tuple[int, int]:
    """Два практически уникальных ID в точном целочисленном диапазоне JS."""
    maximum = (1 << 53) - 1
    install_id = secrets.randbelow(maximum) + 1
    confirm_id = secrets.randbelow(maximum) + 1
    while confirm_id == install_id:
        confirm_id = secrets.randbelow(maximum) + 1
    return install_id, confirm_id


def _install_via_decky(
    offer: DeckyOffer,
    artifact_url: str,
    digest: str,
    *,
    deadline: float | None = None,
    stop: Event | None = None,
) -> None:
    connection: _DeckySocket | None = None
    confirmed = False
    finish_by = time.monotonic() + _INSTALL_TIMEOUT if deadline is None else deadline
    install_id, confirm_id = _rpc_ids()
    install_type = 2 if offer.update else 0
    try:
        connection = _DeckySocket(_read_auth_token(), stop=stop)
        connection.send_json({
            "type": 0,
            "route": "utilities/install_plugin",
            "args": [artifact_url, "MDA", offer.version, digest, install_type],
            "id": install_id,
        })
        while time.monotonic() < finish_by:
            _check_cancelled(stop)
            try:
                message = connection.receive_json(
                    max(0.0, finish_by - time.monotonic())
                )
            except _DeckyConnectionLostError:
                if not confirmed:
                    raise
                # Decky разрешает лишь один WebSocket. Когда Steam UI через
                # несколько секунд возвращает своё соединение, backend уже
                # продолжает подтверждённую установку независимо от MDA.
                log.info(
                    "Decky сменил WebSocket после подтверждения; "
                    "ожидаю установленный плагин на диске"
                )
                return
            kind = message.get("type")
            if not isinstance(kind, int) or isinstance(kind, bool):
                continue
            if kind == 5 and message.get("event") == "loader/add_plugin_install_prompt":
                arguments = message.get("args")
                if (
                    isinstance(arguments, list)
                    and len(arguments) >= 5
                    and arguments[0] == "MDA"
                    and arguments[1] == offer.version
                    and isinstance(arguments[2], str)
                    and arguments[2]
                    and isinstance(arguments[3], str)
                    and secrets.compare_digest(arguments[3], digest)
                    and arguments[4] == install_type
                ):
                    connection.send_json({
                        "type": 0,
                        "route": "utilities/confirm_plugin_install",
                        "args": [str(arguments[2])],
                        "id": confirm_id,
                    })
                    confirmed = True
            elif kind in {1, -1}:
                call_id = message.get("id")
                if (
                    not isinstance(call_id, int)
                    or isinstance(call_id, bool)
                    or call_id not in {install_id, confirm_id}
                ):
                    continue
                connection.send_json({"type": 3, "id": call_id})
                if kind == -1:
                    raise DeckyInstallError(
                        _error_text(message) or "Decky Loader отказался установить плагин"
                    )
                if kind == 1 and call_id == confirm_id and confirmed:
                    return
        raise DeckyInstallError("Decky Loader не завершил установку вовремя")
    finally:
        if connection is not None:
            connection.close()


def _wait_for_installed_version(offer: DeckyOffer, deadline: float, *, stop: Event | None = None) -> None:
    while True:
        _check_cancelled(stop)
        if installed_plugin_version(offer.homebrew) == offer.version:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if stop is None:
            time.sleep(min(0.25, remaining))
        else:
            stop.wait(min(0.25, remaining))
    raise DeckyInstallError(
        "Decky Loader принял установку, но новая версия плагина не появилась. "
        "Перезапустите Steam и повторите."
    )


def _check_cancelled(stop: Event | None) -> None:
    if stop is not None and stop.is_set():
        raise InterruptedError("Decky operation cancelled")


def uninstall_plugin(homebrew: Path | None = None, *, stop: Event | None = None) -> None:
    """Снять плагин MDA руками Decky Loader.

    Decky отдаёт каталог плагина root, и деинсталлятор приложения правами
    пользователя стереть его не может. Плагина нет — делать нечего. Итог
    подтверждается по диску: ответ Decky может не дойти, если Steam UI
    вернёт себе единственное подключение.
    """
    _check_cancelled(stop)
    plugin = _our_plugin(Path.home() / "homebrew" if homebrew is None else homebrew)
    if plugin is None:
        return
    deadline = time.monotonic() + _UNINSTALL_TIMEOUT
    call_id, _ = _rpc_ids()
    connection: _DeckySocket | None = None
    try:
        connection = _DeckySocket(_read_auth_token(), stop=stop)
        connection.send_json({
            "type": 0,
            "route": "utilities/uninstall_plugin",
            "args": ["MDA"],
            "id": call_id,
        })
        while time.monotonic() < deadline:
            _check_cancelled(stop)
            try:
                message = connection.receive_json(max(0.0, deadline - time.monotonic()))
            except _DeckyConnectionLostError:
                break
            if message.get("id") != call_id:
                continue
            kind = message.get("type")
            if kind not in {-1, 1, 2}:
                continue
            connection.send_json({"type": 3, "id": call_id})
            if kind == -1:
                raise DeckyInstallError(
                    _error_text(message) or "Decky Loader отказался удалить плагин"
                )
            break
    except InterruptedError:
        raise
    except OSError as exc:
        raise DeckyInstallError(f"Decky Loader недоступен: {exc}") from exc
    finally:
        if connection is not None:
            connection.close()
    while plugin.exists():
        _check_cancelled(stop)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeckyInstallError("Decky Loader не удалил плагин MDA")
        if stop is None:
            time.sleep(min(0.25, remaining))
        else:
            stop.wait(min(0.25, remaining))


def install_plugin(offer: DeckyOffer, *, stop: Event | None = None) -> None:
    """Передать встроенный архив Decky и дождаться проверенной установки."""
    _check_cancelled(stop)
    archive = _archive_for_decky(offer.archive)
    digest = _sha256(archive)
    deadline = time.monotonic() + _INSTALL_TIMEOUT
    _install_via_decky(
        offer,
        _local_archive_url(archive),
        digest,
        deadline=deadline,
        stop=stop,
    )
    # Установка продолжает выполняться в Decky после возврата Steam UI и
    # закрытия нашего WebSocket; её окончание подтверждаем по файлу версии.
    _wait_for_installed_version(offer, deadline, stop=stop)


def reinstall_plugin(offer: DeckyOffer, *, stop: Event | None = None) -> None:
    """Сначала снять прежний плагин: та же версия на диске не доказывает переустановку."""
    uninstall_plugin(offer.homebrew, stop=stop)
    _check_cancelled(stop)
    install_plugin(DeckyOffer(offer.archive, offer.homebrew, offer.version, ""), stop=stop)
