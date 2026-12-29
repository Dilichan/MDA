"""Разговор приложения с процессом проигрывателя.

Проигрыватель вынесен в отдельный процесс не для красоты. Счётчики кадров,
оверлеи и драйверы видеокарты внедряются в чужие процессы и падают внутри
них: два вылета подряд были в чужих библиотеках — `fps-mon64.dll` и
`amdxx64.dll`, оба с обращением к чужой памяти. Внутри одного процесса от
такого защиты нет. В отдельном — падение остаётся у него, а приложение
живёт дальше и поднимает его заново.

Общение построчным JSON поверх частного канала на stdin процесса
(`player_channel`): порта нет, подключиться со стороны нельзя. Первым делом
процесс предъявляет разовый пропуск своего запуска.

Модуль чистый — ни Qt, ни mpv, — поэтому проверяется тестами целиком.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

from mediadl.config.defaults import (
    OVERLAY_MAX_HEIGHT,
    OVERLAY_MAX_WIDTH,
    OVERLAY_MIN_HEIGHT,
    OVERLAY_MIN_WIDTH,
)

# Разбор строки и чистка числа — общие с разговором о комнате. Модуль от
# этого чище не становится, но и грязнее не становится тоже: `protocol`
# не знает ни Qt, ни pydantic, ни сети.
from mediadl.watch.protocol import ProtocolError, parse_object
from mediadl.watch.protocol import clean_number as clean_number

log = logging.getLogger(__name__)

# Пропуск живёт ровно один запуск и передаётся дочернему процессу
# аргументом командной строки.
TOKEN_BYTES = 24

# Ключ, по которому приложение узнаёт, что его запустили проигрывателем.
PLAYER_HOST_FLAG = "--player-host"

# Одно сообщение не бывает длинным: команды короткие, состояние — числа.
MAX_LINE_BYTES = 64 * 1024
MAX_READ_BYTES = MAX_LINE_BYTES
MAX_SOCKET_BYTES = 2 * MAX_LINE_BYTES
MAX_FRAMES_PER_READ = 64
MAX_PENDING_BYTES = 256 * 1024


class ReadBudget:
    """Per-connection work ceiling, independent of the peer's packet sizes."""

    def __init__(self) -> None:
        self._since = time.monotonic()
        self._bytes = 0
        self._frames = 0

    def admit(self, chunk: bytes) -> bool:
        now = time.monotonic()
        if now - self._since >= 1.0:
            self._since, self._bytes, self._frames = now, 0, 0
        self._bytes += len(chunk)
        self._frames += chunk.count(b"\n")
        return self._bytes <= 512 * 1024 and self._frames <= 256

# ---------------------------------------------------------------- команды

HELLO = "hello"          # пропуск от дочернего процесса
LOAD = "load"            # открыть источник
UNLOAD = "unload"        # закрыть старый источник перед разбором нового
PAUSE = "pause"          # играть или пауза
SEEK = "seek"            # перемотка
SPEED = "speed"          # темп воспроизведения
LOG_LEVEL = "log_level"  # подробность журнала дочернего процесса
VOLUME = "volume"        # громкость
SUBTITLES = "subtitles"  # какую дорожку субтитров показывать
AUDIO_TRACK = "audio_track"  # какую звуковую дорожку играть
GEOMETRY = "geometry"    # положение и размер окна
CLICKS = "clicks"        # сквозные клики
OPACITY = "opacity"      # прозрачность окна
VISIBLE = "visible"      # показать или спрятать
QUIT = "quit"            # завершиться
AUDIO_DEVICE = "audio_device"    # куда выводить звук
LIST_AUDIO = "list_audio"        # перечислить устройства вывода

COMMANDS = frozenset({
    HELLO, LOAD, UNLOAD, PAUSE, SEEK, SPEED, LOG_LEVEL, VOLUME, SUBTITLES,
    AUDIO_TRACK, GEOMETRY, CLICKS, OPACITY, VISIBLE, QUIT,
    AUDIO_DEVICE, LIST_AUDIO,
})

# Номер команды и номер последней применённой команды в докладе.
#
# Проигрыватель докладывает о себе четыре раза в секунду, а команда
# доходит до него между докладами. Доклад, собранный до неё, называет
# прежнюю паузу и прежнее место — и приложение, поверив ему, посылало
# ту же команду второй раз: в журнале это видно парами «пауза, пауза», а
# на экране рывком.
#
# Номер отвечает на вопрос точно: приложение нумерует каждую команду,
# процесс возвращает номер последней применённой. Меньше нашего — доклад
# отстал, и о том, чем мы только что распорядились, он не знает.
COMMAND_NUMBER = "n"
APPLIED_NUMBER = "applied"
# FAILED от открытого источника называет именно его LOAD, а не последнюю
# произвольную команду (PAUSE/VOLUME могли уйти уже для следующего ролика).
LOAD_NUMBER = "load_n"

# ---------------------------------------------------------------- ответы

READY = "ready"          # пропуск принят, окно создано
STATE = "state"          # позиция, длительность, пауза
FAILED = "failed"        # источник не открылся
WHEEL = "wheel"          # колесо мыши над окном
WINDOW = "window"        # фактическое положение и размер окна
AUDIO_LIST = "audio_list"    # устройства вывода, какими их видит mpv
FULL_SCREEN = "full_screen"  # двойной щелчок по окну: во весь экран и обратно
LEAVE_FULL_SCREEN = "leave_full_screen"  # Esc в окне: только выйти
# Главы открытого файла. Один раз на файл, а не в каждом докладе: они не
# меняются, а доклад идёт пять раз в секунду. Номер применённой команды
# едет и здесь — по нему приложение отличает главы нового файла от глав
# прежнего.
CHAPTERS = "chapters"

REPLIES = frozenset({
    READY, STATE, FAILED, WHEEL, WINDOW, AUDIO_LIST,
    FULL_SCREEN, LEAVE_FULL_SCREEN, CHAPTERS,
})


class IpcError(ValueError):
    """Сообщение не соответствует протоколу."""


def new_token() -> str:
    """Разовый пропуск для дочернего процесса."""
    return secrets.token_urlsafe(TOKEN_BYTES)


def encode_line(kind: str, **fields: Any) -> bytes:
    """Собрать строку для отправки. Перевод строки — граница сообщения."""
    payload = json.dumps({"t": kind, **fields}, ensure_ascii=False, separators=(",", ":"))
    return payload.encode("utf-8") + b"\n"


def decode_line(line: bytes | str) -> dict[str, Any]:
    """Разобрать одну строку. Бросает :class:`IpcError` на всём странном.

    Сам разбор — общий с комнатой (`protocol.parse_object`): это тот же
    недоверенный ввод из сокета, и своя копия проверок отличалась бы от
    неё ровно тогда, когда одну из двух починят.
    """
    try:
        return parse_object(line, MAX_LINE_BYTES)
    except ProtocolError as exc:
        raise IpcError(str(exc)) from exc


def split_lines(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Разделить накопленное на готовые строки и незаконченный остаток.

    Сокет отдаёт данные кусками произвольного размера: в одном чтении может
    прийти половина сообщения или полтора. Остаток возвращается вызывающему,
    чтобы дождаться продолжения.
    """
    if b"\n" not in buffer:
        return [], buffer

    *complete, tail = buffer.split(b"\n")
    return [line for line in complete if line.strip()], tail


def take_lines(buffer: bytes, chunk: bytes) -> tuple[list[bytes], bytes, bool]:
    """Добавить прочитанное и отделить готовые строки от остатка.

    Третье в ответе — «поток испорчен»: остаток длиннее предела означает,
    что сосед шлёт строку без конца, и ждать её продолжения незачем.
    Буфер при этом сбрасывается — соединение всё равно рвут.

    Обе стороны разговора читают сокет одинаково, и раньше этот кусок был
    написан у каждой свой. Разошлись они ровно здесь: одна сторона мусор
    сбрасывала, другая оставляла.
    """
    # Reject before concatenation or materializing thousands of tiny frames.
    # A socket must also bound its own Qt buffer and read size before this API.
    if len(buffer) > MAX_LINE_BYTES or len(chunk) > MAX_READ_BYTES:
        return [], b"", True
    combined = buffer + chunk
    if combined.count(b"\n") > MAX_FRAMES_PER_READ:
        return [], b"", True
    lines, tail = split_lines(combined)
    if len(tail) > MAX_LINE_BYTES or any(len(line) > MAX_LINE_BYTES for line in lines):
        return [], b"", True
    return lines, tail, False


def is_authorised(message: dict[str, Any], expected: str) -> bool:
    """Проверить пропуск в приветствии.

    Сравнение постоянное по времени: подбирать пропуск по скорости ответа
    не должно быть возможно.
    """
    if message.get("t") != HELLO:
        return False

    supplied = message.get("token")
    if not isinstance(supplied, str) or not expected:
        return False

    # Сравнение в байтах, а не в строках: compare_digest на строках с
    # символами вне ASCII бросает исключение вместо отказа, и подложенный
    # кириллический пропуск ронял бы саму проверку.
    return secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


# ---------------------------------------------------------------- геометрия окна

# Пределы одни на обе стороны провода. Пока каждая чистила по-своему,
# сменённый минимум в одном месте оставил бы вторую резать по старому:
# процесс поставил бы окно 300×170, приложение запомнило бы 240×135, и при
# следующем запуске окно опять «усохло» бы — этот сценарий уже случался.
MIN_WINDOW_WIDTH = OVERLAY_MIN_WIDTH
MIN_WINDOW_HEIGHT = OVERLAY_MIN_HEIGHT
MAX_WINDOW_WIDTH = OVERLAY_MAX_WIDTH
MAX_WINDOW_HEIGHT = OVERLAY_MAX_HEIGHT
MAX_WINDOW_OFFSET = 100_000


class Geometry(NamedTuple):
    x: int
    y: int
    width: int
    height: int

    def fields(self) -> dict[str, int]:
        """Поля для сообщения — тем же именам, что и на входе."""
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


def clean_geometry(
    message: Mapping[str, Any], *, default_width: int = 480, default_height: int = 270
) -> Geometry:
    """Положение и размер окна из чужого сообщения — в допустимых пределах."""
    return Geometry(
        x=max(-MAX_WINDOW_OFFSET, min(MAX_WINDOW_OFFSET, int(clean_number(message.get("x"), 0)))),
        y=max(-MAX_WINDOW_OFFSET, min(MAX_WINDOW_OFFSET, int(clean_number(message.get("y"), 0)))),
        width=max(MIN_WINDOW_WIDTH, min(
            MAX_WINDOW_WIDTH, int(clean_number(message.get("width"), default_width))
        )),
        height=max(MIN_WINDOW_HEIGHT, min(
            MAX_WINDOW_HEIGHT, int(clean_number(message.get("height"), default_height))
        )),
    )


# ---------------------------------------------------------------- номер дорожки

# «Никакой дорожки» едет числом: `None` в JSON стал бы `null`, а его легко
# спутать с «поле не прислали». Кодирует и разбирает одна пара функций —
# иначе, поменяв кодирование, получили бы «дорожка 0» вместо «никакой».
NO_TRACK = -1


def track_to_wire(ordinal: int | None) -> int:
    return NO_TRACK if ordinal is None else int(ordinal)


def track_from_wire(value: Any) -> int | None:
    number = int(clean_number(value, NO_TRACK))
    return None if number < 0 else number


# ---------------------------------------------------------------- устройства вывода

MAX_AUDIO_DEVICES = 64
MAX_DEVICE_NAME = 200


def clean_audio_devices(value: Any) -> list[dict[str, str]]:
    """Список устройств вывода — как его показывать: имя и описание.

    Одна чистка на всю цепочку mpv → процесс → приложение → контроллер:
    три копии уже разошлись, и последняя подставляла пустое описание там,
    где первые две защищались от пустоты в выпадающем списке.
    """
    if not isinstance(value, list):
        return []
    devices: list[dict[str, str]] = []
    for item in value[:MAX_AUDIO_DEVICES]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")[:MAX_DEVICE_NAME]
        if not name:
            continue
        devices.append({
            "name": name,
            "description": str(item.get("description") or name)[:MAX_DEVICE_NAME],
        })
    return devices


# ---------------------------------------------------------------- чтение сокета


def read_messages(
    buffer: bytes, chunk: bytes, *, sender: str
) -> tuple[list[dict[str, Any]], bytes, bool]:
    """Разобрать пришедшие байты в сообщения. Третье — «поток испорчен».

    Обе стороны читают одним кодом: разбиение буфера, отказ на переполнении
    и разбор каждой строки. Обрамляющий цикл был у каждой свой — так уже
    разошлось разбиение буфера, пока его не вынесли в ``take_lines``.
    """
    lines, rest, broken = take_lines(buffer, chunk)
    if broken:
        log.warning("%s превысил лимит входящего IPC", sender)
        return [], rest, True
    messages: list[dict[str, Any]] = []
    for line in lines:
        try:
            messages.append(decode_line(line))
        except IpcError as exc:
            log.warning("Испорченное сообщение (%s): %s", sender, exc)
            # The stream channel has no lossy frame boundaries: malformed JSON is a
            # failed peer, not a reason to keep logging an unlimited flood.
            return [], b"", True
    return messages, rest, False
