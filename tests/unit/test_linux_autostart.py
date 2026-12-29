"""Автозапуск под Linux: ярлык XDG, который рабочий стол запустит как надо.

Что видит человек: включил «Запускать при входе в систему» — после входа
MDA запускается, даже если AppImage лежит в папке с пробелом, кириллицей
или знаком ``%``. Выключил или сбросил настройки — больше не запускается.
Слова «вместе с Windows» под Linux на переключателе нет.

Строку ``Exec`` разбирает здесь свой разборщик строго по Desktop Entry
Specification, раздел «The Exec key»: сначала снимаются escape-
последовательности строки (``\\s``, ``\\n``, ``\\t``, ``\\r``, ``\\\\``),
затем кавычки (внутри — ``\\"``, ``\\```, ``\\$``, ``\\\\``), затем ``%%``
превращается в ``%``. Разборщик строгий: особый знак вне кавычек, лишний
пробел и код поля вроде ``%f`` — отказ, а не догадка. Под Linux, где есть
GLib, тот же ярлык ещё и запускается настоящим GIO — так ярлыки автозапуска
запускает GNOME.

Каталог настроек — только ``tmp_path`` через ``XDG_CONFIG_HOME``: настоящий
``~/.config`` машины проверка не трогает.
"""

from __future__ import annotations

import ast
import ctypes
import importlib.util
import json
import sys
import time
import types
from pathlib import Path

import pytest

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import settings_controller as module
from mediadl.utils import desktop_entry, paths

ROOT = Path(__file__).resolve().parents[2]
SETTINGS_PAGE = ROOT / "src" / "mediadl" / "ui" / "qml" / "pages" / "SettingsPage.qml"
QML_ROOT = ROOT / "src" / "mediadl" / "ui" / "qml"

ON_LINUX = sys.platform.startswith("linux")

# ------------------------------------------------------------------ разбор по спецификации

_STRING_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}
_RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")
_QUOTED_ESCAPABLE = frozenset('"`$\\')


def _unescape_string(value: str) -> str:
    """Шаг 1: escape-последовательности значения типа string."""
    out: list[str] = []
    characters = iter(value)
    for character in characters:
        if character != "\\":
            out.append(character)
            continue
        following = next(characters, None)
        if following not in _STRING_ESCAPES:
            raise ValueError(f"недопустимая escape-последовательность \\{following} в {value!r}")
        out.append(_STRING_ESCAPES[following])
    return "".join(out)


def _split_quoted(line: str) -> list[str]:
    """Шаг 2: аргументы через один пробел; кавычки — только вокруг всего аргумента."""
    if not line:
        raise ValueError("пустая строка Exec")
    arguments: list[str] = []
    position, size = 0, len(line)
    while True:
        if line[position] == '"':
            position += 1
            collected: list[str] = []
            while True:
                if position >= size:
                    raise ValueError(f"кавычка не закрыта: {line!r}")
                character = line[position]
                if character == "\\":
                    following = line[position + 1:position + 2]
                    if following not in _QUOTED_ESCAPABLE or not following:
                        raise ValueError(f"обратная коса перед {following!r} внутри кавычек")
                    collected.append(following)
                    position += 2
                    continue
                if character in "`$":
                    raise ValueError(f"{character!r} внутри кавычек без обратной косой")
                if character == '"':
                    position += 1
                    break
                collected.append(character)
                position += 1
            arguments.append("".join(collected))
        else:
            start = position
            while position < size and line[position] != " ":
                if line[position] in _RESERVED:
                    raise ValueError(f"особый знак {line[position]!r} вне кавычек: {line!r}")
                position += 1
            if position == start:
                raise ValueError(f"пустой аргумент без кавычек: {line!r}")
            arguments.append(line[start:position])
        if position == size:
            return arguments
        if line[position] != " ":
            raise ValueError(f"после закрывающей кавычки нет пробела: {line!r}")
        position += 1
        if position == size:
            raise ValueError(f"пробел в конце строки Exec: {line!r}")


def _expand_field_codes(argument: str) -> str:
    """Шаг 3: ``%%`` — это ``%``; любой другой код поля в нашей команде — ошибка."""
    out: list[str] = []
    position = 0
    while position < len(argument):
        if argument[position] == "%":
            code = argument[position + 1:position + 2]
            if code != "%":
                raise ValueError(f"код поля %{code} в аргументе {argument!r}")
            out.append("%")
            position += 2
            continue
        out.append(argument[position])
        position += 1
    return "".join(out)


def parse_exec(value: str) -> list[str]:
    """Значение ``Exec`` из файла — в список аргументов, как его поймёт рабочий стол."""
    return [_expand_field_codes(argument) for argument in _split_quoted(_unescape_string(value))]


def _entry_keys(text: str) -> list[tuple[str, str]]:
    """Строки ярлыка «ключ=значение» по порядку; первая строка — заголовок группы."""
    lines = text.splitlines()
    assert lines[0] == "[Desktop Entry]", f"ярлык начинается не с группы: {lines[0]!r}"
    pairs = []
    for line in lines[1:]:
        assert "=" in line, f"строка ярлыка без ключа: {line!r}"
        key, value = line.split("=", 1)
        pairs.append((key, value))
    return pairs


def _exec_of(text: str) -> list[str]:
    values = [value for key, value in _entry_keys(text) if key == "Exec"]
    assert len(values) == 1, f"строк Exec в ярлыке: {len(values)}"
    return parse_exec(values[0])


# ------------------------------------------------------------------ сам разборщик


def test_the_parser_follows_the_spec_examples():
    """Разборщик проверки сам верен: примеры из спецификации и её запреты.

    Четыре обратные косы в файле — одна в аргументе; ``\\\\$`` — доллар.
    Без этой сверки обратимость доказывала бы только согласие двух ошибок.
    """
    assert parse_exec(r'"/a b/c" x') == ["/a b/c", "x"]
    assert parse_exec(r'"a\\\\b"') == ["a\\b"]
    assert parse_exec(r'"\\$HOME"') == ["$HOME"]
    assert parse_exec(r'"\\"q\\""') == ['"q"']
    assert parse_exec("100%%") == ["100%"]
    assert parse_exec('""') == [""]
    for broken in ("a b c d '", "x  y", "x ", '"a"b', "%f", r'"a\$"', "~/x", "a\\qb"):
        with pytest.raises(ValueError):
            parse_exec(broken)


# ------------------------------------------------------------------ exec_value

COMMANDS = {
    "пробелы": ["/opt/My Apps/MDA/mda", "--from autostart"],
    "кириллица": ["/home/дима/Программы/MDA.AppImage"],
    "процент": ["/home/u/100%/mda", "%f", "%%", "%u", "50%"],
    "кавычка, доллар, обратные кавычка и коса": ['/home/u/a"b$c`d\\e/mda', "$HOME", "`id`"],
    "апостроф": ["/home/u/it's mine/mda", "'"],
    "тильда": ["~/mda", "/home/~user/x", "~"],
    "решётка": ["/home/u/#tag/mda", "#"],
    "равно": ["/home/u/a=b/mda", "--opt=value", "="],
    "пустой аргумент": ["/usr/bin/python3", "", "x"],
    "обратная коса перед буквами escape": ["/home/u/\\new\\temp\\s\\r", "\\\\", "\\"],
    "управляющие знаки": ["a\tb", "c\nd", "e\rf"],
    "прочие особые знаки": ["a>b", "a<b", "a|b", "a&b", "a;b", "a*b", "a?b", "(x)"],
    "обычная команда": ["/usr/bin/python3", "-m", "mediadl.app.main"],
}


@pytest.mark.parametrize("command", list(COMMANDS.values()), ids=list(COMMANDS))
def test_exec_value_parses_back_into_the_same_arguments(command):
    """Ключевое требование: рабочий стол разберёт ``Exec`` ровно в те же аргументы.

    Иначе ярлык автозапуска молча запускает не то или не запускает ничего:
    путь с пробелом развалится на два, ``%f`` станет подстановкой файла,
    ``$`` и обратная коса потеряются.
    """
    value = desktop_entry.exec_value(command)

    assert parse_exec(value) == command, f"Exec={value!r}"


@pytest.mark.parametrize("command", list(COMMANDS.values()), ids=list(COMMANDS))
def test_exec_value_is_one_clean_line(command):
    """Значение — одна строка без управляющих знаков: иначе ярлык рвётся на части."""
    value = desktop_entry.exec_value(command)

    assert not any(ord(character) < 0x20 or character == "\x7f" for character in value), (
        f"в Exec управляющий знак: {value!r}"
    )


# ------------------------------------------------------------------ настоящий GIO


class _GError(ctypes.Structure):
    _fields_ = [("domain", ctypes.c_uint32), ("code", ctypes.c_int), ("message", ctypes.c_char_p)]


def _gio() -> tuple[ctypes.CDLL, ctypes.CDLL] | None:
    if not ON_LINUX:
        return None
    try:
        glib = ctypes.CDLL("libglib-2.0.so.0")
        gio = ctypes.CDLL("libgio-2.0.so.0")
    except OSError:
        return None
    errors = ctypes.POINTER(ctypes.POINTER(_GError))
    glib.g_key_file_new.restype = ctypes.c_void_p
    glib.g_key_file_load_from_data.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, errors,
    ]
    glib.g_key_file_free.argtypes = [ctypes.c_void_p]
    gio.g_desktop_app_info_new_from_keyfile.argtypes = [ctypes.c_void_p]
    gio.g_desktop_app_info_new_from_keyfile.restype = ctypes.c_void_p
    gio.g_app_info_launch.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, errors]
    gio.g_object_unref.argtypes = [ctypes.c_void_p]
    return glib, gio


_LIBRARIES = _gio()

# Программа, которую запускает ярлык: записывает, с какими аргументами её
# запустили. Сама строка с кавычками, запятыми и скобками — тоже проверка.
_REPORTER = (
    "import json,sys; open(sys.argv[1],'w',encoding='utf-8').write(json.dumps(sys.argv[2:]))"
)


@pytest.mark.skipif(_LIBRARIES is None, reason="нет GLib и GIO (они есть только под Linux)")
@pytest.mark.parametrize("command", list(COMMANDS.values()), ids=list(COMMANDS))
def test_gio_launches_the_entry_with_the_same_arguments(command, tmp_path):
    """Ключевое требование: настоящий запуск ярлыка через GIO получает те же аргументы.

    GNOME запускает ярлыки автозапуска через ``GDesktopAppInfo``: он снимает
    escape-последовательности, разворачивает коды полей и разбирает строку
    по правилам оболочки. Запускается безвредная программа, которая
    записывает свои аргументы в файл.
    """
    assert _LIBRARIES is not None
    glib, gio = _LIBRARIES
    report = tmp_path / "argv.json"
    text = desktop_entry.entry_text(
        name="MDA", command=[sys.executable, "-c", _REPORTER, str(report), *command]
    )
    keyfile = glib.g_key_file_new()
    error = ctypes.POINTER(_GError)()
    data = text.encode("utf-8")
    try:
        loaded = glib.g_key_file_load_from_data(keyfile, data, len(data), 0, ctypes.byref(error))
        assert loaded, f"GLib не прочла ярлык: {error.contents.message!r}\n{text}"
        info = gio.g_desktop_app_info_new_from_keyfile(keyfile)
        assert info, f"GIO не принял ярлык как приложение:\n{text}"
        try:
            launched = gio.g_app_info_launch(info, None, None, ctypes.byref(error))
            assert launched, f"GIO не запустил ярлык: {error.contents.message!r}"
        finally:
            gio.g_object_unref(info)
    finally:
        glib.g_key_file_free(keyfile)

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not (report.exists() and report.read_text("utf-8")):
        time.sleep(0.05)
    assert report.exists(), "запущенная по ярлыку программа не отчиталась"
    assert json.loads(report.read_text("utf-8")) == command, f"Exec ярлыка:\n{text}"


# ------------------------------------------------------------------ entry_text


def test_entry_text_is_an_application_entry():
    """Ярлык — приложение рабочего стола, без окна терминала, с нашей командой."""
    command = ["/opt/My Apps/MDA.AppImage"]

    text = desktop_entry.entry_text(name="MDA", command=command)

    pairs = _entry_keys(text)
    assert ("Type", "Application") in pairs
    assert ("Terminal", "false") in pairs
    assert ("Name", "MDA") in pairs
    assert _exec_of(text) == command


def test_name_cannot_inject_lines():
    """Ключевое требование: имя с переводом строки не дописывает в ярлык свои ключи.

    Обратная коса и перевод строки в имени пишутся escape-
    последовательностями; иначе вторая половина имени стала бы
    отдельной строкой ``Exec=``, и рабочий стол запустил бы её.
    """
    name = "Моё\\приложение\nExec=rm -rf ~\tконец"
    command = ["/opt/mda/mda"]

    text = desktop_entry.entry_text(name=name, command=command)

    pairs = _entry_keys(text)
    assert [key for key, _value in pairs].count("Exec") == 1, f"в ярлыке лишние строки:\n{text}"
    names = [value for key, value in pairs if key == "Name"]
    assert len(names) == 1
    assert _unescape_string(names[0]) == name
    assert _exec_of(text) == command


def test_command_cannot_inject_lines():
    """Перевод строки в пути не превращается в ещё один ключ ярлыка."""
    command = ["/tmp/x\nType=Link\nURL=http://example.com"]

    text = desktop_entry.entry_text(name="MDA", command=command)

    keys = [key for key, _value in _entry_keys(text)]
    assert keys.count("Type") == 1, f"в ярлыке лишний Type:\n{text}"
    assert "URL" not in keys
    assert _exec_of(text) == command


def test_comment_is_escaped_too():
    text = desktop_entry.entry_text(name="MDA", command=["/opt/mda"], comment="две\nстроки")

    comments = [value for key, value in _entry_keys(text) if key == "Comment"]
    assert comments and _unescape_string(comments[0]) == "две\nстроки"


# ------------------------------------------------------------------ пути


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Домашний каталог во временном месте: ``HOME`` для Linux, ``USERPROFILE`` для Windows."""
    folder = tmp_path / "дом"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return folder


class TestAutostartPlace:
    """Где лежит ярлык автозапуска."""

    def test_xdg_config_home_is_honoured(self, home, tmp_path, monkeypatch):
        """Ключевое требование: ярлык — в ``$XDG_CONFIG_HOME/autostart/mda.desktop``."""
        config = tmp_path / "настройки"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config))

        assert paths.autostart_entry() == config / "autostart" / "mda.desktop"

    @pytest.mark.parametrize("value", [None, "", "   "], ids=["нет", "пусто", "пробелы"])
    def test_without_xdg_it_is_dot_config(self, home, monkeypatch, value):
        """Без ``XDG_CONFIG_HOME`` — ``~/.config/autostart/mda.desktop``."""
        if value is not None:
            monkeypatch.setenv("XDG_CONFIG_HOME", value)

        assert paths.autostart_entry() == home / ".config" / "autostart" / "mda.desktop"


class TestRelaunchCommand:
    """Чем рабочий стол запустит это же приложение после входа."""

    def test_appimage_is_the_file_itself(self, monkeypatch):
        """Ключевое требование: в AppImage запускается сам файл, а не точка монтирования.

        ``sys.executable`` внутри AppImage лежит во временной точке
        монтирования, своей у каждого запуска; ярлык на неё перестал бы
        работать после первого выхода.
        """
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", "/tmp/.mount_MDAxyz/usr/bin/mda")
        monkeypatch.setenv("APPIMAGE", "/home/дима/Мои программы/MDA 1.0.AppImage")

        assert paths.relaunch_command() == ["/home/дима/Мои программы/MDA 1.0.AppImage"]

    @pytest.mark.parametrize("appimage", [None, ""], ids=["нет", "пусто"])
    def test_plain_build_is_the_executable(self, monkeypatch, appimage):
        """Собранное не из AppImage — сам исполняемый файл."""
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "executable", "/opt/mda/mda")
        if appimage is None:
            monkeypatch.delenv("APPIMAGE", raising=False)
        else:
            monkeypatch.setenv("APPIMAGE", appimage)

        assert paths.relaunch_command() == ["/opt/mda/mda"]

    def test_from_sources_it_runs_the_package(self, monkeypatch):
        """Из исходников — тот же Python и модуль, который действительно запускает приложение."""
        monkeypatch.delattr(sys, "frozen", raising=False)
        monkeypatch.setenv("APPIMAGE", "/home/u/чужой.AppImage")

        command = paths.relaunch_command()

        assert command == [sys.executable, "-m", "mediadl.app.main"]
        spec = importlib.util.find_spec(command[2])
        assert spec is not None and spec.origin, f"модуля {command[2]} нет"
        assert 'if __name__ == "__main__":' in Path(spec.origin).read_text(encoding="utf-8"), (
            f"{command[2]} не запускается через -m"
        )


# ------------------------------------------------------------------ переключатель настроек


class Boot:
    """Подготовка окружения ровно в том виде, в каком её ждёт контроллер."""

    ffmpeg_path = None
    ffprobe_path = None
    ytdlp_version_text = "2026.08.19"
    warnings: tuple[str, ...] = ()


@pytest.fixture
def controller(settings, qtbot):
    return module.SettingsController(settings, CookieService(settings), Boot())


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Linux с каталогом настроек рабочего стола во временном месте.

    Домашний каталог тоже временный: код, который забыл бы про
    ``XDG_CONFIG_HOME``, должен промахнуться во временный ``~/.config``, а не
    в настоящий у машины проверки.
    """
    folder = tmp_path / "конфиг с пробелом"
    fake_home = tmp_path / "дом"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(folder))
    monkeypatch.setattr(sys, "platform", "linux")
    return folder


def _notices(controller) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []
    controller.notice.connect(lambda text, kind: seen.append((text, kind)))
    return seen


class TestXdgAutostartSwitch:
    """Переключатель автозапуска под Linux пишет и убирает ярлык XDG."""

    def test_switching_on_writes_an_entry_that_relaunches_us(self, controller, config_home):
        """Ключевое требование: включение пишет ярлык, который запустит MDA.

        ``Exec`` ярлыка разбирается ровно в ``relaunch_command()`` — ту же
        команду, что запускает приложение.
        """
        notices = _notices(controller)

        controller.set("general.autostart_with_windows", True)

        entry = config_home / "autostart" / "mda.desktop"
        assert entry.is_file(), "включённый автозапуск не оставил ярлыка"
        assert _exec_of(entry.read_text(encoding="utf-8")) == paths.relaunch_command()
        assert sorted(item.name for item in entry.parent.iterdir()) == ["mda.desktop"], (
            "рядом с ярлыком остался временный файл"
        )
        assert not [notice for notice in notices if notice[1] == "error"], notices

    def test_appimage_in_a_tricky_folder_still_starts(self, controller, config_home, monkeypatch):
        """AppImage в папке с пробелом, кириллицей и ``%`` — ярлык запускает именно его."""
        appimage = "/home/дима/Мои 100% программы/MDA 1.0.AppImage"
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setenv("APPIMAGE", appimage)

        controller.set("general.autostart_with_windows", True)

        entry = config_home / "autostart" / "mda.desktop"
        assert entry.is_file(), "включённый автозапуск не оставил ярлыка"
        assert _exec_of(entry.read_text(encoding="utf-8")) == [appimage]

    def test_switching_off_removes_the_entry(self, controller, config_home):
        """Ключевое требование: выключение убирает ярлык — после входа MDA не стартует."""
        controller.set("general.autostart_with_windows", True)
        entry = config_home / "autostart" / "mda.desktop"
        assert entry.is_file(), "включение не сработало — проверять выключение нечего"

        controller.set("general.autostart_with_windows", False)

        assert not entry.exists(), "выключенный автозапуск оставил ярлык"

    def test_switching_off_without_an_entry_is_quiet(self, controller, config_home, settings):
        """Ярлыка уже нет (убрал сам человек) — выключение проходит без ошибки."""
        settings.general.autostart_with_windows = True
        notices = _notices(controller)

        controller.set("general.autostart_with_windows", False)

        assert not [notice for notice in notices if notice[1] == "error"], notices

    def test_unwritable_place_is_a_notice_not_an_exception(self, controller, config_home):
        """Ключевое требование: записать ярлык не вышло — человек видит отказ, слот не падает.

        На месте каталога ``autostart`` — обычный файл: создать в нём ярлык
        нельзя ни на одной системе, и отказ настоящий, а не подменённый.
        """
        config_home.mkdir(parents=True)
        (config_home / "autostart").write_text("не каталог", encoding="utf-8")
        notices = _notices(controller)

        controller.set("general.autostart_with_windows", True)

        assert ("Не удалось изменить автозапуск", "error") in notices, notices

    def test_unremovable_entry_is_a_notice_not_an_exception(
        self, controller, config_home, settings
    ):
        """Убрать ярлык не вышло — тоже отказ словами, а не исключение в QML."""
        settings.general.autostart_with_windows = True
        blocker = config_home / "autostart" / "mda.desktop"
        blocker.mkdir(parents=True)
        (blocker / "внутри").write_text("x", encoding="utf-8")
        notices = _notices(controller)

        controller.set("general.autostart_with_windows", False)

        assert ("Не удалось изменить автозапуск", "error") in notices, notices

    def test_reset_turns_linux_autostart_off(self, controller, config_home, settings):
        """Ключевое требование: после «Сбросить настройки» MDA не запускается при входе.

        Тот же сценарий, что у Windows в ``test_critic3_settings``: включил
        автозапуск переключателем, потом сбросил настройки — переключатель
        выключен, и ярлыка тоже нет.
        """
        controller.set("general.autostart_with_windows", True)
        entry = config_home / "autostart" / "mda.desktop"
        assert entry.is_file(), "включение автозапуска не дошло до ярлыка — проверять нечего"

        controller.resetSettings()

        assert settings.general.autostart_with_windows is False
        assert not entry.exists(), "после сброса настроек ярлык автозапуска остался"


# ------------------------------------------------------------------ подпись переключателя


def _label_on(platform: str) -> str:
    """Подпись, которую модуль посчитал бы при импорте на системе ``platform``.

    Значение считается при импорте, поэтому другая система изображается
    вычислением того же выражения из исходника с подменённым ``sys``.
    """
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "AUTOSTART_LABEL"
                    for target in node.targets)
        ):
            expression = ast.Expression(node.value)
            fake_sys = types.SimpleNamespace(platform=platform)
            return eval(compile(expression, module.__file__, "eval"), {"sys": fake_sys})
    raise AssertionError("в settings_controller нет AUTOSTART_LABEL")


class TestAutostartLabel:
    """«Вместе с Windows» — только на Windows."""

    def test_windows_keeps_its_words(self):
        assert _label_on("win32") == "Запускать вместе с Windows"

    def test_linux_does_not_mention_windows(self):
        """Ключевое требование: под Linux подпись не обещает «вместе с Windows»."""
        label = _label_on("linux")

        assert label, "подпись пустая"
        assert "Windows" not in label, f"под Linux подпись: «{label}»"

    def test_the_controller_gives_the_label_of_this_system(self, controller):
        """Свойство контроллера отдаёт подпись той системы, на которой идёт проверка.

        Здесь подпись посчитана настоящим импортом, без подмены ``sys``.
        """
        label = controller.autostartLabel

        if sys.platform == "win32":
            assert label == "Запускать вместе с Windows"
        else:
            assert label, "подпись пустая"
            assert "Windows" not in label, f"на {sys.platform} переключатель подписан «{label}»"

    def test_the_page_takes_the_label_from_the_controller(self):
        """Страница настроек берёт подпись у контроллера, а не пишет её строкой."""
        text = SETTINGS_PAGE.read_text(encoding="utf-8")

        assert "label: settingsController.autostartLabel" in text
        written = [path.relative_to(QML_ROOT).as_posix() for path in QML_ROOT.rglob("*.qml")
                   if "вместе с Windows" in path.read_text(encoding="utf-8")]
        assert not written, f"подпись «вместе с Windows» написана в разметке строкой: {written}"
