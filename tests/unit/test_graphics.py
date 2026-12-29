"""Выбор способа отрисовки на чужом железе.

Приложение жёстко требовало Direct3D 11. Там, где его нет — сеанс по
удалёнке, виртуальная машина, сломанный драйвер, — Qt не показывает окно
вообще: процесс завершается до первой строки в журнале, и пользователь
видит, что «ничего не произошло». Разобрать такое обращение в поддержку
нечем: ни ошибки, ни журнала.

Вторая половина тестов — про обратное. **Ложный спуск хуже отсутствия
лестницы**: исправная видеокарта простаивает на программной отрисовке, а
причину не найти. Промежуток между записью отметки и первым кадром —
две секунды от исходников и больше в собранном приложении; попасть в него
выключением компьютера или снятием процесса нетрудно. Поэтому здесь
проверяется, что одиночный обрыв ничего не меняет.

Пробу железа тесты подменяют: проверяется решение, а не видеокарта этой
машины.
"""

from __future__ import annotations

import json

import pytest

from mediadl.services import graphics


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("MDA_GRAPHICS", raising=False)
    monkeypatch.setattr(graphics, "_state_path", lambda: tmp_path / "graphics.json")
    # Здесь проверяется Windows-лестница Direct3D. На Linux модуль
    # закономерно начинает с OpenGL; его ветка проверяется отдельно.
    monkeypatch.setattr(graphics.sys, "platform", "win32")


@pytest.fixture
def working_card(monkeypatch):
    """Исправная видеокарта: проба Direct3D отвечает «да»."""
    monkeypatch.setattr(graphics, "_probe_direct3d", lambda: True)


def launch(api: str, *, reached_frame: bool) -> None:
    """Один запуск приложения: отметка о попытке и, может быть, кадр."""
    graphics.remember_attempt(api)
    if reached_frame:
        graphics.confirm_working()


class TestHealthyMachine:
    """На исправной машине ничего меняться не должно."""

    def test_direct3d_when_hardware_answers(self, working_card):
        api, _reason = graphics.choose()

        assert api == graphics.DIRECT3D

    def test_hundred_good_launches_stay_on_direct3d(self, working_card):
        """Ключевое требование: успешные запуски не двигают ступень."""
        for _ in range(100):
            api, _reason = graphics.choose()
            launch(api, reached_frame=True)

        assert graphics.choose()[0] == graphics.DIRECT3D

    def test_single_interrupted_launch_changes_nothing(self, working_card):
        """Ключевое требование: одиночный обрыв — не приговор видеокарте.

        Выключили компьютер, сняли процесс, закрыли окно на третьей
        секунде запуска — всё это выглядит одинаково и случается чаще,
        чем поломка драйвера.
        """
        launch(graphics.DIRECT3D, reached_frame=False)

        assert graphics.choose()[0] == graphics.DIRECT3D

    def test_interruptions_do_not_add_up_across_good_runs(self, working_card):
        """Обрыв, потом удачный запуск, потом снова обрыв — счёт обнулён."""
        launch(graphics.DIRECT3D, reached_frame=False)
        launch(graphics.DIRECT3D, reached_frame=True)
        launch(graphics.DIRECT3D, reached_frame=False)

        assert graphics.choose()[0] == graphics.DIRECT3D

    def test_clean_exit_counts_as_success(self, working_card):
        """Кадра не было, но приложение вышло само — это не отказ драйвера."""
        graphics.remember_attempt(graphics.DIRECT3D)
        graphics.confirm_working()          # это же зовёт aboutToQuit
        graphics.remember_attempt(graphics.DIRECT3D)
        graphics.confirm_working()

        assert graphics.choose()[0] == graphics.DIRECT3D


class TestBrokenMachine:
    def test_opengl_when_direct3d_is_missing(self, monkeypatch):
        """Виртуальная машина без видеокарты — обычное дело в конторах."""
        monkeypatch.setattr(graphics, "_probe_direct3d", lambda: False)

        api, reason = graphics.choose()

        assert api == graphics.OPENGL
        assert "недоступен" in reason

    def test_two_silent_deaths_step_down(self, working_card):
        """Проба отвечает «да» — и всё равно спуск.

        Драйвер может принять устройство и упасть позже; пробой это не
        ловится. Два запуска подряд, не дожившие ни до кадра, ни до
        чистого выхода, — уже закономерность.
        """
        launch(graphics.DIRECT3D, reached_frame=False)
        launch(graphics.DIRECT3D, reached_frame=False)

        api, reason = graphics.choose()

        assert api == graphics.OPENGL
        assert "без единого кадра" in reason

    def test_chosen_step_sticks(self, working_card):
        """Ключевое требование: спуск не откатывается сам собой.

        Иначе машина со сломанным драйвером качается между вариантами:
        два падения, один удачный запуск, снова два падения.
        """
        launch(graphics.DIRECT3D, reached_frame=False)
        launch(graphics.DIRECT3D, reached_frame=False)
        launch(graphics.choose()[0], reached_frame=True)

        assert graphics.choose()[0] == graphics.OPENGL

    def test_second_failure_lands_on_software(self, working_card):
        launch(graphics.OPENGL, reached_frame=False)
        launch(graphics.OPENGL, reached_frame=False)

        assert graphics.choose()[0] == graphics.SOFTWARE

    def test_software_is_the_bottom(self, working_card):
        """Ниже программной отрисовки ступеней нет — иначе спуск зациклится."""
        launch(graphics.SOFTWARE, reached_frame=False)
        launch(graphics.SOFTWARE, reached_frame=False)

        assert graphics.choose()[0] == graphics.SOFTWARE

    def test_card_that_disappeared_drops_immediately(self, monkeypatch):
        """Проба важнее закреплённой ступени, пока ступень — Direct3D."""
        launch(graphics.DIRECT3D, reached_frame=True)
        monkeypatch.setattr(graphics, "_probe_direct3d", lambda: False)

        assert graphics.choose()[0] == graphics.OPENGL


class TestOverrideAndDamage:
    def test_support_can_force_a_variant(self, monkeypatch, working_card):
        """То, что можно попросить нажать пользователя, у которого не идёт."""
        monkeypatch.setenv("MDA_GRAPHICS", "software")

        api, reason = graphics.choose()

        assert api == graphics.SOFTWARE
        assert "MDA_GRAPHICS" in reason

    def test_broken_state_file_does_not_break_the_start(self, working_card):
        graphics._state_path().write_text("{это не json", encoding="utf-8")

        assert graphics.choose()[0] == graphics.DIRECT3D

    def test_unknown_variant_in_state_starts_from_the_top(self, working_card):
        """Отметка от будущей версии не должна ронять выбор."""
        graphics._state_path().write_text(
            json.dumps({"api": "вулкан-3000", "failures": 9}), encoding="utf-8"
        )

        assert graphics.choose()[0] in graphics.LADDER


class TestApplying:
    def test_software_goes_through_the_environment(self, monkeypatch):
        """Программная отрисовка — не интерфейс RHI, а другой узел сцены."""
        # `delenv` отсутствующей переменной monkeypatch не запоминает, и
        # поставленную `apply` переменную никто бы не убрал: она уезжала в
        # следующие проверки (`foreign_env` из исходников переставала
        # отвечать None). `setenv` запоминает прежнее «нет» — его и вернут.
        monkeypatch.setenv("QT_QUICK_BACKEND", "")
        monkeypatch.delenv("QT_QUICK_BACKEND")

        graphics.apply(graphics.SOFTWARE)

        import os

        assert os.environ["QT_QUICK_BACKEND"] == "software"

    def test_hardware_variant_clears_the_software_flag(self, monkeypatch):
        """Иначе спуск в программную отрисовку станет билетом в один конец."""
        monkeypatch.setenv("QT_QUICK_BACKEND", "software")

        graphics.apply(graphics.DIRECT3D)

        import os

        assert "QT_QUICK_BACKEND" not in os.environ


class TestTheStateIsReadOnceAndCleanedOnce:
    """Счётчики чистятся одним правилом, файл читается один раз на решение."""

    def test_a_string_counter_is_written_back_as_a_number(self, tmp_path, monkeypatch):
        """Ключевое требование: одна санитизация на все счётчики.

        note_driver_crash переписывал failures как есть: строка "3" из
        испорченного файла уезжала в JSON, а choose читала её как ноль.
        """
        path = tmp_path / "graphics.json"
        monkeypatch.setattr(graphics, "_state_path", lambda: path)
        path.write_text(json.dumps({"api": graphics.DIRECT3D, "failures": "3"}),
                        encoding="utf-8")
        module = next(iter(graphics.DRIVER_MODULES)) + "64.dll"

        assert graphics.note_driver_crash(module, "2026-08-28T10:00")

        assert json.loads(path.read_text(encoding="utf-8"))["failures"] == 0

    def test_the_file_is_read_once_per_decision(self, tmp_path, monkeypatch):
        """Запись не перечитывает то, что вызывающий только что прочёл."""
        path = tmp_path / "graphics.json"
        monkeypatch.setattr(graphics, "_state_path", lambda: path)
        reads: list[int] = []
        real = graphics._read_state
        monkeypatch.setattr(graphics, "_read_state", lambda: reads.append(1) or real())

        graphics.remember_attempt(graphics.DIRECT3D)

        assert len(reads) == 1
