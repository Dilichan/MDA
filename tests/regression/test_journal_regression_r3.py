"""Исправления после тестировщика 2: журнал не теряет и не калечит строки (коммиты 7dc7273, c241d63).

Что видит поддержка в `mda.log`, когда у человека что-то не так:

* `SecretFilter` маскирует секреты в готовом тексте записи. Раньше он
  маскировал шаблон: в «…запуск без cookies: %s» правило про cookies съедало
  и `%s`, форматирование падало («--- Logging error ---» в stderr), и строка
  пропадала целиком. Требование: строка об отказе копии cookies доходит до
  журнала, причина отказа в ней целиком, секрет в аргументе-исключении
  маскируется, запись не падает при форматировании;
* `write_once` — одна запись в отдельный `launch.log` из процесса, где
  журнал не настроен (второй запуск): строка уровня ERROR не меняет
  существующий `mda.log`, корневые обработчики и уровень процесса после
  вызова те же, файлы закрыты;
* `app/main._refuse_second_start` — отказ второго запуска: строка ERROR,
  записанная отдельно без изменения журнала владельца, и
  сообщение человеку (путь до окна `kdialog` — в
  `test_desktop_message_regression_r3.py`).

Настоящие здесь `setup_logging`, `write_once`, файл журнала и
`ytdlp_cli.private_cookies`; подменено только копирование файла — диском,
на котором кончилось место (`OSError` ENOSPC — договор `shutil.copyfile`),
и системное окно об ошибке — оно записывается, а не показывается.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

from mediadl.utils import logging as mda_logging
from mediadl.utils import paths


@pytest.fixture
def journal():
    """Журнал приложения, как его настраивает подготовка, — и прежний журнал процесса после."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    noisy = {name: logging.getLogger(name).level for name in ("urllib3", "requests", "PIL", "asyncio", "paramiko")}
    path = mda_logging.setup_logging(to_console=False)
    try:
        yield path
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            if handler not in handlers:
                handler.close()
        for handler in handlers:
            root.addHandler(handler)
        root.setLevel(level)
        for name, value in noisy.items():
            logging.getLogger(name).setLevel(value)


def _read(path: Path) -> list[str]:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return path.read_text(encoding="utf-8").splitlines()


# Чем `SecretFilter` заменяет найденный секрет. Проверка ниже ищет её в
# строке журнала; что это действительно нынешняя маска, сверяется на месте.
_MASK = "<скрыто>"


def _fields(line: str) -> tuple[str, str, str]:
    """Уровень, имя логгера и сообщение строки `mda.log` (формат `utils/logging._FORMAT`)."""
    parts = line.split(" | ", 5)
    if len(parts) < 6:
        return "", "", ""
    return parts[1].strip(), parts[2].strip(), parts[5]


def test_cookie_template_message_reaches_the_journal_whole(journal, tmp_path, monkeypatch):
    """Ключевое требование: причина отказа копии cookies доходит до `mda.log` целиком.

    Путь человека: загрузка с cookies, а диск полон — копия файла cookies
    не создаётся (`ytdlp_cli.private_cookies`), и yt-dlp идёт без них.
    Поддержка открывает `mda.log` и должна прочитать причину целиком:
    «[Errno 28] No space left on device». Секрета в этой причине нет —
    маскировать в ней нечего, и ни одно её слово не должно пропасть.

    Требование то же, что и раньше; изменилось устройство. Прежняя версия
    проверки требовала дословного окончания «запуск без cookies: {причина}».
    Такую строку фильтр секретов калечит всегда: он по своему правилу
    маскирует значение после «cookies:» в готовом тексте записи — так он
    ловит и случайное `token=%s` с настоящим токеном, поэтому маскировать
    один шаблон нельзя. Слова после «cookies:» он принимает за значение
    cookie и съедает первое слово причины («[Errno»); для причины, которая
    начинается с «Нет…», смысл строки переворачивается. Поэтому код
    (коммит 77f5431) сменил формулировку: причина стоит не после
    «cookies:». Проверка смотрит не на слова, а на требование: строка об
    отказе копии одна, причина входит в неё целиком, маски в ней нет.
    """
    from mediadl.downloader import ytdlp_cli

    assert _MASK in mda_logging.sanitize("Cookie: SID=deadbeefcafe0123"), (
        f"фильтр секретов маскирует уже не «{_MASK}» — проверка ниже искала бы не ту маску"
    )
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    def disk_full(_source, _target, *args, **kwargs):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    before = len(_read(journal))
    monkeypatch.setattr(shutil, "copyfile", disk_full)
    with ytdlp_cli.private_cookies(["--cookies", str(cookies), "https://example.com/v"]) as arguments:
        assert "--cookies" not in arguments, "проверка не про то: копия cookies должна была не создаться"

    reason = str(OSError(errno.ENOSPC, os.strerror(errno.ENOSPC)))
    added = _read(journal)[before:]
    # Строка об отказе копии — предупреждение загрузчика о cookies, написанное
    # за время этого вызова; формулировка её не важна.
    lines = [
        line for line in added
        if _fields(line)[:2] == ("WARNING", ytdlp_cli.__name__) and "cookies" in _fields(line)[2].lower()
    ]
    assert len(lines) == 1, f"строки об отказе копии cookies в журнале: {lines}\nвсё записанное: {added}"
    message = _fields(lines[0])[2]
    assert reason in message, (
        f"причина дошла до журнала не целиком:\n{message}\nв строке должна быть вся причина «{reason}»"
    )
    assert _MASK not in message, f"фильтр секретов замаскировал часть строки, где секрета нет:\n{message}"


def test_secret_in_an_exception_argument_is_masked_and_the_line_survives(journal, capsys):
    """Ключевое требование: секрет в аргументе-исключении скрыт, строка в журнале есть, форматирование не падает.

    Исключение yt-dlp несёт ссылку с подписью и заголовок cookies. В
    журнал не должно попасть ни то, ни другое, а сама строка — должна:
    раньше маска шаблона ломала `%s`, логирование печатало «--- Logging
    error ---» в stderr, и в журнале не оставалось ничего.
    """
    error = RuntimeError(
        "HTTP Error 403 при запросе https://example.com/videoplayback?id=7&signature=Zm9vYmFyMTIzNDU2 "
        "с заголовком Cookie: SID=deadbeefcafe0123"
    )
    logging.getLogger("mediadl.downloader.ytdlp_cli").warning(
        "Копия файла cookies не создалась, запуск без cookies: %s", error
    )

    lines = [line for line in _read(journal) if "Копия файла cookies не создалась" in line]
    printed = capsys.readouterr().err
    assert "Logging error" not in printed, f"запись упала при форматировании:\n{printed[-2000:]}"
    assert len(lines) == 1, f"строка не дошла до журнала: {lines}"
    assert "Zm9vYmFyMTIzNDU2" not in lines[0] and "deadbeefcafe0123" not in lines[0], (
        f"секрет из исключения попал в журнал:\n{lines[0]}"
    )
    assert "Error 403 при запросе https://example.com/" in lines[0] and "с заголовком Cookie" in lines[0], (
        f"вместе с секретом пропала и причина:\n{lines[0]}"
    )


def _held_open(path: Path) -> bool:
    """Держит ли этот процесс файл открытым."""
    if sys.platform.startswith("linux"):
        target = str(path.resolve())
        for link in Path("/proc/self/fd").iterdir():
            try:
                if str(link.readlink()) == target:
                    return True
            except OSError:
                continue
        return False
    # Windows не даёт переименовать открытый файл — а ротация владельца
    # журнала делает именно это.
    probe = path.with_name(path.name + ".probe")
    try:
        path.replace(probe)
    except PermissionError:
        return True
    probe.replace(path)
    return False


def test_write_once_appends_an_error_line_and_leaves_the_process_journal_alone():
    """`write_once` пишет ERROR в `launch.log`, сохраняя журнал владельца и настройки процесса.

    Им пишет второй запуск, у которого журнал не настроен. Журнал владельца
    остаётся побайтово прежним. После вызова у процесса те же корневые
    обработчики и уровень, у логгера — те же обработчики, файл закрыт:
    иначе ротация у владельца упрётся в чужой открытый файл, а всё, что
    второй запуск напишет потом, уйдёт в чужой журнал.
    """
    target = paths.logs_dir() / "mda.log"
    owner_line = "2026-10-06 09:00:00.000 | INFO     | mediadl.queue | - | - | строка владельца"
    target.write_text(owner_line + "\n", encoding="utf-8")
    owner_bytes = target.read_bytes()
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    logger = logging.getLogger("mediadl.app.main")
    own = list(logger.handlers)

    mda_logging.write_once(
        logger, logging.ERROR, "Второй запуск не получил приложение: %s", "владелец замка не ответил"
    )

    assert (list(root.handlers), root.level) == (handlers, level), "write_once перенастроил корневой журнал"
    assert list(logger.handlers) == own, f"у логгера остались обработчики: {logger.handlers}"
    assert target.read_bytes() == owner_bytes, "write_once изменил журнал владельца"
    launch = target.with_name("launch.log")
    lock = target.with_name(".launch.lock")
    assert {path.name for path in target.parent.iterdir()} == {"mda.log", "launch.log", ".launch.lock"}
    lines = launch.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "| ERROR" in lines[0] and lines[0].endswith(
        "Второй запуск не получил приложение: владелец замка не ответил"
    ), f"в launch.log: {lines}"
    for path in (target, launch, lock):
        assert not _held_open(path), f"write_once оставил {path.name} открытым"


def test_refused_second_start_appends_one_error_line_to_the_owner_journal(monkeypatch, tmp_path):
    """Отказ второго запуска — ERROR в `launch.log`, журнал владельца и настройки процесса прежние.

    Владелец замка пишет в тот же `mda.log`, и его журнал уже большой —
    больше предела ротации (5 МБ). Второй запуск обязан записать одну
    строку в отдельный журнал и уйти: не менять и не переименовывать файл
    под руками владельца, не менять корневые обработчики и уровень своего
    процесса и не держать файл открытым. Человеку при этом показывается
    сообщение. Системное окно здесь записывается, а не показывается.
    """
    from mediadl.app import main as app_main
    from mediadl.utils import paths

    journal = paths.logs_dir() / "mda.log"
    owner_line = "2026-10-06 09:00:00.000 | INFO     | mediadl.queue | - | - | строка владельца"
    filler = ("x" * 1023 + "\n").encode("ascii") * (5 * 1024 + 16)
    journal.write_bytes(owner_line.encode("utf-8") + b"\n" + filler)
    before = journal.read_bytes()

    shown: list[str] = []
    monkeypatch.setattr(app_main, "_show_fatal_dialog", shown.append)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        app_main._refuse_second_start("владелец замка не ответил")
        after_handlers, after_level = list(root.handlers), root.level
    finally:
        for handler in root.handlers[:]:
            if handler not in handlers:
                root.removeHandler(handler)
                handler.close()
        for handler in handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)

    assert after_handlers == handlers and after_level == level, (
        f"второй запуск перенастроил журнал процесса: обработчики {after_handlers} вместо {handlers}, "
        f"уровень {after_level} вместо {level}"
    )
    assert {path.name for path in journal.parent.iterdir()} == {"mda.log", "launch.log", ".launch.lock"}, (
        "второй запуск создал файлы вне отдельного журнала и его блокировки"
    )
    assert journal.read_bytes() == before, "второй запуск изменил журнал владельца"
    launch = journal.with_name("launch.log")
    lock = journal.with_name(".launch.lock")
    added = launch.read_text(encoding="utf-8").splitlines()
    assert len(added) == 1 and "| ERROR" in added[0] and added[0].endswith(
        "Второй запуск не получил приложение: владелец замка не ответил"
    ), f"дописано: {added}"
    for path in (journal, launch, lock):
        assert not _held_open(path), f"второй запуск оставил {path.name} открытым"
    assert len(shown) == 1 and "уже запущено, но не отвечает" in shown[0], f"человеку показано: {shown}"
