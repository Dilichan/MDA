"""Тесты навигации по страницам.

Защищают от ошибки, на которой уже обожглись: предел номера страницы был
вписан числом, при добавлении страницы его забыли поднять, и новый пункт
меню молча ничего не делал — без ошибки в журнале и без единого признака
неисправности.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mediadl.ui.controllers.app_controller import PAGE_COUNT, PAGE_ROUTES

MAIN_QML = (
    Path(__file__).resolve().parents[2]
    / "src" / "mediadl" / "ui" / "qml" / "Main.qml"
)


def _stack_pages() -> list[str]:
    """Страницы из StackLayout главного окна, по порядку."""
    text = MAIN_QML.read_text(encoding="utf-8")

    start = text.index("StackLayout")
    depth = 0
    index = text.index("{", start)
    body_start = index

    while index < len(text):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                break
        index += 1

    body = text[body_start:index]
    # Страницы объявлены не типом, а именем файла: их собирают при первом
    # открытии, а не на запуске (`components/LazyPage.qml`).
    return re.findall(r'page:\s*"(\w+)"', body)


class TestPageCount:
    def test_constant_matches_main_qml(self):
        """Ключевое требование: предел совпадает с числом страниц.

        Если он меньше, последние пункты меню перестают открываться и
        никак об этом не сообщают.
        """
        pages = _stack_pages()
        assert pages, "не удалось разобрать StackLayout в Main.qml"
        assert len(pages) == PAGE_COUNT, (
            f"в Main.qml страниц {len(pages)} ({', '.join(pages)}), "
            f"а PAGE_COUNT = {PAGE_COUNT}"
        )

    def test_named_routes_match_stack_order(self):
        """Имя маршрута обязано вести к своей странице после перестановок."""
        assert tuple(zip(PAGE_ROUTES, _stack_pages(), strict=True)) == (
            ("download", "HomePage"),
            ("queue", "QueuePage"),
            ("history", "HistoryPage"),
            ("settings", "SettingsPage"),
            ("converter", "ConverterPage"),
            ("watch", "WatchPage"),
            ("player", "PlayerPage"),
            ("servers", "ServersPage"),
        )

    def test_watch_page_is_present(self):
        assert "WatchPage" in _stack_pages()


class TestNavigate:
    @pytest.fixture
    def controller(self, settings, database, tmp_path):
        from mediadl.app.bootstrap import BootstrapResult
        from mediadl.ui.controllers.app_controller import AppController

        boot = BootstrapResult(
            settings=settings,
            database=database,
            log_path=tmp_path / "app.log",
            ffmpeg_path=None,
            ffprobe_path=None,
        )
        return AppController(boot)

    def test_every_page_can_be_opened(self, controller):
        """Каждая страница из StackLayout должна открываться."""
        for index in range(PAGE_COUNT):
            controller.navigate(index)
            assert controller.currentPage == index

    def test_starts_on_shared_watching(self, controller):
        """Основной сценарий открывается первым, а не служебная загрузка."""
        assert controller.currentPage == 5
        assert controller.currentRoute == "watch"

    @pytest.mark.parametrize("index, route", enumerate(PAGE_ROUTES))
    def test_named_route_opens_its_page(self, controller, index, route):
        controller.navigateTo(route)

        assert controller.currentPage == index
        assert controller.currentRoute == route

    def test_unknown_named_route_is_ignored(self, controller):
        controller.navigateTo("unknown")

        assert controller.currentRoute == "watch"

    def test_last_page_opens(self, controller):
        """Именно на последней странице и ломалось."""
        controller.navigate(PAGE_COUNT - 1)
        assert controller.currentPage == PAGE_COUNT - 1

    def test_out_of_range_is_ignored(self, controller):
        controller.navigate(2)
        controller.navigate(PAGE_COUNT)
        assert controller.currentPage == 2

    def test_negative_is_ignored(self, controller):
        controller.navigate(2)
        controller.navigate(-1)
        assert controller.currentPage == 2


def test_production_qml_uses_named_routes():
    """Число страницы в QML после перестановки молча открывает не тот экран."""
    qml = MAIN_QML.parent
    offenders = []
    for path in qml.rglob("*.qml"):
        if re.search(r"appController\.navigate\(\d+\)", path.read_text(encoding="utf-8")):
            offenders.append(path.relative_to(qml).as_posix())

    assert not offenders, f"числовые маршруты остались в: {offenders}"


def test_ctrl_v_is_not_an_application_shortcut():
    """Вставка в код комнаты или плеер не должна открывать загрузки."""
    text = MAIN_QML.read_text(encoding="utf-8")

    assert 'sequences: ["Ctrl+V"]' not in text
