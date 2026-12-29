"""Что делает приложение, когда в комнате уже два ролика.

Комната держит два ролика: текущий и подготовленный. Третий обязан честно
ждать — и говорить, что ждёт двух роликов, а не места, — и загрузиться сам,
как только один из них уберут, без вмешательства пользователя и без потери
подготовленного файла.

Второе правило: место достаётся тому, кто ближе к показу. Ролик, которого
хозяин поставил первым, забирает место у самого дальнего, а тот возвращается
в очередь ожидания и загрузится заново, когда до него дойдёт черёд.

Проверять удобнее на локальном сервере с маленьким потолком::

    .venv\\Scripts\\python.exe -m checks.server --ceiling 8388608
    .venv\\Scripts\\python.exe -m checks.room_space ws://127.0.0.1:8123/ws C:\\видео\\клип.mp4
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from checks.common import (
    FFMPEG,
    FFPROBE,
    Loop,
    Report,
    register_cleanup,
    register_upload_cleanup,
    require_components,
)

from mediadl.watch import protocol  # isort: skip
from mediadl.watch.upload_queue import NO_SLOT_STAGE  # isort: skip
from mediadl.watch.room_client import RoomClient  # isort: skip
from mediadl.watch.upload_queue import UploadQueue  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужен сервер с маленьким потолком, поднимается руками.
BUILD_CHECK = "manual"


# Ждём дольше обычного: между отказом «подождите» и повтором проходит
# пятнадцать секунд, и это правильное поведение, а не задержка.
PATIENCE = 180.0


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("server", help="адрес вида ws://127.0.0.1:8123/ws")
    parser.add_argument("clip", type=Path, help="небольшой видеофайл")
    return parser.parse_args()


def main() -> int:
    arguments = parse_arguments()
    report = Report("Два ролика в комнате")
    if not require_components(report):
        return report.finish()
    if not arguments.clip.is_file():
        report.check("файл существует", False, str(arguments.clip))
        return report.finish()

    loop = Loop()
    room = RoomClient()
    register_cleanup(room.close)
    room.open(arguments.server, "Проверка места")
    if not report.check("связь с сервером", loop.wait_for(lambda: room.connected, 15)):
        return report.finish()

    room.create_room()
    loop.wait_for(lambda: bool(room.room_code), 15)
    uploads = UploadQueue(room, FFMPEG, FFPROBE)
    register_upload_cleanup(uploads, loop)

    def states() -> list[str]:
        return [item["state"] for item in room.queue if item["kind"] == protocol.ITEM_PERSONAL]

    def state_of(item_id: str) -> str:
        return next((item["state"] for item in room.queue if item["id"] == item_id),
                    "нет в очереди")

    report.section("Два ролика помещаются")
    uploads.add_file(str(arguments.clip))
    report.check("первый принят",
                 loop.wait_for(lambda: states().count(protocol.ITEM_READY) == 1, PATIENCE))
    uploads.add_file(str(arguments.clip))
    report.check("второй принят",
                 loop.wait_for(lambda: states().count(protocol.ITEM_READY) == 2, PATIENCE))

    report.section("Третий ждёт, пока досмотрят текущий")
    uploads.add_file(str(arguments.clip))
    waiting = loop.wait_for(lambda: protocol.ITEM_NO_SLOT in states(), PATIENCE)
    report.check("третий честно ждёт, а не падает с ошибкой", waiting, f"состояния: {states()}")
    if not waiting:
        return report.finish()

    third = next(item["id"] for item in room.queue if item["state"] == protocol.ITEM_NO_SLOT)
    report.check("пользователю названа причина: два ролика, а не место",
                 uploads.stage == NO_SLOT_STAGE, uploads.stage)
    report.check("файл не потерян, планировщик занят им", uploads.busy)

    report.section("Место освободилось")
    first = next(item["id"] for item in room.queue if item["state"] == protocol.ITEM_READY)
    room.queue_remove(first)
    report.check("досмотренный убран",
                 loop.wait_for(lambda: state_of(first) == "нет в очереди", 20))
    report.check("третий загрузился сам, без вмешательства",
                 loop.wait_for(lambda: state_of(third) == protocol.ITEM_READY, PATIENCE),
                 f"остался в состоянии {state_of(third)}")
    report.check("планировщик освободился", loop.wait_for(lambda: not uploads.busy, 30))

    report.section("Место уходит к ближнему")
    uploads.add_file(str(arguments.clip))
    waiting = loop.wait_for(lambda: protocol.ITEM_NO_SLOT in states(), PATIENCE)
    report.check("четвёртый ждёт, пока досмотрят текущий", waiting, f"состояния: {states()}")
    if not waiting:
        return report.finish()

    fourth = next(item["id"] for item in room.queue if item["state"] == protocol.ITEM_NO_SLOT)
    far = next(
        item["id"]
        for item in reversed(room.queue)
        if item["state"] == protocol.ITEM_READY
    )
    room.queue_move(fourth, 0)
    report.check("хозяин поставил ждущего первым",
                 loop.wait_for(lambda: bool(room.queue) and room.queue[0]["id"] == fourth, 20))
    report.check("дальний уступил место",
                 loop.wait_for(lambda: state_of(far) == protocol.ITEM_WAITS_TURN, PATIENCE),
                 f"он остался в состоянии {state_of(far)}")
    report.check("ближний загрузился",
                 loop.wait_for(lambda: state_of(fourth) == protocol.ITEM_READY, PATIENCE),
                 f"он остался в состоянии {state_of(fourth)}")
    report.check("уступивший не пропал из очереди",
                 state_of(far) != "нет в очереди")

    uploads.cancel_all()
    room.close()
    loop.pump(1)
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
