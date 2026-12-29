"""Разговор с сервером комнат по HTTP: TLS доверяет pin или системе.

Личное видео участника лежит на сервере комнаты, а сервер этот у каждого
свой, с самоподписанным сертификатом. Чужим корневым центрам такой
сертификат неизвестен — доверять ему можно только по отпечатку, который
пришёл в ссылке вместе с адресом.

yt-dlp для этого не годится, и это не вопрос вкуса: подсунуть ему свой
корень нечем. Он берёт связку certifi (или системное хранилище) и другого
пути не знает — личное видео с такого сервера у него всегда кончается
`CERTIFICATE_VERIFY_FAILED`. Обойти отказ можно только выключив проверку
целиком, а это ровно то «в этот раз пропустим», которого в приложении быть
не должно.

Поэтому свой файл со своего сервера приложение забирает само: пробный байт
и строгие диапазоны (`probe_file`, `read_range`), а отпечаток сверяется сразу
после рукопожатия — до того, как уйдёт запрос. Склеивает диапазоны в файл
`watch/fragmented`.

Модуль не знает ни про Qt, ни про очередь: на входе адрес, на выходе байты.
"""

from __future__ import annotations

import http.client
import json
import logging
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.error import URLError
from urllib.parse import SplitResult, quote, unquote, urlsplit, urlunsplit

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.utils.filename import sanitize_filename
from mediadl.utils.network import HttpTransfer, ResponseTooLargeError, close_socket
from mediadl.watch import servers

log = logging.getLogger(__name__)

# Размер куска. Меньше — лишние переключения, больше — заметные рывки в
# отмене: между кусками проверяется, не бросил ли человек просмотр.
CHUNK_BYTES = 256 * 1024

# Ожидание ответа. Само скачивание идёт сколько нужно — это потолок на
# молчание сервера, а не на длину файла.
TIMEOUT_SEC = 30.0
RANGE_IDLE_SECONDS = 30.0

DEFAULT_NAME = "видео.mp4"

# Потолок на ответ healthz включает до 500 карточек открытых комнат. В
# худшем случае каждое Unicode-имя JSON экранирует, поэтому прежние 64 КиБ
# обрезали честный ответ уже на нескольких десятках комнат. Два МиБ
# покрывают протокольный максимум и всё ещё не дают чужому серверу занять
# память произвольным телом.
MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_DIAGNOSTIC_ACK_BYTES = 4096


class DiagnosticHTTPError(DownloadError):
    """HTTP refusal of a diagnostic packet, without response or request secrets."""

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(ErrorCode.NETWORK_ERROR, f"diagnostics HTTP {status}")

# Серверы, о незашифрованном HTTP которых журнал уже предупредил.
_PLAIN_WARNED: set[str] = set()


def file_name_from(url: str) -> str:
    """Имя файла из адреса. Пусто в адресе — своё имя, лишь бы не пустое."""
    tail = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    return sanitize_filename(tail) if tail.strip() else DEFAULT_NAME


def _connect(
    url: str, fingerprint: str, timeout: float = TIMEOUT_SEC
) -> http.client.HTTPConnection:
    """Соединение с проверенным сервером. Отпечаток сверяется до запроса.

    Пустой отпечаток — не «доверяем любому», а «сертификат обычный»: так
    отвечает сервер за чужим nginx, и проверяет его система.
    """
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise DownloadError(
            ErrorCode.UNKNOWN, f"сервер комнат дал странный адрес: {parts.scheme}"
        )
    if parts.scheme == "http":
        if fingerprint:
            raise DownloadError(
                ErrorCode.SERVER_CERTIFICATE,
                "незашифрованный сервер не может подтвердить отпечаток сертификата",
            )
        connection = http.client.HTTPConnection(
            parts.hostname, parts.port or 80, timeout=timeout
        )
        try:
            connection.connect()
        except OSError as exc:
            connection.close()
            raise DownloadError(
                ErrorCode.NETWORK_ERROR, f"нет связи с {parts.hostname}: {exc}"
            ) from exc
        # Фрагмент — отдельное соединение: строка на каждый засыпала бы
        # журнал сотнями одинаковых. Хватит одной на сервер за запуск.
        if parts.hostname not in _PLAIN_WARNED:
            _PLAIN_WARNED.add(parts.hostname)
            log.warning("Ролик комнаты скачивается по незашифрованному HTTP: %s", parts.hostname)
        return connection

    context = unverified_context() if fingerprint else ssl.create_default_context()

    connection = http.client.HTTPSConnection(
        parts.hostname, parts.port or 443, context=context, timeout=timeout
    )
    try:
        connection.connect()
    except ssl.SSLCertVerificationError as exc:
        connection.close()
        raise DownloadError(
            ErrorCode.SERVER_CERTIFICATE,
            f"сертификат {parts.hostname} не прошёл проверку: {exc}",
        ) from exc
    except OSError as exc:
        connection.close()
        raise DownloadError(
            ErrorCode.NETWORK_ERROR, f"нет связи с {parts.hostname}: {exc}"
        ) from exc

    if not fingerprint:
        return connection

    socket = connection.sock
    der = socket.getpeercert(binary_form=True) if socket is not None else b""
    if not servers.certificate_trusted(der or b"", fingerprint):
        connection.close()
        log.warning("Сертификат сервера не совпал с отпечатком — файл не берём")
        raise DownloadError(
            ErrorCode.SERVER_CERTIFICATE,
            f"отпечаток сервера {parts.hostname} не тот, что в ссылке",
        )
    return connection


@contextmanager
def _response(
    url: str, fingerprint: str, *, timeout: float,
    stopped: Callable[[], bool] | None, headers: dict[str, str] | None = None,
    method: str = "GET", data: bytes | None = None,
) -> Iterator[tuple[HttpTransfer, http.client.HTTPResponse]]:
    """Небольшой pinned-запрос с отменой до headers и общим сроком."""
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise DownloadError(ErrorCode.UNKNOWN, "неверный адрес сервера комнат")
    if parts.scheme == "http" and fingerprint:
        raise DownloadError(ErrorCode.SERVER_CERTIFICATE, "HTTP не подтверждает TLS-отпечаток")

    def verify_peer(der: bytes) -> None:
        if fingerprint and not servers.certificate_trusted(der, fingerprint):
            log.warning("Сертификат сервера не совпал с отпечатком — запрос отменён")
            raise DownloadError(
                ErrorCode.SERVER_CERTIFICATE, "отпечаток сервера не тот, что в ссылке",
            )

    transfer = HttpTransfer(stopped or (lambda: False))
    context = unverified_context() if fingerprint else None
    try:
        # Preserve the same wire encoding as the persistent Range transport.
        target = f"{parts.scheme}://{parts.netloc}{_request_path(parts)}"
        with transfer.open_response(
            target, timeout=timeout, headers=headers, method=method, data=data,
            ssl_context=context,
            verify_peer=verify_peer, redirects=False, use_proxy=False,
        ) as answer:
            yield transfer, answer
    except URLError as error:
        if stopped is not None and stopped():
            raise StoppedError from error
        if isinstance(error.reason, ssl.SSLCertVerificationError):
            raise DownloadError(
                ErrorCode.SERVER_CERTIFICATE, "сертификат сервера не прошёл проверку",
            ) from error
        raise
    except (OSError, http.client.HTTPException, ValueError) as error:
        if stopped is not None and stopped():
            raise StoppedError from error
        raise


def unverified_context() -> ssl.SSLContext:
    """TLS без проверки цепочки — её у самоподписанного сертификата нет.

    Вместо цепочки — отпечаток, и он строже: цепочке доверяют сотни
    центров, отпечатку — только этот сервер. Одно место на приложение и
    живые проверки: те заявляли «тем же способом, что и приложение», а
    собирали контекст сами.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def peer_certificate(host: str, port: int, timeout: float = TIMEOUT_SEC) -> bytes:
    """Сертификат сервера в DER — отпечаток с него считает ``servers``."""
    with (
        socket.create_connection((host, port), timeout=timeout) as raw,
        unverified_context().wrap_socket(raw, server_hostname=host) as tls,
    ):
        return tls.getpeercert(binary_form=True) or b""


def read_json(
    url: str,
    fingerprint: str = "",
    timeout: float = TIMEOUT_SEC,
    *,
    headers: dict[str, str] | None = None,
    stopped: Callable[[], bool] | None = None,
) -> dict:
    """Прочитать небольшой JSON с сервера комнат.

    Пустой отпечаток — обычный сертификат, и проверяет его система: так
    отвечает сервер за чужим nginx. Свой сертификат проверяется тем же
    отпечатком, что и всё остальное.

    Два отказа здесь разные, и путать их нельзя. **Соединение не
    поднялось** — связи нет: машина выключена, интернет оборван, порт
    закрыт; это чинится ожиданием. **Машина ответила, но не сервером
    комнат** — сервера на ней нет: сняли скриптом (nginx отвечает 404),
    остановили службу (502) или машину отдали под другое; ожидание тут не
    поможет никогда, помогает установка заново.

    Сервер комнат стоит на чужом VPS, и приложение — не единственный, кто
    до него дотягивается: снести его могут мимо приложения и не спросив.
    Пока оба отказа назывались «ошибка сети», человеку советовали
    проверить интернет, целый и ни при чём.
    """
    parts = urlsplit(url)
    try:
        with _response(
            url, fingerprint, timeout=timeout, stopped=stopped, headers=headers,
        ) as (transfer, answer):
            status = answer.status
            if status != 200:
                raise DownloadError(ErrorCode.SERVER_GONE, f"{parts.hostname} ответил {status}")
            raw = transfer.read_bytes(answer, maximum=MAX_JSON_BYTES)
    except ResponseTooLargeError as exc:
        raise DownloadError(ErrorCode.SERVER_GONE, "слишком большой ответ состояния") from exc
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise DownloadError(
            ErrorCode.NETWORK_ERROR, f"не удалось спросить сервер комнат: {exc}"
        ) from exc

    try:
        answer_json = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DownloadError(
            ErrorCode.SERVER_GONE, f"{parts.hostname} ответил не JSON"
        ) from exc
    if not isinstance(answer_json, dict):
        # Пустой словарь вместо отказа — это ложь в удобной форме: карточка
        # сервера показала бы «людей 0, комнат 0» вместо правды о том, что
        # отвечает вообще не он.
        raise DownloadError(
            ErrorCode.SERVER_GONE, f"{parts.hostname} ответил не сервером комнат"
        )
    return answer_json


def post_diagnostics(
    server_url: str, fingerprint: str, token: str, payload: dict,
    stopped: Callable[[], bool] | None = None, *, timeout: float | None = None,
) -> str:
    """Pinned POST с отменой и общим сроком от DNS до полного ACK."""
    parts = urlsplit(server_url)
    if parts.scheme != "wss" or not parts.path.endswith("/ws") or not token:
        raise DownloadError(
            ErrorCode.SERVER_CERTIFICATE,
            "Диагностические отчёты отправляются только по защищённому соединению комнаты",
        )
    target = urlunsplit(parts._replace(
        scheme="https", path=parts.path[:-3] + "/diagnostics", query="", fragment="",
    ))
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    report_id = payload.get("id")
    if not isinstance(report_id, str) or not report_id:
        raise DownloadError(ErrorCode.UNKNOWN, "У отчёта нет идентификатора")
    if len(raw) > 128 * 1024:
        raise DownloadError(ErrorCode.UNKNOWN, "Диагностический отчёт слишком большой")
    try:
        with _response(
            target, fingerprint, timeout=TIMEOUT_SEC if timeout is None else timeout,
            stopped=stopped, method="POST", data=raw,
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Content-Length": str(len(raw)),
            },
        ) as (transfer, answer):
            if answer.status != 201:
                raise DiagnosticHTTPError(answer.status)
            body = transfer.read_bytes(answer, maximum=MAX_DIAGNOSTIC_ACK_BYTES)
            acknowledged = json.loads(body.decode("utf-8"))
    except (OSError, http.client.HTTPException, UnicodeDecodeError, ValueError) as exc:
        raise DownloadError(ErrorCode.NETWORK_ERROR, "Не удалось отправить отчёт") from exc
    if not isinstance(acknowledged, dict) or acknowledged.get("id") != report_id:
        raise DownloadError(ErrorCode.NETWORK_ERROR, "Сервер подтвердил другой отчёт")
    return report_id


def _bounded_content_range(
    value: str | None,
) -> tuple[int | None, int | None, int | None]:
    """Разобрать ``bytes 100-199/1000`` вместе с включённым концом."""
    unit, _space, spec = (value or "").strip().partition(" ")
    span, _slash, whole = spec.partition("/")
    first, dash, last = span.partition("-")
    if unit != "bytes" or not dash:
        return None, None, None
    try:
        start = int(first)
        end = int(last)
        total = int(whole) if whole not in ("", "*") else None
    except ValueError:
        return None, None, None
    if start < 0 or end < start or (total is not None and end >= total):
        return None, None, None
    return start, end, total


@dataclass(frozen=True)
class RemoteFile:
    """Что должно совпасть, прежде чем склеивать независимые диапазоны."""

    size: int
    etag: str
    content_type: str


def probe_file(
    url: str, fingerprint: str, *, timeout: float = TIMEOUT_SEC,
    stopped: Callable[[], bool] | None = None,
) -> RemoteFile:
    """Узнать размер и ETag файла одним запросом на один байт."""
    try:
        with _response(
            url, fingerprint, timeout=timeout, stopped=stopped,
            headers={"Range": "bytes=0-0", "Accept-Encoding": "identity"},
        ) as (transfer, answer):
            if answer.status == 404:
                raise DownloadError(ErrorCode.ROOM_CLIP_GONE, "сервер ответил 404 на ролик комнаты")
            if answer.status != 206:
                raise DownloadError(
                    ErrorCode.NETWORK_ERROR,
                    f"сервер не отдаёт ролик диапазонами (ответ {answer.status})",
                )
            start, end, total = _bounded_content_range(answer.getheader("Content-Range"))
            data = transfer.read_bytes(answer, maximum=2)
            if (start, end) != (0, 0) or total is None or total <= 0 or len(data) != 1:
                raise DownloadError(ErrorCode.NETWORK_ERROR, "негодный ответ на пробный байт ролика")
            etag = answer.getheader("ETag") or ""
            if not etag:
                raise DownloadError(
                    ErrorCode.NETWORK_ERROR,
                    "у ролика нет ETag — склеивать фрагменты нельзя",
                )
            return RemoteFile(
                size=total, etag=etag,
                content_type=(answer.getheader("Content-Type") or "application/octet-stream")
                .partition(";")[0].strip(),
            )
    except DownloadError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise DownloadError(ErrorCode.NETWORK_ERROR, f"пробный байт ролика не дошёл: {exc}") from exc


class RangeSession:
    """Один последовательный Range worker и его проверенное соединение.

    reset допускает новое соединение, close окончательно отменяет владельца.
    Отмена из другого потока прерывает также чтение тела с Connection: close.
    Сетевые повторы остаются в ChunkScheduler, здесь их нет.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connection: http.client.HTTPConnection | None = None
        self._socket: socket.socket | None = None
        self._identity: tuple[str, str, int, str] | None = None
        self._last_used = 0.0
        self._closed = False

    def connection(
        self, url: str, fingerprint: str, size: int, etag: str,
    ) -> http.client.HTTPConnection:
        identity = (url, fingerprint, size, etag)
        with self._lock:
            if self._closed:
                raise StoppedError
            existing = self._connection
            reusable = (
                existing is not None and existing.sock is not None
                and identity == self._identity
                and 0 <= time.monotonic() - self._last_used < RANGE_IDLE_SECONDS
            )
        if reusable:
            assert existing is not None
            return existing
        self.reset()
        # Не держим lock на DNS/TCP/TLS: stop не должен ждать рукопожатия.
        connection = _connect(url, fingerprint)
        # HTTPConnection.request умеет сам вызвать connect после sock=None.
        # Для pin-контекста это обошло бы _connect и проверку сертификата.
        connection.auto_open = 0
        with self._lock:
            closed = self._closed
            if not closed:
                self._connection = connection
                self._socket = connection.sock
                self._identity = identity
                self._last_used = time.monotonic()
        if closed:
            connection.close()
            raise StoppedError
        return connection

    def completed(self, connection: http.client.HTTPConnection) -> None:
        with self._lock:
            if self._connection is connection:
                self._last_used = time.monotonic()

    def reset(self) -> None:
        self._disconnect(final=False)

    def close(self) -> None:
        self._disconnect(final=True)

    def _disconnect(self, *, final: bool) -> None:
        with self._lock:
            if final:
                self._closed = True
            connection, transport = self._connection, self._socket
            self._connection = None
            self._socket = None
            self._identity = None
        if transport is not None:
            close_socket(transport)
        if connection is not None:
            connection.close()


def read_range(
    url: str,
    fingerprint: str,
    start: int,
    end: int,
    *,
    expected_size: int,
    expected_etag: str = "",
    stopped: Callable[[], bool] | None = None,
    on_bytes: Callable[[int], None] | None = None,
    session: RangeSession | None = None,
) -> bytes:
    """Забрать ровно один диапазон с включённым концом и сверить, тот ли файл.

    ``on_bytes`` узнаёт о каждом пришедшем куске сразу, а не по концу
    диапазона: по нему считается скорость канала.

    Другой файл под тем же адресом — 412, иной ETag или иной размер — повтором
    не лечится: это «ролика на сервере уже нет», а не обрыв. Раньше такой
    отказ считался обрывом, и один фрагмент переспрашивался двадцать раз,
    почти десять минут.
    """
    if start < 0 or end < start or end >= expected_size:
        raise ValueError("диапазон за пределами файла")
    if stopped is not None and stopped():
        raise StoppedError
    parts = urlsplit(url)
    connection = (
        _connect(url, fingerprint) if session is None
        else session.connection(url, fingerprint, expected_size, expected_etag)
    )
    answer = None
    complete = False
    try:
        headers = {
            "Range": f"bytes={start}-{end}",
            "Accept-Encoding": "identity",
        }
        if expected_etag:
            headers["If-Match"] = expected_etag
        connection.request("GET", _request_path(parts), headers=headers)
        answer = connection.getresponse()
        if answer.status == 404:
            raise DownloadError(ErrorCode.ROOM_CLIP_GONE, "сервер ответил 404 на ролик комнаты")
        if answer.status in (412, 416):
            raise DownloadError(
                ErrorCode.ROOM_CLIP_GONE,
                f"ролик на сервере сменился (ответ {answer.status})",
            )
        if answer.status != 206:
            raise DownloadError(
                ErrorCode.NETWORK_ERROR,
                f"сервер ответил {answer.status} на ограниченный диапазон",
            )
        actual_start, actual_end, total = _bounded_content_range(
            answer.getheader("Content-Range")
        )
        actual_etag = answer.getheader("ETag") or ""
        if (total is not None and total != expected_size) or (
            expected_etag and actual_etag != expected_etag
        ):
            raise DownloadError(
                ErrorCode.ROOM_CLIP_GONE,
                "под адресом ролика теперь другой файл",
            )
        if (actual_start, actual_end, total) != (start, end, expected_size):
            raise DownloadError(ErrorCode.NETWORK_ERROR, "сервер вернул не тот диапазон")
        expected = end - start + 1
        chunks: list[bytes] = []
        received = 0
        while received < expected:
            if stopped is not None and stopped():
                raise StoppedError
            block = _read(answer)
            if not block:
                break
            received += len(block)
            if received > expected:
                raise DownloadError(ErrorCode.NETWORK_ERROR, "диапазон длиннее заказанного")
            if on_bytes is not None:
                on_bytes(len(block))
            chunks.append(block)
        if received != expected:
            raise DownloadError(
                ErrorCode.NETWORK_ERROR,
                f"диапазон оборвался ({received} из {expected} байт)",
            )
        # До reuse тело должно закончиться полностью, включая zero chunk.
        # Лишний байт нельзя оставить префиксом следующего HTTP-ответа.
        if not answer.isclosed() and answer.read(1):
            raise DownloadError(ErrorCode.NETWORK_ERROR, "диапазон длиннее заказанного")
        if stopped is not None and stopped():
            raise StoppedError
        complete = True
        return b"".join(chunks)
    except (StoppedError, DownloadError):
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise DownloadError(ErrorCode.NETWORK_ERROR, f"диапазон ролика не дошёл: {exc}") from exc
    finally:
        if answer is not None:
            answer.close()
        if session is None:
            connection.close()
        elif complete:
            session.completed(connection)
        else:
            session.reset()


def _request_path(parts: SplitResult) -> str:
    """Путь запроса в ASCII.

    `http.client` кодирует строку запроса именно так и падает на первой же
    кириллической букве в имени файла. `safe="/%"` бережёт уже
    закодированное от второго прохода — иначе `%20` превратился бы в
    `%2520`.
    """
    path = quote(parts.path, safe="/%") or "/"
    if parts.query:
        path = f"{path}?{quote(parts.query, safe='=&%')}"
    return path


class _LostError(OSError):
    """Сокет оборвался посреди ответа — это сеть, а не диск."""


def _read(answer: http.client.HTTPResponse) -> bytes:
    """Следующий кусок ответа. Отказ здесь — всегда обрыв связи."""
    try:
        return answer.read(CHUNK_BYTES)
    except (OSError, http.client.HTTPException) as exc:
        raise _LostError(str(exc)) from exc


class StoppedError(Exception):
    """Скачивание прекратил человек. Не ошибка и не повод для сообщения."""


# Короткое имя для вызывающих: отмена — не ошибка, и читаться должна так же.
Stopped = StoppedError
