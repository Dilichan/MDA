"""Тесты положения окна проигрывателя.

Само окно живёт в отдельном процессе, приложение только помнит и указывает
место. Здесь проверяется, что оно не потеряется и не уедет за экран.
"""

from __future__ import annotations

import pytest
from PySide6.QtCore import QRect

from mediadl.config.settings import WatchSettings
from mediadl.watch.overlay import (
    MIN_HEIGHT,
    MIN_WIDTH,
    default_geometry,
    fit_to_screen,
    remember_geometry,
    saved_geometry,
    screen_area,
    to_native_pixels,
)


class TestNativePixels:
    """Экраны Qt отдаёт в логических пикселях, Windows двигает окно в физических.

    Смешение единиц молчаливо: на масштабе 100 % они совпадают, и ни один
    тест разницы не видел. На 125 % «весь экран» накрывал четыре пятых
    настоящего — ровно так выглядит машина из checks.hardware: 1366×768,
    масштаб 125 %.
    """

    def test_the_reference_machine_gets_its_whole_screen(self):
        """Ключевое требование: полный экран — это весь физический экран."""
        logical = QRect(0, 0, 1093, 614)  # 1366×768 после масштаба 125 %

        native = to_native_pixels(logical, 1.25)

        assert (native.width(), native.height()) == (1366, 768)

    def test_a_scale_of_one_changes_nothing(self):
        rect = QRect(40, 40, 480, 270)
        assert to_native_pixels(rect, 1.0) == rect

    def test_generic_logical_rect_transform_scales_its_origin_too(self):
        """Generic rect conversion is distinct from QScreen mapping.

        On Windows QScreen origins already use physical screen positions;
        the screen mapping applies this transform only to local offsets.
        """
        native = to_native_pixels(QRect(2048, 0, 1536, 864), 1.25)
        assert (native.x(), native.y()) == (2560, 0)
        assert (native.width(), native.height()) == (1920, 1080)


@pytest.fixture(autouse=True)
def fixed_screen(monkeypatch):
    """Чистые проверки геометрии не зависят от созданного другими тестами Qt."""
    from mediadl.watch import overlay

    primary = QRect(0, 0, 1920, 1040)
    monkeypatch.setattr(overlay, "screen_area", lambda: primary)
    monkeypatch.setattr(overlay, "screen_areas", lambda: [primary])
    # ``screen_area`` импортирован в модуль теста напрямую; заменяем и эту
    # ссылку, чтобы ожидания и функция под тестом видели одну область.
    monkeypatch.setitem(globals(), "screen_area", lambda: primary)


class TestDefaultPlace:
    def test_lands_in_bottom_right(self):
        area = screen_area()
        rect = default_geometry(480, 270)

        assert rect.right() <= area.right()
        assert rect.bottom() <= area.bottom()
        assert rect.right() > area.center().x()
        assert rect.y() > area.center().y()

    def test_keeps_requested_size(self):
        rect = default_geometry(640, 360)
        assert (rect.width(), rect.height()) == (640, 360)


class TestFitToScreen:
    def test_offscreen_window_is_pulled_back(self):
        """Ключевое требование: окно с отключённого монитора не пропадает.

        Иначе после отсоединения второго экрана до него было бы не добраться.
        """
        area = screen_area()
        rect = fit_to_screen(QRect(9000, 9000, 480, 270))

        assert rect.x() < area.right()
        assert rect.y() < area.bottom()

    def test_negative_position_is_pulled_back(self):
        area = screen_area()
        rect = fit_to_screen(QRect(-5000, -5000, 480, 270))
        assert rect.x() >= area.left()
        assert rect.y() >= area.top()

    def test_tiny_size_is_raised_to_minimum(self):
        rect = fit_to_screen(QRect(100, 100, 10, 10))
        assert rect.width() >= MIN_WIDTH
        assert rect.height() >= MIN_HEIGHT

    def test_huge_size_is_capped_by_screen(self):
        area = screen_area()
        rect = fit_to_screen(QRect(0, 0, 99999, 99999))
        assert rect.width() <= area.width()
        assert rect.height() <= area.height()

    def test_exact_screen_size_starts_at_the_screen_origin(self):
        area = screen_area()
        rect = fit_to_screen(QRect(100, 100, area.width(), area.height()))

        assert rect == area

    def test_sensible_rect_is_left_alone(self):
        area = screen_area()
        original = QRect(area.left() + 50, area.top() + 50, 480, 270)
        assert fit_to_screen(original) == original


class TestRemembering:
    def test_negative_coordinates_on_second_monitor_are_restored(self, monkeypatch):
        from mediadl.watch import overlay

        primary = QRect(0, 0, 1920, 1040)
        secondary = QRect(-1920, 0, 1920, 1080)
        monkeypatch.setattr(overlay, "screen_areas", lambda: [primary, secondary])
        monkeypatch.setattr(overlay, "screen_area", lambda: primary)

        watch = WatchSettings()
        watch.overlay_x, watch.overlay_y = -1600, 100
        watch.overlay_width, watch.overlay_height = 640, 360

        assert saved_geometry(watch) == QRect(-1600, 100, 640, 360)

    def test_fresh_settings_use_the_default_corner(self):
        watch = WatchSettings()
        assert watch.overlay_x == -1

        rect = saved_geometry(watch)
        area = screen_area()

        # Сравниваем по правому краю: окно по умолчанию стало вдвое
        # больше — кино в 480×270 не смотрят, — и на узком экране его
        # левый край честно оказывается левее середины.
        assert rect.right() > area.center().x()
        assert rect.bottom() > area.center().y()
        assert area.contains(rect), "окно по умолчанию не помещается на экран"

    def test_saved_place_is_restored(self):
        watch = WatchSettings()
        area = screen_area()
        remember_geometry(watch, QRect(area.left() + 300, area.top() + 200, 640, 360))

        rect = saved_geometry(watch)
        assert (rect.x(), rect.y()) == (area.left() + 300, area.top() + 200)
        assert (rect.width(), rect.height()) == (640, 360)

    def test_round_trip_survives_settings(self):
        watch = WatchSettings()
        area = screen_area()
        original = QRect(area.left() + 100, area.top() + 100, 800, 450)

        remember_geometry(watch, original)
        assert saved_geometry(watch) == original

    def test_broken_saved_size_is_repaired(self):
        watch = WatchSettings()
        watch.overlay_x, watch.overlay_y = 100, 100
        watch.overlay_width, watch.overlay_height = 10, 10

        rect = saved_geometry(watch)
        assert rect.width() >= MIN_WIDTH
        assert rect.height() >= MIN_HEIGHT
