"""Где `paths.find_library` ищет проигрыватель, если своей копии нет.

Своя копия (`paths._candidate_binary_dirs`: обновлённая в каталоге данных,
поставочная рядом с программой или в `vendor-linux/`) всегда сильнее
системной. Если своей нет, библиотеку ищут там же, где её нашла бы сама
система:

* Windows — по `PATH`, как загрузчик DLL;
* Linux — по `LD_LIBRARY_PATH` и системным каталогам, куда кладёт libmpv
  пакет дистрибутива. `PATH` загрузчик Linux для библиотек не смотрит, и
  найденное там приложение загрузить всё равно не смогло бы.

Платформа изображается подстановкой `sys.platform` — так продукт её и
узнаёт; поэтому проверки идут и на Windows, и на Linux. Имя библиотеки
выдуманное: в системных каталогах настоящей машины его заведомо нет.
"""

from __future__ import annotations

import os
import sys
import sysconfig
from pathlib import Path

import pytest

from mediadl.utils import paths

LIBRARY = "libmda-проба.so.7"

ON_LINUX = sys.platform.startswith("linux")


@pytest.fixture
def machine(tmp_path: Path, monkeypatch) -> Path:
    """Запуск из исходников: пустая рабочая копия, пустые `PATH` и `LD_LIBRARY_PATH`."""
    root = tmp_path / "рабочая копия"
    root.mkdir()
    monkeypatch.setattr(paths, "project_root", lambda: root)
    monkeypatch.delattr(sys, "frozen", raising=False)
    empty = tmp_path / "пусто"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    return root


def place(folder: Path, name: str = LIBRARY) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    library = folder / name
    library.write_bytes(b"\x7fELF library")
    return library.resolve()


def on_path(monkeypatch, variable: str, *folders: Path) -> None:
    monkeypatch.setenv(variable, os.pathsep.join(str(folder) for folder in folders))


class TestLinuxLooksWhereTheLoaderLooks:
    def test_ld_library_path_is_searched(self, machine, tmp_path, monkeypatch):
        """Ключевое требование: на Linux библиотека находится по `LD_LIBRARY_PATH`.

        Так её кладут, когда libmpv собран не пакетом: загрузчик её найдёт,
        а приложение, искавшее только по `PATH`, говорило «проигрывателя нет».
        """
        monkeypatch.setattr(sys, "platform", "linux")
        library = place(tmp_path / "свои библиотеки")
        on_path(monkeypatch, "LD_LIBRARY_PATH", tmp_path / "нет такого", library.parent)

        assert paths.find_library(LIBRARY) == library

    def test_path_is_not_searched(self, machine, tmp_path, monkeypatch):
        """Ключевое требование: на Linux `PATH` для библиотек не просматривается.

        Найденную там библиотеку загрузчик Linux не возьмёт: приложение
        сочло бы проигрыватель установленным, а он бы не загрузился.
        """
        monkeypatch.setattr(sys, "platform", "linux")
        library = place(tmp_path / "программы")
        on_path(monkeypatch, "PATH", library.parent)

        assert paths.find_library(LIBRARY) is None

    def test_system_folders_follow_ld_library_path(self, machine, tmp_path, monkeypatch):
        """Ключевое требование: после `LD_LIBRARY_PATH` — каталоги архитектуры и общие.

        Пакет Debian и Ubuntu кладёт libmpv в `/usr/lib/<архитектура>`, а не
        в `/usr/lib`. `PATH` в этом списке нет вовсе.
        """
        monkeypatch.setattr(sys, "platform", "linux")
        own = tmp_path / "свои библиотеки"
        on_path(monkeypatch, "LD_LIBRARY_PATH", own)
        on_path(monkeypatch, "PATH", tmp_path / "программы")
        real = sysconfig.get_config_var
        monkeypatch.setattr(
            sysconfig, "get_config_var",
            lambda name: "проба-linux-gnu" if name == "MULTIARCH" else real(name),
        )

        found = paths._system_library_dirs()

        assert found[0] == own, f"первым ищется {found[0]}, а не LD_LIBRARY_PATH"
        assert Path("/usr/lib") / "проба-linux-gnu" in found
        assert Path("/usr/local/lib") / "проба-linux-gnu" in found
        assert found.index(Path("/usr/lib") / "проба-linux-gnu") < found.index(Path("/usr/lib"))
        assert tmp_path / "программы" not in found, "на Linux в список попал PATH"

    @pytest.mark.skipif(not ON_LINUX, reason="настоящий пакет libmpv есть только у Linux")
    def test_the_distribution_libmpv_is_found(self, machine, monkeypatch):
        """Ключевое требование: без своей копии берётся libmpv из пакета дистрибутива.

        Путь человека: запуск из исходников на Debian с установленным
        `libmpv2`, своей сборки в `vendor-linux/` нет. Раньше «Плеер»
        говорил «проигрывателя нет» при установленном пакете.
        """
        multiarch = sysconfig.get_config_var("MULTIARCH")
        candidates = (
            [Path("/usr/local/lib") / multiarch / "libmpv.so.2", Path("/usr/lib") / multiarch / "libmpv.so.2"]
            if multiarch else []
        )
        present = [candidate for candidate in candidates if candidate.is_file()]
        if not present:
            pytest.skip("в системе нет пакета libmpv в каталоге архитектуры")

        assert paths.find_library("libmpv.so.2") == present[0].resolve()


class TestWindowsLooksAlongPath:
    def test_path_is_searched(self, machine, tmp_path, monkeypatch):
        """Ключевое требование: на Windows библиотека находится по `PATH`, как у загрузчика DLL."""
        monkeypatch.setattr(sys, "platform", "win32")
        library = place(tmp_path / "программы")
        on_path(monkeypatch, "PATH", tmp_path / "нет такого", library.parent)

        assert paths.find_library(LIBRARY) == library


class TestOwnCopyComesFirst:
    @pytest.mark.parametrize(
        ("platform", "vendor", "variable"),
        [("linux", "vendor-linux", "LD_LIBRARY_PATH"), ("win32", "vendor", "PATH")],
    )
    def test_own_copy_beats_the_system_one(self, machine, tmp_path, monkeypatch, platform, vendor, variable):
        """Ключевое требование: своя копия сильнее системной.

        Своя — та, что прошла проверку годности и закреплена описью.
        Системная может оказаться любой версии, и с ней приложение упало бы
        на первом ролике.
        """
        monkeypatch.setattr(sys, "platform", platform)
        own = place(machine / vendor / "mpv")
        system = place(tmp_path / "системные")
        on_path(monkeypatch, variable, system.parent)

        assert paths.find_library(LIBRARY) == own

    def test_updated_copy_beats_everything(self, machine, tmp_path, monkeypatch):
        """Сторож: обновлённая копия в каталоге данных сильнее и поставочной, и системной."""
        monkeypatch.setattr(sys, "platform", "linux")
        place(machine / "vendor-linux" / "mpv")
        updated = place(paths.updates_bin_dir())
        system = place(tmp_path / "системные")
        on_path(monkeypatch, "LD_LIBRARY_PATH", system.parent)

        assert paths.find_library(LIBRARY) == updated
