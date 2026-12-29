"""Дочерние процессы запускаются одним способом — из utils/processes.

Флаг «без консольного окна» был записан в семи модулях тремя способами и
уже расходился по смыслу. Перенос на другую систему потребовал бы семи
правок, и одну пропустили бы молча.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

from mediadl.utils import processes

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "mediadl"


class TestWindowsFlags:
    @pytest.fixture(autouse=True)
    def only_on_windows(self):
        if sys.platform != "win32":
            pytest.skip("флаги Windows")

    def test_no_console_window(self):
        assert processes.quiet_kwargs()["creationflags"] == subprocess.CREATE_NO_WINDOW

    def test_low_priority_adds_the_class(self):
        flags = processes.quiet_kwargs(low_priority=True)["creationflags"]

        assert flags & subprocess.BELOW_NORMAL_PRIORITY_CLASS
        assert flags & subprocess.CREATE_NO_WINDOW

    def test_utf8_asks_the_child_to_speak_utf8(self):
        assert processes.quiet_kwargs(utf8=True)["env"]["PYTHONIOENCODING"] == "utf-8"
        assert "env" not in processes.quiet_kwargs()


def test_another_system_gets_no_windows_flags(monkeypatch):
    """Чужой Popen отвергает Windows-флаги как неизвестные — их там нет."""
    monkeypatch.setattr(processes.sys, "platform", "linux")

    assert "creationflags" not in processes.quiet_kwargs(low_priority=True)


class TestTheFlagLivesInOnePlace:
    def test_no_module_spells_it_itself(self):
        """Ключевое требование: флаг знает один модуль."""
        offenders = [
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if path.name != "processes.py"
            and re.search(r"CREATE_NO_WINDOW|creationflags=",
                          path.read_text(encoding="utf-8"))
        ]

        assert offenders == []

    def test_the_platform_list_names_existing_modules(self):
        """Список платформенных модулей — карта переноса; мёртвая запись в ней врёт."""
        tree = ast.parse((ROOT / "scripts" / "check_conventions.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "PLATFORM_MODULES"
                for target in node.targets
            ):
                listed = ast.literal_eval(node.value.args[0])  # type: ignore[attr-defined]
                break
        else:
            raise AssertionError("PLATFORM_MODULES не найден")

        missing = [name for name in listed if not (SRC / name).is_file()]

        assert missing == []
        assert "utils/processes.py" in listed
