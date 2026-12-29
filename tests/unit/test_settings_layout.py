"""Настройки: что видно сразу, что спрятано и чего больше нет.

Шестьдесят строк на одной странице пользователь не читает — он их
пролистывает. Поэтому строка, смысл которой понятен только тому, кто знает
устройство приложения, помечается ``advanced: true`` и по умолчанию не
показывается.

Проверяется разметкой, а не на глаз: строки добавляют по одной, и без
проверки страница за полгода возвращается к прежнему виду.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from mediadl.config.settings import RETIRED_KEYS, SETTINGS_VERSION, AppSettings

QML = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"
PAGE = QML / "pages" / "SettingsPage.qml"


def test_debug_settings_offer_secure_diagnostic_target_and_removal():
    source = PAGE.read_text(encoding="utf-8")
    before, after = source.split('label: "Сервер отладочных журналов"', 1)
    section = before.rsplit("SettingsRow {", 1)[1] + after.split(
        "SettingsRow {", 1
    )[0]
    assert 'visible: page.s.advanced.log_level === "DEBUG"' in section
    assert "watchController.servers.filter(function(server) { return server.secure; })" in section
    assert "watchController.selectDiagnosticServer(server.id)" in section
    assert "diagnosticConsentDialog.show(server.id, server.name, server.url, true)" in section
    assert 'visible: watchController.diagnosticServerId !== ""' in section
    assert "watchController.clearDiagnosticServer()" in section


def rows(text: str | None = None) -> list[tuple[str, bool]]:
    """Все строки страницы: подпись и признак расширенной."""
    found: list[tuple[str, bool]] = []
    advanced = False
    for line in (text if text is not None else PAGE.read_text(encoding="utf-8")).split("\n"):
        if re.match(r"^\s+advanced: true", line):
            advanced = True
            continue
        label = re.match(r'^\s+label: "(.+)"$', line)
        if label:
            found.append((label.group(1), advanced))
            advanced = False
    return found


def sections() -> list[tuple[str, bool, list[tuple[str, bool]]]]:
    """Разделы страницы: заголовок, признак расширенного и его строки."""
    found: list[tuple[str, bool, list[tuple[str, bool]]]] = []
    for chunk in PAGE.read_text(encoding="utf-8").split("SettingsSection {")[1:]:
        head, marker, tail = chunk.partition("SettingsRow {")
        title = re.search(r'title: "(.+)"', head)
        found.append((
            title.group(1) if title else "?",
            bool(re.search(r"^\s+advanced: true", head, re.MULTILINE)),
            rows(marker + tail),
        ))
    return found


class TestOrdinaryUserSeesLess:
    def test_page_is_not_a_wall_of_settings(self):
        """Ключевое требование: по умолчанию видно заметно меньше половины."""
        visible = [label for label, advanced in rows() if not advanced]

        assert len(visible) < len(rows()) * 0.65, (
            f"видно сразу {len(visible)} строк из {len(rows())} — "
            "страница снова превращается в стену"
        )

    @pytest.mark.parametrize("label", [
        "Только IPv4",
        "Свой путь к FFmpeg",
        "Уровень логирования",
    ])
    def test_settings_for_those_who_know_are_hidden(self, label):
        """Их нельзя выставить осмысленно, не зная устройства приложения."""
        assert (label, True) in rows(), f"«{label}» обязана быть расширенной"

    @pytest.mark.parametrize("label", [
        "Папка загрузок",
        "Тема оформления",
        "Ограничение скорости",
        "При совпадении имени файла",
        "Аппаратное ускорение",
        "Имя в комнате",
        "Логи приложения",
        "Временные файлы",
    ])
    def test_everyday_settings_stay_visible(self, label):
        """Прятать их нельзя: за ними приходят чаще всего.

        «Логи приложения» и «Временные файлы» — не про любопытство, а про
        разбор поломки: их просит поддержка, и искать переключатель в такой
        момент пользователь не должен.
        """
        assert (label, False) in rows(), f"«{label}» спрятана, а нужна всем"

    def test_hidden_rows_do_not_take_height(self):
        """Скрытая строка обязана выпасть из раскладки.

        `visible: false` выключает элемент и в ColumnLayout. Без этого
        карточка раздела осталась бы прежнего роста с пустотой внутри —
        ровно та поломка, ради которой у Card задаётся высота вручную.
        """
        row = (QML / "components" / "SettingsRow.qml").read_text(encoding="utf-8")

        assert "visible: !root.advanced || settingsController.showAdvanced" in row


class TestSettingsHaveAnOwner:
    """На странице видно, к какой части приложения относится настройка."""

    def test_user_facing_groups_include_the_statistics_page(self):
        text = PAGE.read_text(encoding="utf-8")
        model = re.search(
            r'objectName: "settingsGroups".*?model: \[(.*?)\]\s*onActivated:',
            text,
            re.DOTALL,
        )

        assert model is not None
        labels = re.findall(r'"text": "([^"]+)"', model.group(1))
        values = re.findall(r'"value": "([^"]+)"', model.group(1))
        assert labels == [
            "Общие",
            "Загрузка видео",
            "Плеер и комнаты",
            "Статистика",
        ]
        assert values == ["general", "download", "player", "statistics"]

    def test_every_section_belongs_to_exactly_one_of_the_groups(self):
        text = PAGE.read_text(encoding="utf-8")
        allowed = {"general", "download", "player"}

        for chunk in text.split("SettingsSection {")[1:]:
            head = chunk.partition("SettingsRow {")[0]
            groups = re.findall(
                r'visible: page\.settingsGroup === "([^"]+)"', head
            )
            assert len(groups) == 1, head
            assert groups[0] in allowed

    def test_pause_auto_hide_is_explained_as_shared(self):
        text = PAGE.read_text(encoding="utf-8")

        assert 'label: "Прятать окно на долгой паузе"' in text
        assert 'settingsController.set("watch.auto_hide_on_pause", checked)' in text
        assert '"watch.auto_hide_pause_seconds", text' in text
        assert 'Действует и в «Плеере», и в комнате' in text


class TestRetiredSettings:
    def test_dead_settings_are_gone_from_the_model(self):
        """Их значение не читал никто, а в интерфейсе они выглядели рычагами.

        Смотрим на поля модели, а не на атрибуты: имя может остаться
        вычисляемым свойством. Так и вышло с `diagnostic_logging` — он
        больше не хранится в файле, а считается по уровню журнала.
        """
        settings = AppSettings()

        for group, keys in RETIRED_KEYS.items():
            stored = set(getattr(settings, group).model_fields)
            for key in keys:
                assert key not in stored, f"{group}.{key} всё ещё хранится в настройках"

    def test_saving_tags_checkbox_is_gone(self):
        """«Сохранять теги» ничего не делала: теги включает «Записывать
        метаданные в файл» из другого раздела. Две галочки про одно и то же,
        и переключалась не та."""
        assert "Сохранять теги" not in [label for label, _ in rows()]

    def test_old_file_loses_dead_keys_but_keeps_the_rest(self, tmp_path):
        """Ключевое требование: уборка не трогает выбор пользователя.

        pydantic лишние ключи молча игнорирует, поэтому без явной уборки они
        пережили бы любое число обновлений и всплыли бы при следующей
        попытке завести настройку с тем же именем.
        """
        path = tmp_path / "settings.json"
        path.write_text(json.dumps({
            "version": 4,
            "general": {"theme": "dark", "legal_notice_accepted": True,
                        "minimize_to_tray": False},
            "download": {"speed_limit_kib": 700, "max_concurrent": 4,
                         "confirm_before_queue": False},
            "audio": {"format": "flac", "embed_tags": False},
            "network": {"force_ipv4": True, "proxy_host": "127.0.0.1",
                        "user_agent": "Chrome/126", "timeout": 30},
            "window": {"width": 900, "maximized": True},
        }), encoding="utf-8")

        loaded = AppSettings.load(path)
        saved = json.loads(path.read_text(encoding="utf-8"))

        assert saved["version"] == SETTINGS_VERSION
        assert "legal_notice_accepted" not in saved["general"]
        # Уборка идёт на любом переходе версии: имя вычеркнули в пятой, а
        # файл пришёл из четвёртой — своей ветки под каждое имя нет.
        assert "minimize_to_tray" not in saved["general"]
        assert "user_agent" not in saved["network"]
        assert "timeout" not in saved["network"]
        assert "proxy_host" not in saved["network"]
        assert "confirm_before_queue" not in saved["download"]
        assert "max_concurrent" not in saved["download"]
        assert "embed_tags" not in saved["audio"]
        assert "maximized" not in saved["window"]
        # Выбранное пользователем осталось нетронутым.
        assert loaded.general.theme == "dark"
        assert loaded.download.speed_limit_kib == 700
        assert loaded.audio.format == "flac"
        assert loaded.network.force_ipv4 is True
        assert loaded.window.width == 900


class TestNothingIsAskedTwice:
    """Две настройки про одно решение — это конфликт, а не выбор."""

    def test_tray_toggle_is_gone(self):
        """Ключевое требование: про трей спрашивают один раз.

        «Сворачивать в системный трей» и «Поведение при закрытии окна»
        отвечали на один вопрос и могли противоречить друг другу: закрытие
        прячет окно в трей, а значок трея выключен. Осталось поведение при
        закрытии; значок показывается всегда, когда система его даёт.
        """
        assert "Сворачивать в системный трей" not in [label for label, _ in rows()]

    def test_diagnostic_toggle_follows_the_log_level(self):
        """Отдельный флажок «Подробная диагностика» убран.

        Он стоял рядом с уровнем журнала и отвечал на тот же вопрос:
        «нужны подробности?». Теперь подробности yt-dlp приходят вместе с
        уровнем DEBUG — проверяется в test_ytdlp_arguments.
        """
        assert "Подробная диагностика" not in [label for label, _ in rows()]

    @pytest.mark.parametrize("label", ["Прозрачность окна", "Горячие клавиши"])
    def test_player_window_controls_live_next_to_the_player(self, label):
        """Их место — рядом с плеером, а не в настройках.

        Блок «Окно плеера поверх окон» есть и на «Плеере», и в «Совместном
        просмотре». Копия на странице настроек меняла то же самое, но
        смотреть на результат приходилось на другой странице.
        """
        assert label not in [row for row, _ in rows()]

    @pytest.mark.parametrize("what", ["Прозрачность", "hotkeyHints"])
    def test_the_remaining_copy_is_where_the_player_is(self, what):
        """Удалять дубль можно, только если уцелел оригинал."""
        overlay = (QML / "components" / "OverlayControls.qml").read_text(encoding="utf-8")

        assert what in overlay, f"«{what}» исчезло вместе с дублем"

    @pytest.mark.parametrize("page_name", ["PlayerPage", "WatchPage"])
    def test_both_pages_show_that_block(self, page_name):
        page = (QML / "pages" / f"{page_name}.qml").read_text(encoding="utf-8")

        assert "OverlayControls" in page


class TestSectionsAndRowsAgree:
    def test_section_of_only_advanced_rows_is_advanced_itself(self):
        """Иначе останется заголовок раздела над пустой карточкой.

        Card считает высоту по содержимому, а скрытые строки её не дают:
        пользователь увидел бы название раздела и полосу пустоты под ним.
        """
        for title, advanced, section_rows in sections():
            if not section_rows or advanced:
                continue
            assert not all(hidden for _label, hidden in section_rows), (
                f"в разделе «{title}» все строки расширенные, а сам он нет"
            )

    def test_proxy_section_is_gone(self):
        """Прокси убран целиком: настраивать его никто не станет.

        Лечил он то же, что и системный VPN, а душат прокси наравне с
        самими видеосервисами. Оставался ещё и пароль на диске.
        """
        assert "Сеть" not in [title for title, _advanced, _rows in sections()]
        assert not [label for label, _ in rows() if "рокси" in label]


class TestTheToggleItself:
    def test_choice_survives_restart(self, tmp_path):
        """Включивший расширенные включает их один раз, а не каждый запуск."""
        path = tmp_path / "settings.json"
        settings = AppSettings()
        settings.general.show_advanced_settings = True
        settings.save(path)

        assert AppSettings.load(path).general.show_advanced_settings is True

    def test_hidden_by_default(self):
        assert AppSettings().general.show_advanced_settings is False


class TestCookiesHaveTwoWays:
    """Файл cookies.txt вернулся, и это не откат, а вывод из замера.

    Прежнее решение — «только браузер, одно действие без подготовки» —
    опиралось на то, что чтение у браузера работает. На машине
    пользователя оно не работает ни у одного из двух настоящих браузеров:
    Chrome не отдаёт свою базу, пока открыт, а Edge не отдаёт её вовсе —
    с Chrome 127 браузеры Chromium шифруют cookies по-новому, и yt-dlp
    этого не умеет.

    Просить закрыть браузер ради загрузки — плохой ответ: браузер открыт
    всегда. Поэтому способов два, и файл здесь равный, а не запасной.
    """

    def test_the_file_is_offered_again(self):
        labels = [label for label, _ in rows()]

        assert "Файл cookies.txt" in labels

    def test_browser_choice_stays_visible(self):
        assert ("Использовать cookies браузера", False) in rows()

    def test_the_file_can_be_forgotten(self):
        """Cookies — то же, что пароль: убрать их должно быть одним нажатием."""
        labels = [label for label, _ in rows()]

        assert "Не использовать cookies" in labels

    def test_only_installed_browsers_are_offered(self):
        """Список из девяти браузеров, восьми из которых нет, — не выбор.

        Человек ткнёт в первый попавшийся и узнает об отказе в середине
        загрузки.
        """
        from mediadl.services.cookies import BROWSER_HOMES, installed_browsers

        assert set(installed_browsers()) <= set(BROWSER_HOMES)

    def test_cookies_never_reach_the_log(self):
        source = Path("src/mediadl/services/cookies.py").read_text(encoding="utf-8")

        for line in source.splitlines():
            if "log." in line:
                assert "cookie_value" not in line and "jar[" not in line, line


class TestAccentPicker:
    """Выбор цвета рисуется приложением, а не системой.

    Системный диалог выглядел чужим — белая рамка Windows посреди тёмного
    окна — и ронял приложение: падение приходило из драйвера видеокарты
    (amdxx64.dll, код c0000005), когда экранная пипетка захватывала
    картинку у окна, которое Qt рисует через Direct3D.
    """

    def test_no_native_colour_dialog(self):
        page = PAGE.read_text(encoding="utf-8")

        assert "ColorDialog {" not in page, "вернулся системный диалог цвета"
        assert "ColorPickerDialog {" in page

    def test_picker_keeps_hue_in_its_own_state(self):
        """Цвет разбирается на тон, насыщенность и яркость.

        Хранить готовый цвет нельзя: уведи яркость в ноль — и тон пропал,
        вернуть ползунок обратно нечем, из чёрного не следует, каким он был.
        """
        dialog = (QML / "dialogs" / "ColorPickerDialog.qml").read_text(encoding="utf-8")

        for name in ("property real hue", "property real saturation",
                     "property real brightness"):
            assert name in dialog, f"в диалоге нет «{name}»"

    def test_pulse_duration_is_one_number(self):
        """Одно поле в секундах, а не два — вдох и выдох отдельно."""
        page = PAGE.read_text(encoding="utf-8")
        labels = [label for label, _ in rows()]

        assert "Длительность пульсации" in labels
        assert "accentPulseSeconds" in page
        assert 'visible: appController.accentMode === "pulse"' in page

    def test_modes_are_named_shortly(self):
        from mediadl.config.defaults import ACCENT_MODES

        names = dict(ACCENT_MODES)
        assert names == {"static": "Постоянный", "rgb": "Перелив", "pulse": "Пульсация"}
        for label in names.values():
            assert "—" not in label, "название режима снова стало объяснением"


class TestPulseDuration:
    def test_out_of_range_is_pulled_back(self):
        """Быстрее половины секунды — мигание, дольше двадцати — незаметно."""
        from mediadl.config.defaults import PULSE_SECONDS_MAX, PULSE_SECONDS_MIN

        fast = AppSettings.model_validate({"general": {"accent_pulse_seconds": 0.01}})
        slow = AppSettings.model_validate({"general": {"accent_pulse_seconds": 900}})

        assert fast.general.accent_pulse_seconds == PULSE_SECONDS_MIN
        assert slow.general.accent_pulse_seconds == PULSE_SECONDS_MAX

    def test_theme_reads_the_setting(self):
        """Иначе поле есть, а пульсация идёт по своему прежнему сроку."""
        theme = (QML / "themes" / "Theme.qml").read_text(encoding="utf-8")

        assert "property real accentPulseSeconds" in theme
        assert "theme.accentPulseSeconds * 1000" in theme


class TestYtdlpIsNotUpdatedFromTheApp:
    """Обновлять yt-dlp из приложения было нечем и незачем.

    В собранной версии кнопка отвечала отказом всегда: `sys.frozen`
    проверялся первой строкой обработчика, а проверка версии рядом с ней
    показывала «Последняя доступная: …» и подталкивала нажать.

    Хуже другое: обновлённый yt-dlp приложение не проверяло. Новая версия
    меняет поведение экстракторов, и ломается ровно то, ради чего его и
    обновляли, — загрузка.
    """

    def test_no_markup_offers_it(self):
        for path in sorted(QML.rglob("*.qml")):
            markup = path.read_text(encoding="utf-8")

            assert "updatesController" not in markup, path.name
            assert "Обновить yt-dlp" not in markup, path.name

    def test_the_service_is_gone(self):
        source = Path(__file__).resolve().parents[2] / "src" / "mediadl"

        assert not (source / "services" / "updates.py").exists()

    def test_the_version_is_still_shown(self):
        """Число нужно в отчётах о поломках — его и оставили."""
        markup = PAGE.read_text(encoding="utf-8")

        assert "Версия yt-dlp" in markup
        assert "settingsController.ytdlpVersion" in markup

    def test_the_switch_about_checking_on_start_is_gone(self):
        assert "Проверять обновления при запуске" not in [label for label, _ in rows()]
        assert "Проверить обновления" not in [label for label, _ in rows()]
