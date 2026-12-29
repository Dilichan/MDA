"""Окно плеера: одно на оба режима и по формату кадра.

Пользователь замечал, что размеры «иногда разные». Оба режима обязаны
брать одно и то же запомненное окно, а растягивание — идти строго по
соотношению сторон ролика: иначе mpv вписывает кадр внутрь и добивает
разницу чёрными полосами, и окно приходится подгонять на глаз заново
после каждой смены ролика.
"""

from __future__ import annotations

import inspect

import pytest

from mediadl.watch.player_host import (
    WMSZ_BOTTOM,
    WMSZ_BOTTOMLEFT,
    WMSZ_BOTTOMRIGHT,
    WMSZ_LEFT,
    WMSZ_RIGHT,
    WMSZ_TOP,
    WMSZ_TOPLEFT,
    WMSZ_TOPRIGHT,
    fit_to_aspect,
)

WIDE = 16 / 9
TALL = 9 / 16


def sides(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    left, top, right, bottom = rect
    return right - left, bottom - top


class TestKeepingTheFrameShape:
    def test_dragging_a_side_recomputes_the_other(self):
        """Тянут ширину — высота считается от неё, и наоборот."""
        width, height = sides(fit_to_aspect((0, 0, 1600, 400), WMSZ_RIGHT, WIDE))
        assert (width, height) == (1600, 900)

        width, height = sides(fit_to_aspect((0, 0, 400, 900), WMSZ_BOTTOM, WIDE))
        assert (width, height) == (1600, 900)

    @pytest.mark.parametrize("edge", [WMSZ_TOPLEFT, WMSZ_TOPRIGHT, WMSZ_BOTTOMLEFT,
                                      WMSZ_BOTTOMRIGHT])
    def test_corner_keeps_the_ratio(self, edge):
        width, height = sides(fit_to_aspect((0, 0, 1280, 500), edge, WIDE))

        assert width / height == pytest.approx(WIDE, abs=0.01)

    def test_vertical_video_is_kept_vertical(self):
        """Вертикальный ролик — тот же расчёт, иначе полосы уходят вбок."""
        width, height = sides(fit_to_aspect((0, 0, 540, 300), WMSZ_RIGHT, TALL))

        assert (width, height) == (540, 960)

    def test_dragged_side_is_the_one_that_moves(self):
        """Иначе окно уезжает из-под курсора.

        Тянут за верхний край — правится верх, нижний остаётся на месте.
        """
        left, top, right, bottom = fit_to_aspect((100, 100, 1700, 1000), WMSZ_TOPLEFT, WIDE)

        assert bottom == 1000        # нижняя граница не двигалась
        assert (left, right) == (100, 1700)
        assert bottom - top == 900

    def test_unknown_frame_size_leaves_the_window_alone(self):
        """Пока ролик не открыт, соотношения нет — окно не трогаем."""
        rect = (10, 20, 400, 300)

        assert fit_to_aspect(rect, WMSZ_RIGHT, 0.0) == rect
        assert fit_to_aspect(rect, WMSZ_RIGHT, -1.0) == rect

    def test_window_never_collapses(self):
        """Ноль по стороне — окно исчезло бы вместе с возможностью его вернуть."""
        for edge in (WMSZ_LEFT, WMSZ_TOP, WMSZ_BOTTOMRIGHT):
            width, height = sides(fit_to_aspect((0, 0, 1, 1), edge, WIDE))
            assert width >= 1 and height >= 1


class TestOneWindowForBothModes:
    def test_geometry_lives_in_the_shared_layer(self):
        """Ключевое требование: «Плеер» и комната делят одно окно.

        Обе настройки — и место, и размер — читаются и пишутся в общем
        родителе. Заведись у режима свой путь, окна разъехались бы, а
        заметить это можно только переключаясь между ними.
        """
        from mediadl.ui.controllers import playback_controller as shared
        from mediadl.ui.controllers import player_controller, watch_controller

        base = inspect.getsource(shared)
        assert "_apply_saved_geometry" in base
        assert "remember_geometry" in base

        for module in (player_controller, watch_controller):
            source = inspect.getsource(module)
            assert "overlay_width" not in source, f"{module.__name__} трогает окно сам"
            assert "remember_geometry" not in source, f"{module.__name__} пишет окно сам"

    def test_player_start_goes_through_the_shared_path(self):
        """Оба режима поднимают проигрыватель одним и тем же методом."""
        from mediadl.ui.controllers.playback_controller import PlaybackController
        from mediadl.ui.controllers.player_controller import PlayerController
        from mediadl.ui.controllers.watch_controller import WatchController

        assert PlayerController._ensure_player is PlaybackController._ensure_player
        assert "self._ensure_player()" in inspect.getsource(PlayerController._play)
        # У комнаты своего запуска нет вовсе — берётся родительский.
        assert "_ensure_player" not in [
            name for name, _ in inspect.getmembers(WatchController, inspect.isfunction)
            if name == "_ensure_player"
            and "_ensure_player" in WatchController.__dict__
        ]
