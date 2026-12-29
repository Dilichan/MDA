"""Справка о машине в журнале.

Жалобы приходят про связку: «чёрные полосы на втором мониторе», «окно не
растягивается», «дёргается видео». Без сведений о машине разбирать это
нечем, а спрашивать у человека долго и неточно.

Здесь проверяется и обратное требование: журнал человек присылает
целиком, поэтому в справке не должно быть ни его имени, ни путей к его
файлам.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from mediadl.services import machine
from mediadl.utils import formatting


class FakeSize:
    def __init__(self, width: int, height: int, x: int = 0, y: int = 0) -> None:
        self._values = (width, height, x, y)

    def width(self) -> int:
        return self._values[0]

    def height(self) -> int:
        return self._values[1]

    def x(self) -> int:
        return self._values[2]

    def y(self) -> int:
        return self._values[3]


def screen(width: int, height: int, scale: float, rate: float, x: int = 0):
    return SimpleNamespace(
        geometry=lambda: FakeSize(width, height, x),
        devicePixelRatio=lambda: scale,
        refreshRate=lambda: rate,
    )


class TestWhatGoesIntoTheLog:
    def test_the_machine_is_described(self):
        """Ключевое требование: система, процессор и память названы."""
        lines = machine.describe()

        together = " ".join(lines)
        assert "Система:" in together
        assert "Процессор:" in together
        assert "потоков" in together

    def test_no_name_of_the_person_and_no_paths(self):
        """Журнал присылают целиком — лишнего в нём быть не должно."""
        import os

        who = os.environ.get("USERNAME", "").lower()
        together = " ".join(machine.describe()).lower()

        assert "c:\\users" not in together
        if who:
            assert who not in together

    def test_sizes_are_written_the_russian_way(self):
        """Память пишется так же, как размер файла в очереди.

        Свой пересчёт в гигабайты жил здесь отдельной функцией — вторая
        реализация `format_size` в модуле, которому она не принадлежит.
        """
        memory = [line for line in machine.describe() if line.startswith("Память:")]
        if not memory:
            pytest.skip("система не сообщает о памяти")

        # Единицы берём у самого форматтера: список в тесте был бы третьей
        # копией того же правила.
        units = "|".join(formatting._SIZE_UNITS)
        number = rf"\d+(,\d+)? ({units})"

        assert re.fullmatch(rf"Память: {number} всего, свободно {number}", memory[0]), memory[0]
        assert not hasattr(machine, "gigabytes"), "свой пересчёт размера вернулся"


class TestScreens:
    def test_every_monitor_is_listed_with_its_scale(self):
        """Размер окна плеера считается по монитору, а не по главному.

        Ровно здесь и ломается картинка на втором мониторе: другой
        масштаб, другое разрешение — и чёрные поля по краям кадра.
        """
        lines = machine.screen_lines([
            screen(2560, 1440, 1.0, 165.0),
            screen(1920, 1080, 1.25, 60.0, x=2560),
        ])

        assert len(lines) == 2
        assert "2560×1440" in lines[0] and "(главный)" in lines[0]
        assert "масштаб 125%" in lines[1]
        assert "60 Гц" in lines[1]
        assert "(2560, 0)" in lines[1]

    def test_without_monitors_there_is_nothing_to_say(self):
        assert machine.screen_lines([]) == []


class TestOnSomeoneElsesSystem:
    """Модуль знает про Windows и молчит на остальных, а не падает."""

    @pytest.fixture(autouse=True)
    def not_windows(self, monkeypatch):
        monkeypatch.setattr(machine.sys, "platform", "linux")

    def test_memory_is_simply_unknown(self):
        assert machine.memory_line() == ""

    def test_video_cards_are_simply_unknown(self):
        assert machine.video_lines() == []

    def test_the_system_is_still_named(self):
        assert machine.system_line()

    def test_the_description_still_works(self):
        assert machine.describe()


class TestHowLongTheProcessLived:
    """Сколько человек ждёт до первой строки в журнале.

    Пока распаковывается упаковщик и загружаются Python с библиотеками Qt,
    своих окон у приложения нет вовсе — и спорить о «долго открывается»
    было нечем: журнал начинался уже после этого времени.
    """

    def test_the_number_grows_with_time(self):
        """Ключевое требование: это настоящее время, а не ноль и не выдумка.

        Сломанный пересчёт времени Windows (метка считается от 1601 года)
        даёт миллиарды, а `max(0, ...)` зажимает их в ноль — проверка на
        «неотрицательное» такое пропускает.
        """
        import sys
        import time

        from mediadl.utils import processes

        if sys.platform != "win32":
            assert processes.age_ms() == 0
            return

        before = processes.age_ms()
        assert before > 0, "процесс не может быть моложе нуля миллисекунд"

        time.sleep(0.3)
        after = processes.age_ms()

        grew = after - before
        assert 200 <= grew <= 2000, f"за 300 мс сна возраст изменился на {grew} мс"
