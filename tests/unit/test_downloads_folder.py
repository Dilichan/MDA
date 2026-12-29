"""Папка загрузок по умолчанию — настоящая «Загрузки» Windows.

Её переносят на другой диск через «Свойства → Расположение». Приложение
брало «профиль + Downloads» и складывало ролики в пустую старую папку на C:,
где человек их не ищет.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from mediadl.utils import paths


def test_downloads_moved_to_another_disk_are_followed(monkeypatch):
    """Ключевое требование: ролики ложатся туда, где у человека «Загрузки», а не в профиль."""
    moved = Path("D:/Загрузки")
    monkeypatch.setattr(paths, "_known_downloads", lambda: moved)

    assert paths.default_download_dir() == moved / "Video"


@pytest.mark.skipif(sys.platform != "win32", reason="известные папки есть только у Windows")
def test_the_folder_is_the_one_windows_knows():
    """Resolve with the native API; its default mode verifies existence.

    Registry strings expanded under an isolated USERPROFILE are not an
    authoritative positive control. DONT_VERIFY resolves the actual native
    location even if the runner's redirected Downloads has not been created.
    """
    import ctypes
    import json
    import uuid
    from ctypes import wintypes

    shell = ctypes.WinDLL("shell32", use_last_error=True)
    resolve = shell.SHGetKnownFolderPath
    resolve.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE,
                        ctypes.POINTER(ctypes.c_wchar_p)]
    resolve.restype = ctypes.HRESULT
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes, free.restype = [ctypes.c_void_p], None
    identity = (ctypes.c_byte * 16).from_buffer_copy(
        uuid.UUID("374de290-123f-4565-9164-39c4925e467b").bytes_le,
    )
    buffer = ctypes.c_wchar_p()
    try:
        resolve(ctypes.byref(identity), 0x4000, None, ctypes.byref(buffer))  # KF_FLAG_DONT_VERIFY
        assert buffer.value
        expected = Path(buffer.value)
    finally:
        free(buffer)

    if not expected.exists():
        profile = Path(os.environ["USERPROFILE"]).resolve()
        marker_path = profile.parent / ".mda-test-owner.json"
        marker = json.loads(marker_path.read_text()) if marker_path.is_file() else {}
        if (marker.get("signature") != "MDA_TEST_RUN_V1"
                or Path(marker.get("path", ".")).resolve() != profile.parent
                or not expected.resolve().is_relative_to(profile)):
            pytest.skip("native Downloads is absent outside the runner-owned redirected profile")
        assert paths._known_downloads() is None, "default Windows lookup must report the missing target"
        # Canonical runner registered cleanup for this entire signed root
        # before pytest; never create a directory in the user's real profile.
        expected.mkdir(parents=True)
    verified = ctypes.c_wchar_p()
    try:
        try:
            resolve(ctypes.byref(identity), 0, None, ctypes.byref(verified))
        except OSError as error:
            # Folder verification also depends on native profile metadata.
            # An isolated process need not have a registered Windows profile,
            # even after the resolved directory exists on disk.
            assert error.winerror == -2147024894  # HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND)
            assert paths._known_downloads() is None
        else:
            assert verified.value and Path(verified.value) == expected
            assert paths._known_downloads() == expected
    finally:
        free(verified)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows GUID/ABI contract")
@pytest.mark.parametrize("refused", [False, True], ids=["native-selected-folder", "native-refusal"])
def test_native_known_folder_result_and_allocation_have_one_owner(tmp_path, monkeypatch, caplog, refused):
    import ctypes
    import uuid
    from types import SimpleNamespace

    selected = tmp_path / "native-selected"
    allocated = ctypes.create_unicode_buffer(str(selected))
    freed = []

    class Resolve:
        def __call__(self, identity, flags, token, output):
            assert ctypes.string_at(identity, 16) == uuid.UUID(
                "374de290-123f-4565-9164-39c4925e467b").bytes_le
            assert flags == 0 and token is None
            if refused:
                raise OSError("controlled native known-folder refusal")
            ctypes.cast(output, ctypes.POINTER(ctypes.c_wchar_p))[0] = ctypes.cast(
                allocated, ctypes.c_wchar_p,
            )
            return 0

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(
        shell32=SimpleNamespace(SHGetKnownFolderPath=Resolve()),
        ole32=SimpleNamespace(CoTaskMemFree=lambda value: freed.append(
            ctypes.cast(value, ctypes.c_void_p).value,
        )),
    ))
    assert paths._known_downloads() == (None if refused else selected)
    assert freed == [None if refused else ctypes.addressof(allocated)]
    if refused:
        assert "controlled native known-folder refusal" in caplog.text
