"""Договор ``utils/state_file``: файл состояния при чужих дескрипторах.

Повторяется только временный отказ совместного доступа Windows: чужой
читатель держит файл или файл как раз заменяют. Постоянный отказ — каталог
вместо файла, запрет ACL, атрибут «только чтение», нет файла или каталога —
поднимается сразу: две секунды ожидания на пути запуска ему ни к чему.
Удержание дольше предела-предохранителя даёт честный отказ, а не зависание.

Повтор и немедленный отказ различаются по времени с большим запасом:
предел повторов — 2 с, немедленный отказ укладывается в миллисекунды.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from mediadl.utils import state_file
from tests.unit import sharing_holds
from tests.unit.sharing_holds import WATCHDOG_SECONDS, non_bmp_targets, plain_reader, released_after

windows_only = pytest.mark.skipif(
    sys.platform != "win32",
    reason="совместный доступ Windows: на Linux открытый файл не мешает замене",
)

# Немедленный отказ — миллисекунды, повтор до предела — около 2 с.
AT_ONCE_SECONDS = 1.0
# Удержание, которое отпускается во время вызова.
SHORT_HOLD_SECONDS = 0.15


def _is_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def timed(action):
    started = time.monotonic()
    try:
        action()
    except OSError as error:
        return error, time.monotonic() - started
    pytest.fail("ожидался отказ, а вызов прошёл")


def test_read_and_replace_round_trip(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir()
    target = folder / "graphics.json"
    first = folder / ".graphics-1"
    first.write_bytes('{"api": "d3d11", "имя": "первый"}'.encode())
    state_file.replace(first, target)          # первого файла ещё нет
    assert not first.exists()
    assert state_file.read_text(target) == '{"api": "d3d11", "имя": "первый"}'

    second = folder / ".graphics-2"
    second.write_bytes(b'{"api": "opengl"}')
    state_file.replace(second, target)         # поверх существующего
    assert not second.exists()
    assert state_file.read_bytes(target) == b'{"api": "opengl"}'
    assert sorted(path.name for path in folder.iterdir()) == ["graphics.json"]


def test_missing_file_or_folder_fails_at_once(tmp_path):
    error, elapsed = timed(lambda: state_file.read_bytes(tmp_path / "graphics.json"))
    assert isinstance(error, FileNotFoundError) and elapsed < AT_ONCE_SECONDS, (error, elapsed)

    error, elapsed = timed(lambda: state_file.replace(tmp_path / ".missing", tmp_path / "graphics.json"))
    assert isinstance(error, FileNotFoundError) and elapsed < AT_ONCE_SECONDS, (error, elapsed)

    source = tmp_path / ".graphics-1"
    source.write_bytes(b"{}")
    error, elapsed = timed(lambda: state_file.replace(source, tmp_path / "gone" / "graphics.json"))
    assert isinstance(error, FileNotFoundError) and elapsed < AT_ONCE_SECONDS, (error, elapsed)
    assert source.read_bytes() == b"{}", "отказ замены не должен терять подготовленную запись"


def _read_folder(tmp_path: Path):
    folder = tmp_path / "graphics.json"
    folder.mkdir()
    return lambda: state_file.read_bytes(folder)


def _replace_onto_folder(tmp_path: Path):
    folder = tmp_path / "graphics.json"
    folder.mkdir()
    source = tmp_path / ".graphics-1"
    source.write_bytes(b"{}")
    return lambda: state_file.replace(source, folder)


def _read_denied(tmp_path: Path, stack):
    target = tmp_path / "graphics.json"
    target.write_bytes(b"{}")
    if sys.platform == "win32":
        stack.enter_context(sharing_holds.read_data_denied(target))
    else:
        if _is_root():
            pytest.skip("root читает файл без прав доступа")
        target.chmod(0)
        stack.callback(target.chmod, stat.S_IRUSR | stat.S_IWUSR)
    return lambda: state_file.read_bytes(target)


def _replace_read_only(tmp_path: Path, stack):
    target = tmp_path / "graphics.json"
    target.write_bytes(b"{}")
    source = tmp_path / ".graphics-1"
    source.write_bytes(b'{"api": "opengl"}')
    if sys.platform == "win32":
        # Атрибут «только чтение» ставят «чистильщики» и копирование с диска.
        target.chmod(stat.S_IREAD)
        stack.callback(target.chmod, stat.S_IREAD | stat.S_IWRITE)
    else:
        # На Linux заменой распоряжаются права каталога, а не файла.
        if _is_root():
            pytest.skip("root пишет в каталог без прав доступа")
        tmp_path.chmod(stat.S_IRUSR | stat.S_IXUSR)
        stack.callback(tmp_path.chmod, stat.S_IRWXU)
    return lambda: state_file.replace(source, target)


@pytest.mark.parametrize("case", ["read-folder", "replace-onto-folder", "read-denied", "replace-read-only"])
def test_permanent_refusal_is_not_retried(tmp_path, case):
    with contextlib.ExitStack() as stack:
        action = {
            "read-folder": lambda: _read_folder(tmp_path),
            "replace-onto-folder": lambda: _replace_onto_folder(tmp_path),
            "read-denied": lambda: _read_denied(tmp_path, stack),
            "replace-read-only": lambda: _replace_read_only(tmp_path, stack),
        }[case]()
        error, elapsed = timed(action)
    assert elapsed < AT_ONCE_SECONDS, (
        f"постоянный отказ ({case}) повторялся {elapsed:.2f} с вместо немедленного отказа", error,
    )


@windows_only
def test_read_held_past_the_limit_fails_honestly(tmp_path):
    target = tmp_path / "graphics.json"
    target.write_bytes(b'{"api": "opengl"}')
    with released_after(sharing_holds.replace_in_progress(target), WATCHDOG_SECONDS) as hold:
        error, elapsed = timed(lambda: state_file.read_bytes(target))
        returned_while_held = hold.held
    assert returned_while_held, "чтение ждало освобождения дольше предела вместо отказа"
    assert isinstance(error, PermissionError) and error.winerror == 32, error
    assert state_file.read_bytes(target) == b'{"api": "opengl"}'
    assert elapsed < WATCHDOG_SECONDS


@windows_only
def test_replace_held_past_the_limit_fails_honestly_and_keeps_both_files(tmp_path):
    target = tmp_path / "graphics.json"
    target.write_bytes(b'{"api": "d3d11"}')
    source = tmp_path / ".graphics-1"
    source.write_bytes(b'{"api": "opengl"}')
    with released_after(plain_reader(target), WATCHDOG_SECONDS) as hold:
        error, _elapsed = timed(lambda: state_file.replace(source, target))
        returned_while_held = hold.held
    assert returned_while_held, "замена ждала освобождения дольше предела вместо отказа"
    assert isinstance(error, PermissionError) and error.winerror in {5, 32}, error
    assert target.read_bytes() == b'{"api": "d3d11"}'
    assert source.read_bytes() == b'{"api": "opengl"}', "подготовленная запись потеряна"


@windows_only
def test_short_holds_are_waited_out_on_both_sides(tmp_path):
    target = tmp_path / "graphics.json"
    target.write_bytes(b'{"api": "d3d11"}')
    with released_after(sharing_holds.replace_in_progress(target), SHORT_HOLD_SECONDS) as hold:
        assert state_file.read_bytes(target) == b'{"api": "d3d11"}'
        finished = time.monotonic()
    assert hold.released_at is not None and finished >= hold.released_at, "удержание не мешало чтению"

    source = tmp_path / ".graphics-1"
    source.write_bytes(b'{"api": "opengl"}')
    with released_after(plain_reader(target), SHORT_HOLD_SECONDS) as hold:
        state_file.replace(source, target)
        finished = time.monotonic()
    assert hold.released_at is not None and finished >= hold.released_at, "удержание не мешало замене"
    assert state_file.read_bytes(target) == b'{"api": "opengl"}' and not source.exists()


def test_reader_of_the_application_kind_does_not_block_replace(tmp_path):
    """Читатель приложения (Windows: с ``FILE_SHARE_DELETE``) не задерживает запись.

    Обычный ``os.replace`` на Windows отказывал бы такому читателю (ошибка 5),
    поэтому проверка заодно показывает, что замена идёт с POSIX-семантикой:
    держатель старого файла дочитывает своё, новые читатели видят новое.
    """
    target = tmp_path / "graphics.json"
    target.write_bytes(b'{"api": "d3d11"}')
    source = tmp_path / ".graphics-1"
    source.write_bytes(b'{"api": "opengl"}')
    if sys.platform == "win32":
        hold, stream = sharing_holds.sharing_reader(target)
    else:
        stream = target.open("rb")
        hold = sharing_holds.Hold(stream.close)
    with released_after(hold, WATCHDOG_SECONDS):
        state_file.replace(source, target)
        returned_while_held = hold.held
        old = stream.read()
    assert returned_while_held, "замена ждала читателя, который разрешил удаление"
    assert old == b'{"api": "d3d11"}'
    assert state_file.read_bytes(target) == b'{"api": "opengl"}' and not source.exists()


@windows_only
@pytest.mark.parametrize("code", [1, 50, 87])
def test_filesystem_without_posix_rename_falls_back_to_plain_replace(tmp_path, monkeypatch, code):
    """FAT, часть сетевых дисков: ``SetFileInformationByHandle`` отвечает FALSE."""

    def unsupported(_handle, _kind, _info, _size):
        ctypes.set_last_error(code)
        return False

    monkeypatch.setattr(state_file, "_set_information", unsupported)
    target = tmp_path / "graphics.json"
    target.write_bytes(b'{"api": "d3d11"}')
    source = tmp_path / ".graphics-1"
    source.write_bytes(b'{"api": "opengl"}')
    state_file.replace(source, target)
    assert target.read_bytes() == b'{"api": "opengl"}' and not source.exists()

    # На откате чужой читатель даёт ту же ошибку 5, что и ACL: запись
    # дожидается его, а не теряется, как до пакета.
    source.write_bytes(b'{"api": "software"}')
    with released_after(plain_reader(target), SHORT_HOLD_SECONDS) as hold:
        state_file.replace(source, target)
        finished = time.monotonic()
    assert hold.released_at is not None and finished >= hold.released_at, "удержание не мешало замене"
    assert target.read_bytes() == b'{"api": "software"}' and not source.exists()

    # «Только чтение» отличимо и на откате: отказ сразу, запись цела.
    source.write_bytes(b'{"api": "d3d11"}')
    target.chmod(stat.S_IREAD)
    try:
        error, elapsed = timed(lambda: state_file.replace(source, target))
    finally:
        target.chmod(stat.S_IREAD | stat.S_IWRITE)
    assert isinstance(error, PermissionError) and elapsed < AT_ONCE_SECONDS, (error, elapsed)
    assert source.read_bytes() == b'{"api": "d3d11"}'


def test_replace_moves_a_folder_whole_like_os_replace(tmp_path):
    """Каталог на месте файла состояния уезжает целиком, как у ``os.replace``.

    Так непрочитанный ``settings.json``-каталог отодвигается в
    ``settings.broken.json``, а на его место встают умолчания.
    """
    source = tmp_path / "settings.json"
    source.mkdir()
    (source / "внутри.txt").write_bytes(b"kept")
    target = tmp_path / "settings.broken.json"
    started = time.monotonic()
    state_file.replace(source, target)
    assert time.monotonic() - started < AT_ONCE_SECONDS
    assert not os.path.lexists(source)
    assert (target / "внутри.txt").read_bytes() == b"kept"


def _make_link(link: Path, destination: Path, kind: str) -> None:
    if kind == "folder" and sys.platform == "win32":
        import _winapi

        # Соединение каталогов не требует прав на символические ссылки.
        _winapi.CreateJunction(str(destination), str(link))
        return
    try:
        link.symlink_to(destination, target_is_directory=kind == "folder")
    except OSError as error:
        pytest.skip(f"символическая ссылка недоступна без прав: {error}")


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _remove_link(path: Path) -> None:
    if path.is_junction():
        path.rmdir()               # убирает само соединение, цель остаётся
    elif path.is_symlink():
        path.unlink()


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_replace_moves_the_link_itself_not_its_target(tmp_path, kind):
    """``settings.json`` — ссылка на файл человека в другом месте (dotfiles).

    Отодвигается сама ссылка, как у ``os.replace``. Переименование цели
    унесло бы файл человека из его каталога под чужое имя.
    """
    real = tmp_path / "настоящий"
    if kind == "folder":
        real.mkdir()
        (real / "данные.txt").write_bytes(b"person")
    else:
        real.write_bytes(b"person")
    link = tmp_path / "settings.json"
    target = tmp_path / "settings.broken.json"
    _make_link(link, real, kind)
    try:
        state_file.replace(link, target)
        assert not os.path.lexists(link)
        assert _is_link(target), "переименована цель ссылки, а не сама ссылка"
        assert Path(os.path.realpath(target)) == Path(os.path.realpath(real))
        content = real / "данные.txt" if kind == "folder" else real
        assert content.read_bytes() == b"person", "цель ссылки тронута"
    finally:
        # Ссылка внутри временного корня не даёт сценарию запуска его убрать.
        for path in list(tmp_path.iterdir()):
            _remove_link(path)


def test_replace_keeps_exact_name_for_paths_outside_bmp(tmp_path):
    for target in non_bmp_targets(tmp_path):
        target.parent.mkdir()
        for attempt in range(3):
            source = target.parent / f".graphics-{attempt}"
            content = f'{{"attempt": {attempt}}}'.encode()
            source.write_bytes(content)
            state_file.replace(source, target)
            names = sorted(path.name for path in target.parent.iterdir())
            assert names == ["graphics.json"], (str(target), [name.encode("unicode_escape") for name in names])
            assert state_file.read_bytes(target) == content
