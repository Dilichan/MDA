"""Удаление приложения — кнопкой в настройках.

Найти деинсталлятор человеку негде: установка идёт в профиль, а не в
«Program Files», и в «Параметрах → Приложения» его находят не все. Ярлык
в папке программы есть, но папку эту ещё надо открыть.

Спрашивает приложение, а деинсталлятор работает молча. Своё окно тот
рисует средствами Windows — зелёная полоса, светлые кнопки, заголовок в
цвете системы, — и тёмная шапка поверх этого делала окно не похожим ни
на приложение, ни на систему.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from mediadl.app import single_instance
from mediadl.services import installer
from mediadl.ui.controllers import settings_controller as module

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src" / "mediadl" / "ui" / "qml"
PAGE = QML / "pages" / "SettingsPage.qml"
DIALOG = QML / "dialogs" / "UninstallDialog.qml"
MAIN = QML / "Main.qml"


class Boot:
    """Подготовка окружения ровно в том виде, в каком её ждёт контроллер."""

    ffmpeg_path = None
    ffprobe_path = None
    ytdlp_version = "2026.08.19"
    warnings: tuple[str, ...] = ()

    @property
    def ytdlp_version_text(self) -> str:
        return self.ytdlp_version


@pytest.fixture
def controller(settings, monkeypatch, tmp_path, settings_controller_factory):
    monkeypatch.setattr(module.paths, "executable_dir", lambda: tmp_path)
    return settings_controller_factory(Boot()), tmp_path


@pytest.fixture
def started(monkeypatch) -> list[list[str]]:
    """Чем запускали деинсталлятор. Сам он в проверке не запускается."""
    seen: list[list[str]] = []
    monkeypatch.setattr(
        module.subprocess, "Popen", lambda command, **_rest: seen.append(list(command))
    )
    return seen


class TestTheUninstallerIsFoundBesideTheProgram:
    def test_it_is_seen_when_installed(self, controller):
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")

        assert control.canUninstall is True

    def test_running_from_sources_offers_nothing(self, controller):
        """Ключевое требование: удалять нечего — кнопки нет.

        Из исходников приложение не установлено, и кнопка вела бы в
        никуда: человек нажал бы её и не понял, почему ничего не вышло.
        """
        control, _folder = controller

        assert control.canUninstall is False


class TestLinuxUninstaller:
    def test_installed_appimage_finds_sibling_script(self, tmp_path, monkeypatch):
        appimage = tmp_path / "MDA.AppImage"
        appimage.write_bytes(b"app")
        uninstaller = tmp_path / installer.LINUX_UNINSTALLER
        uninstaller.write_text("#!/bin/sh\n", encoding="utf-8")
        monkeypatch.setattr(installer.sys, "platform", "linux")
        monkeypatch.setenv("APPIMAGE", str(appimage))

        assert installer.uninstaller() == uninstaller
        assert installer.uninstall_command(uninstaller, purge=False, pid=42) == [
            str(uninstaller), "--yes", "--keep-data", "--wait-pid", "42"
        ]
        assert installer.uninstall_command(uninstaller, purge=True, pid=43) == [
            str(uninstaller), "--yes", "--purge-data", "--wait-pid", "43"
        ]

    def test_portable_appimage_has_no_uninstall_button(self, tmp_path, monkeypatch):
        monkeypatch.setattr(installer.sys, "platform", "linux")
        monkeypatch.setenv("APPIMAGE", str(tmp_path / "MDA.AppImage"))

        assert installer.uninstaller() is None


class TestPressingItStartsTheRemoval:
    def test_the_uninstaller_is_launched_and_the_app_leaves(self, controller, started):
        """Ключевое требование: приложение уходит с дороги.

        Деинсталлятор не сможет убрать файлы, которые держит запущенная
        программа, — и удаление кончится половиной.
        """
        control, folder = controller
        program = folder / installer.UNINSTALLER
        program.write_bytes(b"MZ")
        left: list[bool] = []
        control.quitRequested.connect(lambda: left.append(True))

        control.uninstall(False)

        assert started and started[0][0] == str(program)
        assert left == [True], "приложение осталось держать свои файлы"

    def test_it_shows_no_windows_of_its_own(self, controller, started):
        """Ключевое требование: деинсталлятор работает молча.

        Вопросы задаёт приложение — своим окном и в своём оформлении.
        Чужое окно мы не красим: полосу и кнопки в нём рисует Windows.
        """
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")

        control.uninstall(False)

        assert installer.SILENTLY in started[0]
        assert installer.KEEP_DATA in started[0], "данные удалились бы без спроса"
        assert installer.PURGE_DATA not in started[0]

    def test_the_answer_about_data_reaches_the_uninstaller(self, controller, started):
        """Галочка «удалить и данные» — единственное, что их удаляет."""
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")

        control.uninstall(True)

        assert installer.PURGE_DATA in started[0]
        assert installer.KEEP_DATA not in started[0]

    def test_the_uninstaller_is_told_whom_to_wait_for(self, controller, started):
        """Ключевое требование: ждать нас деинсталлятор будет по факту.

        О конце процесса Windows сообщает точно. Отсчёт секунд «наверное,
        уже закрылось» на медленной машине оставил бы половину программы
        на диске, и человек прочитал бы это как поломку.
        """
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")

        control.uninstall(False)

        assert f"{installer.AFTER_PROCESS}{os.getpid()}" in started[0]

    def test_without_an_uninstaller_it_says_so(self, controller):
        control, _folder = controller
        said: list[tuple[str, str]] = []
        control.notice.connect(lambda text, kind: said.append((text, kind)))
        control.quitRequested.connect(
            lambda: pytest.fail("закрылись, не начав удаления")
        )

        control.uninstall(False)

        assert said and said[-1][1] == "warning"

    def test_a_failed_start_does_not_close_the_app(self, controller, monkeypatch):
        """Не запустился — остаёмся работать и говорим об этом.

        Закрыться, не начав удаления, значит просто выключить приложение
        по нажатию «Удалить».
        """
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")
        said: list[tuple[str, str]] = []
        control.notice.connect(lambda text, kind: said.append((text, kind)))
        control.quitRequested.connect(
            lambda: pytest.fail("закрылись, не начав удаления")
        )

        def refuse(*_args, **_rest):
            raise OSError("нечем запустить")

        monkeypatch.setattr(module.subprocess, "Popen", refuse)

        control.uninstall(False)

        assert said and said[-1][1] == "error"


class TestLeavingIsNotTheOrdinaryClose:
    """Обычное закрытие спрашивает, свернуть ли в трей. Удаление — нет.

    Вопрос выглядел недоделкой, но хуже другое: пока человек его читал,
    приложение держало свои файлы, а деинсталлятор уже пытался их убрать
    и заканчивал словами «часть элементов не удалось удалить».
    """

    def test_the_window_is_told_to_leave_for_good(self):
        """Ключевое требование: просьба уйти доходит до окна.

        Закрытие окна поднимает тот самый вопрос про трей. Мимо него
        уходит только `forceQuit`.
        """
        main = MAIN.read_text(encoding="utf-8")
        start = main.index("target: settingsController")
        near = main[start:start + 200]

        assert "onQuitRequested" in near
        assert "forceQuit()" in near

    def test_nobody_quits_around_the_window(self):
        """Мимо окна выход не зовут: вопрос о трее так не снимается."""
        source = (ROOT / "src" / "mediadl" / "ui" / "controllers"
                  / "settings_controller.py").read_text(encoding="utf-8")

        assert "QCoreApplication.quit" not in source


class TestTheButtonIsWhereItWasAsked:
    def test_it_sits_at_the_very_bottom(self):
        """Дословно: «в настройках в самом низу».

        Опасная кнопка внизу и не бывает нажата случайно: до неё надо
        доскроллить всю страницу.
        """
        page = PAGE.read_text(encoding="utf-8")
        removal = page.index("uninstallDialog.open()")
        about = page.index('text: "MDA " + appController.appFullVersion')

        assert removal > about, "удаление оказалось выше сведений о программе"

    def test_it_hides_when_there_is_nothing_to_remove(self):
        page = PAGE.read_text(encoding="utf-8")

        assert (
            'visible: page.settingsGroup === "general" '
            '&& settingsController.canUninstall'
        ) in page


class TestTheQuestionIsAskedByTheApplication:
    def test_the_dialog_asks_about_the_data(self):
        """Ключевое требование: о данных спрашиваем мы, а не Windows.

        Оба вопроса — «удалять ли» и «удалять ли данные» — в одном окне
        приложения. Деинсталлятор задавал их двумя системными окнами
        подряд, посреди тёмного приложения.
        """
        dialog = DIALOG.read_text(encoding="utf-8")

        assert "settingsController.uninstall(purgeCheck.checked)" in dialog
        assert "AppCheckBox" in dialog

    def test_the_data_are_kept_unless_asked(self):
        """Галочка снята каждый раз, когда окно открывают заново.

        Свойство `checked` пережило бы закрытие: человек, однажды решивший
        стереть всё и передумавший, нашёл бы галочку на месте.
        """
        dialog = DIALOG.read_text(encoding="utf-8")

        assert "onOpened: purgeCheck.checked = false" in dialog


class TestTheInstallerIsToldWeAreRunning:
    """Пока приложение работает, его файлы заняты — и об этом надо сказать.

    Деинсталлятор из меню «Пуск», запущенный при живом приложении, убирал
    что мог и заканчивал словами «часть элементов не удалось удалить».
    Мьютекс с известным установщику именем превращает это в понятное
    «закройте MDA».
    """

    def test_both_sides_call_it_the_same(self):
        """Ключевое требование: имена совпадают.

        Разойдясь, они не сломают ни сборку, ни тесты: установщик просто
        перестанет замечать работающее приложение — молча и навсегда.
        """
        installer = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")

        assert f"AppMutex={single_instance.INSTALLER_MUTEX}" in installer

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="мьютекс AppMutex есть только у установщика Inno Setup в Windows",
    )
    def test_we_stop_saying_it_before_removing_ourselves(self, controller,
                                                        monkeypatch):
        """Ключевое требование: заявление снято **до** запуска.

        Не сняв его, приложение получило бы от запущенного им
        деинсталлятора собственное «закройте MDA» — про себя. Порядок и
        проверяется: в мгновение запуска мьютекса быть уже не должно.
        Ждать нас деинсталлятор будет по номеру процесса.
        """
        control, folder = controller
        (folder / installer.UNINSTALLER).write_bytes(b"MZ")
        single_instance.tell_the_installer_we_are_here()
        assert single_instance._installer_mutex is not None, "заявления не было"

        at_launch: list[object] = []
        monkeypatch.setattr(
            module.subprocess, "Popen",
            lambda _command, **_rest: at_launch.append(
                single_instance._installer_mutex
            ),
        )

        control.uninstall(False)

        assert at_launch == [None], "деинсталлятор запущен при живом заявлении"

    def test_outside_windows_there_is_no_one_to_tell(self, monkeypatch):
        """Ключевое требование: вне Windows заявления нет, и снимать его не падает.

        Установщика с `AppMutex` на Linux нет, как нет и `ctypes.windll`:
        попытка создать мьютекс уронила бы приложение на запуске, а кнопка
        «Удалить приложение» — на снятии заявления.
        """
        monkeypatch.setattr(single_instance.sys, "platform", "linux")
        monkeypatch.setattr(single_instance, "_installer_mutex", None)

        single_instance.tell_the_installer_we_are_here()

        assert single_instance._installer_mutex is None, "вне Windows заявлять некому"
        single_instance.stop_telling_the_installer()
        assert single_instance._installer_mutex is None
