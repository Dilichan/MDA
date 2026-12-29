"""Исправления финального критика 2: ссылка комнаты — только печатные знаки, предел в байтах.

Что видит человек: хозяин комнаты ставит в очередь ссылку. Управляющий
знак или знак направления текста в ней либо подменяет видимый адрес
(U+202E перед «gpj.exe» показывает его как «exe.jpg»), либо раздувает снимок комнаты:
в JSON-кадре такой знак весит шесть байт, и 2048 «знаков» превращались в
двенадцать килобайт на ссылку — клиент рвал связь у всей комнаты.

Где правка: `clean_url` в `src/mediadl/watch/protocol.py` и его копии
`server/app/protocol.py` (коммит a8405f1). Общий набор примеров —
`tests/fixtures/room_urls.json`. Ожидаемые ответы записаны в
наборе по требованию, а не сняты с кода.
"""

from __future__ import annotations

import importlib.util
import json
import types
from pathlib import Path

import pytest

from mediadl.watch import protocol as app_protocol

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "room_urls.json"
SERVER_PROTOCOL = ROOT / "server" / "app" / "protocol.py"


def _server_protocol() -> types.ModuleType:
    """Копия сервера: на VPS она живёт одна, без остального приложения."""
    spec = importlib.util.spec_from_file_location("mda_server_protocol_r2_fixes", SERVER_PROTOCOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COPIES = {"приложение": app_protocol, "сервер": _server_protocol()}


def _cases() -> list[tuple[str, str, str]]:
    """(имя, ссылка как её прислали, что должна вернуть очистка)."""
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cases: list[tuple[str, str, str]] = []
    for case in data["literal"]:
        url = case["url"]
        cleaned = case.get("clean", url) if case["accepted"] else ""
        cases.append((case["name"], url, cleaned))
    for case in data["sized"]:
        url = case["prefix"] + case["fill"] * case["repeat"] + case["suffix"]
        trimmed = url.strip()
        # Набор сам себя проверяет: длина в байтах та, что заявлена.
        assert len(trimmed.encode("utf-8")) == case["bytes"], case["name"]
        cases.append((case["name"], url, trimmed if case["accepted"] else ""))
    return cases


CASES = _cases()


@pytest.mark.parametrize("copy", list(COPIES))
@pytest.mark.parametrize(("name", "url", "cleaned"), CASES, ids=[case[0] for case in CASES])
def test_room_link_keeps_only_printable_characters_within_utf8_limit(copy, name, url, cleaned):
    """Ключевое требование: в ссылке комнаты только печатные знаки, предел — 2048 байт UTF-8.

    Ссылка с управляющим знаком даже по краям, неразрывным пробелом внутри
    или знаком направления текста отвергается; ссылка ровно в 2048 байт с
    кириллицей или эмодзи принимается, на байт длиннее — нет. Пробельные
    безопасные края (пробелы и NBSP) обрезаются перед подсчётом байтов.
    """
    got = COPIES[copy].clean_url(url)

    assert got == cleaned, (
        f"{copy}: «{name}» — ожидалось "
        f"{'принять как ' + repr(cleaned[:60]) if cleaned else 'отвергнуть'}, "
        f"а clean_url вернул {repr(got[:60]) if got else 'пусто (отверг)'}; "
        f"байт UTF-8 после обрезки: {len(url.strip().encode('utf-8', 'surrogatepass'))}"
    )


def test_the_limit_is_the_shared_protocol_constant():
    """Ключевое требование: предел ссылки — одна постоянная протокола, 2048 байт.

    Набор примеров считает от 2048: поднимут или опустят предел — набор
    должен меняться вместе с ним, а не проходить по старым числам.
    """
    assert app_protocol.MAX_URL_LENGTH == 2048
    assert COPIES["сервер"].MAX_URL_LENGTH == 2048
