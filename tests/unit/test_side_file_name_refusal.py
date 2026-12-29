"""Отказ диска при выборе имени — понятная ошибка или предупреждение, а не сырой OSError.

Выбор имени (`utils/filename.resolve_output_path`) сам спрашивает диск:
занято ли имя. Система может ответить отказом на сам вопрос — на Linux
`stat` слишком длинного имени бросает `ENAMETOOLONG` (зашифрованная
домашняя папка Ubuntu принимает только 143 байта), а `Path.exists()` в
Python 3.12 такую ошибку не глотает. Отказ на выборе имени должен
обходиться так же, как отказ на самой записи:

* имя главного файла при «Спросить» и «Пропустить» проверяется до
  скачивания — отказ называется `output_error` сразу, понятными словами;
* имя субтитров, обложки и описания выбирается, когда ролик уже сохранён, —
  теряется только побочный файл, а человек получает предупреждение.

Подменён уровень `os` и `io`, а не `resolve_output_path`: бросить отказ
или ответить «файла нет» решает настоящий `pathlib`, как и у человека.
"""

from __future__ import annotations

import errno
import functools
import io
import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path, PurePath

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.core.models import DownloadOptions, DownloadTask, MediaInfo
from mediadl.downloader.download_worker import DownloadWorker
from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.downloader.format_selector import Selection
from mediadl.utils.filename import ConflictPolicy

# Предел имени eCryptfs — свойство файловой системы, а не приложения.
ECRYPTFS_NAME_BYTES = 143

# Название, основа которого после пределов приложения длиннее 143 байт.
LONG_TITLE = "Очень длинное название ролика про путешествие по России " * 3

WORKER_LOG = "mediadl.downloader.download_worker"


@pytest.fixture(autouse=True)
def application():
    QCoreApplication.instance() or QCoreApplication([])


def too_long(path: str) -> OSError:
    """Отказ Linux на слишком длинное имя: errno `ENAMETOOLONG`."""
    return OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), path)


def denied(path: str) -> OSError:
    return PermissionError(errno.EACCES, os.strerror(errno.EACCES), path)


@pytest.fixture
def refusing_disk(monkeypatch) -> Callable[[Callable[[str], bool], Callable[[str], OSError]], None]:
    """Диск, который отвергает обращения к путям по признаку.

    Отвергается любое обращение к такому пути — `stat`, открытие, перенос,
    удаление: система отказывает имени, а не одной операции.
    """

    def install(refused: Callable[[str], bool], make_error: Callable[[str], OSError]) -> None:
        def check(value) -> None:
            if isinstance(value, (str, os.PathLike)):
                text = os.fspath(value)
                if isinstance(text, str) and refused(text):
                    raise make_error(text)

        def guard(original, checked: int):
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


def named(folder: Path, *names: str) -> Callable[[str], bool]:
    """Признак: файл с одним из этих имён в этой папке."""
    return lambda path: PurePath(path).parent == PurePath(folder) and PurePath(path).name in names


def longer_than(folder: Path, limit: int) -> Callable[[str], bool]:
    """Признак системы, которая в этой папке не принимает имена длиннее ``limit`` байт."""
    return lambda path: (
        PurePath(path).parent == PurePath(folder)
        and len(PurePath(path).name.encode("utf-8")) > limit
    )


def make_worker(folder: Path, settings, **options) -> DownloadWorker:
    task = DownloadTask(
        url="https://youtu.be/abc",
        options=DownloadOptions(output_directory=str(folder), **options),
    )
    return DownloadWorker(task, settings, None, None, None)


def heard(worker: DownloadWorker) -> list[str]:
    """Предупреждения, которые дошли бы до карточки задачи."""
    said: list[str] = []
    worker.signals.warning.connect(lambda _task, text: said.append(text))
    return said


class TestTheMainNameIsCheckedBeforeDownloading:
    """«Спросить» и «Пропустить» проверяют имя главного файла до скачивания."""

    @pytest.mark.parametrize("policy", [ConflictPolicy.ASK, ConflictPolicy.SKIP])
    def test_a_refused_long_name_is_named_before_downloading(
        self, tmp_path, settings, refusing_disk, policy
    ):
        """Ключевое требование: отказ системы на проверке имени — «Слишком длинное имя».

        Путь человека: домашняя папка на eCryptfs, настройка «Спросить»,
        ролик с длинным русским названием. Проверка «занято ли имя» получает
        `ENAMETOOLONG`, и наружу из воркера летел сырой `OSError` — человек
        видел «Не удалось выполнить операцию» вместо настоящей причины.
        """
        folder = tmp_path / "Загрузки"
        worker = make_worker(folder, settings, conflict_policy=policy)
        info = MediaInfo(id="abc", title=LONG_TITLE, url="https://youtu.be/abc")
        selection = Selection()
        stem, extension = worker._main_name(info, selection)
        name = f"{stem}.{extension}"
        assert len(name.encode("utf-8")) > ECRYPTFS_NAME_BYTES, (
            f"имя {len(name.encode('utf-8'))} байт: система бы его приняла, проверка ни о чём"
        )
        asked: list[str] = []
        worker.signals.conflict.connect(lambda _task, shown: asked.append(shown))
        refusing_disk(longer_than(folder, ECRYPTFS_NAME_BYTES), too_long)

        try:
            worker._settle_conflict(info, selection)
        except DownloadError as error:
            refusal = error
        except OSError as raw:
            pytest.fail(f"из проверки имени вылетел сырой {raw!r}")
        else:
            pytest.fail("система отвергла имя, а воркер пошёл качать")

        assert refusal.code == ErrorCode.NAME_TOO_LONG
        assert refusal.url == "https://youtu.be/abc"
        assert asked == [], "человека спросили о совпадении имени, которого система не принимает"

    def test_a_denied_check_is_named_as_no_access(self, tmp_path, settings, refusing_disk):
        """Отказ в доступе на проверке имени — «Нет прав на запись», тоже до скачивания."""
        folder = tmp_path / "Загрузки"
        worker = make_worker(folder, settings, conflict_policy=ConflictPolicy.ASK)
        info = MediaInfo(id="abc", title="Ролик", url="https://youtu.be/abc")
        refusing_disk(named(folder, "Ролик.mp4"), denied)

        try:
            worker._settle_conflict(info, Selection())
        except DownloadError as error:
            refusal = error
        except OSError as raw:
            pytest.fail(f"из проверки имени вылетел сырой {raw!r}")
        else:
            pytest.fail("система отказала в доступе, а воркер пошёл качать")

        assert refusal.code == ErrorCode.NO_WRITE_ACCESS


@pytest.fixture
def saved_video(tmp_path) -> Path:
    """Ролик уже лежит в папке человека — дальше только побочные файлы."""
    folder = tmp_path / "Загрузки"
    folder.mkdir()
    main = folder / "Ролик.mp4"
    main.write_bytes(b"video")
    return main


@pytest.fixture
def task_dir(tmp_path) -> Path:
    folder = tmp_path / "задача"
    folder.mkdir()
    return folder


class TestSubtitlesSurviveARefusedName:
    def test_one_refused_name_loses_only_those_subtitles(
        self, settings, saved_video, task_dir, refusing_disk, caplog
    ):
        """Ключевое требование: отказ на имени одних субтитров — предупреждение, а не провал.

        Путь человека: ролик уже сохранён, субтитры ru и en ложатся рядом.
        Система отвергает имя русских. Задача обязана закончиться с
        роликом и английскими субтитрами и сказать, что русских нет. Пока
        выбор имени стоял вне защиты, сырой `OSError` ронял задачу целиком —
        при уже сохранённом ролике — и английские не сохранялись вовсе.
        """
        folder = saved_video.parent
        worker = make_worker(folder, settings)
        worker._temp_dir = task_dir
        russian = task_dir / "media.ru.srt"
        english = task_dir / "media.en.srt"
        russian.write_text("Русские", encoding="utf-8")
        english.write_text("English", encoding="utf-8")
        warnings = heard(worker)
        refusing_disk(named(folder, "Ролик.ru.srt"), too_long)

        with caplog.at_level(logging.WARNING, logger=WORKER_LOG):
            try:
                moved = worker._move_extras([russian, english], saved_video)
            except OSError as raw:
                pytest.fail(f"отказ на имени субтитров уронил задачу: сырой {raw!r}")

        assert [path.name for path in moved] == ["Ролик.en.srt"]
        assert moved[0].read_text(encoding="utf-8") == "English"
        assert warnings == ["Не удалось сохранить субтитры рядом с файлом"]
        assert any(
            "субтитры" in record.getMessage() and record.levelno == logging.WARNING
            for record in caplog.records
        ), "в журнале нет строки о потерянных субтитрах"
        assert saved_video.read_bytes() == b"video"


class TestCoverAndDescriptionSurviveARefusedName:
    """Обложка и описание: отказ на имени одного не трогает другое."""

    @staticmethod
    def worker_with_both(folder: Path, settings, task_dir: Path, monkeypatch) -> DownloadWorker:
        worker = make_worker(folder, settings, write_thumbnail=True, write_description=True)
        worker._temp_dir = task_dir
        cover = task_dir / "incoming.jpg"
        cover.write_bytes(b"COVER")
        monkeypatch.setattr(worker, "_download_thumbnail", lambda _info: cover)
        return worker

    @staticmethod
    def info() -> MediaInfo:
        return MediaInfo(
            id="abc", title="Ролик", url="https://youtu.be/abc", description="ОПИСАНИЕ"
        )

    def test_a_refused_cover_name_keeps_the_description(
        self, settings, saved_video, task_dir, refusing_disk, monkeypatch, caplog
    ):
        """Ключевое требование: отказ на имени обложки — предупреждение, описание сохраняется."""
        folder = saved_video.parent
        worker = self.worker_with_both(folder, settings, task_dir, monkeypatch)
        warnings = heard(worker)
        refusing_disk(named(folder, "Ролик.jpg"), too_long)

        with caplog.at_level(logging.WARNING, logger=WORKER_LOG):
            try:
                saved = worker._save_side_files(self.info(), saved_video)
            except OSError as raw:
                pytest.fail(f"отказ на имени обложки уронил задачу: сырой {raw!r}")

        assert [path.name for path in saved] == ["Ролик.txt"]
        assert saved[0].read_text(encoding="utf-8") == "ОПИСАНИЕ"
        assert warnings == ["Не удалось сохранить обложку рядом с файлом"]
        assert any("обложку" in record.getMessage() for record in caplog.records), (
            "в журнале нет строки о потерянной обложке"
        )

    def test_a_refused_description_name_keeps_the_cover(
        self, settings, saved_video, task_dir, refusing_disk, monkeypatch, caplog
    ):
        """Ключевое требование: отказ на имени описания — предупреждение, обложка сохраняется."""
        folder = saved_video.parent
        worker = self.worker_with_both(folder, settings, task_dir, monkeypatch)
        warnings = heard(worker)
        refusing_disk(named(folder, "Ролик.txt"), too_long)

        with caplog.at_level(logging.WARNING, logger=WORKER_LOG):
            try:
                saved = worker._save_side_files(self.info(), saved_video)
            except OSError as raw:
                pytest.fail(f"отказ на имени описания уронил задачу: сырой {raw!r}")

        assert [path.name for path in saved] == ["Ролик.jpg"]
        assert saved[0].read_bytes() == b"COVER"
        assert warnings == ["Не удалось сохранить описание рядом с файлом"]
        assert any("описание" in record.getMessage() for record in caplog.records), (
            "в журнале нет строки о потерянном описании"
        )
