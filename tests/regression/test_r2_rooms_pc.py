"""Финальный критик 2, блок 3: комнаты на ПК рядом с исправлениями раунда 1.

Планировщик своих роликов — настоящий `UploadQueue`; комната — заглушка
`tests.unit.test_upload_queue.FakeRoom`, дополненная договором сервера
(`server/app/rooms.Room.add_item`): общий предел очереди
`MAX_QUEUE_ITEMS` и предел на человека `MAX_QUEUE_PER_PEER`, отказ —
`ERR_QUEUE_FULL` со словами `protocol.ERROR_MESSAGES`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mediadl.watch import protocol
from tests.unit.test_upload_queue import FakeRoom, Queue


class ServerRoom(FakeRoom):
    """Комната, которая отказывает так же, как `rooms.Room.add_item`."""

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        mine = sum(1 for item in self.queue if item.get("mine"))
        if len(self.queue) >= protocol.MAX_QUEUE_ITEMS or mine >= protocol.MAX_QUEUE_PER_PEER:
            # `RoomClient._on_error` отдаёт отказ с номером запроса этим сигналом.
            self.queueAddRejected.emit(
                request_id,
                protocol.ERR_QUEUE_FULL,
                protocol.ERROR_MESSAGES[protocol.ERR_QUEUE_FULL],
            )
            return
        super().queue_add_personal(title, request_id)


def _friends_items(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": f"{index:012x}", "kind": protocol.ITEM_PERSONAL, "owner": "friend",
            "ownerName": "Боря", "title": f"Боря, серия {index}",
            "state": protocol.ITEM_READY, "progress": -1.0, "size": 0, "mine": False,
        }
        for index in range(count)
    ]


def _season(folder: Path, count: int) -> list[Path]:
    made = []
    for number in range(1, count + 1):
        path = folder / f"Серия {number:02d}.mkv"
        path.write_bytes(b"video")
        made.append(path)
    return made


def test_folder_counts_the_room_limit_not_only_the_personal_one(qapp, tmp_path):
    """CF2-5. Ключевое требование: папка сразу говорит, сколько поместится в очередь комнаты.

    Что видит человек: в комнате Боря уже поставил 25 серий своего сезона.
    Аня добавляет папку из 30 серий. Приложение пишет «Из папки в очередь:
    30», серии уезжают одна за другой, а на 26-й приходит «Очередь
    заполнена — дождитесь, пока что-нибудь досмотрят», и остаток папки
    молча забыт. Ровно то, от чего предупреждает комментарий
    `add_folder`: «человек не понимает, доехала папка или нет».

    Причина: `watch/upload_queue.py:218-232` — заранее считается только
    предел на человека (`MAX_QUEUE_PER_PEER - mine`), а общий предел
    комнаты `MAX_QUEUE_ITEMS` — нет. После CF1-7 он стал 50 при пяти
    участниках по 30: двух сезонов достаточно, чтобы упереться в него.
    """
    room = ServerRoom()
    room.queue = _friends_items(protocol.MAX_QUEUE_ITEMS - 25)
    queue = Queue(room)
    notices: list[tuple[str, str]] = []
    queue.notice.connect(lambda text, kind: notices.append((text, kind)))

    taken = queue.add_folder(_season(tmp_path, protocol.MAX_QUEUE_PER_PEER))

    accepted = sum(1 for item in room.queue if item.get("mine"))
    errors = [text for text, kind in notices if kind == "error"]
    assert taken == accepted == 25 and not errors, (
        f"папка обещала взять {taken} серий, комната приняла {accepted}, "
        f"а потом пришёл отказ: {errors}. Предел очереди комнаты "
        f"({protocol.MAX_QUEUE_ITEMS}) заранее не посчитан"
    )
