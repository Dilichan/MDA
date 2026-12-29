"""Отказ при записи в папку человека — одна карта на перенос, копию и проверку папки."""

from __future__ import annotations

import errno
from pathlib import Path

from mediadl.downloader.exceptions import ErrorCode, output_error

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


def test_no_space_is_named_as_such():
    assert output_error(OSError(errno.ENOSPC, "нет места")).code == ErrorCode.NO_SPACE


def test_a_vanished_folder_is_not_a_permission_problem():
    """Ключевое требование: вынутая флешка — «папки нет», а не «нет прав»."""
    assert output_error(FileNotFoundError(errno.ENOENT, "нет папки")).code == ErrorCode.OUTPUT_DIR_MISSING
    assert output_error(OSError(errno.ENOTDIR, "не папка")).code == ErrorCode.OUTPUT_DIR_MISSING


def test_everything_else_is_write_access():
    assert output_error(PermissionError(errno.EACCES, "нельзя")).code == ErrorCode.NO_WRITE_ACCESS


def test_the_worker_does_not_map_errno_itself():
    worker = (SOURCE / "downloader/download_worker.py").read_text(encoding="utf-8")
    assert "== 28" not in worker
    assert "ErrorCode.NO_WRITE_ACCESS" not in worker
