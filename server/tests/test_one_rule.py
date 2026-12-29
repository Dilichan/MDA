"""Одно место на одно правило — на сервере комнат.

Каждая проверка здесь — уже разошедшаяся пара копий или её будущее.
"""

from __future__ import annotations

from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"


def text(name: str) -> str:
    return (APP / name).read_text(encoding="utf-8")


def test_the_source_change_guard_is_written_once():
    """Три обработчика смены ролика начинались одним и тем же блоком."""
    assert text("main.py").count("слишком часто меняется источник") == 1
    assert text("main.py").count("context.require_source_change()") == 3


def test_can_control_is_decided_in_the_room():
    """Показ права и проверка команды CONTROL не расходятся."""
    assert '"canControl"' not in text("main.py")
    assert "room.can_control(context.peer)" in text("main.py")


def test_the_media_route_is_one_string():
    """Сервер обещает комнате тот же адрес, по которому отдаёт файл."""
    assert '"/media/' not in text("main.py")
    assert "add_get(MEDIA_ROUTE, media_handler)" in text("main.py")
    assert "MEDIA_ROUTE.format(" in text("media_storage.py")


def test_the_default_name_is_the_protocols():
    assert '"Гость"' not in text("main.py")
    assert '"Гость"' not in text("rooms.py")


def test_disk_space_is_measured_once():
    """Три statvfs на один /healthz — и два способа снять числа с тома."""
    assert "def _disk_space" not in text("main.py")
    assert "disk_free=int(disk.free)" in text("media_storage.py")


def test_queue_media_is_released_one_way():
    assert text("main.py").count("await release_item_media(") == 2


class TestRoomMessagesAreTheContract:
    def test_every_handler_that_needs_a_room_is_listed(self):
        """Ключевое требование: список ROOM_MESSAGES совпадает с тем, что требует комнату.

        У приложения была своя копия без четырёх сообщений, и они уходили
        до подтверждения входа — человек видел «Вы не в комнате».
        """
        import inspect

        from app import main, protocol

        needs_room = set()
        for kind, handler in main.HANDLERS.items():
            source = inspect.getsource(handler)
            if any(word in source for word in ("require_room", "require_host", "require_source_change")):
                needs_room.add(kind)

        assert needs_room == protocol.ROOM_MESSAGES

    def test_welcome_carries_no_field_nobody_reads(self):
        import inspect

        from app import main

        source = inspect.getsource(main.handle_hello)
        assert "upload_max_bytes" not in source
        assert "max_members" not in source
