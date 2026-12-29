"""Одна рама на все страницы.

Поля страницы раньше задавала каждая страница сама, и они разъехались:
у шести было 28 точек по краям, у «Плеера» — ноль, заголовок упирался в
боковое меню. Ни один тест логики такого не замечает, а видно всем.

Теперь рама одна — `PageShell`. Эти проверки следят, чтобы страницы не
начали снова заводить свои поля и свои шапки.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mediadl.utils.paths import qml_root

PAGES = sorted((qml_root() / "pages").glob("*.qml"))

# Корневой элемент файла: первая строка вида «Что-то {» без отступа.
_ROOT = re.compile(r"^(\w+)\s*\{", re.MULTILINE)


def root_element(path: Path) -> str:
    match = _ROOT.search(path.read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def test_pages_exist():
    """Иначе остальные проверки молча пройдут на пустом списке."""
    assert len(PAGES) >= 7


@pytest.mark.parametrize("page", PAGES, ids=lambda path: path.stem)
class TestOneShell:
    def test_root_is_the_shell(self, page: Path):
        """Ключевое требование: поля и шапка у всех из одного места."""
        assert root_element(page) == "PageShell", (
            f"{page.name} начинается с {root_element(page)!r}. "
            "Страница обязана быть PageShell — иначе её поля разойдутся "
            "с остальными."
        )

    def test_no_own_outer_padding(self, page: Path):
        """Свой внешний отступ — это и есть разъезд, который чинили."""
        text = page.read_text(encoding="utf-8")
        offenders = [
            line.strip()
            for line in text.split("\n")
            if re.search(r"anchors\.margins:\s*Theme\.spacingHuge", line)
            or re.search(r"Layout\.(left|right)Margin:\s*Theme\.spacingHuge", line)
        ]

        assert not offenders, (
            f"{page.name} задаёт внешние поля сам: {offenders}. "
            "Поля даёт PageShell."
        )

    def test_no_own_header(self, page: Path):
        """Шапку рисует рама: у неё же поля и предел ширины."""
        text = page.read_text(encoding="utf-8")

        assert "PageHeader {" not in text, (
            f"{page.name} создаёт свой PageHeader. "
            "Заголовок задаётся свойствами title/subtitle у PageShell."
        )


class TestShellItself:
    def test_shell_reads_sizes_from_the_theme(self):
        """Ни одного отступа числом — иначе набор оформления их не тронет."""
        text = (qml_root() / "components" / "PageShell.qml").read_text(encoding="utf-8")
        code = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        code = "\n".join(
            line for line in code.split("\n") if not line.strip().startswith("//")
        )

        numbers = set(re.findall(r"\b(\d{2,})\b", code))

        # Числами задаются только пороги ширины окна и предел содержимого:
        # это границы поведения, а не размеры оформления.
        assert numbers <= {"600", "800", "1240"}, (
            f"в PageShell появились размеры числом: {sorted(numbers)}"
        )


class TestSidebarBlocks:
    """Меню делится на блоки, и делится в назначенных местах.

    Совместный просмотр, серверы и плеер — основной путь. Загрузка со своей
    очередью и историей идёт следом, конвертер — последним. Порядок в меню
    задаётся вручную, поэтому следующая правка легко вернёт всё как было —
    заметить это можно только глазами.

    Раздел совместного просмотра с Protocol 14 называется «Комнаты», а не
    «Вместе»: в нём теперь список открытых комнат всех серверов, и одно
    имя раздела у всех клиентов (`CLAUDE.md` → «Обнаружение комнат»).
    Проверки ниже ждали прежнее имя; требование — главный сценарий выше
    черты и первым в меню — осталось прежним, сменилась только подпись.
    """

    ROOMS = "Комнаты"

    @staticmethod
    def menu_items() -> list[str]:
        """Подписи разделов бокового меню по порядку, `NavDivider` — чертой."""
        text = (qml_root() / "Main.qml").read_text(encoding="utf-8")
        sidebar = text[: text.index("Item { Layout.fillHeight: true }")]
        return re.findall(r'NavDivider \{\}|text: "([^"]+)"\n\s+iconName', sidebar)

    def test_blocks_are_separated_once(self):
        items = self.menu_items()

        assert items.count("") == 1, f"черта в меню не одна: {items}"

    def test_primary_scenarios_live_above_the_line(self):
        """Комнаты, серверы и плеер — над чертой, загрузки — под ней.

        Первым пунктом раньше стояло «Вместе»; раздел переименован в
        «Комнаты» вместе с переходом на список комнат (Protocol 14).
        """
        items = self.menu_items()
        line = items.index("")

        assert items[:line] == [self.ROOMS, "Серверы", "Плеер"]
        assert items[line + 1:] == ["Загрузки", "Конвертер"]

    def test_servers_are_a_section_and_not_a_setting(self):
        """Ключевое требование: серверам отведён раздел, а не строка.

        Их несколько — свой и по одному от каждого друга, — у каждого своё
        имя, адрес и сертификат. Поле в настройках означало бы один сервер
        на всё приложение.
        """
        text = (qml_root() / "Main.qml").read_text(encoding="utf-8")
        sidebar = text[: text.index("Item { Layout.fillHeight: true }")]

        assert '"Серверы"' in sidebar
        assert "ServersPage" in text, "страница серверов не подключена"
        settings = (qml_root() / "pages" / "SettingsPage.qml").read_text(encoding="utf-8")
        assert "watch.server_url" not in settings

    def test_menu_starts_with_the_primary_scenario(self):
        """Меню открывается совместным просмотром — теперь это «Комнаты».

        Прежде проверка ждала «Вместе»: имя раздела сменилось в Protocol 14,
        место первым пунктом — нет.
        """
        assert self.menu_items()[0] == self.ROOMS

    def test_download_cycle_is_one_sidebar_section(self):
        """Новая задача, очередь и история не занимают три пункта меню."""
        items = self.menu_items()

        assert items.count("Загрузки") == 1
        assert "Очередь" not in items
        assert "История" not in items


class TestDownloadTabs:
    """Три прежних экрана воспринимаются как один раздел загрузок."""

    QML = qml_root()

    def test_tabs_name_all_three_stages_once(self):
        tabs = (self.QML / "components" / "DownloadTabs.qml").read_text(
            encoding="utf-8"
        )

        assert tabs.count('"text": "Добавить"') == 1
        assert tabs.count('"text": "Очередь"') == 1
        assert tabs.count('"text": "История"') == 1

    @pytest.mark.parametrize("page", ["HomePage.qml", "QueuePage.qml", "HistoryPage.qml"])
    def test_each_download_page_has_the_same_tabs(self, page: str):
        text = (self.QML / "pages" / page).read_text(encoding="utf-8")

        assert "DownloadTabs {" in text


class TestPagesAreBuiltWhenOpened:
    """Восемь страниц, собранных на запуске, — это полторы секунды пустоты.

    Столько стоила разметка до появления окна: больше, чем база, поиск
    компонентов и все контроллеры вместе. Человеку в эту секунду нужна
    одна страница — та, на которую он смотрит.
    """

    MAIN = (Path(__file__).resolve().parents[2]
            / "src" / "mediadl" / "ui" / "qml" / "Main.qml")

    def test_every_page_goes_through_the_lazy_holder(self):
        text = self.MAIN.read_text(encoding="utf-8")
        names = sorted(
            path.stem
            for path in (self.MAIN.parent / "pages").glob("*.qml")
        )

        assert len(names) >= 8, f"страниц найдено: {names}"
        for name in names:
            assert f'page: "{name}"' in text, f"{name} не открывается через LazyPage"
            assert f"{name} {{" not in text, f"{name} собирается на запуске, а не при открытии"


class TestWindowTransparencyIsNeverAnimated:
    """Прозрачность окна — не оформление, а layered window поверх D3D11.

    Плавное проявление главного окна и угасание окна ожидания роняли
    драйвер видеокарты AMD (`amdxx64.dll`, нарушение доступа) через две
    секунды после запуска. Приложение считало это отказом видеокарты,
    спускалось на программную отрисовку — и у человека пропадали половина
    меню и содержимое страниц.

    Живым проверкам прозрачность окна нужна: они рисуют настоящее окно, но
    человеку его не показывают. Им она выставляется один раз и не
    трогается.
    """

    ROOT = Path(__file__).resolve().parents[2] / "src" / "mediadl"
    QML = ROOT / "ui" / "qml"

    # Прозрачность самого окна — это его свойство верхнего уровня. У
    # элементов внутри сцены она своя и анимируется сколько угодно: там
    # это обычная альфа, никакого layered window.
    WAYS = (
        # Источник значения или Behavior прямо на корне файла — окно и есть
        # корень, поэтому смотрим отступ в четыре пробела.
        re.compile(r"^    Behavior\s+on\s+opacity", re.MULTILINE),
        re.compile(
            r"^    (?:NumberAnimation|PropertyAnimation|OpacityAnimator)\s+on\s+opacity",
            re.MULTILINE,
        ),
        # Анимация, наведённая на окно по имени.
        re.compile(r"target:\s*(?:root|window)\b[^}]*?propert(?:y|ies):\s*\"[^\"]*opacity",
                   re.DOTALL),
        re.compile(r"OpacityAnimator\s*\{[^}]*?target:\s*(?:root|window)\b", re.DOTALL),
    )

    def windows(self) -> list[Path]:
        """Файлы разметки, которые заводят своё окно. Их два, и оба важны."""
        found = [
            markup
            for markup in sorted(self.QML.rglob("*.qml"))
            if re.search(r"^(?:Application)?Window\s*\{", markup.read_text(encoding="utf-8"),
                         re.MULTILINE)
        ]
        assert found, "окон в разметке не нашлось — проверять нечего"
        return found

    def test_no_window_animates_its_own_opacity(self):
        offenders: list[str] = []
        for markup in self.windows():
            text = markup.read_text(encoding="utf-8")
            if any(way.search(text) for way in self.WAYS):
                offenders.append(markup.name)

        assert not offenders, "окно анимирует свою прозрачность: " + ", ".join(offenders)

    def test_python_does_not_animate_it_either(self):
        """Из Python прозрачность своих окон тоже не двигают.

        Окно проигрывателя — не в счёт: оно чужого процесса и рисуется не
        нами, там прозрачность и задумана (`playback_controller`).
        """
        offenders: list[str] = []
        for source in sorted((self.ROOT / "app").rglob("*.py")):
            text = source.read_text(encoding="utf-8")
            if 'b"opacity"' in text or "setOpacity(" in text or '"opacity"' in text:
                offenders.append(source.name)

        assert not offenders, "прозрачность окна двигают из Python: " + ", ".join(offenders)


class TestNoticesAreHeardByTheWindow:
    """Уведомление слушает окно, а не страница, которую могут не открыть.

    Пока «История очищена», «Ссылка скопирована» и «Не удалось удалить
    запись» слушала страница «Настройки», а страницы собирались на
    запуске, всё работало. Теперь страница собирается при первом открытии:
    человек удалял запись в «Истории» и не видел ни строчки, пока хоть раз
    не зайдёт в «Настройки».
    """

    QML = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"

    def heard_by(self, markup: Path) -> set[str]:
        """Кого слушает разметка на предмет уведомлений."""
        import re

        text = markup.read_text(encoding="utf-8")
        return {
            block.group(1)
            for block in re.finditer(
                r"Connections\s*\{\s*target:\s*(\w+)(.*?)\n    \}", text, re.DOTALL
            )
            if "onNotice" in block.group(2)
        }

    def test_pages_do_not_listen(self):
        deaf = [
            page.name
            for page in sorted((self.QML / "pages").glob("*.qml"))
            if "onNotice" in page.read_text(encoding="utf-8")
        ]

        assert not deaf, "страница слушает уведомления, которых не услышит: " + ", ".join(deaf)

    def test_the_window_hears_settings_and_history(self):
        heard = self.heard_by(self.QML / "Main.qml")

        assert {"settingsController", "historyController"} <= heard, heard
