"""Ограниченное отдельное хранилище диагностических отчётов.

Отчёты приходят от подключённых клиентов через HTTP API без требования
комнаты. Содержимое
не пишется в journald; владелец VPS забирает файлы по SSH вместе с журналом
службы. Имена задаёт сервер после проверки идентификатора пакета.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

MAX_REPORT_BYTES = 256 * 1024
MAX_STORED_BYTES = 32 * 1024 * 1024
MAX_STORED_REPORTS = 500
RETENTION_SECONDS = 14 * 24 * 60 * 60


class DiagnosticStorageError(Exception):
    """Отказ хранилища, который HTTP обработчик покажет без содержимого отчёта."""


class DiagnosticStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self.measure: Callable[[str, float, str], None] = lambda _name, _value, _label: None

    def prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            self.root.chmod(0o700)
        self._prune_parts()
        # До разделения отправителей файлы не имели владельца. Оставляем
        # последние в пределах одной доли, освобождая место новым источникам.
        migration = self.root / ".sender-quota-v1"
        if not migration.exists():
            # Старый клиент выбирал id сам, в том числе похожий на новый
            # namespace. Формат имени не доказывает владение старым отчётом.
            legacy = sorted(
                (path for path in self.root.glob("*.json")
                 if not path.is_symlink() and path.is_file()),
                key=lambda path: (path.stat().st_mtime, path.name),
            )
            total = sum(path.stat().st_size for path in legacy)
            while legacy and (len(legacy) > max(1, MAX_STORED_REPORTS // 4)
                              or total > MAX_STORED_BYTES // 4):
                oldest = legacy.pop(0)
                total -= oldest.stat().st_size
                oldest.unlink()
            migration.touch(mode=0o600)

    def _prune_parts(self) -> None:
        # Сервер выпускается для Linux. На Windows для разработки отсутствие
        # PID не доказываем os.kill(pid, 0): там это может завершить процесс.
        if os.name == "nt":
            return
        for path in self.root.glob(".report-*.part"):
            match = re.fullmatch(r"\.report-([0-9]+)-[a-z0-9_]+\.part", path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            pid = int(match[1])
            if not 0 < pid <= 0x7FFFFFFF:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            except OSError:
                pass

    def store(self, raw: bytes, report_id: str, *, sender: str = "") -> None:
        """Атомарно принять новый пакет; повтор того же id не создаёт дубль."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", report_id):
            raise DiagnosticStorageError("Недопустимый идентификатор отчёта")
        prefix = hashlib.sha256(sender.encode()).hexdigest()[:16] + "-" if sender else ""
        name = prefix + hashlib.sha256(report_id.encode()).hexdigest()[:32] if sender else report_id
        with self._lock:
            self._prune_parts()
            destination = self.root / f"{name}.json"
            if destination.exists():
                if destination.read_bytes() == raw:
                    self.measure("diagnostics_dedup", 1, "retry")
                    return
                raise DiagnosticStorageError("Идентификатор отчёта уже занят")

            now = time.time()
            total = 0
            retained: list[tuple[float, Path, int]] = []
            for path in self.root.glob("*.json"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_mtime < now - RETENTION_SECONDS:
                    path.unlink(missing_ok=True)
                    self.measure("diagnostics_evicted_bytes", stat.st_size, "retention")
                    continue
                total += stat.st_size
                retained.append((stat.st_mtime, path, stat.st_size))
            if MAX_STORED_REPORTS < 1 or len(raw) > MAX_STORED_BYTES:
                raise DiagnosticStorageError("Хранилище отчётов заполнено")

            own = [entry for entry in retained if not sender or entry[1].name.startswith(prefix)]
            own_bytes = sum(entry[2] for entry in own)
            own_count = len(own)
            byte_limit = max(1, MAX_STORED_BYTES // 4) if sender else MAX_STORED_BYTES
            count_limit = max(1, MAX_STORED_REPORTS // 4) if sender else MAX_STORED_REPORTS
            if len(raw) > byte_limit:
                raise DiagnosticStorageError("Пакет превышает долю хранилища отправителя")

            # Один источник может заменять только свою историю. Переподключение
            # не меняет namespace; новые id не вытесняют отчёты другого IP.
            own.sort(key=lambda entry: (entry[0], entry[1].name))
            victims: list[Path] = []
            count = len(retained)
            while (own_count >= count_limit or own_bytes + len(raw) > byte_limit
                   or count >= MAX_STORED_REPORTS or total + len(raw) > MAX_STORED_BYTES):
                if not own:
                    raise DiagnosticStorageError("Хранилище отчётов заполнено")
                _when, oldest, size = own.pop(0)
                victims.append(oldest)
                own_count -= 1
                own_bytes -= size
                total -= size
                count -= 1

            temporary: Path | None = None
            began = time.monotonic()
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=self.root, prefix=f".report-{os.getpid()}-", suffix=".part",
                    delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    stream.write(raw)
                    stream.flush()
                    fsync_began = time.monotonic()
                    os.fsync(stream.fileno())
                    self.measure("disk_fsync_ms", (time.monotonic() - fsync_began) * 1000, "diagnostics")
                for oldest in victims:
                    oldest.unlink()
                temporary.replace(destination)
                self.measure("diagnostics_accepted", 1, "committed")
                self.measure("diagnostics_committed_bytes", len(raw), "committed")
                self.measure("diagnostics_write_ms", (time.monotonic() - began) * 1000, "committed")
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
