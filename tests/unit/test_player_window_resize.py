"""Растягивание окна проигрывателя не должно вешать процесс.

Окно безрамочное, и его углы обрабатывает собственный обработчик
сообщений Windows. Соблазн там простой: спросить у mpv, какой сейчас
размер кадра, чтобы тянуть строго по формату.

Спрашивать нельзя. Обработчик работает в потоке сообщений — том самом,
которого libmpv ждёт, пока рисует кадр. Синхронный вопрос сцеплял оба
потока намертво: окно переставало отвечать при первом же растягивании,
сторож замечал молчание и убивал проигрыватель. В журнале это выглядело
так:

    Связь с проигрывателем потеряна, перезапускаю процесс
    Процесс проигрывателя завершился (код 3489660927), попытка 1 из 3

Отсюда правило: обработчик окна читает только сохранённое значение.
"""

from __future__ import annotations

import inspect
import re

import pytest

from mediadl.watch import player_host


def window_procedure_source() -> str:
    """Тело обработчика окна вместе со всем, что он зовёт напрямую."""
    return inspect.getsource(player_host.PlayerHost._install_window_hit_test)


class TestTheWindowProcedure:
    def test_it_never_asks_mpv_anything(self):
        """Ключевое требование: из обработчика окна нет вопросов к mpv."""
        code = window_procedure_source()

        assert "_mpv" not in code, "обработчик окна снова спрашивает mpv напрямую"
        assert "integer(" not in code
        assert "property(" not in code

    def test_the_aspect_comes_from_a_kept_value(self):
        """Формат кадра читается из поля, а не считается на месте."""
        code = inspect.getsource(player_host.PlayerHost._video_aspect)
        body = re.sub(r'"""[\s\S]*?"""', "", code, count=1)

        assert "self._aspect" in body
        assert "_mpv" not in body


class TestKeepingTheAspect:
    def test_it_starts_unknown(self):
        """Ноль означает «размер ещё неизвестен» — тянем как получится."""
        host = player_host.PlayerHost.__new__(player_host.PlayerHost)
        host._aspect = 0.0
        host._player = None

        assert host._video_aspect() == 0.0

    def test_the_poll_updates_it(self):
        """Значение обновляет обычный опрос состояния, а не окно."""
        class FakeMpv:
            alive = True

            def integer(self, name: str) -> int:
                return {"dwidth": 1920, "dheight": 1080}[name]

        class FakePlayer:
            _mpv = FakeMpv()
            ready = False

        host = player_host.PlayerHost.__new__(player_host.PlayerHost)
        host._aspect = 0.0
        host._player = FakePlayer()

        host._refresh_aspect()

        assert host._video_aspect() == 1920 / 1080

    def test_a_dead_player_does_not_reset_it(self):
        """Кадр не изменился оттого, что mpv перезапускается."""
        class DeadMpv:
            alive = False

            def integer(self, name: str) -> int:  # pragma: no cover — не зовётся
                raise AssertionError("у мёртвого mpv ничего не спрашивают")

        class FakePlayer:
            _mpv = DeadMpv()

        host = player_host.PlayerHost.__new__(player_host.PlayerHost)
        host._aspect = 16 / 9
        host._player = FakePlayer()

        host._refresh_aspect()

        assert host._video_aspect() == 16 / 9

    def test_zero_size_is_ignored(self):
        """Между файлами mpv отвечает нулями — прежний формат честнее."""
        class ZeroMpv:
            alive = True

            def integer(self, _name: str) -> int:
                return 0

        class FakePlayer:
            _mpv = ZeroMpv()

        host = player_host.PlayerHost.__new__(player_host.PlayerHost)
        host._aspect = 16 / 9
        host._player = FakePlayer()

        host._refresh_aspect()

        assert host._video_aspect() == 16 / 9

    def test_the_poll_refreshes_it_on_every_tick(self):
        """Иначе после смены ролика окно тянулось бы по прошлому формату."""
        source = inspect.getsource(player_host.PlayerHost._send_state)

        assert "_refresh_aspect()" in source


class TestTheWindowIsNotLost:
    """Окно просмотра обязано возвращаться на экран по кнопке.

    На первом же вечере оно потерялось: «Спрятать» и «Показать» не
    помогали, достать его удалось только «свернуть всё / развернуть всё».
    Так выглядит окно, уехавшее за край экрана или оставшееся на
    отключённом мониторе: показать его — не значит увидеть.
    """

    SCREEN = (0, 0, 2560, 1440)

    def test_a_window_on_screen_is_left_alone(self):
        assert player_host.on_screen((100, 100, 960, 540), self.SCREEN)

    def test_a_window_hanging_off_the_edge_still_counts(self):
        """Наполовину за краем — обычное дело, трогать не надо."""
        assert player_host.on_screen((2200, 1300, 960, 540), self.SCREEN)

    @pytest.mark.parametrize(
        "window",
        [
            (-4000, 200, 960, 540),      # монитор слева отключили
            (5000, 200, 960, 540),        # монитор справа отключили
            (100, -2000, 960, 540),       # монитор сверху отключили
            (2555, 100, 960, 540),        # заехало за правый край почти целиком
        ],
    )
    def test_a_window_out_of_sight_is_noticed(self, window):
        assert not player_host.on_screen(window, self.SCREEN)

    def test_it_comes_back_to_the_middle(self):
        """Ключевое требование: окно возвращается туда, где его видно."""
        x, y, width, height = player_host.bring_onto_screen(
            (-4000, 200, 960, 540), self.SCREEN
        )

        assert (width, height) == (960, 540), "размер трогать незачем"
        assert player_host.on_screen((x, y, width, height), self.SCREEN)

    def test_a_window_bigger_than_the_screen_is_trimmed(self):
        _x, _y, width, height = player_host.bring_onto_screen(
            (-9000, -9000, 4000, 3000), self.SCREEN
        )

        assert (width, height) == (2560, 1440)

    def test_the_second_monitor_is_a_normal_place(self):
        """Виртуальный экран — все мониторы вместе, а не только главный."""
        two = (-1920, 0, 4480, 1440)

        assert player_host.on_screen((-1800, 100, 960, 540), two)


class TestStretchingIsLimitedByAllMonitors:
    """Растянуть окно шире главного монитора Windows не даёт сама.

    Предел она берёт из главного монитора, а не из того, где окно стоит:
    на втором мониторе окно упиралось в невидимую стену, а на большом
    экране не разворачивалось целиком. Отсюда и «дальше не растягивается»
    в жалобах.
    """

    def test_the_procedure_answers_the_question_about_limits(self):
        source = inspect.getsource(player_host.PlayerHost._install_window_hit_test)

        assert "WM_GETMINMAXINFO" in source
        assert "virtual_screen()" in source

    def test_the_limit_is_the_whole_desktop(self):
        """Все мониторы вместе: их прямоугольник и есть потолок."""
        assert player_host.virtual_screen()[2] > 0
        assert player_host.virtual_screen()[3] > 0
