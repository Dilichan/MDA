"""Исправления финального критика 2: папка в очередь комнаты считает оба предела сервера.

Что видит человек: он перетаскивает папку с сезоном в очередь комнаты.
Сервер держит два предела — свои ролики человека (`MAX_QUEUE_PER_PEER`) и
вся очередь комнаты (`MAX_QUEUE_ITEMS`). Раньше заранее считался только
первый: приложение брало всю папку, серии уезжали одна за другой, и на
переполнении общей очереди приходил отказ, а остаток папки молча терялся.

Где правка: `watch/upload_queue.UploadQueue.add_folder` (коммит 1ecf9ef).
Планировщик настоящий, издатель подменён (`tests.unit.test_upload_queue`);
комната отвечает по договору сервера `server/app/rooms.Room.add_item`:
сначала общий предел, потом личный, отказ — `ERR_QUEUE_FULL`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from mediadl.watch import protocol
from tests.unit.test_upload_queue import FakeRoom, Queue


class ServerRoom(FakeRoom):
    """Комната с пределами `rooms.Room.add_item`; помнит каждое предложение."""

    def __init__(self) -> None:
        super().__init__()
        self.offered: list[str] = []

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        self.offered.append(title)
        mine = sum(1 for item in self.queue if item.get("mine"))
        if len(self.queue) >= protocol.MAX_QUEUE_ITEMS or mine >= protocol.MAX_QUEUE_PER_PEER:
            self.queueAddRejected.emit(
                request_id,
                protocol.ERR_QUEUE_FULL,
                protocol.ERROR_MESSAGES[protocol.ERR_QUEUE_FULL],
            )
            return
        super().queue_add_personal(title, request_id)


def _items(count: int, *, mine: bool, start: int = 0) -> list[dict[str, Any]]:
    owner = "me" if mine else "friend"
    return [
        {
            "id": f"{start + index:012x}", "kind": protocol.ITEM_PERSONAL, "owner": owner,
            "ownerName": "Аня" if mine else "Боря", "title": f"{owner} {index}",
            "state": protocol.ITEM_READY, "progress": -1.0, "size": 0, "mine": mine,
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


def _watch(queue: Queue) -> list[tuple[str, str]]:
    notices: list[tuple[str, str]] = []
    queue.notice.connect(lambda text, kind: notices.append((text, kind)))
    return notices


def test_full_room_queue_says_why_none_of_the_folder_is_taken(qapp, tmp_path):
    """Ключевое требование: общая очередь полна, личное место есть — человек сразу знает, почему ни одной.

    В комнате друзья уже поставили 50 роликов, у Ани в очереди ничего.
    Она добавляет папку из 12 серий. Приложение сразу говорит «В очереди
    комнаты уже 50 роликов — добавьте папку, когда что-нибудь досмотрят.»,
    берёт ноль и комнате ничего не предлагает. Раньше личный предел (30)
    разрешал всю папку: «Из папки в очередь: 12», первая серия уезжала и
    получала отказ сервера.
    """
    room = ServerRoom()
    room.queue = _items(protocol.MAX_QUEUE_ITEMS, mine=False)
    queue = Queue(room)
    notices = _watch(queue)

    taken = queue.add_folder(_season(tmp_path, 12))

    expected = (
        f"В очереди комнаты уже {protocol.MAX_QUEUE_ITEMS} роликов — "
        "добавьте папку, когда что-нибудь досмотрят."
    )
    assert taken == 0 and room.offered == [] and notices == [(expected, "warning")], (
        f"общая очередь полна ({protocol.MAX_QUEUE_ITEMS}), а папка взяла {taken} серий; "
        f"комнате предложено {len(room.offered)}; человек увидел {notices}"
    )


def test_folder_says_up_front_how_many_fit_in_the_room_queue(qapp, tmp_path):
    """Ключевое требование: человек до отправки узнаёт, сколько серий поместится в очередь комнаты.

    В очереди 45 чужих роликов, у Ани своих нет (личный предел разрешил бы
    30). Папка из 12 серий: приложение сразу пишет «В очередь помещается
    ещё 5 — берём первые 5.» и берёт пять — до того, как первая серия
    уехала, а не отказом на шестой.
    """
    room = ServerRoom()
    room.queue = _items(protocol.MAX_QUEUE_ITEMS - 5, mine=False)
    queue = Queue(room)
    notices = _watch(queue)

    taken = queue.add_folder(_season(tmp_path, 12))

    told_first = notices[:1]
    assert taken == 5 and told_first == [("В очередь помещается ещё 5 — берём первые 5.", "info")], (
        f"в очереди комнаты свободно 5 мест, а папка взяла {taken}; "
        f"первым человек увидел {told_first or 'ничего'}"
    )
    accepted = sum(1 for item in room.queue if item.get("mine"))
    errors = [text for text, kind in notices if kind == "error"]
    assert accepted == 5 and not errors, (
        f"комната приняла {accepted} из 5 обещанных, отказы: {errors}"
    )


def test_the_tighter_of_both_limits_decides_how_many_fit(qapp, tmp_path):
    """Ключевое требование: берётся меньший из двух остатков — личного и общего.

    У Ани 25 своих роликов (личных мест ещё 5), у друзей 23 — в очереди
    комнаты 48 из 50, свободно 2. Папка из 4 серий: «В очередь помещается
    ещё 2 — берём первые 2.», обе принимаются, отказа нет. Раньше личный
    остаток 5 пропускал все 4, и третья получала отказ сервера.
    """
    room = ServerRoom()
    room.queue = _items(25, mine=True) + _items(23, mine=False, start=100)
    queue = Queue(room)
    notices = _watch(queue)

    taken = queue.add_folder(_season(tmp_path, 4))

    accepted = sum(1 for item in room.queue if item.get("mine")) - 25
    errors = [text for text, kind in notices if kind == "error"]
    assert taken == accepted == 2 and not errors, (
        f"свободно 2 места в очереди комнаты (личных 5): папка взяла {taken}, "
        f"комната приняла {accepted}, отказы: {errors}"
    )
    assert ("В очередь помещается ещё 2 — берём первые 2.", "info") in notices
