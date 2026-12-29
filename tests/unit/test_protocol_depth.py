"""Протокол отвергает слишком глубокую вложенность — одинаково на Windows и Linux.

`protocol.parse_object` разбирает недоверенный ввод из двух сокетов: от
сервера комнат и от процесса проигрывателя. Глубину он не мерил: её резал
предел рекурсии самого интерпретатора, а он у Python 3.12 на Windows и на
Linux разный — JSON с вложенностью 3000 Windows отвергала, Linux принимал.
Сервер комнат работает на Linux, поэтому там такое сообщение проходило
разбор целиком, и дальше каждый обработчик имел дело с деревом в тысячи
уровней.

Нужен свой предел, не зависящий от платформы. Настоящие сообщения
неглубоки: самое глубокое — кадр комнаты и состояния участников — три
уровня (объект → список → объект), и предел обязан оставлять им запас.

Замер на Python 3.12 (`json.loads`, список в списке): Windows принимает
до 2997 уровней, Linux — до 9997. Отсюда глубины ниже: 200 и 2000
пропускают оба интерпретатора, 3000 и 9000 — только Linux.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediadl.watch import player_ipc, protocol
from mediadl.watch.chapters import MAX_CHAPTERS, Chapter

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "room_frames.json"

# Глубже любого разумного сообщения и в пределах длины кадра (64 КиБ).
REJECTED_DEPTHS = (200, 2000, 3000, 9000)

# Запас над самым глубоким настоящим сообщением: новое поле со списком
# объектов, внутри которых ещё списки, не должно упереться в предел.
MARGIN_DEPTH = 16

SHAPES = ("список", "объект")


def nested(depth: int, shape: str) -> str:
    """Сообщение, в поле которого вложенность ``depth`` уровней."""
    if shape == "список":
        inner = "[" * depth + "0" + "]" * depth
    else:
        inner = '{"a":' * depth + "0" + "}" * depth
    return '{"t":"state","nested":' + inner + "}"


def depth_of(value: object) -> int:
    if isinstance(value, dict):
        return 1 + max((depth_of(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((depth_of(item) for item in value), default=0)
    return 0


def real_frames() -> dict[str, dict]:
    """Кадры комнаты, собранные настоящим кодом сервера (см. test_room_frames)."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("depth", REJECTED_DEPTHS)
def test_the_room_rejects_deep_nesting(depth, shape):
    """Ключевое требование: кадр комнаты с вложенностью в сотни уровней — `ProtocolError`.

    На Linux, где работает сервер комнат, вложенность 3000 и 9000 проходила
    разбор; на Windows — 200 и 2000. Отказ обязан быть одинаковым везде и
    не зависеть от того, где предел рекурсии у интерпретатора.
    """
    raw = nested(depth, shape)
    assert len(raw.encode("utf-8")) <= protocol.MAX_MESSAGE_BYTES, "кадр отвергнут бы по длине"

    with pytest.raises(protocol.ProtocolError):
        protocol.decode(raw)
    with pytest.raises(protocol.ProtocolError):
        protocol.decode(raw.encode("utf-8"))


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("depth", REJECTED_DEPTHS)
def test_the_player_rejects_deep_nesting(depth, shape):
    """Ключевое требование: строка проигрывателя с такой вложенностью — `IpcError`, а не разбор."""
    raw = nested(depth, shape)
    assert len(raw.encode("utf-8")) <= player_ipc.MAX_LINE_BYTES, "строка отвергнута бы по длине"

    with pytest.raises(player_ipc.IpcError):
        player_ipc.decode_line(raw.encode("utf-8"))


@pytest.mark.parametrize("name", sorted(real_frames()))
def test_real_room_frames_still_parse(name):
    """Ключевое требование: предел не задевает ни одного настоящего кадра комнаты."""
    frame = real_frames()[name]

    assert protocol.decode(protocol.encode(frame)) == frame


def test_a_full_room_with_bracketed_titles_still_parses():
    """Ключевое требование: скобки в названиях роликов и именах — не вложенность.

    Название ролика — чужая строка, и в ней бывает что угодно: «[[[4K]]]»,
    фигурные скобки, кавычки и обратная косая черта. Считать их уровнями
    нельзя: комната с такой очередью перестала бы открываться у всех.
    """
    frame = real_frames()["room"]
    title = ('[[[{{{"4K"}}}]]] \\ ' * 20)[: protocol.MAX_TITLE_LENGTH]
    template = frame["queue"][0] if frame["queue"] else {
        "id": "q0", "kind": "url", "owner": "a1b2c3d4", "owner_name": "Хозяин",
        "state": "ready", "progress": -1.0, "size": 0,
    }
    frame["queue"] = [
        {**template, "id": f"q{index}", "title": title}
        for index in range(protocol.MAX_QUEUE_ITEMS)
    ]
    for member in frame["members"]:
        member["name"] = "{[Гость]}"[: protocol.MAX_NAME_LENGTH]
    raw = protocol.encode(frame)
    assert len(raw.encode("utf-8")) <= protocol.MAX_MESSAGE_BYTES

    assert protocol.decode(raw) == frame


def test_real_player_lines_still_parse():
    """Ключевое требование: главы и устройства от проигрывателя разбираются, как раньше."""
    chapters = [
        Chapter(start=float(index * 60), title=f"Глава [{index}] {{часть}}").fields()
        for index in range(MAX_CHAPTERS)
    ]
    devices = [{"name": f"wasapi/{{{index}}}", "description": f"Динамики [{index}]"} for index in range(8)]

    assert player_ipc.decode_line(player_ipc.encode_line(player_ipc.CHAPTERS, chapters=chapters)) == {
        "t": player_ipc.CHAPTERS, "chapters": chapters,
    }
    assert player_ipc.decode_line(player_ipc.encode_line(player_ipc.AUDIO_LIST, devices=devices)) == {
        "t": player_ipc.AUDIO_LIST, "devices": devices,
    }


@pytest.mark.parametrize("shape", SHAPES)
def test_the_limit_leaves_room_above_real_messages(shape):
    """Ключевое требование: предел с запасом над самым глубоким настоящим сообщением.

    Предел впритык к нынешним кадрам сломал бы комнату при первом же новом
    поле со списком внутри списка — молча, у всех сразу.
    """
    deepest = max(depth_of(frame) for frame in real_frames().values())
    assert deepest * 2 <= MARGIN_DEPTH, f"настоящие кадры стали глубже: {deepest}"

    parsed = protocol.decode(nested(MARGIN_DEPTH, shape))

    assert depth_of(parsed) == MARGIN_DEPTH + 1
