"""Окно ожидания уходит вовремя: и по-хорошему, и на пути отказа.

Оно показывается до главного окна и до цикла событий приложения. Значит,
всё, что оно делает «потом» — угасание, отложенное удаление движка, — на
пути отказа не случится вовсе: цикла событий не будет, приложение покажет
системное окно с ошибкой и завершится.
"""

from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtGui import QWindow

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "app" / "application.py"


class TestTheOrderOfStartup:
    """Порядок в `run()` — то единственное, что делает окно ожидания видимым."""

    def body(self) -> str:
        text = SOURCE.read_text(encoding="utf-8")
        start = text.index("    def run(self")
        end = text.index("\n    def ", start + 1)
        return text[start:end]

    def test_the_waiting_window_opens_before_the_long_work(self):
        """Ключевое требование: окно открывается раньше обновления и разметки.

        Ни один тест не зовёт `run()` целиком, поэтому строку
        `open_startup_window()` можно было удалить, оставив всё зелёным, —
        и человек снова смотрел бы несколько секунд в пустой экран.
        """
        body = self.body()
        order = [
            body.index("self.open_startup_window()"),
            body.index("self.update_components()"),
            body.index("self.load_qml()"),
            body.index("self._start_background_component_updates()"),
        ]

        assert order == sorted(order), (
            "важные компоненты должны завершиться до главного окна, фоновые — после"
        )

    def test_a_broken_markup_takes_the_window_away_too(self):
        """На пути отказа окно убирают тоже: цикла событий дальше не будет.

        Приложение покажет системное окно с ошибкой и завершится, а окно
        ожидания осталось бы висеть поверх сообщения о поломке.
        """
        body = self.body()

        assert re.search(
            r"except BaseException:\s*\n\s*self\.close_startup_window\(immediate=True\)", body
        ), (
            "окно ожидания останется висеть поверх окна с ошибкой"
        )


class TestASecondLaunchWhileStartingUp:
    """Щелчок по ярлыку, пока идёт долгое обновление, даёт хоть что-то."""

    def test_it_raises_the_waiting_window(self):
        """Ключевое требование: второй запуск показывает окно ожидания.

        Главного окна ещё нет, а у окна ожидания нет кнопки на панели
        задач: человек, щёлкнувший мимо, не мог его достать вовсе, а
        повторный запуск с ярлыка молча ничего не делал.
        """
        from mediadl.app import application as module

        seen: dict[str, object] = {}

        class Splash:
            def setProperty(self, name: str, value: object) -> None:
                seen[name] = value

            def requestActivate(self) -> None:
                seen["activated"] = True

        app = module.Application()
        app._window = None
        app._splash = Splash()  # type: ignore[assignment]

        app.show_window()

        assert seen == {"visible": True, "activated": True}


class TestWhenTheWaitingWindowLeaves:
    """Окно ожидания уходит по первому кадру главного, а не раньше."""

    def test_the_first_frame_takes_it_away(self):
        """Ключевое требование: между сборкой и первым кадром окно пустое.

        Разметка собрана — окно уже есть, но ещё ничего не нарисовало.
        Убери окно ожидания в этот миг, и человек увидит пустой
        прямоугольник вместо приложения.
        """
        text = SOURCE.read_text(encoding="utf-8")
        start = text.index("    def _on_frame(self")
        end = text.index("\n    def ", start + 1)

        assert "close_startup_window()" in text[start:end]

    def test_the_timeout_checks_for_a_frame_instead_of_hiding_the_warning(self):
        """Timeout cannot hide a visible main window that never drew a frame."""
        from mediadl.app import application as module

        assert module.SPLASH_LAST_CALL_MS >= 10_000
        assert "QTimer.singleShot(SPLASH_LAST_CALL_MS, self._on_startup_frame_timeout)" in (
            SOURCE.read_text(encoding="utf-8")
        )

    def test_visible_window_without_first_frame_keeps_splash_and_shows_error(
        self, monkeypatch, qapp,
    ):
        from mediadl.app import application as module

        app = module.Application()
        splash = _Splash()
        app._splash = splash  # type: ignore[assignment]
        app._window = _MainWindow(QWindow.Visibility.Windowed)  # type: ignore[assignment]
        confirmed: list[bool] = []
        monkeypatch.setattr(module.graphics, "confirm_working", lambda: confirmed.append(True))

        app._on_startup_frame_timeout()

        assert app._splash is splash and splash.visible
        assert app.startup().failed is True
        assert app.startup().what != "Готово"
        assert confirmed == []

        app._on_clean_exit()
        assert confirmed == [], "failed startup must not mark graphics as working"

        app._on_frame()
        assert confirmed == [True], "a real late frame proves graphics can render"
        assert app._splash is None

    def test_hidden_or_minimized_window_may_close_splash_without_frame(self):
        from mediadl.app import application as module

        for visibility in (
            QWindow.Visibility.Hidden,
            QWindow.Visibility.Minimized,
        ):
            app = module.Application()
            splash = _Splash()
            app._splash = splash  # type: ignore[assignment]
            app._window = _MainWindow(visibility)  # type: ignore[assignment]

            app._on_startup_frame_timeout()

            assert app._splash is None
            assert not splash.visible
            assert not app.startup().failed

    def test_clean_exit_before_first_frame_confirms_graphics(self, monkeypatch, qapp):
        from mediadl.app import application as module

        app = module.Application()
        confirmed: list[bool] = []
        monkeypatch.setattr(module.graphics, "confirm_working", lambda: confirmed.append(True))

        app._on_quit()
        assert app._shutdown_complete
        app._on_clean_exit()

        assert confirmed == [True]

    def test_error_state_has_an_exit_action(self):
        from mediadl.ui.controllers.startup_controller import READY, StartupController

        startup = StartupController()
        changed: list[bool] = []
        startup.changed.connect(lambda: changed.append(startup.failed))
        startup.fail("Главное окно не открылось")
        assert startup.failed and startup.what == "Главное окно не открылось"
        assert changed == [True]
        assert startup.metaObject().indexOfMethod("requestExit()") >= 0

        qml = (SOURCE.parents[1] / "ui" / "qml" / "SplashWindow.qml").read_text(
            encoding="utf-8"
        )
        assert "root.startup.failed" in qml
        assert "root.startup.requestExit()" in qml
        assert "Закрыть MDA" in qml

        startup.say(READY)
        assert not startup.failed


class _MainWindow:
    def __init__(self, visibility: QWindow.Visibility) -> None:
        self._visibility = visibility

    def isVisible(self) -> bool:
        return self._visibility != QWindow.Visibility.Hidden

    def visibility(self) -> QWindow.Visibility:
        return self._visibility

    def property(self, name: str) -> bool | QWindow.Visibility:
        if name == "visible":
            return self.isVisible()
        assert name == "visibility"
        return self._visibility


class _Splash:
    def __init__(self) -> None:
        self.visible = True

    def finish(self) -> None:
        self.visible = False

    def leave(self) -> None:
        self.visible = False

    def setProperty(self, name: str, value: bool) -> None:
        assert name == "visible"
        self.visible = value


class TestNothingIsTornDownWhileTheAppRuns:
    """Окно QML не сносят на ходу: это освобождение цепочки кадров D3D11.

    Драйвер видеокарты AMD падал с нарушением доступа, а приложение
    считало это отказом видеокарты и уезжало на программную отрисовку.
    `deleteLater` на выходе исполняется сразу после возврата из цикла
    событий — главное окно в этот момент ещё живо, и это тот же приём.
    """

    def test_the_waiting_engine_is_never_deleted(self):
        lines = SOURCE.read_text(encoding="utf-8").splitlines()
        code = " ".join(line for line in lines if not line.strip().startswith("#"))

        assert "deleteLater" not in code, (
            "движок окна сносится на ходу — драйвер видеокарты от этого падал"
        )
