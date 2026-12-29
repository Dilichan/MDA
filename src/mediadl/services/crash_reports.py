"""Падения приложения из журнала Windows — в собственный журнал.

Когда процесс убивает обращение к чужой памяти, записать в свой файл он
уже ничего не успевает: Python не получает управление. Windows при этом
исправно заносит подробности в журнал «Приложение» — включая **имя
библиотеки, в которой всё сломалось**. Это самое ценное сведение: оно
сразу показывает, чей код виноват.

Пользователю объяснять, как открыть «Просмотр событий» и что там искать,
бесполезно. Поэтому приложение при запуске само заглядывает в журнал
Windows и переписывает найденное к себе. Дальше достаточно обычной просьбы
прислать папку с логами.

Читаем через ``wevtutil`` — он есть в любой Windows и не требует прав
администратора для журнала «Приложение». Просим XML, а не текст: текст
переведён на язык системы, а имена полей в XML одинаковы везде.

У Linux такого журнала нет: падение в чужой библиотеке убивает процесс
молча. Там ``faulthandler`` успевает записать, где в Python-коде были все
потоки, — в отдельный ``crash.log``, потому что обычный журнал в этот миг
уже не пишется. Следующий запуск переносит записанное в обычный журнал.
"""

from __future__ import annotations

import contextlib
import faulthandler
import logging
import re
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import IO

from mediadl import APP_NAME, BUILD_NUMBER, __version__
from mediadl.utils import paths, processes

log = logging.getLogger(__name__)

# Больше пяти записей в журнале не нужны: старые падения уже разобраны.
MAX_RECORDS = 5

# Насколько назад смотреть. Сутки: падение, о котором сообщают, произошло
# только что, а разбирать месячную давность смысла нет.
LOOKBACK_HOURS = 24

# Дольше этого не ждём: запуск приложения важнее диагностики.
QUERY_TIMEOUT_SEC = 10

# Куда faulthandler пишет падение вне Windows и сколько строк из него
# переносить в обычный журнал: стопки всех потоков бывают длинными.
FAULT_LOG = "crash.log"
MAX_FAULT_LINES = 200
# Серия аварий до настройки обычного журнала иначе увеличивает crash.log
# без предела; при переносе достаточно хвоста с последним стеком.
MAX_FAULT_BYTES = 256 * 1024
FAULT_HEADER = "Fatal Python error"

# Файл держится открытым весь запуск: faulthandler пишет в его дескриптор
# в момент падения, открыть файл тогда уже нельзя.
_fault_file: IO[str] | None = None

# Запись включена ещё до Qt (`start_fault_log`), а прошлое падение ждёт
# переноса в журнал, пока тот не настроен и замок каталога данных не взят.
_awaiting_report = False

_NAMESPACE = "{http://schemas.microsoft.com/win/2004/08/events/event}"

# Порядок полей события 1000 на случай, если имена не проставлены.
_ORDER = [
    "AppName", "AppVersion", "AppTimeStamp",
    "ModuleName", "ModuleVersion", "ModuleTimeStamp",
    "ExceptionCode", "FaultingOffset", "ProcessId",
    "ProcessCreationTime", "AppPath", "ModulePath",
]

# Что входит в поставку. Всё остальное пришло со стороны.
_OWN_MODULES = ("python", "qt6", "pyside", "mpv", "av", "swscale", "swresample", "ffmpeg")


def is_this_build(version: str) -> bool:
    """Та ли это сборка, что работает сейчас.

    Windows пишет в журнал полную версию файла — «1.15.0.93». Своя — это
    ``__version__`` и номер сборки; из исходников номера нет, и чужим
    падение не считается: пусть лучше учтётся лишнее, чем потеряется своё.
    """
    said = (version or "").strip()
    if not said:
        return False
    if BUILD_NUMBER == "dev":
        return said.startswith(f"{__version__}.")
    return said == f"{__version__}.{BUILD_NUMBER}"


@dataclass(frozen=True, slots=True)
class CrashRecord:
    """Одно падение по данным Windows."""

    moment: str
    application: str
    version: str
    module: str
    code: str
    module_path: str

    @property
    def blames_foreign_module(self) -> bool:
        """Виновата чужая библиотека, а не наш код."""
        name = self.module.lower()
        if not name or name == self.application.lower():
            return False
        return not any(part in name for part in _OWN_MODULES)

    def as_line(self) -> str:
        where = f" ({self.module_path})" if self.module_path else ""
        return (
            f"{self.moment} | версия {self.version} | "
            f"модуль {self.module}{where} | код {self.code}"
        )


def parse_events(xml_text: str) -> list[CrashRecord]:
    """Разобрать вывод ``wevtutil ... /f:xml``.

    Разбор отделён от чтения журнала: чужой формат — то, что ломается
    молча, и его нужно проверять тестами. ``wevtutil`` отдаёт события
    подряд, без общего корня, поэтому оборачиваем сами.
    """
    if "<Event" not in xml_text:
        return []

    try:
        root = ElementTree.fromstring(f"<events>{xml_text}</events>")
    except ElementTree.ParseError as exc:
        log.debug("Журнал Windows разобрать не удалось: %s", exc)
        return []

    records: list[CrashRecord] = []

    for event in root.iter(f"{_NAMESPACE}Event"):
        values = _event_data(event)
        if not values.get("AppName"):
            continue

        records.append(
            CrashRecord(
                moment=_readable_time(_system_time(event)),
                application=values.get("AppName", ""),
                version=values.get("AppVersion", ""),
                module=values.get("ModuleName", ""),
                code=values.get("ExceptionCode", ""),
                module_path=values.get("ModulePath", ""),
            )
        )

    return records


def _event_data(event: ElementTree.Element) -> dict[str, str]:
    values: dict[str, str] = {}
    for index, item in enumerate(event.iter(f"{_NAMESPACE}Data")):
        name = item.get("Name") or (_ORDER[index] if index < len(_ORDER) else str(index))
        values[name] = (item.text or "").strip()
    return values


def _system_time(event: ElementTree.Element) -> str:
    created = event.find(f"{_NAMESPACE}System/{_NAMESPACE}TimeCreated")
    return created.get("SystemTime", "") if created is not None else ""


def _readable_time(raw: str) -> str:
    """``2026-08-11T20:17:15.0438015Z`` → местное ``2026-08-11 23:17:15``."""
    if not raw:
        return "время неизвестно"
    # Windows пишет семь знаков после точки, а разбор понимает не больше
    # шести — лишние отбрасываем.
    trimmed = re.sub(r"\.(\d{6})\d+", r".\1", raw.replace("Z", "+00:00"))
    try:
        moment = datetime.fromisoformat(trimmed)
    except ValueError:
        return raw
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _query(hours: int) -> str:
    """Спросить у Windows недавние падения. Пустая строка, если не вышло."""
    # Отбор по времени и источнику делает сам Windows: разбирать весь
    # журнал приложений на слабой машине — секунды на пустом месте.
    query = (
        "*[System[Provider[@Name='Application Error'] and "
        f"TimeCreated[timediff(@SystemTime) <= {hours * 3_600_000}]]]"
    )

    try:
        result = subprocess.run(
            [
                "wevtutil", "qe", "Application",
                f"/q:{query}",
                f"/c:{MAX_RECORDS * 4}",
                "/rd:true",
                "/f:xml",
            ],
            capture_output=True,
            timeout=QUERY_TIMEOUT_SEC,
            **processes.quiet_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.debug("Журнал Windows прочитать не удалось: %s", exc)
        return ""

    # Кириллица в чужих полях нас не интересует, а ломать разбор из-за неё
    # нельзя: имена библиотек и коды — латиница.
    return result.stdout.decode("utf-8", errors="replace")


def recent_crashes(
    application: str = f"{APP_NAME}.exe", hours: int = LOOKBACK_HOURS
) -> list[CrashRecord]:
    """Недавние падения нашего приложения по данным Windows."""
    if sys.platform != "win32":
        return []

    # Имя сравнивается целиком, а не по вхождению: «MDA» встречается внутри
    # чужих имён — например, в «AMDApplication.exe», — и в наш журнал
    # попадали бы падения драйвера видеокарты.
    needle = application.lower()
    found = [
        record
        for record in parse_events(_query(hours))
        if record.application.lower() == needle
    ]
    return found[:MAX_RECORDS]


def report_previous_crashes() -> int:
    """Записать недавние падения в журнал. Возвращает их число.

    Вызывается при запуске: если прошлый сеанс закончился падением,
    объяснение окажется в начале нового журнала.
    """
    try:
        crashes = recent_crashes()
    except Exception as exc:
        # Диагностика не должна мешать запуску.
        log.debug("Не удалось прочитать падения: %s", exc)
        return 0

    if not crashes:
        return 0

    log.warning("Windows сообщает о падениях приложения за сутки: %s", len(crashes))
    for record in crashes:
        log.warning("  %s", record.as_line())

    # Падение внутри драйвера видеокарты — повод сменить способ отрисовки.
    # Само по себе оно нашей ошибкой не является, но продолжать рисовать
    # тем же способом означает ждать следующего.
    from mediadl.services import graphics

    # Считаем только падения этой самой сборки. Журнал Windows держит
    # сутки, а обновление выходит в тот же день: падения версии, которую
    # мы только что заменили, о нынешней не говорят ничего. Без этого
    # человек ставил починенную сборку и со второго запуска уезжал на
    # запасной способ отрисовки — из-за падений той, которой у него уже
    # нет.
    #
    # От старого к новому: счётчик запоминает самое свежее учтённое
    # падение, а журнал приходит в обратном порядке. Пойди мы по нему как
    # есть — учлось бы только последнее, а остальные пропали бы навсегда.
    ours = [record for record in crashes if is_this_build(record.version)]
    for record in sorted(ours, key=lambda item: item.moment):
        graphics.note_driver_crash(record.module, record.moment)

    foreign = {record.module for record in crashes if record.blames_foreign_module}
    if foreign:
        log.warning(
            "Падения происходили в чужих библиотеках: %s. Обычно это счётчики "
            "кадров и подобные надстройки, внедряющиеся в чужие процессы",
            ", ".join(sorted(foreign)),
        )

    return len(crashes)


def start_fault_log() -> bool:
    """Включить запись падений до того, как поднимется Qt. Вне Windows.

    Самый частый отказ запуска под Linux — Qt не загрузил платформенный
    модуль и прервал процесс. Включись запись только в ``bootstrap``, такое
    падение не попало бы никуда. Файл открывается на дозапись: замок
    каталога данных ещё не взят. При разрастании заменяем сам файл его
    хвостом, не обрезая дескриптор другого экземпляра. Прошлое падение
    переносит в журнал ``keep_fault_log``, когда журнал уже настроен.
    """
    global _fault_file, _awaiting_report
    if sys.platform == "win32" or _fault_file is not None:
        return False
    try:
        path = paths.logs_dir() / FAULT_LOG
        _shrink_fault_log(path)
        _fault_file = path.open("a", encoding="utf-8")
    except OSError:
        # Журнал ещё не настроен, сказать некому. Запись попробует включить
        # `keep_fault_log` — и об отказе скажет уже в журнал.
        return False
    faulthandler.enable(_fault_file, all_threads=True)
    _awaiting_report = True
    return True


def keep_fault_log(directory: Path) -> bool:
    """Записывать падения в ``crash.log`` вне Windows. ``False`` — не включено.

    Сначала переносит в обычный журнал то, что оставил упавший прошлый
    запуск. У Windows своё: журнал событий читает ``report_previous_crashes``,
    а faulthandler там принимал бы за падение каждое исключение C++, которое
    Qt и драйвер ловят у себя сами.

    Если запись уже включил ``start_fault_log``, здесь остаётся перенос: в
    файле лежит только чужое — падения прошлых запусков, — потому что этот
    запуск, упади он, сюда бы не дошёл.
    """
    global _fault_file, _awaiting_report
    if sys.platform == "win32":
        return False
    if _awaiting_report and _fault_file is not None:
        _awaiting_report = False
        _carry_over(directory / FAULT_LOG)
        try:
            _fault_file.truncate(0)
        except OSError as error:
            log.debug("Журнал падений не опустел: %s", error)
        return True
    if _fault_file is not None:
        return False
    path = directory / FAULT_LOG
    _carry_over(path)
    try:
        _fault_file = path.open("w", encoding="utf-8")
    except OSError as error:
        log.warning("Журнал падений не открылся: %s", error)
        return False
    faulthandler.enable(_fault_file, all_threads=True)
    return True


def _fault_tail_bytes(path: Path) -> bytes:
    """Прочитать ограниченный хвост с начала целой строки."""
    with path.open("rb") as stream:
        start = max(0, stream.seek(0, 2) - MAX_FAULT_BYTES)
        stream.seek(start)
        data = stream.read(MAX_FAULT_BYTES)
    if start:
        newline = data.find(b"\n")
        last_header = data.rfind(FAULT_HEADER.encode("ascii"))
        if last_header >= 0 and (newline < 0 or last_header < newline):
            # Очень длинная повреждённая строка могла закончиться прямо
            # перед заголовком последнего падения без перевода строки.
            data = data[last_header:]
        else:
            data = data[newline + 1:] if newline >= 0 else b""
    return data


def _fault_tail(path: Path) -> str:
    return _fault_tail_bytes(path).decode("utf-8", errors="replace")


def _shrink_fault_log(path: Path) -> None:
    """Заменить разросшийся журнал его хвостом перед новым ранним запуском.

    Не обрезаем уже открытый файл: другой процесс мог направить в него
    faulthandler. Уникальный временный файл исключает столкновение двух
    запускающихся экземпляров при подготовке замены.
    """
    temporary: Path | None = None
    try:
        if path.stat().st_size <= MAX_FAULT_BYTES:
            return
        tail = _fault_tail_bytes(path)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent,
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            stream.write(tail)
        temporary.replace(path)
    except OSError:
        # Журнала может ещё не быть; диагностике нельзя прерывать запуск.
        pass
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink(missing_ok=True)


def _carry_over(path: Path) -> None:
    """Переписать в обычный журнал последнее падение прошлого запуска."""
    try:
        text = _fault_tail(path).strip()
    except FileNotFoundError:
        return
    except OSError as error:
        log.debug("Журнал падений не прочитался: %s", error)
        return
    if not text:
        return
    # После нескольких ранних аварий важен последний стек, а не первые
    # строки предыдущего запуска. Счётчик относится к доступному хвосту.
    last = text.rfind(FAULT_HEADER)
    earlier = text.count(FAULT_HEADER) - 1 if last >= 0 else 0
    lines = text[max(last, 0):].splitlines()
    log.warning("Прошлый запуск упал. Где были потоки в этот момент:")
    if earlier:
        log.warning("  (до него падений в сохранённом журнале: %s; показано последнее)", earlier)
    for line in lines[:MAX_FAULT_LINES]:
        log.warning("  %s", line)
    if len(lines) > MAX_FAULT_LINES:
        log.warning("  … ещё строк: %s", len(lines) - MAX_FAULT_LINES)


def report_previous_crashes_async() -> threading.Thread:
    """То же, но не задерживая запуск.

    Опрос журнала Windows занимает около четырёх десятых секунды — при
    запуске в полторы это заметно, а ждать его незачем: строки нужны
    потом, при разборе, а не сейчас.
    """

    def work() -> None:
        # Приложение может закрыться раньше — журнал окажется уже закрыт.
        with contextlib.suppress(Exception):
            report_previous_crashes()

    thread = threading.Thread(target=work, name="crash-reports", daemon=True)
    thread.start()
    return thread
