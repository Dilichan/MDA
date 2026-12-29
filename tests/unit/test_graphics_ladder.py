"""Спуск по лестнице отрисовки: когда и почему.

Приложение рисует через Direct3D 11, а при неудаче спускается на OpenGL и
дальше на программную отрисовку. Раньше поводом был только запуск, не
доживший до первого кадра. Но драйвер роняет приложение и посреди работы:
у пользователя это было падение в amdxx64.dll на открытии системного окна
выбора цвета. Такое падение прежняя лестница не видела вовсе — приложение
исправно стартовало и падало снова.

Ложный спуск хуже отсутствия лестницы: исправная видеокарта простаивает, а
виноватого не найти. Поэтому одного падения мало, а одно и то же падение
из журнала Windows не должно считаться дважды.
"""

from __future__ import annotations

import json

import pytest

from mediadl.services import graphics


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Своё состояние отрисовки: настоящее трогать нельзя."""
    path = tmp_path / "graphics.json"
    monkeypatch.setattr(graphics, "_state_path", lambda: path)
    monkeypatch.setenv("MDA_GRAPHICS", "")
    return path


@pytest.fixture
def working_direct3d(monkeypatch):
    """Видеокарта исправна: устройство Direct3D 11 создаётся.

    Проба спрашивает настоящую машину. На Linux и в удалённом сеансе без
    видеокарты она отвечает «нет», и `choose` уходит на OpenGL ещё до счёта
    падений — проверка сравнивала бы железо, а не счёт. Счёт падений
    проверяется в том мире, где Direct3D работает, — ровно в том, где
    ложный спуск и стоит человеку видеокарты.
    """
    monkeypatch.setattr(graphics, "_probe_direct3d", lambda: True)


def written(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


class TestWhoIsBlamed:
    @pytest.mark.parametrize("module", [
        "amdxx64.dll", "nvoglv64.DLL", "igdumdim64.dll", "d3d11.dll", "vulkan-1.dll",
    ])
    def test_driver_modules_are_recognised(self, module):
        assert graphics.blames_driver(module)

    @pytest.mark.parametrize("module", ["python312.dll", "Qt6Quick.dll", "mpv-2.dll", ""])
    def test_our_own_modules_are_not(self, module):
        assert not graphics.blames_driver(module)


class TestCounting:
    def test_first_crash_only_counts(self, state, working_direct3d):
        graphics._write_state({}, graphics.DIRECT3D, 0)

        assert graphics.note_driver_crash("amdxx64.dll", "2026-08-18 04:40:08")
        assert written(state)["driver_failures"] == 1

        api, reason = graphics.choose()
        assert api == graphics.DIRECT3D, reason

    def test_the_same_crash_is_not_counted_twice(self, state):
        """Журнал Windows отдаёт сутки: одно падение видно много запусков.

        Без этого единственный сбой за вечер утащил бы отрисовку до
        программной за три запуска подряд.
        """
        graphics._write_state({}, graphics.DIRECT3D, 0)
        moment = "2026-08-18 04:40:08"

        assert graphics.note_driver_crash("amdxx64.dll", moment)
        assert not graphics.note_driver_crash("amdxx64.dll", moment)
        assert written(state)["driver_failures"] == 1

    def test_second_crash_steps_down(self, state):
        """Ключевое требование: два падения в драйвере меняют отрисовку."""
        graphics._write_state({}, graphics.DIRECT3D, 0)
        graphics.note_driver_crash("amdxx64.dll", "2026-08-18 04:40:08")
        graphics.note_driver_crash("amdxx64.dll", "2026-08-18 06:12:44")

        api, reason = graphics.choose()

        assert api == graphics.OPENGL
        assert "драйвер" in reason

    def test_after_the_step_the_count_starts_over(self, state):
        """У новой ступени свой драйвер: старые падения к ней не относятся."""
        graphics._write_state({}, graphics.DIRECT3D, 0)
        graphics.note_driver_crash("amdxx64.dll", "2026-08-18 04:40:08")
        graphics.note_driver_crash("amdxx64.dll", "2026-08-18 06:12:44")
        graphics.choose()

        assert written(state)["driver_failures"] == 0
        assert written(state)["api"] == graphics.OPENGL

    def test_a_working_frame_does_not_forgive_a_driver_crash(self, state):
        """Падение случилось посреди работы — кадр до него ничего не значит."""
        graphics._write_state({}, graphics.DIRECT3D, 0)
        graphics.note_driver_crash("amdxx64.dll", "2026-08-18 04:40:08")

        graphics.confirm_working()

        assert written(state)["driver_failures"] == 1

    def test_our_own_crash_changes_nothing(self, state):
        graphics._write_state({}, graphics.DIRECT3D, 0)

        assert not graphics.note_driver_crash("python312.dll", "2026-08-18 04:40:08")
        assert "driver_failures" not in written(state)


class TestAJournalIsReadEveryLaunch:
    """Windows отдаёт журнал за сутки, и приложение читает его каждый запуск."""

    def test_three_crashes_stay_three(self, state):
        """Ключевое требование: три падения за вечер — это три, а не девять.

        Сравнение с последним записанным падением ловило только повтор
        того же самого. Журнал приходит от нового к старому, поэтому
        записанным оказывалось самое старое, и все три считались заново на
        каждом запуске. У человека это выглядело так: приложение уехало на
        программную отрисовку, половина меню пропала, а страницы остались
        пустыми — при том что упало оно три раза, а не девять.
        """
        graphics._write_state({}, graphics.DIRECT3D, 0)
        # Настоящий журнал: новое сверху.
        journal = [
            ("amdxx64.dll", "2026-09-01 15:15:45"),
            ("amdxx64.dll", "2026-09-01 15:14:31"),
            ("amdxx64.dll", "2026-09-01 15:13:35"),
        ]

        for _launch in range(4):
            for module, moment in sorted(journal, key=lambda item: item[1]):
                graphics.note_driver_crash(module, moment)

        assert written(state)["driver_failures"] == len(journal)

    def test_the_reader_counts_each_crash_once(self, state, monkeypatch):
        """Ключевое требование: читаем журнал по-настоящему, а не по букве.

        Журнал приходит от нового к старому. Пойди чтение по нему как
        есть — из трёх падений учлось бы одно, и остальные два не
        восстановились бы никогда: спуск на запасную отрисовку не
        случился бы там, где видеокарта действительно не тянет.
        """
        from mediadl import BUILD_NUMBER, __version__
        from mediadl.services import crash_reports

        ours = f"{__version__}.{BUILD_NUMBER}"
        journal = [
            crash_reports.CrashRecord(moment, "MDA.exe", ours, "amdxx64.dll", "c0000005", "")
            for moment in (
                "2026-09-01 15:15:45",
                "2026-09-01 15:14:31",
                "2026-09-01 15:13:35",
            )
        ]
        monkeypatch.setattr(crash_reports, "recent_crashes", lambda *_a, **_k: list(journal))
        graphics._write_state({}, graphics.DIRECT3D, 0)

        for _launch in range(3):
            crash_reports.report_previous_crashes()

        assert written(state)["driver_failures"] == len(journal)

    def test_crashes_of_a_replaced_build_are_not_ours(self, state, monkeypatch, working_direct3d):
        """Ключевое требование: падения заменённой сборки ничего не значат.

        Журнал Windows держит сутки, а обновление выходит в тот же день.
        Человек ставил починенную сборку, и со второго запуска приложение
        уезжало на запасную отрисовку — из-за падений той версии, которой
        у него уже нет.
        """
        from mediadl.services import crash_reports

        journal = [
            crash_reports.CrashRecord(
                "2026-09-01 15:15:45", "MDA.exe", "1.0.0.1", "amdxx64.dll", "c0000005", ""
            )
        ]
        monkeypatch.setattr(crash_reports, "recent_crashes", lambda *_a, **_k: list(journal))
        graphics._write_state({}, graphics.DIRECT3D, 0)

        crash_reports.report_previous_crashes()

        assert written(state).get("driver_failures", 0) == 0
        assert graphics.choose()[0] == graphics.DIRECT3D


class TestStateFromTheOldRule:
    def test_a_verdict_counted_by_the_old_rule_is_dropped(self, state):
        """Приговор, набранный неверным счётом, не должен пережить починку.

        Обратной дороги у лестницы нет: закреплённая программная отрисовка
        осталась бы у человека навсегда.
        """
        state.write_text(
            json.dumps({"api": "software", "failures": 0, "driver_failures": 9}),
            encoding="utf-8",
        )

        api, reason = graphics.choose()

        assert api != graphics.SOFTWARE, reason


class TestOutsideWindows:
    """Direct3D есть только в Windows: вне её лестница начинается с OpenGL."""

    def test_direct3d_is_never_chosen_outside_windows(self, state, monkeypatch):
        """Ключевое требование: на Linux отрисовка — OpenGL, даже если в состоянии записан Direct3D.

        Qt на Linux не умеет Direct3D 11: выбери его приложение — окно не
        появилось бы вовсе. Проба Direct3D вне Windows обязана отвечать «нет»
        сама, не трогая `ctypes.windll`, которого там нет. Состояние с
        Direct3D — файл, перенесённый с Windows вместе с каталогом данных.
        """
        monkeypatch.setattr(graphics.sys, "platform", "linux")

        assert graphics.choose()[0] == graphics.OPENGL

        graphics._write_state({}, graphics.DIRECT3D, 0)

        assert graphics.choose()[0] == graphics.OPENGL
