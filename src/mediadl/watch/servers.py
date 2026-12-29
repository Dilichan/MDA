"""Серверы комнат: список своих и чужих, ссылка-приглашение.

Общего сервера у приложения нет. Каждый разворачивает свой на своём VPS и
зовёт друзей ссылкой — в ней и адрес, и отпечаток сертификата. Отпечаток
не украшение: самоподписанному сертификату иначе доверять нечему, а с ним
подменить сервер по дороге невозможно.

Ссылка не пропуск и не секрет: она говорит, куда идти. Пускает внутрь код
комнаты, а не она.

Модуль не знает ни про Qt, ни про настройки: на входе строки, на выходе
разобранный сервер.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

# Схема приглашения. Своя, а не https: ссылка ведёт не на страницу, а в
# приложение, и открывать её браузером бессмысленно.
SCHEME = "mda"

# Отпечаток сертификата: sha256 и 64 шестнадцатеричные цифры.
FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

# Разрешённые схемы адреса. Только WebSocket: ничего другого приложение с
# сервером комнат не делает.
SCHEMES = ("ws", "wss")

MAX_NAME_LENGTH = 40
MAX_URL_LENGTH = 300
_INVITE_VERSION = 1
_MAX_INVITE_TOKEN_LENGTH = 2048
_INVITE_TOKEN = re.compile(r"[A-Za-z0-9_-]+\Z")


@dataclass(frozen=True, slots=True)
class Server:
    """Один сервер комнат в списке."""

    url: str
    name: str = ""
    fingerprint: str = ""
    mine: bool = False
    id: str = field(default_factory=lambda: secrets.token_hex(6))

    @property
    def secure(self) -> bool:
        """Связь шифруется. Без этого всё видно любому по дороге."""
        return self.url.startswith("wss://")

    @property
    def self_signed(self) -> bool:
        """Сертификат свой, и доверять ему можно только по отпечатку."""
        return bool(self.fingerprint)


def clean_server_url(value: Any) -> str:
    """Адрес сервера комнат или пустая строка.

    Пропускаются только ``ws://`` и ``wss://``: чужая ссылка приходит из
    мессенджера, и `file://` в ней открыл бы файл на своём компьютере.
    """
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_URL_LENGTH:
        return ""
    try:
        parts = urlsplit(candidate)
        _port = parts.port
    except ValueError:
        return ""
    if parts.scheme.lower() not in SCHEMES or not parts.hostname:
        return ""
    return candidate


def clean_fingerprint(value: Any) -> str:
    """Отпечаток сертификата или пустая строка."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower().replace(" ", "")
    return candidate if FINGERPRINT_RE.match(candidate) else ""


def clean_name(value: Any, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    return value.strip()[:MAX_NAME_LENGTH] or fallback


def host_of(url: str) -> str:
    """Узел из адреса. Пусто — адрес не разобрался.

    Нужен там, где важен не показ, а сама машина: снятие сервера идёт по
    SSH на тот же узел, на который приложение ходит за комнатами.
    """
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def name_from_url(url: str) -> str:
    """Имя по адресу: человеку нужен ориентир, а не «сервер №2»."""
    return host_of(url) or "Сервер"


def invite(server: Server) -> str:
    """Ссылка на сервер: куда идти и какому сертификату верить.

    Кода комнаты здесь нет намеренно. Сервер добавляют один раз и надолго,
    а комнату создают каждый вечер заново — и её код хозяин присылает
    отдельным сообщением, когда комната появилась.
    """
    # Версия, флаг отпечатка, длина URL, URL, 32 байта SHA-256, длина имени
    # и имя. Base64url делает ссылку удобной для мессенджера; это кодировка,
    # а не шифрование. Имя, совпадающее с адресом, повторять незачем.
    url = server.url.encode("utf-8")
    fingerprint = clean_fingerprint(server.fingerprint)
    name = clean_name(server.name, name_from_url(server.url))
    named = b"" if name == name_from_url(server.url) else name.encode("utf-8")
    if len(url) > 65535 or len(named) > 255:
        raise ValueError("Адрес или имя сервера слишком длинные для приглашения")
    payload = (
        bytes((_INVITE_VERSION, bool(fingerprint)))
        + len(url).to_bytes(2, "big") + url
        + (bytes.fromhex(fingerprint.removeprefix("sha256:")) if fingerprint else b"")
        + bytes((len(named),)) + named
    )
    # Короткая контрольная сумма ловит случайно обрезанную или изменённую
    # ссылку. Она не является подписью: подлинность задаёт сам отпечаток TLS.
    payload += hashlib.sha256(payload).digest()[:4]
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{SCHEME}://join/v1/{token}"


def _parse_compact_invite(token: str) -> Server | None:
    """Проверить границы и версию до создания сервера из присланного кода."""
    if not 1 <= len(token) <= _MAX_INVITE_TOKEN_LENGTH or not _INVITE_TOKEN.fullmatch(token):
        return None
    try:
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        return None
    if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != token:
        return None
    if len(raw) < 9 or raw[-4:] != hashlib.sha256(raw[:-4]).digest()[:4]:
        return None
    raw = raw[:-4]
    if raw[0] != _INVITE_VERSION or raw[1] not in (0, 1):
        return None
    url_size = int.from_bytes(raw[2:4], "big")
    offset = 4 + url_size
    fingerprint_size = 32 if raw[1] else 0
    if not url_size or len(raw) < offset + fingerprint_size + 1:
        return None
    try:
        url_text = raw[4:offset].decode("utf-8")
        url = clean_server_url(url_text)
        if not url:
            return None
        fingerprint = (
            "sha256:" + raw[offset:offset + 32].hex() if fingerprint_size else ""
        )
        offset += fingerprint_size
        name_size = raw[offset]
        offset += 1
        if len(raw) != offset + name_size:
            return None
        name = raw[offset:].decode("utf-8") if name_size else ""
    except UnicodeDecodeError:
        return None
    return Server(url=url, name=clean_name(name, name_from_url(url)), fingerprint=fingerprint)


def parse_invite(text: Any) -> Server | None:
    """Разобрать приглашение. ``None`` — это не приглашение.

    Понимается и голый адрес: человек присылает то, что у него под рукой,
    и `wss://…` из чужого сообщения работать обязан. Отпечатка в нём нет,
    поэтому такой сервер должен предъявить обычный сертификат.
    """
    if not isinstance(text, str):
        return None
    candidate = text.strip()
    if not candidate:
        return None

    direct = clean_server_url(candidate)
    if direct:
        return Server(url=direct, name=name_from_url(direct))

    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() != SCHEME:
        return None

    if parts.netloc.lower() != "join" or parts.fragment:
        return None
    if parts.path.startswith("/v1/"):
        return _parse_compact_invite(parts.path[4:]) if not parts.query else None
    if parts.path:
        return None

    fields = dict(parse_qsl(parts.query, keep_blank_values=False))
    url = clean_server_url(fields.get("server"))
    if not url:
        return None

    return Server(
        url=url,
        name=clean_name(fields.get("name"), name_from_url(url)),
        fingerprint=clean_fingerprint(fields.get("fp")),
    )


def certificate_fingerprint(der: bytes) -> str:
    """Отпечаток сертификата в том же виде, что печатает установщик."""
    return "sha256:" + hashlib.sha256(der).hexdigest()


def certificate_trusted(der: bytes, expected: str) -> bool:
    """Тот ли это сертификат, о котором сказала ссылка.

    Пустой ожидаемый отпечаток — не «доверяем всему», а «проверять нечем»:
    у сервера с обычным сертификатом его и не должно быть, там доверие
    решает система. Здесь же ответ один — нет.
    """
    wanted = clean_fingerprint(expected)
    return bool(wanted and der) and certificate_fingerprint(der) == wanted


def same_host(first: str, second: str) -> bool:
    """Один ли это узел: сравниваются хост и порт, схема не в счёт."""
    try:
        left, right = urlsplit(first), urlsplit(second)
    except ValueError:
        return False
    if not left.hostname or not right.hostname:
        return False
    return (left.hostname.lower(), left.port) == (right.hostname.lower(), right.port)


def same_server(first: Server, second: Server) -> bool:
    """Один и тот же сервер: сравниваем адрес, а не имя и не отпечаток."""
    return first.url.rstrip("/").lower() == second.url.rstrip("/").lower()
