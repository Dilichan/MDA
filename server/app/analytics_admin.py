"""Explicit local/SSH owner operations; never mounted in the peer HTTP API.

The service remains the only telemetry writer. These infrequent owner actions
use SQLite's transaction/backup locks and leave a deduplicated durable receipt.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import secrets
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from app.analytics import read_owner, utc


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if not path.is_file() or path.is_symlink():
        raise ValueError("analytics_database_unavailable")
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if readonly else "?mode=rw"),
                         uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def receipt(db: sqlite3.Connection, operation_id: str, action: str,
            result: dict[str, Any]) -> dict[str, Any]:
    result = {"schema": 1, "id": operation_id, "action": action, "captured_utc": utc(), **result}
    with db:
        inserted = db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?,?,?,?)",
            ("owner:" + operation_id, "owner", utc()[:10], "owner_operation", "", "",
             json.dumps(result, separators=(",", ":"), allow_nan=False))).rowcount
        if inserted:
            label = action + ":" + str(result["outcome"])
            db.execute("""INSERT INTO metrics VALUES(?,'maintenance',?,1,1,1,1)
                ON CONFLICT(day,metric,label) DO UPDATE SET value=value+1,count=count+1""", (utc()[:10], label))
            db.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='sequence'")
        else:
            previous = db.execute("SELECT payload FROM events WHERE id=?", ("owner:" + operation_id,)).fetchone()
            return json.loads(previous[0])
    return result


def create_backup(database: Path, destination: Path) -> dict[str, Any]:
    """Prepare privately, then publish without replacing a concurrent file."""
    if not destination.is_absolute() or destination.exists() or destination.is_symlink():
        raise ValueError("backup_destination_must_be_new_absolute_path")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".mda-backup-", dir=destination.parent) as temporary:
        staging = Path(temporary) / "analytics.sqlite3"
        descriptor = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        with contextlib.ExitStack() as resources:
            source = resources.enter_context(contextlib.closing(connect(database, readonly=True)))
            target = resources.enter_context(contextlib.closing(sqlite3.connect(staging)))
            source.backup(target, pages=256)
            if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("backup_integrity_failed")
        with staging.open("r+b") as stream:
            os.fsync(stream.fileno())
        ownership = staging.stat()
        published = False
        try:
            # Staging is on the same filesystem. link is atomic and refuses
            # an existing name, including a concurrently created symlink.
            os.link(staging, destination)
            published = True
            if hasattr(os, "O_DIRECTORY"):
                directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except BaseException:
            if published:
                with contextlib.suppress(FileNotFoundError):
                    current = destination.lstat()
                    if (current.st_dev, current.st_ino) == (ownership.st_dev, ownership.st_ino):
                        destination.unlink()
            raise
    db = connect(database)
    try:
        return receipt(db, uuid.uuid4().hex, "backup", {"outcome": "success",
            "sha256": digest(destination), "bytes": destination.stat().st_size})
    finally:
        db.close()


def verify_restore(database: Path, backup: Path) -> dict[str, Any]:
    """Restore a real user backup into isolation and compare its retained data."""
    operation_id = "restore-" + digest(backup)
    source = connect(backup, readonly=True)
    try:
        with tempfile.TemporaryDirectory(prefix="watchsync-owner-restore-") as directory:
            restored = sqlite3.connect(Path(directory) / "restored.sqlite3")
            restored.row_factory = sqlite3.Row
            try:
                source.backup(restored, pages=256)
                if restored.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("restore_integrity_failed")
                before, after = read_owner(source), read_owner(restored)
                if before != after:
                    # Capture time is not evidence of a changed backup.
                    before.pop("captured_utc", None)
                    after.pop("captured_utc", None)
                    if before != after:
                        raise ValueError("restore_aggregate_mismatch")
                tables = [row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for name in tables:
                    if not name.replace("_", "").isalnum():
                        raise ValueError("restore_table_name_invalid")
                    quoted = '"' + name + '"'
                    if (source.execute("SELECT count(*) FROM " + quoted).fetchone()[0]
                            != restored.execute("SELECT count(*) FROM " + quoted).fetchone()[0]):
                        raise ValueError("restore_row_count_mismatch")
            finally:
                restored.close()
    finally:
        source.close()
    db = connect(database)
    try:
        return receipt(db, operation_id, "restore", {"outcome": "success",
            "isolated": True, "integrity_checked": True, "aggregate_compared": True,
            "tables_compared": len(tables), "backup_sha256": operation_id[8:],
            "live_service_replaced": False})
    finally:
        db.close()


def _grant_schema(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS owner_grants(hash TEXT PRIMARY KEY,
        issued TEXT,expires REAL,revoked INTEGER NOT NULL DEFAULT 0)""")


def read_scoped(database: Path, token: str) -> dict[str, Any]:
    """A separate read-only scope, checked afresh on every CLI invocation."""
    if not 32 <= len(token) <= 128:
        raise PermissionError("owner_scope_required")
    db = connect(database, readonly=True)
    try:
        try:
            row = db.execute("SELECT expires,revoked FROM owner_grants WHERE hash=?",
                (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        except sqlite3.OperationalError as error:
            raise PermissionError("owner_scope_required") from error
        if not row or row["revoked"] or row["expires"] <= time.time():
            raise PermissionError("owner_scope_revoked")
        return read_owner(db)
    finally:
        db.close()


def verify_access_revocation(database: Path) -> dict[str, Any]:
    """Issue a test read-only scope, read, revoke, and prove a fresh denial."""
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    db = connect(database)
    try:
        with db:
            _grant_schema(db)
            db.execute("INSERT INTO owner_grants VALUES(?,?,?,0)", (token_hash, utc(), time.time() + 60))
        try:
            if not read_scoped(database, token)["available"]:
                raise ValueError("owner_scope_read_failed")
        finally:
            # Even a failed test must close the capability it created.
            with db:
                db.execute("UPDATE owner_grants SET revoked=1 WHERE hash=?", (token_hash,))
        denied = False
        try:
            read_scoped(database, token)
        except PermissionError:
            denied = True
        if not denied:
            raise ValueError("owner_scope_revocation_failed")
        return receipt(db, uuid.uuid4().hex, "access_revocation", {"outcome": "success",
            "read_only": True, "read_before": True, "fresh_read_denied_after": True})
    finally:
        db.close()


def set_tariff(database: Path, value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("tariff_required")
    currency = value.get("currency")
    days = value.get("period_days")
    if (not isinstance(currency, str) or len(currency) != 3 or not currency.isascii()
            or not currency.isalpha() or not currency.isupper()
            or type(days) is not int or not 1 <= days <= 366):
        raise ValueError("tariff_currency_period_invalid")
    clean = {"currency": currency, "period_days": days}
    for field in ("fixed_cost", "included_bytes", "cost_per_gib"):
        number = value.get(field)
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not math.isfinite(number) or not 0 <= number < 2**53:
            raise ValueError("tariff_amount_invalid")
        clean[field] = number
    direction = value.get("direction", "egress")
    if direction not in {"egress", "ingress", "both"}:
        raise ValueError("tariff_direction_invalid")
    clean["direction"] = direction
    db = connect(database)
    try:
        db.execute("INSERT OR REPLACE INTO meta VALUES('tariff',?)",
                   (json.dumps(clean, separators=(",", ":")),))
        return receipt(db, uuid.uuid4().hex, "tariff", {"outcome": "success", "tariff": clean})
    finally:
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Explicit owner operations through trusted local/SSH access")
    parser.add_argument("--database", type=Path, default=Path(os.environ.get("WATCHSYNC_ANALYTICS_DB",
        "/var/lib/watchsync/analytics/analytics.sqlite3")))
    commands = parser.add_subparsers(dest="action", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("--destination", required=True, type=Path)
    restore = commands.add_parser("verify-restore")
    restore.add_argument("--backup", required=True, type=Path)
    commands.add_parser("verify-access-revocation")
    commands.add_parser("set-tariff")
    commands.add_parser("read-scope")
    options = parser.parse_args()
    try:
        if options.action == "backup":
            result = create_backup(options.database, options.destination)
        elif options.action == "verify-restore":
            result = verify_restore(options.database, options.backup)
        elif options.action == "verify-access-revocation":
            result = verify_access_revocation(options.database)
        elif options.action == "read-scope":
            result = read_scoped(options.database, sys.stdin.read(129).strip())
        else:
            result = set_tariff(options.database, json.loads(sys.stdin.read(8193)))
        print(json.dumps(result, separators=(",", ":"), allow_nan=False))
    except (OSError, sqlite3.Error, ValueError) as error:
        print(json.dumps({"schema": 1, "outcome": "failed", "reason": type(error).__name__}))
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
