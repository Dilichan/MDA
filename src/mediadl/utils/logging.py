"""Логирование с ротацией и маскированием секретов.

Формат записи::

    2026-08-04 12:00:00.123 | INFO     | downloader.worker | task=ab12cd34 | stage=download | сообщение

Из логов вырезаются cookies, токены, заголовки авторизации и параметры подписи
ссылок — это требование безопасности (раздел 22 и 30 ТЗ).
"""

from __future__ import annotations

import logging
import re
import sys
import time
import traceback
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from urllib.parse import urlsplit

from mediadl.utils import paths
from mediadl.utils.bounded_logging import (
    DEFAULT_LOG_BYTES,
    BoundedFormatter,
    BoundedRotatingFileHandler,
)
from mediadl.utils.bounded_logging import MAX_LOG_RECORD_BYTES as MAX_LOG_RECORD_BYTES

LOG_FILENAME = "mda.log"
_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}

# Шаблоны, значения которых никогда не должны попадать в лог.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Earlier builds wrote the bearer room code on INFO. Old log tails and
    # SSH exports must be safe too, including the canonical XXX-XXX form.
    (re.compile(r"(?i)(\b(?:в комнате|комнат[аеуы]|room(?:[_ -]?code)?)[\"']?[ \t]*(?:[:=#][ \t]*)?[\"']?)"
                r"[A-Z0-9]{3}[-_ ]?[A-Z0-9]{3}(?![A-Z0-9])"), r"\1<скрыто>"),
    (re.compile(r"(?i)\b(cookie|cookies|set-cookie)\s*[:=]\s*\S+"), r"\1=<скрыто>"),
    # Заголовок авторизации скрывается целиком: схема (Bearer/Basic) и сам токен.
    (re.compile(r"(?i)\b(authorization|proxy-authorization)\s*[:=]\s*[^\r\n;,}]+"), r"\1=<скрыто>"),
    # Имя заголовка ограничено: `x-[a-z-]*token` на строке «x-x-x-…» (имя
    # ролика или ответ чужого сервера) откатывался квадратично — секунды на
    # строку журнала. Настоящие заголовки короче 64 знаков.
    (re.compile(r"(?i)\b(x-[a-z-]{0,64}token|api[_-]?key|access[_-]?token|refresh[_-]?token|bearer)"
                r"\s*[:=]?\s*[\w.\-]{8,}"), r"\1=<скрыто>"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret)\s*[:=]\s*\S+"), r"\1=<скрыто>"),
    (re.compile(r"(?i)([?&](?:signature|sig|token|key|auth|expire|pot|sessionid|csrftoken)=)"
                r"[^&\s\"']+"), r"\1<скрыто>"),
    (re.compile(r"(?i)\bsessionid\s*[:=]\s*\S+"), "sessionid=<скрыто>"),
)

_WEB_URL = re.compile(r"(?i)\b(?:https?|wss?|socks5h?)://[^\s<>\"']+")


def safe_url_for_log(url: str) -> str:
    """Оставить от сетевой ссылки только схему и адрес сервера.

    Путь тоже может быть секретом (например, ссылка-приглашение или
    capability URL), поэтому недостаточно удалить лишь ``?token=...``.
    """
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme.lower() not in {"http", "https", "ws", "wss", "socks5", "socks5h"} or not host:
            return "<ссылка>"
        display_host = f"[{host}]" if ":" in host else host
        try:
            port = parsed.port
        except ValueError:
            port = None
        origin = f"{parsed.scheme.lower()}://{display_host}"
        if port is not None:
            origin += f":{port}"
        hidden_part = bool(parsed.username or parsed.password or parsed.path not in {"", "/"})
        hidden_part = hidden_part or bool(parsed.query or parsed.fragment)
        return origin + ("/…" if hidden_part else "")
    except (TypeError, ValueError):
        return "<ссылка>"


def _hide_url(match: re.Match[str]) -> str:
    return safe_url_for_log(match.group(0))


def sanitize(text: str) -> str:
    """Убрать из строки секреты. Используется и для логов, и для отчётов об ошибках."""
    if not text:
        return text
    # Сначала скрываем URL целиком: отдельные правила query-параметров не
    # защищают пароль в userinfo и секрет, зашитый прямо в путь.
    result = _WEB_URL.sub(_hide_url, text)
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


class SecretFilter(logging.Filter):
    """Маскирует секреты в сообщении и аргументах записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        self._mask_message(record)
        # Трассу исключения и стек форматтер дописывает после фильтров — из
        # `exc_text`, если она уже собрана. Собираем её здесь и маскируем:
        # иначе cookie, скрытый в строке сообщения, лежал открытым тремя
        # строками ниже, в тексте того же исключения.
        if record.exc_info and not record.exc_text:
            record.exc_text = _TRACE_FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = sanitize(record.exc_text)
        if record.stack_info:
            record.stack_info = sanitize(record.stack_info)
        return True

    @staticmethod
    def _mask_message(record: logging.LogRecord) -> None:
        # Маскируется готовый текст, а не шаблон: в шаблоне «без cookies: %s»
        # маска съедала и `%s`, запись падала при форматировании, и сообщение
        # пропадало вместо того, чтобы прийти без секрета.
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            message = None
        if message is not None:
            record.msg = sanitize(message)
            record.args = None
            return
        if isinstance(record.msg, str):
            record.msg = sanitize(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {k: sanitize(str(v)) for k, v in record.args.items()}
            else:
                record.args = tuple(
                    sanitize(a) if isinstance(a, str) else a for a in record.args
                )


# Трасса собирается так же, как её собрал бы любой форматтер журнала.
_TRACE_FORMATTER = logging.Formatter()


class ContextFilter(logging.Filter):
    """Гарантирует наличие полей ``task`` и ``stage`` у каждой записи."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "task"):
            record.task = "-"
        if not hasattr(record, "stage"):
            record.stage = "-"
        return True


_FORMAT = "%(asctime)s.%(msecs)03d | %(levelname)-8s | %(name)-28s | task=%(task)-10s | stage=%(stage)-12s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(
    level: str = "INFO",
    max_bytes: int = DEFAULT_LOG_BYTES,
    backup_count: int = 5,
    to_console: bool = True,
    archive: bool = False,
) -> Path:
    """Настроить корневой логгер. Возвращает путь к файлу лога."""
    log_path = paths.logs_dir() / LOG_FILENAME

    root = logging.getLogger()
    root.setLevel(_LEVELS.get(level.upper(), logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    formatter = BoundedFormatter(_FORMAT, datefmt=_DATEFMT)
    secret_filter = SecretFilter()
    context_filter = ContextFilter()

    file_handler = BoundedRotatingFileHandler(
        log_path, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler.addFilter(secret_filter)
    file_handler.addFilter(context_filter)
    root.addHandler(file_handler)

    if archive:
        from mediadl.services.statistics import ArchiveHandler

        root.addHandler(ArchiveHandler(paths.statistics_path()))

    if to_console and sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        console.addFilter(secret_filter)
        console.addFilter(context_filter)
        root.addHandler(console)

    # Библиотеки не должны засорять лог. paramiko на уровне отладки пишет
    # сотни строк обмена ключами и SFTP на каждое подключение к VPS.
    for noisy in ("urllib3", "requests", "PIL", "asyncio", "paramiko"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return log_path


@contextmanager
def _secondary_lock(directory: Path) -> Iterator[None]:
    """Сериализовать только редкие вторые запуски, без задержек основного журнала."""
    with (directory / ".launch.lock").open("a+b") as stream:
        if stream.seek(0, 2) == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        deadline = time.monotonic() + 1.0
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            stream.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def write_once(logger: logging.Logger, level: int, message: str, *args: object) -> None:
    """Отказ второго запуска — в отдельную конечную цепочку launch.log.

    Активный mda.log принадлежит первому процессу: check+append рядом с его
    записью/ротацией не атомарен. Только отсутствующий журнал создаётся
    одной строкой через O_EXCL, если первый запуск не дошёл до bootstrap.
    """
    directory = paths.logs_dir()
    main_path = directory / LOG_FILENAME
    record = logger.makeRecord(logger.name, level, "", 0, message, args, None)
    formatter = BoundedFormatter(_FORMAT, datefmt=_DATEFMT)
    secret_filter, context_filter = SecretFilter(), ContextFilter()
    secret_filter.filter(record)
    context_filter.filter(record)
    with _secondary_lock(directory):
        handler = BoundedRotatingFileHandler(
            directory / "launch.log", maxBytes=64 * 1024, backupCount=1, encoding="utf-8"
        )
        handler.setFormatter(formatter)
        try:
            handler.handle(record)
        finally:
            handler.close()
        try:
            with main_path.open("x", encoding="utf-8", newline="") as stream:
                stream.write(formatter.format(record) + "\n")
        except FileExistsError:
            pass


def install_excepthook(target: logging.Logger | None = None) -> None:
    """Необработанные исключения пишутся в журнал, а не теряются.

    В собранном .exe консоли нет: упавший процесс не оставляет следа
    нигде, кроме журнала. Ставят перехват оба процесса — приложение и
    проигрыватель, — и обработчик был написан у каждого свой: в одном
    Ctrl+C уходил в журнал как CRITICAL, в другом нет.
    """
    logger = target if target is not None else logging.getLogger("mediadl")

    def handler(
        exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logger.critical(
            "Необработанное исключение:\n%s",
            "".join(traceback.format_exception(exc)),
        )

    sys.excepthook = handler


def set_level(level: str) -> None:
    logging.getLogger().setLevel(_LEVELS.get(level.upper(), logging.INFO))




def read_log_tail(lines: int = 500) -> str:
    """Последние строки лога — для окна диагностики."""
    log_path = paths.logs_dir() / LOG_FILENAME
    if not log_path.exists():
        return ""
    # Журнал до пяти мегабайт (и больше — по настройке), а нужны последние
    # строки: читаем потоком и держим в памяти только их.
    try:
        with log_path.open(encoding="utf-8", errors="replace") as source:
            tail = deque((line.rstrip("\r\n") for line in source), maxlen=lines)
    except OSError as exc:
        return f"Не удалось прочитать лог: {exc}"
    return "\n".join(tail)
