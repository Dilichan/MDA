"""Читаемый обзор диагностики и полные очищенные данные в соседнем ZIP."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from mediadl.utils.logging import sanitize

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_HEADER = re.compile(r"^MDA-SNAPSHOT v1 utc=(\S+) session=([0-9a-f]{12}) tz=(\S+)")
_EVENT = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}")


class ExportRecoveryError(OSError):
    """Прежние данные сохранены для ручного восстановления, а не удалены cleanup."""


@contextmanager
def _staging(parent: Path) -> Iterator[Path]:
    root = Path(tempfile.mkdtemp(prefix=".mda-server-export-", dir=parent))
    keep = False
    try:
        yield root
    except ExportRecoveryError:
        keep = True
        raise
    finally:
        if not keep:
            shutil.rmtree(root)


@dataclass
class Report:
    identifier: str
    mtime: float
    payload: dict[str, Any] | None
    parse_error: str | None = None
    raw: str = ""

    def metadata(self) -> dict[str, Any]:
        payload = self.payload or {}
        result = {key: payload.get(key, "") for key in ("platform", "app_version", "build")}
        match = _HEADER.match(str(payload.get("log_tail", "")))
        if match:
            result.update(session=match[2], captured_at=match[1], timezone=match[3])
        return result


def _clean(value: Any, password: str) -> Any:
    if isinstance(value, str):
        return sanitize(value.replace(password, "<скрыто>") if password else value)
    if isinstance(value, dict):
        return {_clean(str(key), password): _clean(item, password) for key, item in value.items()}
    if isinstance(value, list):
        return [_clean(item, password) for item in value]
    return value


def _invalid_constant(_value: str) -> NoReturn:
    raise ValueError("Некорректная константа JSON")


def _reports(text: str, password: str) -> list[Report]:
    found: dict[str, Report] = {}
    legacy_id = ""
    for line in text.splitlines():
        if not line.strip():
            continue
        marker = re.fullmatch(r"@@ MDA REPORT ([A-Za-z0-9_-]{1,64}) @@", line)
        if marker:
            legacy_id = marker[1] if not password or password not in marker[1] else ""
            continue
        fallback = "unparsed-" + hashlib.sha256(line.encode("utf-8")).hexdigest()[:12]
        try:
            envelope = json.loads(line, parse_constant=_invalid_constant)
            if not isinstance(envelope, dict):
                raise ValueError("report is not an object")
            identifier = envelope.get("id", legacy_id or fallback)
            if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
                identifier = fallback
            if password and password in identifier:
                identifier = fallback
            when = envelope.get("mtime", 0)
            mtime = float(when) if isinstance(when, (int, float)) and math.isfinite(when) else 0.0
            payload = envelope.get("report", envelope)
            error = envelope.get("parse_error")
            if error or not isinstance(payload, dict):
                report = Report(identifier, mtime, None, _clean(str(error or "Некорректный JSON"), password),
                                _clean(str(envelope.get("raw", line)), password))
            else:
                report = Report(identifier, mtime, _clean(payload, password))
        except (ValueError, RecursionError):
            report = Report(legacy_id or fallback, 0, None, "Некорректный JSON",
                            _clean(line, password))
        legacy_id = ""
        # Повтор транспортного пакета не создаёт второй текст или zip member.
        found.setdefault(report.identifier, report)
    return sorted(found.values(), key=lambda report: (report.mtime, report.identifier))


def _utc(seconds: float) -> str:
    if not seconds:
        return "время получения неизвестно"
    try:
        return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return "время получения неизвестно"


def _readable_tail(text: str, session: str, seen: dict[str, set[str]]) -> str:
    """Повторные timestamp-события одной сессии остаются полностью в ZIP."""
    if not session:
        return text
    output: list[str] = []
    block: list[str] = []
    file_name = ""
    skipped = 0

    def flush() -> None:
        nonlocal skipped
        if not block:
            return
        value = "\n".join(block)
        key = session + ":" + file_name
        known = seen.setdefault(key, set())
        if _EVENT.match(block[0]) and value in known:
            skipped += 1
        else:
            output.append(value)
            if _EVENT.match(block[0]):
                known.add(value)
        block.clear()

    for line in text.splitlines():
        if re.fullmatch(r"\[(mda|player|launch|crash)\.log\]", line):
            flush()
            file_name = line
            output.append(line)
        elif _EVENT.match(line):
            flush()
            block.append(line)
        else:
            block.append(line)
    flush()
    if skipped:
        output.append(f"Повторных событий в прежних снимках: {skipped}; полный снимок в ZIP.")
    return "\n".join(output)


def _overview(reports: list[Report], archive: str, journal: str) -> str:
    lines = [
        "MDA — диагностическая выгрузка",
        "Время создания UTC: " + datetime.now(UTC).isoformat(timespec="seconds"),
        f"Отчётов: {len(reports)}; повреждённых: {sum(bool(r.parse_error) for r in reports)}",
        f"Полные очищенные данные: {archive}",
        "Время получения — часы сервера; UTC/tz в снимке — часы устройства.",
    ]
    index_lines: list[str] = []
    issues: dict[tuple[str, str], str] = {}

    def remember_issue(label: str, identifier: str, line: str) -> None:
        if not re.search(r"\b(ERROR|CRITICAL|FATAL)\b", line):
            return
        key = (label, hashlib.sha256(line.encode("utf-8")).hexdigest())
        issues.pop(key, None)
        issues[key] = f"- {identifier} / {label} | {line[:400]}"

    for line in journal.splitlines():
        remember_issue("server", "server.log", line)
    peaks: dict[tuple[str, str, str], tuple[float, int]] = {}
    for report in reports:
        metadata = report.metadata()
        payload = report.payload or {}
        error = str(report.parse_error or payload.get("error", "")).splitlines()
        index_lines.append(
            f"- {report.identifier} | {_utc(report.mtime)} | "
            f"{metadata.get('platform', '?')} {metadata.get('app_version', '?')}."
            f"{metadata.get('build', '?')} | session={metadata.get('session', 'legacy')} | "
            + (error[0][:180] if error else "без сообщения об ошибке")
        )
        for line in str(payload.get("log_tail", "")).splitlines():
            remember_issue(
                str(metadata.get("platform", "?")) + "/" + str(metadata.get("session", "legacy")),
                report.identifier, line,
            )
            if "resource_sample {" not in line:
                continue
            try:
                sample = json.loads(line[line.index("resource_sample {") + len("resource_sample "):])
                for process in sample.get("processes", []):
                    key = (str(metadata.get("platform", "")), str(metadata.get("session", "legacy")),
                           str(process.get("name", "?"))[:64])
                    cpu, rss = peaks.get(key, (0.0, 0))
                    value = process.get("cpu_percent")
                    memory = process.get("rss_bytes")
                    if isinstance(value, (int, float)) and math.isfinite(value):
                        cpu = max(cpu, value)
                    if isinstance(memory, int):
                        rss = max(rss, memory)
                    peaks[key] = (cpu, rss)
            except (ValueError, TypeError, AttributeError):
                continue
    lines.append(f"Уникальных строк ERROR/CRITICAL/FATAL: {len(issues)} (повторы хвостов объединены).")
    lines.extend(list(issues.values())[-20:])
    if peaks:
        lines.append("Пики ресурсов по наблюдавшимся процессам (100% CPU = одно ядро; RSS не уникальная RAM):")
        for key, (cpu, rss) in sorted(peaks.items(), key=lambda item: (-item[1][0], -item[1][1]))[:20]:
            lines.append(f"- {' / '.join(key)} | CPU {cpu:.3f}% | RSS {rss / 1048576:.2f} MiB")
    lines.append("Оглавление отчётов (по времени получения):")
    lines.extend(index_lines)
    lines.append("Для анализа отдельного снимка: reports/<id>.json и report-index.json в ZIP.")
    return "\n".join(lines) + "\n"


def write_export(destination: Path, journal: str, transport: str, password: str,
                 max_bytes: int) -> Path:
    """Подготовить оба файла до публикации; при отказе вернуть прежнюю пару."""
    archive = destination.with_suffix(".zip")
    if archive == destination:
        raise ValueError("Для читаемой выгрузки нужен отдельный текстовый файл")
    journal = _clean(journal, password)
    reports = _reports(transport, password)
    overview = _overview(reports, archive.name, journal)
    text = [overview, "=== Журнал сервера ===\n", journal, "\n=== Пользовательские отчёты ===\n"]
    members = {"overview.txt": overview, "server.log": journal}
    index: list[dict[str, Any]] = []
    seen: dict[str, set[str]] = {}
    for report in reports:
        metadata = report.metadata()
        index.append({"id": report.identifier, "mtime": report.mtime,
                      "parse_error": report.parse_error, "metadata": metadata})
        text.append(f"\n@@ MDA REPORT {report.identifier} @@\nПолучено UTC: {_utc(report.mtime)}\n")
        if report.payload is None:
            text.append(f"Повреждённый отчёт: {report.parse_error}\n{report.raw}\n")
            members[f"reports/{report.identifier}.txt"] = report.raw
            continue
        payload = report.payload
        actions = payload.get("actions", [])
        if not isinstance(actions, list):
            actions = [str(actions)]
        text.append(
            f"Устройство: {metadata.get('platform', '?')}; версия {metadata.get('app_version', '?')}; "
            f"сборка {metadata.get('build', '?')}; session={metadata.get('session', 'legacy')}\n"
            f"Сообщение: {payload.get('error', '')}\n"
            f"Действия: {', '.join(str(x) for x in actions)}\n"
            f"Стек:\n{payload.get('traceback', '')}\nЖурналы:\n"
            + _readable_tail(str(payload.get("log_tail", "")), str(metadata.get("session", "")), seen)
            + "\n"
        )
        members[f"reports/{report.identifier}.json"] = json.dumps(payload, ensure_ascii=False, indent=2)
    members["report-index.json"] = json.dumps({"reports": index}, ensure_ascii=False, indent=2)
    encoded = "".join(text).encode("utf-8")
    if len(encoded) > max_bytes or sum(len(value.encode("utf-8")) for value in members.values()) > max_bytes:
        raise ValueError("Выгрузка сервера больше 40 МиБ.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _staging(destination.parent) as root:
        prepared_text, prepared_zip = root / "new.txt", root / "new.zip"
        with prepared_text.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        with zipfile.ZipFile(prepared_zip, "w", zipfile.ZIP_DEFLATED) as zipped:
            for name, value in members.items():
                zipped.writestr(name, value.encode("utf-8"))
        if prepared_zip.stat().st_size > max_bytes:
            raise ValueError("Архив диагностики больше 40 МиБ.")
        with prepared_zip.open("r+b") as stream:
            os.fsync(stream.fileno())
        backups: dict[Path, Path] = {}
        for target, name in ((destination, "previous.txt"), (archive, "previous.zip")):
            if target.exists():
                backup = root / name
                shutil.copy2(target, backup)
                backups[target] = backup
        published: list[Path] = []
        try:
            # TXT — последняя видимая точка готовности: полный ZIP уже
            # существует, если процесс завершится сразу после этого шага.
            for source, target in ((prepared_zip, archive), (prepared_text, destination)):
                source.replace(target)
                published.append(target)
        except OSError:
            rollback_failed = False
            for target in reversed(published):
                try:
                    if target in backups:
                        backups[target].replace(target)
                    else:
                        target.unlink(missing_ok=True)
                except OSError:
                    rollback_failed = True
            if rollback_failed:
                raise ExportRecoveryError(
                    f"Прежняя выгрузка сохранена для восстановления в {root}"
                ) from None
            raise
    return destination
