"""Слишком длинное имя или путь — своя причина, а не «Нет прав на запись».

Имя, которое наши пределы пропустили, система всё равно может отвергнуть:
зашифрованная домашняя папка Ubuntu (eCryptfs) принимает 143 байта, сетевые
и FUSE-диски — свои пределы, а путь на Windows упирается в MAX_PATH.

Как отвечает система:

* Linux — `OSError` с errno `ENAMETOOLONG` на любое обращение к имени,
  в том числе на `stat`: `Path.exists()` в Python 3.12 такую ошибку не
  глотает, а бросает;
* Windows — ошибка 206 `ERROR_FILENAME_EXCED_RANGE`. Python переводит её в
  errno `ENOENT` и отдаёт `FileNotFoundError` — тем же видом, что и
  пропавшую папку; различает их только `winerror`.

Отказ называет `downloader/exceptions.output_error` — единственное место
для отказов при записи в папку человека.
"""

from __future__ import annotations

import errno
import functools
import io
import os
import shutil
from pathlib import PurePath

import pytest

# Код Windows ERROR_FILENAME_EXCED_RANGE и ERROR_PATH_NOT_FOUND — свойства
# системы, а не приложения, поэтому записаны здесь.
WINDOWS_FILENAME_EXCED_RANGE = 206
WINDOWS_PATH_NOT_FOUND = 3

# Предел имени eCryptfs — короче нашего: имя, которое приложение считает
# годным, такая система отвергает.
ECRYPTFS_NAME_BYTES = 143

NAME_TOO_LONG = "name_too_long"

# Название, основа которого после наших пределов длиннее 143 байт.
LONG_STEM = "Очень длинное название ролика про путешествие по России " * 3


def utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def linux_too_long(path: str) -> OSError:
    """Отказ Linux: errno `ENAMETOOLONG`."""
    return OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), path)


def _windows_error(path: str, message: str, winerror: int, number: int) -> OSError:
    """Отказ Windows с кодом ``winerror`` — таким, каким его отдаёт Python.

    На Windows объект строит сам конструктор: errno берётся из winerror,
    класс — из errno. Под Linux конструктор winerror молча отбрасывает,
    поэтому объект тех же свойств собирается руками — правило разбора
    проверяется и там.
    """
    error = OSError(None, message, path, winerror)
    if getattr(error, "winerror", None) == winerror:
        assert error.errno == number, f"Python перевёл winerror {winerror} в errno {error.errno}"
        return error
    error = OSError(number, message, path)
    error.winerror = winerror
    return error


def windows_too_long(path: str) -> OSError:
    """Отказ Windows: ошибка 206, для Python — `FileNotFoundError` с errno ENOENT."""
    error = _windows_error(
        path, "The filename or extension is too long", WINDOWS_FILENAME_EXCED_RANGE, errno.ENOENT
    )
    assert isinstance(error, FileNotFoundError)
    return error


def vanished_folder(path: str) -> OSError:
    """Пропавшая папка (вынутая флешка): на Windows — ошибка 3, на Linux — ENOENT."""
    if os.name == "nt":
        return _windows_error(
            path, "The system cannot find the path specified", WINDOWS_PATH_NOT_FOUND, errno.ENOENT
        )
    return FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), path)


def permission_denied(path: str) -> OSError:
    return PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)


def no_space(path: str) -> OSError:
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), path)


LONG_NAME_REFUSALS = {"linux-ENAMETOOLONG": linux_too_long, "windows-206": windows_too_long}


def longer_than(limit: int):
    """Признак системы с пределом имени ``limit`` байт UTF-8."""
    return lambda path: utf8_size(PurePath(path).name) > limit


def inside(folder):
    """Признак папки, в которой нельзя трогать файлы."""
    return lambda path: PurePath(path).parent == PurePath(folder)


@pytest.fixture
def refusing_system(monkeypatch):
    """Файловая система, которая отвергает пути по признаку.

    Подменён уровень `os`, `io` и `shutil`, а не методы `Path`: что делать
    с отказом — бросить его или ответить «файла нет» — решает настоящий
    `pathlib`. Так и ведёт себя система: `exists()` бросает ENAMETOOLONG и
    EACCES, а ошибку 206 (errno ENOENT) глотает и отвечает «нет»;
    `unlink(missing_ok=True)` глотает её же.
    """

    def install(refused, make_error):
        def check(value):
            if isinstance(value, (str, os.PathLike)):
                text = os.fspath(value)
                if isinstance(text, str) and refused(text):
                    raise make_error(text)

        def guard(original, checked):
            @functools.wraps(original)
            def guarded(*args, **kwargs):
                for argument in args[:checked]:
                    check(argument)
                return original(*args, **kwargs)
            return guarded

        for module, name, checked in (
            (os, "stat", 1), (os, "lstat", 1), (os, "mkdir", 1),
            (os, "unlink", 1), (os, "remove", 1),
            (os, "replace", 2), (os, "rename", 2),
            (io, "open", 1), (shutil, "copy2", 2),
        ):
            monkeypatch.setattr(module, name, guard(getattr(module, name), checked))

    return install


def make_worker(settings, folder):
    from mediadl.core.models import DownloadOptions, DownloadTask
    from mediadl.downloader.download_worker import DownloadWorker

    task = DownloadTask(url="https://youtu.be/abc", options=DownloadOptions(output_directory=str(folder)))
    return DownloadWorker(task, settings, None, None, None)


@pytest.fixture
def worker(tmp_path, settings):
    made = make_worker(settings, tmp_path / "Загрузки")
    made._temp_dir = tmp_path / "задача"
    made._temp_dir.mkdir()
    return made


@pytest.fixture
def source(worker):
    path = worker._temp_dir / "media.mp4"
    path.write_bytes(b"video")
    return path


def place(worker, source, stem):
    """Положить скачанное в папку человека и вернуть отказ, который он увидит."""
    from mediadl.downloader.exceptions import DownloadError

    try:
        saved = worker._place_file(source, stem, "mp4")
    except DownloadError as error:
        return error
    except OSError as raw:
        pytest.fail(
            f"из _place_file вылетел сырой {raw!r}: человек увидит «Не удалось выполнить операцию»"
        )
    pytest.fail(f"файл сохранён, хотя система отвергла имя: {saved}")


def test_a_long_name_has_its_own_catalog_entry():
    """Ключевое требование: у «слишком длинного имени или пути» свой код и своя запись в каталоге.

    Человек должен прочесть, что дело в длине имени или пути, и совет про
    неё — а не «Нет прав на запись» с советом выбрать другую папку и не
    «Папка загрузок недоступна» с советом проверить флешку. Без записи в
    `_CATALOG` код показал бы «Не удалось выполнить операцию». Причина:
    в `ErrorCode` такого кода нет (exceptions.py:19).
    """
    from mediadl.downloader.exceptions import ErrorCode, error_info

    code = ErrorCode.NAME_TOO_LONG

    assert code.value == NAME_TOO_LONG
    info = error_info(code)
    assert info.code is code, "записи в _CATALOG нет: человек увидит «Не удалось выполнить операцию»"
    assert info.title
    assert info.message
    assert info.hint
    for other in (ErrorCode.NO_WRITE_ACCESS, ErrorCode.OUTPUT_DIR_MISSING, ErrorCode.UNKNOWN):
        assert info.title != error_info(other).title, f"заголовок как у {other.value}"
        assert info.hint != error_info(other).hint, f"подсказка как у {other.value}"


@pytest.mark.parametrize("kind", list(LONG_NAME_REFUSALS))
def test_publish_refused_for_a_long_name(kind, worker, source):
    """Ключевое требование: система отвергла имя при публикации — человек читает «слишком длинное имя».

    Путь человека: ролик скачан, на «Сохранении» система отвергает имя
    как слишком длинное. Сейчас он видит «Нет прав на запись» (Linux) или
    «Папка загрузок недоступна» (Windows) и меняет папку, хотя дело в
    длине. Причина: `_place_file` (download_worker.py:1058) отдаёт отказ
    в `output_error` (exceptions.py:359), а та длины не различает: errno
    ENAMETOOLONG уходит в «нет прав» по умолчанию, ошибка 206 — это
    `FileNotFoundError`, то есть «папки нет».

    Соседи остаются собой: пропавшая папка — тот же errno ENOENT, но без
    winerror 206; нет прав и нет места — как раньше.
    """
    refusal = LONG_NAME_REFUSALS[kind]

    def refuse_long_name(_source, target):
        raise refusal(str(target))

    worker._publish_file = refuse_long_name
    error = place(worker, source, "Ролик")

    assert error.code.value == NAME_TOO_LONG, f"человек видит «{error.title}» ({error.code.value})"

    for neighbour, expected in (
        (vanished_folder, "output_dir_missing"),
        (permission_denied, "no_write_access"),
        (no_space, "no_space"),
    ):
        def refuse(_source, target, neighbour=neighbour):
            raise neighbour(str(target))

        worker._publish_file = refuse
        seen = place(worker, source, "Ролик").code.value
        assert seen == expected, f"{neighbour.__name__}: {seen} вместо {expected}"


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("linux-ENAMETOOLONG", NAME_TOO_LONG), ("windows-206", NAME_TOO_LONG), ("нет-прав", "no_write_access")],
)
def test_busy_check_refused_gives_a_named_error(kind, expected, worker, source, refusing_system):
    """Ключевое требование: отказ уже при проверке, занято ли имя, — тоже `DownloadError`, а не сырой `OSError`.

    Путь человека: ролик скачан, система не принимает его имя. Прежде
    публикации `_place_file` спрашивает, занято ли имя, — `exists()` в
    `resolve_output_path` (filename.py:296). На Linux она бросает
    ENAMETOOLONG (и EACCES в папке, где нельзя смотреть файлы), а вызов
    стоит вне `try` (download_worker.py:1046): сырой `OSError` улетает из
    `_place_file`, и человек видит «Не удалось выполнить операцию». Ошибку
    206 на Windows `exists()` глотает — её ловит публикация, и это тоже
    должно стать «слишком длинным именем».
    """
    from mediadl.utils.filename import sanitize_filename

    folder = worker._output_dir()
    refusal, refused = {
        "linux-ENAMETOOLONG": (linux_too_long, longer_than(ECRYPTFS_NAME_BYTES)),
        "windows-206": (windows_too_long, longer_than(ECRYPTFS_NAME_BYTES)),
        "нет-прав": (permission_denied, inside(folder)),
    }[kind]
    assert utf8_size(f"{sanitize_filename(LONG_STEM)}.mp4") > ECRYPTFS_NAME_BYTES, (
        "имя должно быть длиннее предела системы"
    )
    refusing_system(refused, refusal)

    error = place(worker, source, LONG_STEM)

    assert error.code.value == expected, f"человек видит «{error.title}» ({error.code.value})"
    assert source.exists(), "скачанное пропало из каталога задачи — «Повторить» качало бы заново"


@pytest.mark.parametrize("kind", list(LONG_NAME_REFUSALS))
def test_a_download_folder_with_a_too_long_name_is_named(kind, tmp_path, settings, refusing_system):
    """Ключевое требование: слишком длинный путь самой папки загрузок — тоже «слишком длинное имя».

    Путь человека: выбрал папку загрузок, которую система создать не
    может, потому что путь слишком длинный. Проверка папки до скачивания
    (`_ensure_output_dir`, download_worker.py:395) сейчас называет это
    «Папка загрузок недоступна» и советует проверить флешку. Причина:
    `output_error` (exceptions.py:359) длины не различает и отдаёт
    `when_unknown`.
    """
    from mediadl.downloader.exceptions import DownloadError

    folder = tmp_path / ("Очень длинное название папки для загрузок " * 4).strip()
    worker = make_worker(settings, folder)
    refusing_system(longer_than(ECRYPTFS_NAME_BYTES), LONG_NAME_REFUSALS[kind])

    with pytest.raises(DownloadError) as caught:
        worker._ensure_output_dir()

    error = caught.value
    assert error.code.value == NAME_TOO_LONG, f"человек видит «{error.title}» ({error.code.value})"
