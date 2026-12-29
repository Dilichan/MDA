r"""Исправления финального критика 2: юнит службы запускает тот самый AppImage, где бы он ни лежал.

Что видит человек на Steam Deck: AppImage лежит в папке с «особым» именем —
«Мои программы», «скидка 50%», «$HOME копия», «папка "MDA"». Приложение
при запуске пишет `~/.config/systemd/user/mda.service`
(`services/linux_integration._install_service`), и по нему Decky поднимает
службу Gaming Mode. Если systemd прочитает `ExecStart=` иначе, служба не
запускается: Decky уходит в запасной путь, systemd перезапускает упавший
юнит, а в журнале — «not executable» или «bad unit file setting».

Где правка: `_quote_systemd` (коммиты f256ce7, a6572c7).

Как systemd 249 читает `ExecStart=` (systemd.service(5) «Command lines»,
systemd.syntax(7) «Quoting»; исходники: `load-fragment.c:config_parse_exec`,
`extract-word.c:extract_first_word`, `escape.c:cunescape_one`,
`specifier.c:specifier_printf`, `string-util.c:string_is_safe`,
`env-util.c:replace_env_argv`, `execute.c:exec_child`):

1. строка режется на слова: кавычки снимаются, C-экранирование (`\\`, `\"`,
   `\s`, `\xHH`…) раскрывается — и в имени программы, и в аргументах;
2. в каждом слове раскрываются спецификаторы: `%%` → `%`, `%h` — домашний
   каталог и т. д., неизвестный — ошибка юнита;
3. имя программы (первое слово) с управляющим знаком, кавычкой (`"`, `'`)
   или обратной косой отвергается: «Executable name contains special
   characters», юнит не загружается. Аргументы такого запрета не знают;
4. переменные окружения раскрываются при запуске и только в аргументах:
   `${X}` — значение, `$X` отдельным словом — значение, разрезанное по
   пробелам, `$$` → `$`; `$X` внутри слова в 249 остаётся как есть.
   Исполняемый файл (`command->path`) берётся как есть — «the first
   argument (i.e. the program to execute) may not be a variable».

Требование к первому слову для папки с кавычкой или обратной косой
невыполнимо: шаг 3 запрещает такие знаки в имени программы при любом
экранировании. Поэтому прежняя проверка («первое слово — путь AppImage»)
разошлась с устройством, и независимый агент расширил её до требования
человека — «systemd запускает именно этот файл»: такой путь приложение
передаёт аргументом исполнителю, и запущенным файлом считается то, что
запустит исполнитель.

Исполнитель сменился, требование — нет. Сначала им был `/usr/bin/env`.
`env` (GNU coreutils 8.32, env(1)) читает аргументы как
`[КЛЮЧ]... [ИМЯ=ЗНАЧЕНИЕ]... [КОМАНДА [АРГ]...]`: всё, что начинается с
`-`, — его ключ, а всё со знаком `=` до команды — присваивание переменной,
а не команда. Путь вида `папка "A=B"` env принимал за присваивание и
запускал `--service` — этот дефект нашла прежняя версия этой проверки.
Поэтому в коммите efbd145 исполнителем стал `/usr/bin/nice -n 0`.
`nice` (GNU coreutils 8.32, nice(1), `nice.c:main`) читает аргументы как
`[-n N | --adjustment=N | -N] [--] КОМАНДА [АРГ]...`: присваиваний он не
знает, знак `=` в команде для него просто знак. Разбор ниже повторяет оба
договора: `nice` — для нынешнего кода, `env` — для сверки с прежним.

Разбор сверен с настоящим systemd 249: юниты из
`test_spec_reading_matches_what_systemd_249_ran` запущены настоящим
`systemd --user` в контейнере `mda-linux-build` (systemd 249.11, coreutils
8.32), а запущенный файл записывал свои аргументы. Ту же сверку на юнитах,
которые пишет само приложение, делает
`test_real_systemd_runs_the_same_appimage`; ей нужен настоящий systemd и
права на cgroup, поэтому она запускается только по явному
`MDA_TEST_REAL_SYSTEMD=1` и только от root в одноразовом контейнере:

    docker run --rm --init --privileged --cgroupns=private \
        -e MDA_TEST_REAL_SYSTEMD=1 -e PYTHONPATH=/pytest -w /mda \
        -v "<копия>:/mda:ro" -v "<пакеты pytest из mda-linux-test>:/pytest:ro" \
        mda-linux-build python -m pytest -p no:cacheprovider <этот файл>

Требуют Linux: путь с кавычкой и обратной косой создаётся только там.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple

import pytest

from mediadl.services import linux_integration

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="systemd и AppImage — Linux")
# Полный путь — заранее: `_install_unit` оставляет в PATH пустой каталог.
SYSTEMD_ANALYZE = shutil.which("systemd-analyze")

SPECIAL_FOLDERS = {
    "пробел": "Мои программы",
    "процент перед косой": "скидка 50%",
    "процент перед буквой": "100%HD фильмы",
    "доллар": "$HOME копия",
    "доллар со скобками": "${HOME} копия",
    "два доллара": "a$$b",
    "знак равенства": "a=b",
    "кавычка": 'папка "MDA"',
    "обратная косая": "back\\slash",
    "апостроф": "Dad's apps",
    "кавычка и доллар": 'папка "$HOME"',
    "кавычка и скобки": 'папка "${HOME}"',
    "кавычка и процент": 'папка "100%HD"',
    "табуляция и перевод строки": "tab\there\nnext",
    "кавычка и знак равенства": 'папка "A=B"',
}

_SEPARATORS = " \t\n\r"
_SIMPLE_ESCAPES = {
    "a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
    "\\": "\\", '"': '"', "'": "'", "s": " ",
}
# Окружение, в котором пользовательский systemd запускает службу на Steam
# Deck, — к нему добавляются строки `Environment=` самого юнита.
_MANAGER_ENVIRONMENT = {
    "HOME": "/home/deck",
    "USER": "deck",
    "LOGNAME": "deck",
    "SHELL": "/bin/bash",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/bin",
    "XDG_RUNTIME_DIR": "/run/user/1000",
}


class SystemdRefuses(Exception):  # noqa: N818 — так это и называется: отказ systemd
    """systemd не загрузит юнит с такой строкой или запустит не то."""


class Launch(NamedTuple):
    """Что в итоге запущено по `ExecStart=`: файл, его аргументы и почему так."""

    file: str
    args: list[str]
    note: str = ""


def _cunescape_one(text: str, index: int) -> tuple[str, int]:
    """`cunescape_one`: знак после обратной косой → (знак, следующий индекс)."""
    if index >= len(text):
        raise SystemdRefuses("обратная косая в конце строки")
    code = text[index]
    if code in _SIMPLE_ESCAPES:
        return _SIMPLE_ESCAPES[code], index + 1
    for prefix, width, base in (("x", 2, 16), ("u", 4, 16), ("U", 8, 16)):
        if code == prefix:
            digits = text[index + 1:index + 1 + width]
            try:
                value = int(digits, base) if len(digits) == width else -1
            except ValueError:
                value = -1
            if value <= 0:
                raise SystemdRefuses(f"неверное экранирование \\{code}{digits}")
            return chr(value), index + 1 + width
    if code in "01234567":
        digits = text[index:index + 3]
        if len(digits) != 3 or any(digit not in "01234567" for digit in digits) or int(digits, 8) == 0:
            raise SystemdRefuses(f"неверное экранирование \\{digits}")
        return chr(int(digits, 8)), index + 3
    raise SystemdRefuses(f"неизвестное экранирование \\{code}")


def _next_word(value: str, index: int) -> tuple[str | None, int]:
    """`extract_first_word(EXTRACT_UNQUOTE | EXTRACT_CUNESCAPE)` с позиции `index`."""
    while index < len(value) and value[index] in _SEPARATORS:
        index += 1
    if index >= len(value):
        return None, index
    # `config_parse_exec`: «;» отдельным словом без кавычек — начало второй команды.
    if value[index] == ";" and (index + 1 == len(value) or value[index + 1] in _SEPARATORS):
        raise SystemdRefuses("«;» без кавычек — systemd прочтёт дальше вторую команду")
    word: list[str] = []
    quote = ""
    while index < len(value):
        char = value[index]
        if char == "\\":
            unescaped, index = _cunescape_one(value, index + 1)
            word.append(unescaped)
            continue
        if quote:
            if char == quote:
                quote = ""
            else:
                word.append(char)
        elif char in "\"'":
            quote = char
        elif char in _SEPARATORS:
            break
        else:
            word.append(char)
        index += 1
    if quote:
        raise SystemdRefuses("незакрытая кавычка")
    return "".join(word), index


def _words(value: str) -> list[str]:
    words: list[str] = []
    index = 0
    while True:
        word, index = _next_word(value, index)
        if word is None:
            return words
        words.append(word)


def _first_word(value: str) -> str:
    word, _index = _next_word(value, 0)
    if word is None:
        raise SystemdRefuses("пустая команда")
    return word


def _specifiers(path: str) -> str:
    """`specifier_printf` для `unit_path_printf` (имя программы) и `unit_full_printf` (аргументы).

    `%%` → `%`. `%` с латинской буквой или цифрой — спецификатор: известный
    systemd подставляет (`%h` — домашний каталог, `%H` — имя машины),
    неизвестный — ошибка юнита; путь в обоих случаях уже не тот. `%` с
    любым другим знаком и `%` в конце строки остаются как есть.
    """
    out: list[str] = []
    index = 0
    while index < len(path):
        if path[index] == "%":
            following = path[index + 1:index + 2]
            if following == "%":
                out.append("%")
                index += 2
                continue
            if following.isascii() and following.isalnum():
                raise SystemdRefuses(
                    f"«%{following}» — спецификатор: systemd подставит вместо него значение или откажет"
                )
        out.append(path[index])
        index += 1
    return "".join(out)


def _unsafe(path: str) -> bool:
    """`string_is_safe` наоборот: управляющий знак, кавычка или обратная косая."""
    return any(0 < ord(char) < 32 or char in "\"'\\\x7f" for char in path)


def systemd_executable(exec_start: str) -> str:
    """Имя программы, которое systemd запомнит по значению `ExecStart=` (`command->path`)."""
    path = _specifiers(_first_word(exec_start))
    if _unsafe(path):
        raise SystemdRefuses(f"Executable name contains special characters: {path}")
    # Шаг 4: исполняемый файл переменными окружения не раскрывается.
    return path


def systemd_command(exec_start: str) -> list[str]:
    """`command->argv`, как `config_parse_exec` его запомнил: до подстановки переменных."""
    words = _words(exec_start)
    if not words:
        raise SystemdRefuses("пустая команда")
    if words[0][:1] in ("-", "@", ":", "+", "!"):
        raise SystemdRefuses(f"приставка «{words[0][0]}» у программы — разбор её не повторяет")
    return [systemd_executable(exec_start), *(_specifiers(word) for word in words[1:])]


def _replace_env(word: str, environment: dict[str, str]) -> str:
    """`replace_env` без ключей 249: `$$` → `$`, `${X}` → значение, остальное как есть."""
    out: list[str] = []
    index = 0
    while index < len(word):
        if word[index] == "$" and index + 1 < len(word):
            following = word[index + 1]
            if following == "$":
                out.append("$")
                index += 2
                continue
            if following == "{":
                end = word.find("}", index + 2)
                name = word[index + 2:end] if end != -1 else ""
                # `${X:-y}` без REPLACE_ENV_ALLOW_EXTENDED не раскрывается вовсе.
                if end != -1 and ":" not in name:
                    out.append(environment.get(name, ""))
                    index = end + 1
                    continue
        out.append(word[index])
        index += 1
    return "".join(out)


def _exec_argv(argv: list[str], environment: dict[str, str]) -> list[str]:
    """`replace_env_argv`: что получит `execve` вместо `command->argv`."""
    result: list[str] = []
    for word in argv:
        if word.startswith("$") and word[1:2] not in ("{", "$"):
            # `$X` отдельным словом: значение, разрезанное по пробелам; нет — слово пропадает.
            result.extend(environment.get(word[1:], "").split())
            continue
        result.append(_replace_env(word, environment))
    return result


def _gnu_env(arguments: list[str]) -> Launch:
    """Что запустит `/usr/bin/env` (coreutils 8.32) с такими аргументами."""
    rest = list(arguments)
    if rest and rest[0].startswith("-"):
        raise SystemdRefuses(f"env примет «{rest[0]}» за свой ключ")
    assigned: list[str] = []
    while rest and "=" in rest[0]:
        assigned.append(rest.pop(0))
    if not rest:
        raise SystemdRefuses(f"env без команды ничего не запустит (присвоено: {assigned})")
    note = f"env принял за присваивание переменной: {assigned}" if assigned else ""
    if "/" not in rest[0]:
        note = (note + "; " if note else "") + f"«{rest[0]}» env ищет по PATH"
    return Launch(rest[0], rest[1:], note)


_ASCII_DIGITS = frozenset("0123456789")
# `NZERO` glibc: поправку за пределами ±(2·NZERO − 1) nice молча прижимает к краю.
_NZERO = 20


def _gnu_nice(arguments: list[str]) -> Launch:
    """Что запустит `/usr/bin/nice` (coreutils 8.32, `nice.c:main`) с такими аргументами.

    Договор `nice [-n N | --adjustment=N | -N] [--] КОМАНДА [АРГ]...`:

    * слово `-` с цифрой следом (или `--`/`-+` и цифра) — прежняя запись
      поправки: поправка — всё после первого `-` (`-5` → `5`, `--5` → `-5`);
    * иначе — `getopt_long` с `"+n:"`: `-n N` и `-nN`, `--adjustment N` и
      `--adjustment=N` (с сокращениями `--adj…`); `--` кончает ключи; первое
      слово не с `-` — или `-` само по себе — уже команда. Любой другой ключ,
      `--help` и `--version` тоже, — выход без запуска команды;
    * поправка — десятичное целое (`xstrtol`, без суффиксов), иначе отказ
      «invalid adjustment», код 125;
    * без команды nice ничего не запускает: с поправкой — отказ «a command
      must be given with an adjustment», без неё — печатает приоритет;
    * команда уходит в `execvp` как есть: присваиваний `ИМЯ=ЗНАЧЕНИЕ` nice
      не разбирает. Без поправки приоритет понижается на 10.
    """
    rest = list(arguments)
    adjustment: str | None = None
    while rest:
        word = rest[0]
        digit_at = 2 if word[1:2] in ("-", "+") else 1
        if word.startswith("-") and word[digit_at:digit_at + 1] in _ASCII_DIGITS:
            adjustment = word[1:]
            rest.pop(0)
            continue
        if word == "--":
            rest.pop(0)
            break
        if word.startswith("--"):
            name, has_value, value = word[2:].partition("=")
            if not (name and "adjustment".startswith(name)):
                raise SystemdRefuses(f"nice не запустит команду: «{word}» — не ключ поправки")
            rest.pop(0)
            if not has_value:
                if not rest:
                    raise SystemdRefuses(f"nice: у «{word}» нет значения")
                value = rest.pop(0)
            adjustment = value
            continue
        if word.startswith("-") and word != "-":
            if word[1] != "n":
                raise SystemdRefuses(f"nice примет «{word}» за неизвестный ключ и ничего не запустит")
            rest.pop(0)
            value = word[2:]
            if not value:
                if not rest:
                    raise SystemdRefuses("nice: у «-n» нет значения")
                value = rest.pop(0)
            adjustment = value
            continue
        break
    shift = 10
    if adjustment is not None:
        body = adjustment.lstrip(" \t\n\v\f\r")
        body = body[1:] if body[:1] in ("+", "-") else body
        if not body or any(char not in _ASCII_DIGITS for char in body):
            raise SystemdRefuses(f"nice: invalid adjustment «{adjustment}»")
        shift = max(1 - 2 * _NZERO, min(int(adjustment), 2 * _NZERO - 1))
    if not rest:
        raise SystemdRefuses("nice без команды ничего не запустит" + (" и откажет" if adjustment is not None else ""))
    note = f"nice изменит приоритет на {shift:+d}" if shift else ""
    if "/" not in rest[0]:
        note = (note + "; " if note else "") + f"«{rest[0]}» nice ищет по PATH"
    return Launch(rest[0], rest[1:], note)


# Исполнитель, которому приложение передаёт путь аргументом, — по его договору.
_RUNNERS = {"/usr/bin/env": _gnu_env, "/usr/bin/nice": _gnu_nice}


def systemd_launches(exec_start: str, environment: dict[str, str]) -> Launch:
    """Какой файл и с какими аргументами запустится по значению `ExecStart=`."""
    argv = systemd_command(exec_start)
    final = _exec_argv(argv, environment)
    runner = _RUNNERS.get(argv[0])
    if runner is not None:
        return runner(final[1:])
    return Launch(argv[0], final[1:])


def _install_unit(
    monkeypatch, tmp_path: Path, folder: str, body: str = "#!/bin/sh\nexit 0\n"
) -> tuple[Path, Path]:
    """Запуск собранного приложения из этой папки: `remember_launcher` пишет юнит."""
    appimage = tmp_path / "home" / folder / "MDA.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_text(body, encoding="utf-8")
    appimage.chmod(0o755)
    config = tmp_path / "config"
    monkeypatch.setenv("APPIMAGE", str(appimage))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    # daemon-reload здесь не нужен: systemctl в проверке нет.
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))

    descriptor = linux_integration.remember_launcher()

    assert descriptor is not None
    unit = Path(json.loads(descriptor.read_text(encoding="utf-8"))["service"])
    return appimage.resolve(), unit


def _exec_start(unit: Path) -> str:
    lines = [line for line in unit.read_text(encoding="utf-8").splitlines() if line.startswith("ExecStart=")]
    assert len(lines) == 1, f"в юните не одна строка ExecStart: {lines}"
    return lines[0].removeprefix("ExecStart=")


def _unit_environment(unit: Path) -> dict[str, str]:
    """Окружение службы: окружение systemd пользователя и строки `Environment=` юнита."""
    environment = dict(_MANAGER_ENVIRONMENT)
    for line in unit.read_text(encoding="utf-8").splitlines():
        if line.startswith("Environment="):
            name, _, value = line.removeprefix("Environment=").partition("=")
            environment[name] = value
    return environment


@linux_only
@pytest.mark.parametrize("folder", list(SPECIAL_FOLDERS.values()), ids=list(SPECIAL_FOLDERS))
def test_systemd_runs_the_same_appimage_from_a_folder_with_special_characters(
    folder, monkeypatch, tmp_path
):
    """Ключевое требование: по `ExecStart=` юнита systemd запускает именно этот AppImage.

    AppImage лежит в папке с пробелом, `%`, `$`, `=`, кавычкой, апострофом,
    обратной косой или управляющим знаком в имени. systemd обязан запустить
    тот же самый файл и с ключом `--service` — иначе служба Gaming Mode не
    стартует от systemd. Запущенный файл — то, что запустит systemd, а при
    исполнителе (`/usr/bin/nice -n 0 ПУТЬ`, прежде `/usr/bin/env ПУТЬ`) —
    то, что запустит исполнитель по своему договору.
    """
    appimage, unit = _install_unit(monkeypatch, tmp_path, folder)
    value = _exec_start(unit)

    refusal = ""
    try:
        ran = systemd_launches(value, _unit_environment(unit))
    except SystemdRefuses as error:
        ran, refusal = Launch("", []), str(error)
    assert not refusal, f"systemd не запустит службу с ExecStart={value}: {refusal}"
    assert ran.file == str(appimage), (
        f"ExecStart={value}\nsystemd запустит «{ran.file}»{' (' + ran.note + ')' if ran.note else ''},\n"
        f"а AppImage лежит в «{appimage}»"
    )
    assert ran.args == ["--service"], f"ExecStart={value}: AppImage получит аргументы {ran.args}"


@linux_only
@pytest.mark.skipif(SYSTEMD_ANALYZE is None, reason="в системе нет systemd-analyze")
@pytest.mark.parametrize("folder", list(SPECIAL_FOLDERS.values()), ids=list(SPECIAL_FOLDERS))
def test_systemd_itself_accepts_the_unit_for_a_folder_with_special_characters(
    folder, monkeypatch, tmp_path
):
    """Ключевое требование то же; судья — сам systemd (`systemd-analyze verify`).

    `verify` проверяет только имя программы: для `/usr/bin/nice -n 0 ПУТЬ`
    он скажет лишь, что nice существует. Какой файл исполнитель потом
    запустит, видит только настоящий запуск —
    `test_real_systemd_runs_the_same_appimage`.
    """
    _appimage, unit = _install_unit(monkeypatch, tmp_path, folder)

    verdict = subprocess.run(
        [str(SYSTEMD_ANALYZE), "verify", str(unit)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    output = verdict.stdout + verdict.stderr
    broken = [
        line for line in output.splitlines()
        if any(sign in line for sign in ("is not executable", "special characters", "bad unit file setting",
                                         "Failed to resolve", "Invalid"))
    ]
    assert not broken, f"systemd о юните с ExecStart={_exec_start(unit)}:\n" + "\n".join(broken)


def test_spec_reading_matches_known_systemd_answers():
    """Разбор имени программы сам себя проверяет на ответах настоящего systemd 249 (Ubuntu 22.04).

    Строки ниже прогнаны через `systemd-analyze verify` с настоящими файлами
    на этих путях. Разбор обязан отвечать так же, иначе проверка выше судит
    не по systemd.
    """
    assert systemd_executable('"/tmp/sd plain/A B/MDA.AppImage" --service') == "/tmp/sd plain/A B/MDA.AppImage"
    assert systemd_executable('"/tmp/sd pct/50%%x/MDA.AppImage" --service') == "/tmp/sd pct/50%x/MDA.AppImage"
    # «Command /tmp/sd dollar/a$$b/MDA.AppImage is not executable»: `$$` не раскрыт.
    assert systemd_executable('"/tmp/sd dollar/a$$b/MDA.AppImage" --service') == "/tmp/sd dollar/a$$b/MDA.AppImage"
    assert systemd_executable('"/tmp/sd dollar1/a$b/MDA.AppImage" --service') == "/tmp/sd dollar1/a$b/MDA.AppImage"
    # `%` перед косой — не спецификатор: systemd 249 запустил файл по этому пути.
    assert systemd_executable('"/tmp/sd pct2/50%/MDA.AppImage" --service') == "/tmp/sd pct2/50%/MDA.AppImage"
    # «Failed to resolve unit specifiers … Invalid slot»: `%x` — неизвестный спецификатор.
    with pytest.raises(SystemdRefuses):
        systemd_executable('"/tmp/sd pct1/50%x/MDA.AppImage" --service')
    # «Command /tmp/sd host/100<имя машины>D/MDA.AppImage is not executable»: `%H` подставлен.
    with pytest.raises(SystemdRefuses):
        systemd_executable('"/tmp/sd host/100%HD/MDA.AppImage" --service')
    # «Executable name contains special characters»
    with pytest.raises(SystemdRefuses, match="special characters"):
        systemd_executable('"/tmp/sd quote/a\\"b/MDA.AppImage" --service')
    with pytest.raises(SystemdRefuses, match="special characters"):
        systemd_executable('"/tmp/sd bs/a\\\\b/MDA.AppImage" --service')


# Что настоящий `systemd --user` 249.11 запустил по этим строкам (окружение
# службы: HOME=/root). Запущенный файл записывал `$0` и свои аргументы;
# `systemctl --user show -p ExecStart` показал `argv[]` до подстановки
# переменных. Строка с `a\"b=c`: env принял путь за присваивание, запустил
# `--service`, служба упала с кодом 127, файл не запускался. Строки с
# `/usr/bin/nice` прогнаны так же (06.10.2026, coreutils 8.32): те же пути
# через nice, в том числе `a\"b=c` — nice запустил файл; и записи ключей
# поправки (`--`, `--adjustment=0`, `-0`, `-n0`, без поправки), которые
# повторяет разбор. Приоритет записывался тоже: при `-n 0` запущенный файл
# работал с niceness 0, без поправки — с 10.
_SYSTEMD_249_RAN = {
    '"/tmp/sd plain/A B/MDA.AppImage" --service': ("/tmp/sd plain/A B/MDA.AppImage", ["--service"]),
    '"/tmp/sd d/a$b/MDA.AppImage" --service': ("/tmp/sd d/a$b/MDA.AppImage", ["--service"]),
    '"/tmp/sd dd/a$$b/MDA.AppImage" --service': ("/tmp/sd dd/a$$b/MDA.AppImage", ["--service"]),
    '/usr/bin/env "/tmp/sd q/a\\"b/MDA.AppImage" --service': ('/tmp/sd q/a"b/MDA.AppImage', ["--service"]),
    '/usr/bin/env "/tmp/sd bs/a\\\\b/MDA.AppImage" --service': ("/tmp/sd bs/a\\b/MDA.AppImage", ["--service"]),
    '/usr/bin/env "/tmp/sd ed/a\\"$$HOME/MDA.AppImage" --service': ('/tmp/sd ed/a"$HOME/MDA.AppImage', ["--service"]),
    '/usr/bin/env "/tmp/sd er/a\\"$HOME/MDA.AppImage" --service': ('/tmp/sd er/a"$HOME/MDA.AppImage', ["--service"]),
    '/usr/bin/env "/tmp/sd eb/x${HOME}/MDA.AppImage" --service': ("/tmp/sd eb/x/root/MDA.AppImage", ["--service"]),
    '/usr/bin/env "/tmp/sd ep/a\\"5%%/MDA.AppImage" --service': ('/tmp/sd ep/a"5%/MDA.AppImage', ["--service"]),
    '/usr/bin/env "/tmp/sd ec/a\\"\\x01\\x09\\x0ab/MDA.AppImage" --service': (
        '/tmp/sd ec/a"\x01\t\nb/MDA.AppImage', ["--service"],
    ),
    "/usr/bin/env \"/tmp/sd ea/it's/MDA.AppImage\" --service": ("/tmp/sd ea/it's/MDA.AppImage", ["--service"]),
    '/usr/bin/env "/tmp/sd eq/a\\"b=c/MDA.AppImage" --service': ("--service", []),
    '/usr/bin/env "/tmp/sd pl/a\\"100%%HD/MDA.AppImage" --service': ('/tmp/sd pl/a"100%HD/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd nq/a\\"b/MDA.AppImage" --service': ('/tmp/sd nq/a"b/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd nbs/a\\\\b/MDA.AppImage" --service': ("/tmp/sd nbs/a\\b/MDA.AppImage", ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd ned/a\\"$$HOME/MDA.AppImage" --service': (
        '/tmp/sd ned/a"$HOME/MDA.AppImage', ["--service"],
    ),
    '/usr/bin/nice -n 0 "/tmp/sd ner/a\\"$HOME/MDA.AppImage" --service': (
        '/tmp/sd ner/a"$HOME/MDA.AppImage', ["--service"],
    ),
    '/usr/bin/nice -n 0 "/tmp/sd neb/x${HOME}/MDA.AppImage" --service': ("/tmp/sd neb/x/root/MDA.AppImage", ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd nep/a\\"5%%/MDA.AppImage" --service': ('/tmp/sd nep/a"5%/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd nec/a\\"\\x01\\x09\\x0ab/MDA.AppImage" --service': (
        '/tmp/sd nec/a"\x01\t\nb/MDA.AppImage', ["--service"],
    ),
    "/usr/bin/nice -n 0 \"/tmp/sd nea/it's/MDA.AppImage\" --service": ("/tmp/sd nea/it's/MDA.AppImage", ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd neq/a\\"b=c/MDA.AppImage" --service': ('/tmp/sd neq/a"b=c/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n 0 "/tmp/sd npl/a\\"100%%HD/MDA.AppImage" --service': (
        '/tmp/sd npl/a"100%HD/MDA.AppImage', ["--service"],
    ),
    '/usr/bin/nice "/tmp/sd n10/a\\"b=c/MDA.AppImage" --service': ('/tmp/sd n10/a"b=c/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n 0 -- "/tmp/sd ndd/a\\"b=c/MDA.AppImage" --service': (
        '/tmp/sd ndd/a"b=c/MDA.AppImage', ["--service"],
    ),
    '/usr/bin/nice --adjustment=0 "/tmp/sd nla/a\\"b=c/MDA.AppImage" --service': (
        '/tmp/sd nla/a"b=c/MDA.AppImage', ["--service"],
    ),
    '/usr/bin/nice -0 "/tmp/sd nlg/a\\"b=c/MDA.AppImage" --service': ('/tmp/sd nlg/a"b=c/MDA.AppImage', ["--service"]),
    '/usr/bin/nice -n0 "/tmp/sd nat/a\\"b=c/MDA.AppImage" --service': ('/tmp/sd nat/a"b=c/MDA.AppImage', ["--service"]),
}

# По этим строкам настоящий systemd 249.11 запустил nice, а nice не запустил
# ничего: вышел с кодом 125 (неизвестный ключ, неверная поправка, поправка
# без команды).
_SYSTEMD_249_RAN_NOTHING = (
    "/usr/bin/nice -n 0 --service",
    '/usr/bin/nice -n x "/tmp/sd nx/a\\"b/MDA.AppImage" --service',
    "/usr/bin/nice -n 0",
)


@pytest.mark.parametrize("exec_start", list(_SYSTEMD_249_RAN), ids=range(len(_SYSTEMD_249_RAN)))
def test_spec_reading_matches_what_systemd_249_ran(exec_start):
    """Разбор аргументов, env и nice сам себя проверяет на запуске настоящим systemd 249.

    Разбор обязан назвать тот же файл и те же аргументы, что запустил
    настоящий systemd, иначе проверка выше судит не по systemd.
    """
    file, args = _SYSTEMD_249_RAN[exec_start]
    ran = systemd_launches(exec_start, {"HOME": "/root"})
    assert (ran.file, ran.args) == (file, args), f"ExecStart={exec_start}: разбор назвал {ran}"


@pytest.mark.parametrize("exec_start", _SYSTEMD_249_RAN_NOTHING, ids=range(len(_SYSTEMD_249_RAN_NOTHING)))
def test_spec_reading_refuses_what_systemd_249_did_not_run(exec_start):
    """Разбор nice сам себя проверяет на отказах: где настоящий nice не запустил ничего, разбор отказывает."""
    with pytest.raises(SystemdRefuses, match="nice"):
        systemd_launches(exec_start, {"HOME": "/root"})


# ------------------------------------------------- настоящий systemd 249


_REAL_ROOT = Path("/tmp/mda-real-systemd")


@pytest.fixture(scope="module")
def real_user_manager():
    """Настоящий `systemd --user` от root — только в одноразовом контейнере по явной просьбе."""
    if os.environ.get("MDA_TEST_REAL_SYSTEMD") != "1":
        pytest.skip("настоящий systemd — только по MDA_TEST_REAL_SYSTEMD=1 в одноразовом контейнере")
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        pytest.skip("настоящий systemd --user здесь запускается от root")
    systemd = Path("/lib/systemd/systemd")
    if not systemd.exists() or shutil.which("systemctl") is None:
        pytest.skip("в системе нет systemd")
    # Контейнер не загружен systemd: без этого каталога `systemd --user`
    # отказывается работать, а без своей ветки cgroup — создать init.scope.
    Path("/run/systemd/system").mkdir(parents=True, exist_ok=True)
    subprocess.run(["mount", "-o", "remount,rw", "/sys/fs/cgroup"], check=False, capture_output=True)
    branch = Path("/sys/fs/cgroup/mda-real-systemd")
    branch.mkdir(exist_ok=True)
    runtime = _REAL_ROOT / "run"
    config = _REAL_ROOT / "config"
    for folder in (runtime, config / "systemd" / "user"):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    environment = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/root",
        "XDG_RUNTIME_DIR": str(runtime),
        "XDG_CONFIG_HOME": str(config),
    }

    def into_branch() -> None:
        (branch / "cgroup.procs").write_text(str(os.getpid()))

    manager = subprocess.Popen(
        [str(systemd), "--user", "--log-target=console"],
        env=environment, preexec_fn=into_branch,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    private = runtime / "systemd" / "private"
    # Готовность менеджера — его собственный сокет; срок лишь от зависшего.
    deadline = time.monotonic() + 30
    while not private.exists():
        if manager.poll() is not None or time.monotonic() > deadline:
            manager.kill()
            pytest.fail(f"systemd --user не поднялся (код {manager.poll()})")
        time.sleep(0.05)
    try:
        yield environment, config / "systemd" / "user"
    finally:
        manager.terminate()
        manager.wait(timeout=30)


def _systemctl(environment: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *arguments], env=environment,
        capture_output=True, text=True, timeout=60, check=False,
    )


@linux_only
@pytest.mark.parametrize("folder", list(SPECIAL_FOLDERS.values()), ids=list(SPECIAL_FOLDERS))
def test_real_systemd_runs_the_same_appimage(folder, monkeypatch, tmp_path, real_user_manager):
    """Ключевое требование то же; судья — настоящий systemd 249, который запускает юнит приложения.

    Юнит пишет само приложение (`remember_launcher`), systemd его запускает,
    а AppImage записывает метку, по которой видно, что запущен именно он,
    и свои аргументы.
    """
    environment, units = real_user_manager
    record = _REAL_ROOT / "ran"
    record.unlink(missing_ok=True)
    token = f"MDA-{os.getpid()}-{list(SPECIAL_FOLDERS.values()).index(folder)}"
    # Запись целиком или никак: сначала во временный файл, потом переименование.
    body = f"#!/bin/sh\nprintf '%s\\0' '{token}' \"$@\" > '{record}.new' && /bin/mv '{record}.new' '{record}'\n"
    _appimage, unit = _install_unit(monkeypatch, tmp_path, folder, body)
    shutil.copyfile(unit, units / "mda.service")
    _systemctl(environment, "reset-failed", "mda.service")
    assert _systemctl(environment, "daemon-reload").returncode == 0

    started = _systemctl(environment, "start", "mda.service")
    # Факт окончания — запись запущенного файла или итог юнита: служба-заглушка
    # выходит сразу, а неудачный запуск systemd помечает `Result=` (и ждёт
    # перезапуска по Restart=on-failure). Срок — только от зависшего systemd.
    state = ""
    deadline = time.monotonic() + 30
    while started.returncode == 0 and time.monotonic() < deadline:
        state = _systemctl(environment, "show", "mda.service", "-p", "ActiveState", "-p", "Result").stdout
        if record.exists() or "Result=success" not in state:
            break
        time.sleep(0.1)
    _systemctl(environment, "stop", "mda.service")
    ran = record.read_bytes().split(b"\0")[:-1] if record.exists() else []
    assert ran == [token.encode(), b"--service"], (
        f"ExecStart={_exec_start(unit)}\nsystemd 249 не запустил этот AppImage с --service: "
        f"start — код {started.returncode} {started.stderr.strip()}; {state.strip()}; записано {ran}"
    )
