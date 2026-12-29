"""Мелочи интерфейса, о которых просили люди.

Каждая из них проверяется по разметке: это обещания вида «полоса справа»
и «одна длительность на всё движение» — их не поймать ни сборкой страницы
(она проходит), ни обходом (он смотрит геометрию), ни пикселями (цвет тут
ни при чём). Зато вернуть их назад правкой в одну строку легко, и тогда
человек снова пишет то же самое замечание.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
QML = ROOT / "src/mediadl/ui/qml"


class TestTheRightToControlIsNamedHonestly:
    """Галочка у участника отдаёт управление лентой всей комнаты.

    «Перемотка» звучит как «себе, у себя» — а на деле участник двигает
    просмотр всем сразу.
    """

    def test_the_checkbox_says_control(self):
        page = (QML / "pages/WatchPage.qml").read_text(encoding="utf-8")

        assert 'text: "управление"' in page
        assert 'text: "перемотка"' not in page

    def test_it_explains_what_it_gives(self):
        """Обещание подсказки — то же, что делает право.

        Пока «управление» давало одну перемотку, подпись обещала больше,
        чем умела: человек ставил галочку, участник жал пробел и получал
        отказ.
        """
        page = (QML / "pages/WatchPage.qml").read_text(encoding="utf-8")
        tooltip = page[page.index('text: "управление"'):][:600]

        assert "ставить на паузу" in tooltip
        assert "перематывать" in tooltip


class TestTheToastStripe:
    """Полоса-акцент у уведомления — справа.

    Уведомления приходят от правого края экрана, и цветная кромка должна
    быть там же, где взгляд уже находится.
    """

    def test_the_stripe_is_anchored_to_the_right(self):
        area = (QML / "components/ToastArea.qml").read_text(encoding="utf-8")
        stripe = area[area.index("Полоса-акцент"):]

        assert "anchors.right: parent.right" in stripe[:400]
        assert "anchors.left: parent.left" not in stripe[:400]

    def test_the_text_moves_away_from_the_stripe(self):
        """Иначе подпись упирается в кромку."""
        area = (QML / "components/ToastArea.qml").read_text(encoding="utf-8")

        assert "anchors.rightMargin: Theme.spacing + 4" in area


class TestFoldingTheSidebarIsOneMovement:
    """Меню сворачивается одним движением, а не тремя разными.

    Ширина ехала `animSlow`, значки — `animSlow`, подписи гасли
    `animFast`: три анимации кончались в разное время, и движение
    выглядело рваным.
    """

    def durations(self, text: str) -> set[str]:
        return set(re.findall(r"duration: Theme\.(anim\w+)", text))

    def test_the_sidebar_moves_with_one_duration(self):
        main = (QML / "Main.qml").read_text(encoding="utf-8")
        sidebar = main[
            main.index("id: sidebar"):main.index("Сначала ежедневный сценарий")
        ]

        assert "animSlow" not in sidebar, "ширина и значки едут дольше подписей"

    def test_the_menu_item_fades_as_long_as_the_menu_moves(self):
        item = (QML / "components/NavItem.qml").read_text(encoding="utf-8")
        label = item[item.index("opacity: control.collapsed"):]

        assert "duration: Theme.animNormal" in label[:900]

    def test_there_is_a_button_to_fold_it(self):
        """Узкое окно сворачивает меню само, а на широком решает человек."""
        main = (QML / "Main.qml").read_text(encoding="utf-8")

        assert "window.sidebar_collapsed" in main
        assert "Свернуть меню" in main

    def test_the_button_does_not_sit_on_the_app_mark(self):
        """Ключевое требование: у свёрнутого меню кнопка уходит под знак.

        Рядом со знаком в узкой полосе места нет, и кнопка наезжала прямо
        на него. Разметка при этом верна и жалоб QML нет — видно только
        глазами. Геометрию меряет `checks/pages.py` на настоящем окне,
        здесь дешёвая застава: вернуть кнопку на прежнее место значит
        снова привязать её к середине шапки.
        """
        main = (QML / "Main.qml").read_text(encoding="utf-8")
        block = main[main.index('objectName: "sidebarFold"'):][:700]

        assert "logoMark.y + logoMark.height" in block, "кнопка не под знаком"
        assert "anchors.verticalCenter" not in block, "кнопка снова в середине шапки"


class TestTheDownloadSectionIcon:
    def test_the_house_is_gone(self):
        """Раздел не «главная», а скачивание: домик там был странным."""
        main = (QML / "Main.qml").read_text(encoding="utf-8")
        block = main[main.index('text: "Загрузки"'):]

        assert "iconName: Icons.download" in block[:200]


class TestRoomOnboarding:
    def test_join_form_requires_a_server(self):
        """Форма входа и экран «Нужен сервер» не показываются одновременно."""
        page = (QML / "pages" / "WatchPage.qml").read_text(encoding="utf-8")
        join = page[page.index("id: joinLayout") - 250:page.index("id: joinLayout")]

        assert "watchController.serverUrl.length > 0" in join

    def test_missing_server_has_a_direct_action(self):
        page = (QML / "pages" / "WatchPage.qml").read_text(encoding="utf-8")
        empty = page[page.index('title: "Нужен сервер комнат"'):]

        assert 'actionText: "Открыть серверы"' in empty[:300]
        assert 'navigateTo("servers")' in empty[:300]


class TestKeyboardFocusIsVisible:
    def test_segmented_control_works_without_a_mouse(self):
        control = (QML / "components" / "SegmentedControl.qml").read_text(
            encoding="utf-8"
        )

        assert "activeFocusOnTab: true" in control
        assert "Keys.onPressed" in control
        for key in ("Qt.Key_Left", "Qt.Key_Right", "Qt.Key_Home", "Qt.Key_End"):
            assert key in control
        assert "Accessible.PageTabList" in control
        assert "Accessible.PageTab" in control

    def test_icon_buttons_name_themselves_and_show_focus(self):
        button = (QML / "components" / "IconButton.qml").read_text(
            encoding="utf-8"
        )

        assert "Accessible.name: tooltip" in button
        assert "hovered || activeFocus" in button
        assert "control.activeFocus ? Theme.borderWidth * 2" in button

    @pytest.mark.parametrize(
        "component",
        ["AppButton.qml", "NavItem.qml", "AppCheckBox.qml", "AppSwitch.qml"],
    )
    def test_controls_have_a_visible_focus_ring(self, component: str):
        text = (QML / "components" / component).read_text(encoding="utf-8")

        assert "activeFocus" in text
        assert "Theme.accent" in text


class TestSeekingByButtons:
    """Перемотка на десять секунд — не только клавишами.

    Клавиши знает не каждый, а мышь под рукой всегда. Кнопки стоят под
    лентой по краям — там, где их ищут, — и отматывают ровно на тот же
    шаг: число берётся у контроллера, а не пишется в разметке.
    """

    def bar(self) -> str:
        return (QML / "components/PlaybackBar.qml").read_text(encoding="utf-8")

    def test_the_buttons_live_inside_the_timeline_block(self):
        """Ключевое требование: одна видимость на ленту и кнопки.

        Условие «есть что перематывать» было только у ленты, и на пустом
        экране кнопки оставались одни. Пока они стоят на странице
        отдельно, условие приходится писать дважды — а два условия
        расходятся.
        """
        bar = self.bar()

        assert bar.index("SeekButtons {") > bar.index("AppSlider {"), (
            "кнопки выше ленты"
        )
        # Видимость одна на ленту и кнопки: у колонки, внутри которой стоят
        # оба. Сам блок прячется, только когда ролика нет вовсе: пока ролик
        # есть, он держит место, чтобы при смене серии ряд под ним не прыгал
        # (замеры обоих случаев — tests/unit/test_status_line.py).
        assert "readonly property bool shown: control.duration > 0" in bar
        assert bar.count("visible: control.shown") == 1, (
            "у ленты и кнопок снова разные условия видимости"
        )
        assert "required property bool clipOpen" in bar
        assert "visible: control.clipOpen || control.shown" in bar

        for name, controller in (
            ("PlayerPage.qml", "playerController"),
            ("WatchPage.qml", "watchController"),
        ):
            page = (QML / f"pages/{name}").read_text(encoding="utf-8")
            block = page[page.index("PlaybackBar {"):][:400]
            assert f"clipOpen: {controller}.clipOpen" in block, name

        for name in ("PlayerPage.qml", "WatchPage.qml"):
            page = (QML / f"pages/{name}").read_text(encoding="utf-8")
            assert "SeekButtons {" not in page, (
                f"{name} снова ставит кнопки сам — условие разойдётся с лентой"
            )

    def test_both_pages_give_the_block_a_controller(self):
        for name, controller in (
            ("PlayerPage.qml", "playerController"),
            ("WatchPage.qml", "watchController"),
        ):
            page = (QML / f"pages/{name}").read_text(encoding="utf-8")
            block = page[page.index("PlaybackBar {"):]

            assert f"controller: {controller}" in block[:400]

    def test_one_goes_left_and_the_other_right(self):
        component = (QML / "components/SeekButtons.qml").read_text(encoding="utf-8")
        back = component.index("Icons.seekBack")
        spacer = component.index("Layout.fillWidth: true", back)
        forward = component.index("Icons.seekForward")

        assert back < spacer < forward, "кнопки не разъехались по краям"

    def test_the_sign_is_a_circular_arrow(self):
        """Свой знак, а не что попало из соседних кнопок.

        Сначала здесь стояли стрелка «назад» и галка выпадающего списка —
        вид у пары получился случайным. Стрелка по кругу не путается с
        «предыдущий ролик», а на сколько перематывать, говорит подпись
        рядом (замер — tests/unit/test_playback_bar_qml.py).
        """
        component = (QML / "components/SeekButtons.qml").read_text(encoding="utf-8")
        glyphs = json.loads(
            (ROOT / "src/mediadl/resources/themes/default/theme.json").read_text(
                encoding="utf-8"
            )
        )["icons"]["glyphs"]

        assert "Icons.chevron" not in component
        assert "Icons.back" not in component
        for name in ("seekBack", "seekForward"):
            assert name in glyphs, f"знака {name} нет в наборе оформления"

    def test_the_step_is_the_same_as_for_the_keys(self):
        """Клавиши и кнопки обязаны отматывать одинаково."""
        from mediadl.ui.controllers.playback_controller import SEEK_STEP_SEC

        component = (QML / "components/SeekButtons.qml").read_text(encoding="utf-8")

        assert "controller.seekStep" in component
        assert "seekBy(-root.controller.seekStep)" in component
        assert int(SEEK_STEP_SEC) == 10

    def test_the_right_to_seek_is_given_once(self):
        """Прямой эфир не перематывается ни лентой, ни кнопками.

        `enabled` задаётся блоку целиком и наследуется детьми: страница
        пишет право один раз, и разойтись ему негде.
        """
        for name in ("PlayerPage.qml", "WatchPage.qml"):
            page = (QML / f"pages/{name}").read_text(encoding="utf-8")
            block = page[page.index("PlaybackBar {"):]
            block = block[:block.index("onSeekRequested")]

            assert block.count("enabled:") == 1
            assert "seekable" in block

        assert "enabled:" not in (QML / "components/SeekButtons.qml").read_text(
            encoding="utf-8"
        ), "кнопки решают за страницу, кому можно перематывать"


class TestTheCheckBoxSitsOnItsLabel:
    """Квадратик галочки стоит по середине букв, а не по середине строки.

    Строка текста выше самих букв на подъём и спуск: у Segoe UI Variable
    при кегле 13 середина строки и середина строчных букв расходятся на
    полтора пикселя. Квадратик, честно выровненный по середине строки,
    выглядит поднятым над словом — это и заметил человек на галочке
    «управление».

    Пикселями это не проверить: у платформы `offscreen`, на которой идут
    все отрисовочные проверки проекта, **нет ни одного шрифта** — метрики
    там выдуманные (подъём равен высоте, спуск ноль), и оба выравнивания
    дают одно и то же место. Поэтому здесь два захода: правило по
    разметке и разница по настоящим метрикам там, где шрифты есть.
    """

    def component(self) -> str:
        return (QML / "components/AppCheckBox.qml").read_text(encoding="utf-8")

    def test_the_box_is_aligned_to_the_letters(self):
        """Ключевое требование: равняемся на буквы, а не на строку."""
        text = self.component()

        assert "FontMetrics" in text, "метрики шрифта не спрашиваются вовсе"
        assert "metrics.ascent - metrics.xHeight / 2" in text
        assert "control.labelMiddle - height / 2" in text

    def test_a_box_without_a_label_stays_in_the_middle(self):
        """Равняться не на что — значит, просто по середине."""
        text = self.component()

        assert "control.text.length > 0" in text
        assert "(control.height - height) / 2" in text

    def test_the_two_middles_really_differ(self):
        """Число, ради которого всё это: полтора пикселя на живом шрифте.

        Идёт отдельным процессом с настоящей платформой Qt: у `offscreen`,
        на которой работают все остальные тесты, шрифтов нет ни одного, и
        метрики там выдуманные. Окно при этом не создаётся — нужен только
        доступ к шрифтам системы.

        Настоящей платформе на Linux нужен экран: без ``DISPLAY`` и
        ``WAYLAND_DISPLAY`` (SSH на Steam Deck) `xcb` не подключается, и Qt
        прерывает процесс раньше любого замера. Там проверка честно
        пропускается; на Windows, в контейнере с Xvfb и в сеансе Deck она идёт.
        """
        import subprocess

        if sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            pytest.skip(
                "нет настоящей платформы Qt: Linux без DISPLAY и WAYLAND_DISPLAY, "
                "шрифты системы спросить не у кого"
            )

        code = '''
from PySide6.QtGui import QFont, QFontDatabase, QFontMetricsF, QGuiApplication

QGuiApplication([])
assert QFontDatabase.families(), "шрифтов нет и в настоящей среде"
font = QFont("Segoe UI Variable Text")
font.setPixelSize(13)
metrics = QFontMetricsF(font)
line = metrics.height() / 2
letters = metrics.ascent() - metrics.xHeight() / 2
assert letters - line >= 1.0, f"середины сошлись: {line:.1f} и {letters:.1f}"
print(f"строка {line:.1f}, буквы {letters:.1f}")
'''
        environment = dict(os.environ)
        environment.pop("QT_QPA_PLATFORM", None)

        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True,
            encoding="utf-8", errors="replace", env=environment, timeout=120,
        )

        assert done.returncode == 0, done.stdout + done.stderr
