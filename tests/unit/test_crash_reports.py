"""Тесты разбора падений из журнала Windows.

Разбор чужого формата ломается молча: при изменении вывода мы просто
перестанем видеть причину вылетов и не заметим этого.
"""

from __future__ import annotations

import pytest

from mediadl.services import crash_reports
from mediadl.services.crash_reports import CrashRecord, parse_events, recent_crashes

# Настоящее событие: обрезано до полей, которые мы читаем.
EVENT = """<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'>
<System><Provider Name='Application Error'/><EventID>1000</EventID>
<TimeCreated SystemTime='2026-08-11T20:17:15.0438015Z'/><Channel>Application</Channel>
</System><EventData>
<Data Name='AppName'>MDA.exe</Data>
<Data Name='AppVersion'>1.0.0.15</Data>
<Data Name='AppTimeStamp'>6a7b6174</Data>
<Data Name='ModuleName'>fps-mon64.dll</Data>
<Data Name='ModuleVersion'>6.0.0.5520</Data>
<Data Name='ModuleTimeStamp'>685956ac</Data>
<Data Name='ExceptionCode'>c0000005</Data>
<Data Name='FaultingOffset'>0000000000027823</Data>
<Data Name='ProcessId'>0xb048</Data>
<Data Name='ProcessCreationTime'>0x1dd29ce3eadc892</Data>
<Data Name='AppPath'>C:\\Programs\\MDA\\MDA.exe</Data>
<Data Name='ModulePath'>C:\\ProgramData\\FPSMonitor\\hooks\\fps-mon64.dll</Data>
</EventData></Event>"""


class TestParsing:
    def test_reads_the_fields_we_need(self):
        (record,) = parse_events(EVENT)

        assert record.application == "MDA.exe"
        assert record.version == "1.0.0.15"
        assert record.module == "fps-mon64.dll"
        assert record.code == "c0000005"
        assert record.module_path.endswith("fps-mon64.dll")

    def test_several_events_without_common_root(self):
        """wevtutil отдаёт события подряд, без объемлющего элемента."""
        assert len(parse_events(EVENT + EVENT + EVENT)) == 3

    def test_time_becomes_local_and_readable(self):
        (record,) = parse_events(EVENT)

        # Часовой пояс машины неизвестен, поэтому проверяем форму записи.
        assert record.moment.startswith("2026-08-1")
        assert len(record.moment) == len("2026-08-11 23:17:15")

    def test_seven_digit_fraction_does_not_break_time(self):
        """Windows пишет семь знаков после точки, разбор принимает шесть."""
        (record,) = parse_events(EVENT)
        assert "время неизвестно" not in record.moment

    def test_unnamed_data_read_by_order(self):
        """У старых записей имена полей не проставлены."""
        stripped = EVENT
        for name in ("AppName", "AppVersion", "AppTimeStamp", "ModuleName"):
            stripped = stripped.replace(f" Name='{name}'", "")

        (record,) = parse_events(stripped)
        assert record.application == "MDA.exe"
        assert record.module == "fps-mon64.dll"


class TestRubbishInput:
    def test_empty_gives_nothing(self):
        assert parse_events("") == []

    def test_broken_xml_does_not_raise(self):
        """Ключевое требование: диагностика не должна мешать запуску."""
        assert parse_events("<Event><unclosed>") == []

    def test_event_without_our_fields_is_skipped(self):
        other = (
            "<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'>"
            "<System><TimeCreated SystemTime='2026-08-11T20:17:15Z'/></System>"
            "<EventData><Data Name='Something'>значение</Data></EventData></Event>"
        )
        assert parse_events(other) == []


class TestBlame:
    def test_foreign_module_is_recognised(self):
        (record,) = parse_events(EVENT)
        assert record.blames_foreign_module

    def _record(self, module: str) -> CrashRecord:
        return CrashRecord(
            moment="", application="MDA.exe", version="1.0.0.18",
            module=module, code="c0000005", module_path="",
        )

    def test_our_own_modules_are_not_blamed(self):
        """Иначе в журнале появлялось бы обвинение чужих там, где виноваты мы."""
        for module in ("python312.dll", "Qt6Gui.dll", "pyside6.abi3.dll", "libmpv-2.dll"):
            assert not self._record(module).blames_foreign_module, module

    def test_crash_in_the_application_itself_is_not_foreign(self):
        assert not self._record("MDA.exe").blames_foreign_module

    def test_unknown_module_is_foreign(self):
        assert self._record("amdxx64.dll").blames_foreign_module


class TestSelection:
    """Отбор своих падений среди чужих."""

    def _crashes(self, xml: str, monkeypatch: pytest.MonkeyPatch) -> list[CrashRecord]:
        monkeypatch.setattr(crash_reports.sys, "platform", "win32")
        monkeypatch.setattr(crash_reports, "_query", lambda _hours: xml)
        return recent_crashes()

    def test_our_crash_is_taken(self, monkeypatch: pytest.MonkeyPatch):
        assert len(self._crashes(EVENT, monkeypatch)) == 1

    def test_similar_name_is_not_ours(self, monkeypatch: pytest.MonkeyPatch):
        """Короткое имя MDA входит в чужие: «AMDApplication.exe» содержит его.

        При отборе по вхождению в журнал попадали бы падения драйвера
        видеокарты, и разбирать пришлось бы чужие вылеты.
        """
        foreign = EVENT.replace(">MDA.exe<", ">AMDApplication.exe<")

        assert self._crashes(foreign, monkeypatch) == []
