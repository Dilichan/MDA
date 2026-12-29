"""Распаковка компонентов: tar.xz для Linux и zip после выноса общих частей.

Linux-сборки FFmpeg приходят архивом tar.xz (`packaging/components.json`,
раздел «linux»), и распаковывает его тот же `component_update._unpack`,
которым приложение обновляет компоненты у человека. Архив — чужой файл из
сети, а достанутое потом запускается. Поэтому требования те же, что у zip:

* нужные файлы достаются по имени из любых вложенных каталогов, лишние — нет;
* запись, ведущая за каталог (абсолютный путь, `..`), ссылка (символическая
  и жёсткая), устройство и канал отвергают архив целиком;
* число записей и распакованный объём ограничены — бомба не успевает
  развернуться;
* отказ — это `False` и строка в журнале, а не сырое исключение.

Плохая запись в проверках стоит **между** нужными файлами и с ненужным
именем: тогда архив можно отвергнуть только за неё саму. Отвергни разбор её
молча пропустить, все нужные файлы бы достались, и ответ был бы `True`.
"""

from __future__ import annotations

import io
import logging
import lzma
import os
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from mediadl.services import component_update as cu

LOGGER = "mediadl.services.component_update"

FFMPEG = os.urandom(4096)
FFPROBE = os.urandom(4096)

RELEASE = cu.Release(
    "ffmpeg", "9.0.2", "https://example.invalid/ffmpeg.tar.xz", "tar.xz", ("ffmpeg", "ffprobe")
)


@dataclass(frozen=True)
class Entry:
    """Запись архива: имя, вид, содержимое или цель ссылки."""

    name: str
    kind: bytes = tarfile.REGTYPE
    data: bytes = b""
    link: str = ""


def folder(name: str) -> Entry:
    return Entry(name, tarfile.DIRTYPE)


def regular(name: str, data: bytes) -> Entry:
    return Entry(name, tarfile.REGTYPE, data)


def build_tar_xz(path: Path, entries: list[Entry]) -> Path:
    """Собрать tar.xz ровно из этих записей — в этом порядке и с этими именами."""
    with tarfile.open(path, "w:xz") as pack:
        for entry in entries:
            info = tarfile.TarInfo(entry.name)
            info.type = entry.kind
            info.linkname = entry.link
            info.mode = 0o755
            info.size = len(entry.data)
            pack.addfile(info, io.BytesIO(entry.data) if entry.data else None)
    return path


# Так устроен архив BtbN: всё в каталоге сборки, программы — в bin/, рядом
# ffplay, документация и прочее, что нам не нужно.
HEAD = [
    folder("ffmpeg-n9.0.2-linux64-gpl-9.0"),
    folder("ffmpeg-n9.0.2-linux64-gpl-9.0/bin"),
    regular("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffmpeg", FFMPEG),
]
TAIL = [
    regular("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffprobe", FFPROBE),
    regular("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffplay", b"FFPLAY"),
    folder("ffmpeg-n9.0.2-linux64-gpl-9.0/doc"),
    regular("ffmpeg-n9.0.2-linux64-gpl-9.0/doc/ffmpeg.html", b"<html>"),
    regular("ffmpeg-n9.0.2-linux64-gpl-9.0/LICENSE.txt", b"GPL"),
]
GOOD = HEAD + TAIL


def unpack(archive: Path, into: Path, release: cu.Release = RELEASE) -> bool:
    """Распаковать и вернуть ответ. Сырое исключение — провал проверки.

    Наверх `_unpack` отвечает только «да» и «нет»: вылетевшее исключение
    прервало бы обновление всех компонентов разом, а в журнале осталось бы
    «Не удалось выполнить операцию».
    """
    try:
        return cu._unpack(archive, release, into)
    except Exception as raw:
        pytest.fail(f"распаковка выбросила сырое {raw!r}")


class TestWantedFilesComeOut:
    def test_wanted_files_are_taken_by_name_from_nested_folders(self, tmp_path):
        """Ключевое требование: ffmpeg и ffprobe достаются из `каталог/bin/` по имени.

        Каталог сборки в архиве меняется с каждой версией, поэтому искать
        по полному пути нельзя — только по имени файла.
        """
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", GOOD)
        into = tmp_path / "распаковано"

        assert unpack(archive, into) is True
        assert (into / "ffmpeg").read_bytes() == FFMPEG
        assert (into / "ffprobe").read_bytes() == FFPROBE

    def test_nothing_else_is_taken(self, tmp_path):
        """Ключевое требование: лишнее не достаётся — ни файлы, ни каталоги.

        ffplay, документация и лицензия нам не нужны, а каталог распаковки
        потом обходится поиском по имени.
        """
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", GOOD)
        into = tmp_path / "распаковано"

        unpack(archive, into)

        assert sorted(path.name for path in into.iterdir()) == ["ffmpeg", "ffprobe"]

    def test_a_missing_wanted_file_is_a_refusal(self, tmp_path, caplog):
        """Ключевое требование: нет ffprobe в архиве — `False`, а не половина компонента."""
        without = [entry for entry in GOOD if not entry.name.endswith("/ffprobe")]
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", without)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert unpack(archive, tmp_path / "распаковано") is False

        assert any("ffmpeg" in record.getMessage() for record in caplog.records), (
            "отказ распаковки не оставил строки в журнале"
        )


UNSAFE = {
    "абсолютный путь": regular("/opt/evil", b"EVIL"),
    "выход наверх": regular("ffmpeg-n9.0.2-linux64-gpl-9.0/../../evil", b"EVIL"),
    "диск Windows": regular("C:/evil", b"EVIL"),
    "символическая ссылка": Entry(
        "ffmpeg-n9.0.2-linux64-gpl-9.0/bin/evil", tarfile.SYMTYPE, link="/etc/passwd"
    ),
    "жёсткая ссылка": Entry(
        "ffmpeg-n9.0.2-linux64-gpl-9.0/bin/evil",
        tarfile.LNKTYPE,
        link="ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffmpeg",
    ),
    "символьное устройство": Entry("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/evil", tarfile.CHRTYPE),
    "блочное устройство": Entry("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/evil", tarfile.BLKTYPE),
    "канал": Entry("ffmpeg-n9.0.2-linux64-gpl-9.0/bin/evil", tarfile.FIFOTYPE),
}


class TestUnsafeEntriesRejectTheArchive:
    @pytest.mark.parametrize("kind", list(UNSAFE))
    def test_an_unsafe_entry_rejects_the_whole_archive(self, tmp_path, caplog, kind):
        """Ключевое требование: опасная запись отвергает архив целиком.

        Её имя здесь не из нужных, а нужные файлы в архиве все: молча
        пропусти разбор такую запись — архив прошёл бы. Ссылка и
        устройство в каталоге распаковки — это запись в чужой файл или
        чтение чужого устройства, если дальше кто-то пойдёт по ним.
        """
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", [*HEAD, UNSAFE[kind], *TAIL])
        into = tmp_path / "распаковка" / "сюда"

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert unpack(archive, into) is False

        assert not (tmp_path / "распаковка" / "evil").exists()
        assert not (into / "evil").exists()
        assert any("ffmpeg" in record.getMessage() for record in caplog.records), (
            "отказ распаковки не оставил строки в журнале"
        )


class TestBudgets:
    """Пределы считаются по ходу чтения — до того, как бомба развернётся."""

    def test_too_many_entries_reject_the_archive(self, tmp_path, monkeypatch):
        """Ключевое требование: записей больше предела — отказ, хотя нужное уже нашлось."""
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", GOOD)
        monkeypatch.setattr(cu, "MAX_ARCHIVE_ENTRIES", len(GOOD) - 1)

        assert unpack(archive, tmp_path / "распаковано") is False

    def test_exactly_the_limit_of_entries_is_allowed(self, tmp_path, monkeypatch):
        """Сторож границы: ровно предел записей — ещё можно."""
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", GOOD)
        monkeypatch.setattr(cu, "MAX_ARCHIVE_ENTRIES", len(GOOD))

        assert unpack(archive, tmp_path / "распаковано") is True

    def test_expanded_size_counts_every_entry(self, tmp_path, monkeypatch):
        """Ключевое требование: предел объёма — на весь архив, а не на каждый файл.

        Каждый файл здесь меньше предела, а вместе с ненужными — больше.
        Бомба из тысячи «небольших» файлов иначе развернулась бы целиком.
        """
        each = 1000
        entries = [
            regular("сборка/bin/ffmpeg", b"f" * each),
            regular("сборка/bin/ffprobe", b"p" * each),
            regular("сборка/лишнее-1", b"x" * each),
            regular("сборка/лишнее-2", b"y" * each),
        ]
        archive = build_tar_xz(tmp_path / "ffmpeg.tar.xz", entries)
        monkeypatch.setattr(cu, "MAX_UNPACKED_BYTES", each * len(entries) - 1)

        assert unpack(archive, tmp_path / "распаковано") is False

        monkeypatch.setattr(cu, "MAX_UNPACKED_BYTES", each * len(entries))

        assert unpack(archive, tmp_path / "ещё раз") is True, "сторож границы: ровно предел — можно"

    def test_one_huge_wanted_file_is_refused(self, tmp_path, monkeypatch):
        archive = build_tar_xz(
            tmp_path / "ffmpeg.tar.xz",
            [regular("b/ffmpeg", b"f" * 5000), regular("b/ffprobe", b"p")],
        )
        monkeypatch.setattr(cu, "MAX_UNPACKED_BYTES", 4096)

        assert unpack(archive, tmp_path / "распаковано") is False


def broken_archives(tmp_path: Path) -> dict[str, Path]:
    """Архивы, которые не читаются: оборванный, испорченный, вовсе не xz."""
    whole = build_tar_xz(tmp_path / "целый.tar.xz", GOOD).read_bytes()
    made = {}
    # Оборван посреди данных нужного файла: случайные байты не сжимаются,
    # и половина архива — это половина ffmpeg.
    made["оборванный"] = whole[: len(whole) // 2]
    middle = len(whole) // 2
    made["испорченный"] = whole[:middle] + bytes(b ^ 0xFF for b in whole[middle : middle + 64]) + whole[middle + 64 :]
    made["не xz вовсе"] = b"Not an archive at all. " * 64
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w") as pack:
        info = tarfile.TarInfo("b/ffmpeg")
        info.size = 4
        pack.addfile(info, io.BytesIO(b"FFMP"))
    made["tar без сжатия"] = plain.getvalue()
    made["пустой файл"] = b""
    paths = {}
    for name, data in made.items():
        path = tmp_path / f"{name}.tar.xz"
        path.write_bytes(data)
        paths[name] = path
    return paths


BROKEN = ["оборванный", "испорченный", "не xz вовсе", "tar без сжатия", "пустой файл"]


class TestBrokenArchivesAreRefusals:
    @pytest.mark.parametrize("kind", BROKEN)
    def test_a_broken_archive_is_false_not_an_exception(self, tmp_path, caplog, kind):
        """Ключевое требование: нечитаемый архив — `False` и строка в журнале.

        Сырое `LZMAError` или `ReadError` прервало бы обновление всех
        компонентов разом, а не одного.
        """
        archive = broken_archives(tmp_path)[kind]

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert unpack(archive, tmp_path / "распаковано") is False

        assert any("ffmpeg" in record.getMessage() for record in caplog.records), (
            "отказ распаковки не оставил строки в журнале"
        )

    def test_the_broken_fixtures_really_are_broken(self, tmp_path):
        """Сторож самой проверки: «испорченный» и «оборванный» правда не читаются целиком.

        Иначе проверка выше ловила бы не испорченный архив, а «нет нужного
        файла».
        """
        for kind in ("оборванный", "испорченный"):
            archive = broken_archives(tmp_path)[kind]
            with pytest.raises((tarfile.TarError, lzma.LZMAError, EOFError)):
                with tarfile.open(archive, "r|xz") as pack:
                    for member in pack:
                        stream = pack.extractfile(member)
                        if stream is not None:
                            stream.read()


ZIP_RELEASE = cu.Release("tool", "1", "https://example.invalid/tool.zip", "zip", ("tool.exe",))


class TestZipStillStaysInside:
    """Zip после выноса `_unsafe_entry` и `_copy_capped` — те же отказы, что и раньше."""

    @staticmethod
    def zip_with(path: Path, name: str) -> Path:
        with zipfile.ZipFile(path, "w") as pack:
            pack.writestr(zipfile.ZipInfo(name), b"TOOL")
        return path

    @pytest.mark.parametrize(
        "name",
        ["/abs/tool.exe", "C:/tool.exe", "../tool.exe", "dir/../../tool.exe", "dir\\..\\..\\tool.exe"],
    )
    def test_an_escaping_zip_entry_is_rejected(self, tmp_path, name):
        """Ключевое требование: абсолютный путь и `..` в zip отвергают архив.

        Имя записи — нужное, `tool.exe`: zip не проверяет, что всё
        нашлось, и без отказа такой файл достался бы как годный.
        """
        archive = self.zip_with(tmp_path / "tool.zip", name)

        assert unpack(archive, tmp_path / "распаковано", ZIP_RELEASE) is False
        assert not (tmp_path / "tool.exe").exists()

    def test_a_nested_zip_entry_is_taken(self, tmp_path):
        """Сторож: обычная вложенная запись по-прежнему достаётся."""
        archive = self.zip_with(tmp_path / "tool.zip", "dir/bin/tool.exe")
        into = tmp_path / "распаковано"

        assert unpack(archive, into, ZIP_RELEASE) is True
        assert (into / "tool.exe").read_bytes() == b"TOOL"
