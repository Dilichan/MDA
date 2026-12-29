"""Разреженный файл-подложка ролика комнаты."""

from __future__ import annotations

import sys

import pytest

from mediadl.utils import sparse

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="признак есть только у NTFS")

# FILE_ATTRIBUTE_SPARSE_FILE (winnt.h).
SPARSE_ATTRIBUTE = 0x200


def test_the_backing_file_is_marked_sparse(tmp_path):
    """Ключевое требование: подложка — разреженный файл, дыра в ней не пишется нулями."""
    import ctypes

    target = tmp_path / "подложка"
    with target.open("w+b") as output:
        sparse.mark_sparse(output)

    attributes = ctypes.windll.kernel32.GetFileAttributesW(str(target))
    assert attributes & SPARSE_ATTRIBUTE


def test_a_refusal_leaves_an_ordinary_file(tmp_path, monkeypatch):
    """Флешка без признака — обычный файл, а не отказ загрузки."""
    import msvcrt

    def refuse(_descriptor):
        raise OSError("дескриптор недоступен")

    monkeypatch.setattr(msvcrt, "get_osfhandle", refuse)
    target = tmp_path / "подложка"
    with target.open("w+b") as output:
        sparse.mark_sparse(output)
        output.write(b"\x01")

    assert target.read_bytes() == b"\x01"
