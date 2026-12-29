"""Конечные UTF-8 журналы для приложения, плеера и отдельного Decky backend."""

from __future__ import annotations

import logging
import logging.handlers
from io import TextIOWrapper
from pathlib import Path
from typing import Any

DEFAULT_LOG_BYTES = 5 * 1024 * 1024
MAX_LOG_RECORD_BYTES = 64 * 1024
_TRUNCATED = "\n… [запись усечена] …\n"


def limit_record(text: str, limit: int) -> str:
    """Ограничить именно UTF-8 байты, сохранив начало и конец события."""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= limit:
        return text
    marker = _TRUNCATED.encode("utf-8")
    if limit <= len(marker):
        return marker[:max(0, limit)].decode("utf-8", errors="ignore")
    head = (limit - len(marker)) // 2
    tail = limit - len(marker) - head
    return (
        encoded[:head].decode("utf-8", errors="ignore") + _TRUNCATED
        + encoded[-tail:].decode("utf-8", errors="ignore")
    )


class BoundedFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return limit_record(super().format(record), MAX_LOG_RECORD_BYTES - 1)


class BoundedRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Огромное событие и неверная настройка не отключают предел журнала."""

    def __init__(self, filename: str | Path, maxBytes: int = DEFAULT_LOG_BYTES,  # noqa: N803
                 backupCount: int = 5, **kwargs: Any) -> None:  # noqa: N803
        size = min(maxBytes, 20 * 1024 * 1024) if maxBytes > 0 else DEFAULT_LOG_BYTES
        count = min(backupCount, 10) if backupCount > 0 else 5
        super().__init__(filename, maxBytes=max(1, size), backupCount=count, **kwargs)

    def _open(self) -> TextIOWrapper:
        stream = super()._open()
        # Одинаковые LF на обеих платформах: CRLF иначе меняет байтовый
        # предел уже после shouldRollover, особенно у многострочного стека.
        stream.reconfigure(newline="")
        return stream

    def format(self, record: logging.LogRecord) -> str:
        return limit_record(super().format(record), min(MAX_LOG_RECORD_BYTES, self.maxBytes) - 1)

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        # stdlib считает len(str), хотя tell() — байты. Для кириллицы это
        # пропускает границу; одна огромная запись вообще обходила ротацию.
        if self.stream is None:
            self.stream = self._open()
        self.stream.seek(0, 2)
        size = len((self.format(record) + self.terminator).encode("utf-8", errors="replace"))
        return self.stream.tell() + size > self.maxBytes

