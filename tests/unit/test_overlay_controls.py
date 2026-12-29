"""Окно плеера поверх окон настраивается с обеих страниц просмотра.

«Плеер» и «Совместный просмотр» показывают одно и то же окно — то самое,
что рисуется поверх игры. Настройки у него общие: громкость, прозрачность
и сквозные клики. На странице «Плеер» их не было вовсе: разметка жила
только на странице комнаты, и вторая страница про них не знала.

Проверок два рода. Разметка обязана быть одна на две страницы — иначе
копии снова разойдутся, и заметит это опять пользователь. И контроллер:
настраивают окно **до** игры, значит кнопка обязана работать до того, как
пойдёт первый ролик.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.config.settings import AppSettings
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.player_controller import PlayerController
from mediadl.utils.paths import qml_root
from tests.unit.test_watch_controller_lifecycle import (
    FakeCopy,
    FakeProcess,
    InstantLooker,
)

WATCH_PAGES = ("WatchPage.qml", "PlayerPage.qml")


@pytest.fixture
def controller(monkeypatch, settings, qtbot):
    """«Плеер» с подменённым процессом проигрывателя."""
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    monkeypatch.setattr(playback_module, "LocalCopy", FakeCopy)
    FakeCopy.instances.clear()
    instance = PlayerController(settings, CookieService(settings), object())
    # Разбор файлов — без потока: иначе ответ доезжает после проверки.
    instance._looker = InstantLooker()
    instance._looker.ready.connect(instance._on_clips_looked_at)
    monkeypatch.setattr(instance, "_install_hotkeys", lambda: None)
    yield instance
    instance.shutdown()
    qtbot.waitUntil(lambda: instance.drained)


class TestClickThroughBeforePlayback:
    """Сквозные клики настраивают до игры, а не во время неё."""

    def test_toggle_works_without_a_running_player(self, controller):
        """Ключевое требование: кнопка не молчит, пока нет ролика.

        Раньше `toggleClickThrough` выходил сразу, если процесса ещё нет:
        на странице «Плеер» кнопка нажималась и не делала ничего.
        """
        was = controller.clickThrough

        controller.toggleClickThrough()

        assert controller.clickThrough is not was

    def test_choice_survives_a_restart(self, controller):
        """Иначе перед каждой игрой пришлось бы переключать заново."""
        controller.toggleClickThrough()

        assert AppSettings.load().watch.click_through is controller.clickThrough

    def test_running_window_learns_about_it_at_once(self, controller, tmp_path, qtbot):
        clip = tmp_path / "Серия 1.mkv"
        clip.write_bytes(b"video")
        controller.addFile(clip.as_uri())
        qtbot.waitUntil(lambda: bool(FakeProcess.instances) and bool(FakeProcess.instances[-1].loaded))
        process = FakeProcess.instances[-1]

        controller.toggleClickThrough()

        assert process.click_through is controller.clickThrough

    def test_window_gets_the_saved_choice_when_it_appears(self, controller, tmp_path, qtbot):
        """Переключили до ролика — окно обязано открыться уже таким."""
        controller.toggleClickThrough()
        chosen = controller.clickThrough

        clip = tmp_path / "Серия 1.mkv"
        clip.write_bytes(b"video")
        controller.addFile(clip.as_uri())
        qtbot.waitUntil(lambda: bool(FakeProcess.instances) and bool(FakeProcess.instances[-1].loaded))

        assert FakeProcess.instances[-1].click_through is chosen


class TestSliderPersistence:
    """Живой предпросмотр не должен писать JSON на каждый пиксель движения."""

    def test_opacity_is_saved_once_when_drag_finishes(self, controller, monkeypatch):
        saved: list[float] = []

        def remember_save(settings):
            saved.append(settings.watch.overlay_opacity)

        monkeypatch.setattr(AppSettings, "request_save", remember_save)

        controller.previewOpacity(0.55)
        controller.previewOpacity(0.6)
        controller.previewOpacity(0.65)

        assert saved == []

        controller.setOpacity(0.65)

        assert saved == [0.65]


class TestHotkeyHints:
    """Список клавиш виден на «Плеере» всегда — он не должен врать."""

    def test_before_the_player_starts_it_shows_what_is_configured(self, controller, settings):
        """Ключевое требование: «занято» — только про настоящую попытку.

        Пока проигрыватель не запускался, ни одно сочетание не занимали.
        Пять строчек «занято, клавиши нет» на пустой странице означали бы
        поломку, которой нет.
        """
        hints = controller.hotkeyHints

        assert not any("занято" in hint for hint in hints)
        assert any(settings.watch.hotkey_play_pause in hint for hint in hints)

    def test_after_the_start_it_shows_what_was_actually_taken(self, controller):
        """Взяли запасное — показываем запасное, а не желаемое."""
        controller._assigned_hotkeys = {
            playback_module.ACTION_TOGGLE: "Ctrl+Alt+F9",
            playback_module.ACTION_VOLUME_UP: "Ctrl+Alt+Up",
            playback_module.ACTION_VOLUME_DOWN: "Ctrl+Alt+Down",
            playback_module.ACTION_OVERLAY: "Ctrl+Alt+H",
            playback_module.ACTION_CLICKS: "Ctrl+Alt+M",
        }

        assert any("Ctrl+Alt+F9" in hint for hint in controller.hotkeyHints)

    def test_everything_that_works_is_listed(self, controller, settings):
        """Ключевое требование: в списке всё, чем можно управлять.

        Перемотка клавишами и разворот на весь экран работали, а в списке
        их не было: человек читал пять строчек и считал, что больше
        приложение ничего не умеет. Список — единственное место, где он
        про них узнаёт: мышь во время игры занята.
        """
        watch = settings.watch
        hints = " · ".join(controller.hotkeyHints)

        for combination in (
            watch.hotkey_play_pause,
            watch.hotkey_seek_back,
            watch.hotkey_seek_forward,
            watch.hotkey_volume_up,
            watch.hotkey_volume_down,
            watch.hotkey_full_screen,
            watch.hotkey_toggle_overlay,
            watch.hotkey_toggle_clicks,
        ):
            assert combination in hints, f"{combination} работает, а в списке нет"

    def test_the_seek_step_comes_from_one_place(self, controller):
        """Подпись обязана называть тот же шаг, на который отматывает."""
        step = int(playback_module.SEEK_STEP_SEC)
        hints = " · ".join(controller.hotkeyHints)

        assert f"Назад {step} с" in hints
        assert f"Вперёд {step} с" in hints

    def test_a_combination_nobody_gave_us_is_said_plainly(self, controller):
        """Молчащая клавиша хуже честной надписи: её ищут в настройках."""
        controller._assigned_hotkeys = {playback_module.ACTION_TOGGLE: "Ctrl+Alt+P"}

        hints = controller.hotkeyHints

        assert any("занято, клавиши нет" in hint for hint in hints)


class TestOneBlockForBothPages:
    """Разметка окна — один файл, а не копия на страницу."""

    @pytest.mark.parametrize("page", WATCH_PAGES)
    def test_page_uses_the_shared_block(self, page: str):
        text = (qml_root() / "pages" / page).read_text(encoding="utf-8")

        assert "OverlayControls {" in text, (
            f"{page} не использует общий блок настроек окна. "
            "Своя копия разойдётся с соседней страницей — так «Плеер» и "
            "остался без громкости, прозрачности и сквозных кликов."
        )

    @pytest.mark.parametrize("page", WATCH_PAGES)
    def test_page_does_not_keep_its_own_copy(self, page: str):
        """Ползунок в разметке страницы — это и есть начало второй копии."""
        text = (qml_root() / "pages" / page).read_text(encoding="utf-8")

        assert not re.search(r"^\s*Slider\s*\{", text, re.MULTILINE), (
            f"{page} заводит свой ползунок. Громкость и прозрачность живут "
            "в components/OverlayControls.qml."
        )

    def test_the_block_asks_for_a_controller(self):
        """Без обязательного свойства страница молча покажет пустоту."""
        text = (qml_root() / "components" / "OverlayControls.qml").read_text(encoding="utf-8")

        assert "required property var controller" in text

    def test_both_ways_out_of_full_screen_are_mentioned(self):
        """Про двойной щелчок и Esc человеку больше никто не скажет.

        Кнопка «Из полного экрана» живёт в окне приложения, а его в этот
        момент закрывает сам плеер: остаются щелчок, Esc и сочетание.
        """
        text = (qml_root() / "components" / "OverlayControls.qml").read_text(encoding="utf-8")

        assert "двойной щелчок" in text
        assert "Esc" in text


class TestWindowSettingsSitAbovePlaylist:
    """На странице «Плеер» настройки окна стоят выше плейлиста.

    Плейлист растёт: сезон — это двенадцать строк, и громкость, прозрачность
    и горячие клавиши под ним уезжали за край. К ним листали через весь
    список, хотя нужны они раньше всего — до начала ролика.
    """

    def test_overlay_block_comes_before_the_playlist(self):
        """Ключевое требование: сначала окно, потом плейлист.

        Обе карточки — соседи в одной колонке, и порядок в разметке здесь
        и есть порядок на экране.
        """
        text = (qml_root() / "pages" / "PlayerPage.qml").read_text(encoding="utf-8")

        window = text.index("OverlayControls {")
        playlist = text.index("model: playerController.playlist")

        assert window < playlist, "настройки окна снова под плейлистом"
