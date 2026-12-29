"""Финальный критик 3: комната на ПК — решения по времени вместо фактов.

Настоящие здесь `UploadQueue` и его таймеры Qt. Подменён только клиент
комнаты, и он повторяет договор `RoomClient`: без соединения сообщение не
уходит никуда (`_send` → False), обрыв — это `connected=False` и
`connectionChanged`, возвращение — `connectionChanged`, снимок комнаты
(`queueChanged`) и `credentialsChanged` после ROOM. Ход времени — тоже
настоящий в смысле Qt: «прошло N секунд» значит «сработали те одноразовые
таймеры, кому до срабатывания оставалось не больше N секунд», в порядке
сроков. Какой таймер чей, проверка не выбирает.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal

from mediadl.watch.upload_queue import UploadQueue


class Room(QObject):
    """Клиент комнаты по договору `RoomClient`, с сервером «на том конце»."""

    queueItemAdded = Signal(str, str)
    queueAddRejected = Signal(str, str, str)
    queueChanged = Signal(list)
    connectionChanged = Signal()
    credentialsChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.connected = True
        self.in_room = True
        self.server_url = "wss://rooms.example.com/watch/ws"
        self.upload_token = "token"
        self.fingerprint = ""
        self.peer_id = "me"
        self.queue: list[dict[str, Any]] = []
        # Что дошло до сервера, и что приложение пыталось отправить вовсе.
        self.delivered: list[tuple[str, str]] = []
        self.attempts: list[tuple[str, str]] = []
        # Соединение уже умирает: записанное в сокет до сервера не дойдёт.
        self.dying = False

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        self.attempts.append((title, request_id))
        if not self.connected or self.dying:
            return
        self.delivered.append((title, request_id))

    def queue_remove(self, item_id: str) -> None:
        if self.connected:
            self.queue = [item for item in self.queue if item["id"] != item_id]
            self.queueChanged.emit(list(self.queue))

    def queue_report(self, item_id: str, state: str, progress: float = -1.0) -> None:
        return

    # --- сеть

    def drop(self) -> None:
        self.connected = False
        self.upload_token = ""
        self.connectionChanged.emit()

    def come_back(self) -> None:
        """WELCOME и ROOM: сервер прислал свой снимок очереди."""
        self.dying = False
        self.connected = True
        self.connectionChanged.emit()
        self.upload_token = "token-2"
        self.queueChanged.emit(list(self.queue))
        self.credentialsChanged.emit()


def _pass_time(owner: QObject, seconds: float) -> None:
    """Прошло ``seconds``: срабатывают одноразовые таймеры, чей срок настал."""
    left = int(seconds * 1000)
    while True:
        due = [
            timer for timer in owner.findChildren(QTimer)
            if timer.isActive() and timer.isSingleShot() and 0 <= timer.remainingTime() <= left
        ]
        if not due:
            return
        timer = min(due, key=lambda item: item.remainingTime())
        left -= max(0, timer.remainingTime())
        timer.stop()
        timer.timeout.emit()
        QCoreApplication.processEvents()


@pytest.fixture(autouse=True)
def application():
    return QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture
def season(tmp_path: Path) -> list[Path]:
    episodes = []
    for number in (1, 2, 3):
        path = tmp_path / f"Серия {number:02d}.mkv"
        path.write_bytes(b"video")
        episodes.append(path)
    return episodes


def test_short_network_drop_does_not_cancel_the_season_being_queued(season):
    """CF3-3. Ключевое требование: обрыв связи не отменяет папку, которую ставят в очередь.

    Что видит человек: он в комнате, перетаскивает папку сезона — первая
    серия уходит серверу. Тут же на 15 секунд пропадает Wi-Fi (Steam Deck
    на диване, роутер за стеной). Приложение переподключается само, с
    нарастающей паузой — на 25-й секунде, — и возвращается в ту же комнату.
    Но к этому времени уже сказано «Сервер комнат не подтвердил, что ролик
    встал в очередь. Попробуйте ещё раз», а остаток сезона забыт: в очереди
    нет ни одной серии.

    Причина: `watch/upload_queue.py:57,254` — сторож подтверждения
    (`ADD_CONFIRM_TIMEOUT_MS`, 20 с) идёт и без связи:
    `_on_connection_changed` (`upload_queue.py:379-388`) его не
    останавливает. Срок решает «сервер промолчал», хотя факт известен
    точно — соединения нет, и молчать серверу нечем. На этот случай есть
    путь по фактам: после WELCOME/ROOM `_on_credentials_changed`
    (`upload_queue.py:390-405`) повторяет добавление с тем же номером
    запроса. Срок срабатывает раньше и бросает ожидание
    (`_on_add_unconfirmed`: `_awaiting_id=None`, `_forget_folder()`), и
    повторять возвращение уже нечего.
    """
    room = Room()
    queue = UploadQueue(room, None, None)
    said: list[tuple[str, str]] = []
    queue.notice.connect(lambda text, kind: said.append((text, kind)))

    # Первая серия записана в сокет, который уже умирает, — и связь рвётся.
    room.dying = True
    assert queue.add_folder(season) == 3
    first_request = room.attempts[-1][1]
    room.drop()

    # Wi-Fi нет 15 секунд, переподключение — на 25-й.
    _pass_time(queue, 25)
    room.come_back()

    errors = [text for text, kind in said if kind == "error"]
    resent = [request for _title, request in room.delivered if request == first_request]
    assert not errors and resent, (
        "связь пропала на 25 с сразу после отправки первой серии сезона и "
        f"вернулась в ту же комнату; человеку сказано: {errors or '—'}; "
        f"повтор добавления после возвращения: {'был' if resent else 'не было'}, "
        f"в очереди серий сервера: {len(room.delivered)}. Сторож подтверждения "
        "(20 с) шёл и без связи и бросил ожидание раньше, чем вернулась связь"
    )
