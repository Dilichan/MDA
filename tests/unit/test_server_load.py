"""Нагрузка своего сервера: сколько людей и комнат на нём сейчас.

Сервер у каждого свой, и его хозяин вправе знать, что там происходит.
Отдельного сообщения протокола для этого не нужно: сервер уже отвечает
на `/healthz` — тем же ответом, по которому установщик проверяет, что он
поднялся.
"""

from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.watch import protocol, server_load
from mediadl.watch.server_load import (
    ServerLoad,
    people_and_rooms,
    public_rooms,
    room_usage,
    storage_items,
)


@pytest.fixture(autouse=True)
def application():
    return QCoreApplication.instance() or QCoreApplication([])


def settle(application, done, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        application.processEvents()
        if done():
            return True
        time.sleep(0.01)
    return False


class TestReadingTheAnswer:
    def test_people_and_rooms_are_taken_from_healthz(self):
        assert people_and_rooms({"peers": 3, "rooms": 2, "version": 4}) == (3, 2)

    def test_a_silent_server_gives_zeroes(self):
        assert people_and_rooms({}) == (0, 0)

    @pytest.mark.parametrize("value", ["много", None, -5, [1]])
    def test_nonsense_does_not_break_the_screen(self, value):
        """Ответ приходит с чужой машины — значит, это чужой ввод."""
        assert people_and_rooms({"peers": value, "rooms": value}) == (0, 0)

    def test_storage_items_are_cleaned_before_they_reach_qml(self):
        raw = {
            "storage_items": [
                {
                    "id": "ABC123",
                    "title": "  Серия 01  ",
                    "bytes": 42,
                    "mine": True,
                    "uploading": False,
                },
                {"id": "../../secret", "title": "путь", "bytes": 99},
                {"id": "abc123", "title": "дубликат", "bytes": 50},
                {"id": "def456", "title": "ноль", "bytes": 0},
            ]
        }

        assert storage_items(raw) == [
            {
                "id": "abc123",
                "title": "Серия 01",
                "bytes": 42,
                "mine": True,
                "uploading": False,
            }
        ]

    def test_room_usage_exists_only_in_an_authorized_answer(self):
        assert room_usage({"room_share_bytes": 1000}) == (False, 0, 0)
        assert room_usage(
            {
                "room_used_bytes": 350,
                "room_share_bytes": 1000,
                "space_free_bytes": 500,
                "storage_items": [],
            }
        ) == (True, 350, 500)
        assert room_usage(
            {
                "room_used_bytes": 350,
                "room_available_bytes": 125,
                "storage_items": [],
            }
        ) == (True, 350, 125)

    def test_public_rooms_are_bounded_cleaned_and_deduplicated(self):
        raw = {
            "public_rooms": [
                {
                    "code": "acd34f", "name": "  Аня  ",
                    "participants": 2, "max_participants": 5,
                    "used_bytes": 300, "allocated_bytes": 1000,
                    "available_bytes": 700, "title": "  Серия 1  ",
                },
                {"code": "ACD-34F", "name": "дубликат"},
                {"code": "../../secret", "name": "сломано"},
            ]
        }

        assert public_rooms(raw) == [{
            "code": "ACD-34F", "name": "Аня",
            "participants": 2, "maxParticipants": 5,
            "usedBytes": 300, "allocatedBytes": 1000,
            "availableBytes": 700, "title": "Серия 1",
        }]


class TestAsking:
    def test_room_token_is_sent_only_as_an_authorization_header(
        self, application, monkeypatch
    ):
        seen: list[tuple[str, dict[str, str]]] = []

        def answer(url, _pin, timeout=0, *, headers=None, stopped=None):
            seen.append((url, headers or {}))
            return {"peers": 1, "rooms": 1, "version": protocol.PROTOCOL_VERSION}

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        done: list[tuple] = []
        load.updated.connect(lambda *args: done.append(args))

        load.check("мой", "wss://сервер:8443/ws", "", "секретный-токен")

        assert settle(application, lambda: bool(done))
        assert seen == [
            (
                "https://сервер:8443/healthz",
                {"Authorization": "Bearer секретный-токен"},
            )
        ]

    def test_the_answer_reaches_the_interface(self, application, monkeypatch):
        """Ключевое требование: числа с сервера доходят до экрана."""
        def answer(_url, _pin, timeout=0, *, stopped=None):
            return {"peers": 4, "rooms": 1, "version": protocol.PROTOCOL_VERSION}

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        seen: list[tuple[str, int, int]] = []
        load.updated.connect(lambda *args: seen.append(args))

        load.check("мой", "wss://сервер:8443/ws", "sha256:" + "ab" * 32)

        assert settle(application, lambda: bool(seen))
        assert seen == [("мой", 4, 1)]

    def test_public_rooms_reach_the_interface(self, application, monkeypatch):
        def answer(_url, _pin, timeout=0, *, stopped=None):
            return {
                "peers": 1, "rooms": 1,
                "version": protocol.PROTOCOL_VERSION,
                "public_rooms": [{
                    "code": "ACD-34F", "name": "Аня", "participants": 1,
                    "max_participants": 5, "used_bytes": 0,
                    "allocated_bytes": 1000, "available_bytes": 1000,
                }],
            }

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        seen: list[tuple[str, list]] = []
        load.roomsKnown.connect(lambda *args: seen.append(args))

        load.check("друга", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(seen))
        assert seen[0][0] == "друга"
        assert seen[0][1][0]["code"] == "ACD-34F"

    def test_a_whole_vps_disk_fits_into_the_signal(self, application, monkeypatch):
        """Ключевое требование: байты диска доходят до экрана целыми.

        int в сигнале Qt — 32-битный. Диск обычного VPS (десятки
        гигабайт) в него не влезает: PySide заворачивал число, свободное
        становилось отрицательным, и хозяин видел «свободно —» из
        обрезанного «всего», а журнал наполнялся OverflowError каждые
        пятнадцать секунд.
        """
        def answer(_url, _pin, timeout=0, *, stopped=None):
            return {
                "peers": 0,
                "rooms": 0,
                "version": protocol.PROTOCOL_VERSION,
                "space_free_bytes": 16_000_000_000,
                "space_total_bytes": 18_700_000_000,
                "room_share_bytes": 16_000_000_000,
                "room_limit_bytes": 0,
            }

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        seen: list[tuple[str, str, int, int, int, int, bool, int, int, list]] = []
        load.spaceKnown.connect(lambda *args: seen.append(args))

        load.check("мой", "wss://сервер:8443/ws", "sha256:" + "ab" * 32)

        assert settle(application, lambda: bool(seen))
        assert seen == [
            (
                "мой", "", 16_000_000_000, 18_700_000_000,
                16_000_000_000, 0, False, 0, 0, [],
            )
        ]

    def test_a_server_that_did_not_answer_is_told_apart(self, application, monkeypatch):
        """Молчание — не ноль людей: показывать в этом случае нечего."""
        def refuse(*_args, **_rest):
            raise OSError("нет связи")

        monkeypatch.setattr(server_load.pinned_http, "read_json", refuse)
        load = ServerLoad()
        silent: list[tuple[str, str]] = []
        load.unreachable.connect(lambda *args: silent.append(args))

        load.check("мой", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(silent))
        assert silent == [("мой", "", server_load.SILENT)]

    def test_a_removed_server_is_not_the_same_as_a_silent_one(
        self, application, monkeypatch
    ):
        """Ключевое требование: приговор доходит до интерфейса неразмытым.

        Сервер сносят с машины мимо приложения. Выключенную машину ждут,
        а снятый сервер ставят заново — приговор и решает, что человеку
        посоветуют. Пока оба случая звались «не ответил», совет был один
        и в половине случаев неверный.
        """
        def gone(*_args, **_rest):
            raise DownloadError(ErrorCode.SERVER_GONE, "сервер ответил 404")

        monkeypatch.setattr(server_load.pinned_http, "read_json", gone)
        load = ServerLoad()
        silent: list[tuple[str, str]] = []
        load.unreachable.connect(lambda *args: silent.append(args))

        load.check("мой", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(silent))
        assert silent == [("мой", "", server_load.GONE)]

    def test_a_server_of_the_previous_version_is_told_apart(
        self, application, monkeypatch
    ):
        """Ключевое требование: числа прежнего сервера не подставляются нулём.

        Он не знает про место, доступное роликам, и не присылает его. Ноль
        вместо неприсланного — это «свободно 0 Б» на работающей машине:
        человек ищет, куда делось место, а дело в версии сервера.
        """
        def answer(_url, _pin, timeout=0, *, stopped=None):
            return {
                "peers": 1, "rooms": 0,
                "version": protocol.PROTOCOL_VERSION - 1,
                "disk_free_bytes": 16_000_000_000,
            }

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        silent: list[tuple[str, str]] = []
        numbers: list[tuple] = []
        load.unreachable.connect(lambda *args: silent.append(args))
        load.spaceKnown.connect(lambda *args: numbers.append(args))

        load.check("мой", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(silent))
        assert silent == [("мой", "", server_load.MISMATCH)]
        assert numbers == [], "числа прежнего сервера всё-таки ушли на экран"

    def test_a_newer_server_is_told_apart_the_same_way(
        self, application, monkeypatch
    ):
        """Ключевое требование: расхождение ловится в обе стороны.

        Сервер новее приложения — тот же случай, а не «наверное, поймём».
        Его чисел мы не понимаем ровно так же, и работать с ним нельзя.
        Сторону приложение не выясняет: сервер приезжает в его комплекте,
        и переустановка приводит машину к нужной версии откуда угодно.
        """
        def answer(_url, _pin, timeout=0, *, stopped=None):
            return {
                "peers": 1, "rooms": 0,
                "version": protocol.PROTOCOL_VERSION + 1,
                "disk_free_bytes": 16_000_000_000,
            }

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()
        silent: list[tuple[str, str]] = []
        numbers: list[tuple] = []
        load.unreachable.connect(lambda *args: silent.append(args))
        load.spaceKnown.connect(lambda *args: numbers.append(args))

        load.check("мой", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(silent))
        assert silent == [("мой", "", server_load.MISMATCH)]
        assert numbers == [], "числа чужой версии всё-таки ушли на экран"

    def test_an_unexpected_failure_does_not_lock_the_server_out(
        self, application, monkeypatch
    ):
        """Неучтённый отказ не должен оставлять сервер в списке занятых.

        Иначе его не спросят больше ни разу за всё время работы: строка
        на карточке замрёт на том, что было, и не изменится никогда.
        """
        def strange(*_args, **_rest):
            raise RuntimeError("что-то совсем неожиданное")

        monkeypatch.setattr(server_load.pinned_http, "read_json", strange)
        load = ServerLoad()
        silent: list[tuple[str, str]] = []
        load.unreachable.connect(lambda *args: silent.append(args))

        load.check("мой", "wss://сервер:8443/ws", "")

        assert settle(application, lambda: bool(silent))
        assert silent == [("мой", "", server_load.SILENT)]

    def test_a_strange_address_is_not_asked(self, application, monkeypatch):
        asked: list[str] = []
        def answer(url, _pin, timeout=0, *, stopped=None):
            asked.append(url)
            return {}

        monkeypatch.setattr(server_load.pinned_http, "read_json", answer)
        load = ServerLoad()

        load.check("мой", "не адрес вовсе", "")

        application.processEvents()
        assert asked == []

    def test_the_same_server_is_not_asked_twice_at_once(self, application, monkeypatch):
        """Пока сервер думает, второй вопрос ему не задают."""
        started: list[str] = []

        def slow(url, _pin, timeout=0, *, stopped=None):
            started.append(url)
            time.sleep(0.3)
            return {"peers": 1, "rooms": 1}

        monkeypatch.setattr(server_load.pinned_http, "read_json", slow)
        load = ServerLoad()

        load.check("мой", "wss://сервер:8443/ws", "")
        load.check("мой", "wss://сервер:8443/ws", "")
        settle(application, lambda: False, 0.6)

        assert len(started) == 1
