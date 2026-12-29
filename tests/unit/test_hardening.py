"""Защита MDA от графических надстроек, внедряющихся в процесс."""

from __future__ import annotations

import sys

import pytest

from mediadl.app import application, hardening
from mediadl.services import graphics

# Список исключений FPS Monitor и сам FPS Monitor есть только в Windows:
# вне её модуль отвечает «не нужна» раньше, чем прочтёт список (см.
# TestOutsideWindows). Проверять разбор списка там не на чем.
WINDOWS_ONLY = pytest.mark.skipif(
    sys.platform != "win32",
    reason="FPS Monitor и его список исключений существуют только в Windows",
)


@pytest.fixture(autouse=True)
def restore_hardening_state():
    policy = hardening._result
    result = hardening._fps_monitor_result
    software = hardening._software_graphics_required
    yield
    hardening._result = policy
    hardening._fps_monitor_result = result
    hardening._software_graphics_required = software


def _prepare(monkeypatch, tmp_path, *, running: bool = False):
    blacklist = tmp_path / "FPSMonitor" / "blacklist.txt"
    monkeypatch.setattr(hardening, "_fps_monitor_blacklist_path", lambda: blacklist)
    monkeypatch.setattr(hardening, "_fps_monitor_running", lambda: running)
    hardening._software_graphics_required = False
    hardening._fps_monitor_result = "не проверен"
    return blacklist


class TestFpsMonitorExclusion:
    @WINDOWS_ONLY
    def test_adds_mda_to_the_native_blacklist(self, monkeypatch, tmp_path):
        blacklist = _prepare(monkeypatch, tmp_path)
        blacklist.parent.mkdir()
        blacklist.write_bytes("obs64.exe\r\n".encode("utf-16"))

        hardening._protect_from_fps_monitor()

        assert blacklist.read_bytes().decode("utf-16") == "obs64.exe\r\nmda.exe\r\n"
        assert not hardening.requires_software_graphics()

    @WINDOWS_ONLY
    def test_existing_entry_is_case_insensitive_and_not_duplicated(
        self, monkeypatch, tmp_path
    ):
        blacklist = _prepare(monkeypatch, tmp_path, running=True)
        blacklist.parent.mkdir()
        blacklist.write_bytes(b"OBS64.EXE\nMDA.EXE\n")

        hardening._protect_from_fps_monitor()

        assert blacklist.read_bytes() == b"OBS64.EXE\nMDA.EXE\n"
        assert hardening.requires_software_graphics()

    @WINDOWS_ONLY
    def test_active_monitor_uses_safe_graphics_during_first_exclusion(
        self, monkeypatch, tmp_path
    ):
        blacklist = _prepare(monkeypatch, tmp_path, running=True)
        blacklist.parent.mkdir()
        blacklist.write_bytes(b"obs64.exe")

        hardening._protect_from_fps_monitor()

        assert blacklist.read_bytes().endswith(b"\r\nmda.exe\r\n")
        assert hardening.requires_software_graphics()

    @WINDOWS_ONLY
    def test_active_monitor_without_writable_blacklist_uses_safe_graphics(
        self, monkeypatch, tmp_path
    ):
        blacklist = _prepare(monkeypatch, tmp_path, running=True)
        blacklist.parent.mkdir()
        blacklist.mkdir()

        hardening._protect_from_fps_monitor()

        assert hardening.requires_software_graphics()

    @WINDOWS_ONLY
    def test_broken_utf16_blacklist_cannot_break_application_start(
        self, monkeypatch, tmp_path
    ):
        blacklist = _prepare(monkeypatch, tmp_path, running=True)
        blacklist.parent.mkdir()
        blacklist.write_bytes(b"\xff\xfeA")

        hardening._protect_from_fps_monitor()

        assert hardening.requires_software_graphics()
        assert "недоступен" in hardening._fps_monitor_result

    def test_absent_monitor_does_not_change_rendering(self, monkeypatch, tmp_path):
        _prepare(monkeypatch, tmp_path, running=False)

        hardening._protect_from_fps_monitor()

        assert not hardening.requires_software_graphics()

    def test_process_policy_also_prepares_the_fps_monitor_exclusion(
        self, monkeypatch
    ):
        called: list[bool] = []
        monkeypatch.setattr(hardening, "_protect_from_fps_monitor", lambda: called.append(True))
        monkeypatch.setattr(hardening.sys, "platform", "linux")

        hardening.block_foreign_injections()

        assert called == [True]


class TestOutsideWindows:
    """Вне Windows защищаться не от чего: ни FPS Monitor, ни точек внедрения.

    Правило проекта: платформенный модуль сам отвечает «не умею» на чужой
    системе, а всё выше работает дальше без ветки «если Windows» у себя.
    """

    def test_protection_does_nothing_and_never_breaks_the_start(self, monkeypatch, tmp_path):
        """Ключевое требование: на Linux защита молча ничего не делает и запуск не падает.

        Что было бы иначе: на Linux нет ни `kernel32`, ни списка FPS Monitor.
        Попытка их тронуть роняла бы приложение до первого окна, а файл с
        таким именем, окажись он на диске, получил бы чужую строку.
        Безопасная отрисовка, оставшаяся от прежнего решения, сбрасывается:
        рисовать программно на Linux без причины нельзя.
        """
        blacklist = tmp_path / "FPSMonitor" / "blacklist.txt"
        blacklist.parent.mkdir()
        blacklist.write_bytes(b"obs64.exe\r\n")
        monkeypatch.setattr(hardening, "_fps_monitor_blacklist_path", lambda: blacklist)
        monkeypatch.setattr(hardening.sys, "platform", "linux")
        hardening._software_graphics_required = True

        assert hardening.block_foreign_injections() is False

        assert blacklist.read_bytes() == b"obs64.exe\r\n", "чужой список изменён"
        assert not hardening.requires_software_graphics()
        assert "вне Windows" in hardening.report()
        assert "вне Windows" in hardening._fps_monitor_result


def test_temporary_safe_graphics_is_not_saved_as_a_permanent_step(monkeypatch):
    """После выключения FPS Monitor приложение должно вернуться на видеокарту."""
    applied: list[str] = []
    remembered: list[str] = []
    monkeypatch.setattr(application.sys, "platform", "win32")
    monkeypatch.setattr(hardening, "requires_software_graphics", lambda: True)
    monkeypatch.setattr(graphics, "apply", applied.append)
    monkeypatch.setattr(graphics, "remember_attempt", remembered.append)
    monkeypatch.setattr(
        graphics,
        "choose",
        lambda: (_ for _ in ()).throw(AssertionError("D3D-пробу запускать нельзя")),
    )

    description = application.configure_graphics()

    assert applied == [graphics.SOFTWARE]
    assert remembered == []
    assert description.startswith("software (")
