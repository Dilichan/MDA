"""Правила, без которых приложение ломается на чужой машине.

Разработчик видит один экран, один драйвер и одну систему. Пользователь
ставит приложение на всё подряд. Здесь закреплено то, что на машине
разработчика не проявляется никогда — и потому не будет замечено, пока
не придёт обращение в поддержку.

Проверки статические: разбирается разметка, приложение не запускается.
Живой прогон под чужими условиями — `python -m checks.hardware`.
"""

from __future__ import annotations

import re

import pytest

from mediadl.utils.paths import qml_root

MAIN = qml_root() / "Main.qml"
DIALOGS = qml_root() / "dialogs"


def main_text() -> str:
    return MAIN.read_text(encoding="utf-8")


class TestWindowSize:
    """Окно обязано помещаться на экран, который есть у пользователя."""

    def test_size_comes_from_the_screen(self):
        """Ключевое требование: размеры считаются, а не задаются числом.

        1366×768 при масштабе 125% — это 1092×594 точки интерфейса.
        Окно 1180×800 туда не помещается, а нижний край с кнопками
        уезжает под панель задач. На мониторе разработчика этого не
        увидеть никогда.
        """
        text = main_text()
        for name in ("width", "height", "minimumWidth", "minimumHeight"):
            line = re.search(rf"^\s*{name}:\s*(.+)$", text, re.MULTILINE)
            assert line, f"в Main.qml нет свойства {name}"
            assert "Screen." in line.group(1), (
                f"{name} задано числом «{line.group(1).strip()}» — на экране "
                "меньше этого числа окно не поместится"
            )


class TestTray:
    """Прятать окно можно только туда, откуда его можно достать."""

    def test_hiding_happens_in_one_guarded_place(self):
        """Ключевое требование: `window.hide()` — только внутри hideToTray.

        Значка в области уведомлений может не быть: упавший Проводник,
        политика предприятия, сеанс без панели задач. Спрятанное в этом
        случае окно достать нечем — приложение продолжает работать
        процессом без единого следа на экране.
        """
        text = main_text()
        function = re.search(r"function hideToTray\(\)\s*\{(.+?)\n    \}", text, re.DOTALL)
        assert function, "в Main.qml нет функции hideToTray"
        assert "tray.available" in function.group(1), (
            "hideToTray прячет окно, не спросив, есть ли трей"
        )

        outside = text.replace(function.group(0), "")
        assert "window.hide()" not in outside, (
            "окно прячется в обход hideToTray — без проверки доступности трея"
        )

    def test_tray_icon_asks_the_system(self):
        text = main_text()
        line = re.search(
            r"^\s*visible:\s*(.+)$", text[text.index("SystemTrayIcon {") :], re.MULTILINE
        )
        assert line, "у значка трея нет привязки видимости"
        assert "tray.available" in line.group(0), (
            "значок показывается по настройке, не спросив систему"
        )

    def test_tray_icon_cannot_be_switched_off(self):
        """Ключевое требование: значок не выключается настройкой.

        Значок — единственный способ вернуть спрятанное окно. Выключатель у
        него означал бы «спрятать приложение без следа»: окно скрыто,
        значка нет, процесс работает, снять его можно диспетчером задач.
        """
        text = main_text()
        line = re.search(
            r"^\s*visible:\s*(.+)$", text[text.index("SystemTrayIcon {") :], re.MULTILINE
        )
        assert line
        assert "settingsController" not in line.group(1), (
            "видимость значка зависит от настройки — спрятанное окно может "
            "остаться без значка возврата"
        )

    def test_hidden_window_uses_a_system_notification(self):
        """Toast внутри уже скрытого окна пользователь физически не увидит."""
        text = main_text()
        function = re.search(r"function hideToTray\(\)\s*\{(.+?)\n    \}", text, re.DOTALL)
        assert function
        body = function.group(1)

        assert "tray.showMessage" in body
        assert "toastArea." not in body

    def test_offer_to_hide_depends_on_the_tray(self):
        """Кнопка «Свернуть в трей» не предлагается, когда трея нет."""
        dialog = (DIALOGS / "CloseDialog.qml").read_text(encoding="utf-8")
        button = re.search(r"AppButton\s*\{[^}]*?Свернуть в трей.*?\n            \}",
                           dialog, re.DOTALL)
        assert button, "в CloseDialog нет кнопки «Свернуть в трей»"
        assert "trayAvailable" in button.group(0), (
            "кнопка предлагается всегда, даже когда прятать некуда"
        )


class TestToastLifetime:
    """Невидимое или читаемое уведомление не должно исчезать по таймеру."""

    def test_timer_waits_for_a_visible_active_window_and_no_hover(self):
        text = (qml_root() / "components" / "ToastArea.qml").read_text(encoding="utf-8")
        timer = re.search(r"Timer\s*\{(.+?)\n\s*\}", text, re.DOTALL)
        assert timer, "в ToastArea нет таймера автозакрытия"
        body = timer.group(1)

        assert "root.visibleNow" in body
        assert "!toast.hovered" in body

    def test_eviction_also_releases_the_action_callback(self):
        text = (qml_root() / "components" / "ToastArea.qml").read_text(encoding="utf-8")

        assert "if (toastModel.count >= maxVisible)\n            dismiss(0);" in text
        assert "delete root._callbacks[token]" in text


class TestWindowSizeIsNotThemed:
    """Размер окна не зависит от набора оформления.

    Пока в привязке стоял токен набора, смена оформления пересчитывала её
    и схлопывала окно до стартового размера: растянутое пользователем
    пропадало без предупреждения. Набор со своим отступом двигал окно и
    сам — 1180×772 превращались в 740×740.

    Содержимое от набора меняться обязано — в этом весь смысл. Окно —
    нет: его размер выбрал пользователь.
    """

    @pytest.mark.parametrize("name", ["width", "height"])
    def test_size_binding_ignores_the_pack(self, name):
        text = main_text()
        line = re.search(rf"^\s*{name}:\s*(.+)$", text, re.MULTILINE)

        assert line, f"в Main.qml нет свойства {name}"
        assert "Theme." not in line.group(1), (
            f"{name} окна считается из набора: смена оформления сдвинет окно"
        )
