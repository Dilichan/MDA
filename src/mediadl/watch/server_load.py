"""Сколько людей и комнат на сервере прямо сейчас.

Сервер у каждого свой, и его хозяин вправе знать, что там происходит:
сидит ли кто-то, сколько комнат живёт, не занят ли он чужими. Спрашивать
об этом отдельным сообщением протокола незачем — сервер уже отвечает на
``/healthz`` всем и без входа в комнату.

Опрос идёт в фоне: чужая машина может отвечать секунды, а интерфейс
ждать не должен. Не ответила — не беда, но почему именно не ответила,
человеку сказать нужно: выключенную машину ждут, а снятый сервер ставят
заново.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal

from mediadl.downloader.exceptions import DownloadError, ErrorCode
from mediadl.utils.threads import take_queued
from mediadl.watch import pinned_http, protocol
from mediadl.watch.personal_video import watch_http_url

log = logging.getLogger(__name__)

# Сколько ждём ответа. Во время одновременной загрузки большого ролика у
# слабого VPS короткий восьмисекундный предел давал ложное «нет связи»,
# хотя WebSocket и сама загрузка продолжали работать. Пул ограничен четырьмя
# потоками, поэтому более терпеливый запрос не раздувает их число.
TIMEOUT_SEC = 15.0

# Приговор о сервере. Слов здесь нет намеренно: их пишет тот, у кого есть
# экран, а модуль отвечает за факт.
SILENT = "silent"   # машина не ответила: выключена, нет связи, закрыт порт
GONE = "gone"       # ответила, но не сервером комнат: его сняли мимо нас
MISMATCH = "mismatch"   # версия не та: сторона не важна, числа всё равно чужие


def whole_number(health: dict[str, Any], name: str) -> int:
    """Целое из ответа сервера. Чужие значения не должны ломать показ."""
    return protocol.clean_count(health.get(name))


def people_and_rooms(health: dict[str, Any]) -> tuple[int, int]:
    """Сколько людей и комнат на сервере прямо сейчас."""
    # Qt Signal(int) имеет 32 бита, в отличие от байтов Signal(qint64).
    maximum = (1 << 31) - 1
    people, rooms = whole_number(health, "peers"), whole_number(health, "rooms")
    return (
        people if people <= maximum else 0,
        rooms if rooms <= maximum else 0,
    )


def our_space(health: dict[str, Any]) -> tuple[int, int, int, int]:
    """Наше место на машине — в байтах: свободно, всего, доля, предел.

    Диск тома сюда не входит, и это главное. Том делят с системой,
    журналами и файлом подкачки: на машине со свободными 3,48 ГБ роликам
    достаётся 2,05, и разницу человек видел как «место есть» ровно до
    отказа при загрузке.

    Считает эти числа сервер — он же по ним и принимает файлы. Считать их
    здесь второй раз значило бы завести второе правило, которое рано или
    поздно разойдётся с первым молча.
    """
    return (
        whole_number(health, "space_free_bytes"),
        whole_number(health, "space_total_bytes"),
        whole_number(health, "room_share_bytes"),
        whole_number(health, "room_limit_bytes"),
    )


def storage_items(health: dict[str, Any]) -> list[dict[str, Any]]:
    """Безопасный список сегментов полосы из ответа чужой машины."""
    raw = health.get("storage_items")
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw[:100]:
        if not isinstance(item, dict):
            continue
        item_id = protocol.clean_id(item.get("id"))
        size = whole_number(item, "bytes")
        if not item_id or item_id in seen or size <= 0:
            continue
        seen.add(item_id)
        cleaned.append(
            {
                "id": item_id,
                "title": protocol.clean_text(
                    item.get("title"), protocol.MAX_TITLE_LENGTH
                ) or "Ролик комнаты",
                "bytes": size,
                "mine": bool(item.get("mine", False)),
                "uploading": bool(item.get("uploading", False)),
            }
        )
    return cleaned


def room_usage(health: dict[str, Any]) -> tuple[bool, int, int]:
    """Есть ли данные комнаты, сколько занято и реально доступно."""
    if "room_used_bytes" not in health or not isinstance(
        health.get("storage_items"), list
    ):
        return False, 0, 0
    used = whole_number(health, "room_used_bytes")
    if "room_available_bytes" in health:
        available = whole_number(health, "room_available_bytes")
    else:
        # Совместимость с сервером первой реализации этой шкалы: правило
        # то же, но нынешний сервер присылает готовое число из snapshot.
        room_left = max(0, whole_number(health, "room_share_bytes") - used)
        available = min(room_left, whole_number(health, "space_free_bytes"))
    return True, used, available


def public_rooms(health: dict[str, Any]) -> list[dict[str, Any]]:
    """Проверенный список открытых комнат одного сервера.

    Ответ публичный и потому считается недоверенным вводом. Размер списка
    ограничен тем же пределом сервера; повторяющийся код принимается один
    раз, чтобы повреждённый ответ не рисовал две кнопки одной комнаты.
    """
    raw = health.get("public_rooms")
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw[:500]:
        if not isinstance(item, dict):
            continue
        code = protocol.normalize_room_code(str(item.get("code") or ""))
        if not code or code in seen:
            continue
        seen.add(code)
        maximum = min(
            protocol.MAX_ROOM_MEMBERS,
            max(1, whole_number(item, "max_participants")),
        )
        participants = min(maximum, whole_number(item, "participants"))
        allocated = whole_number(item, "allocated_bytes")
        used = whole_number(item, "used_bytes")
        available = min(allocated, whole_number(item, "available_bytes"))
        cleaned.append(
            {
                "code": code,
                "name": protocol.clean_peer_name(item.get("name")),
                "participants": participants,
                "maxParticipants": maximum,
                "usedBytes": used,
                "allocatedBytes": allocated,
                "availableBytes": available,
                "title": protocol.clean_text(
                    item.get("title"), protocol.MAX_TITLE_LENGTH
                ),
            }
        )
    return cleaned


class ServerLoad(QObject):
    """Опрос серверов из списка ограниченным пулом, ответы сигналами."""

    updated = Signal(str, int, int)             # сервер, людей, комнат
    roomsKnown = Signal(str, list)              # сервер, публичные комнаты
    # Байты только «qint64»: int в сигнале Qt — 32-битный. Диск обычного
    # VPS в него не влезает, PySide молча заворачивает число, и хозяин
    # видел «свободно —» (отрицательное) «из 1,51 ГБ» (обрезанное) при
    # настоящих шестнадцати из девятнадцати, а журнал наполнялся
    # OverflowError каждые пятнадцать секунд.
    # сервер, комната запроса, свободно, всего, доля комнаты, предел на ролик,
    # есть данные комнаты, занято комнатой, доступно комнате, файлы комнаты
    spaceKnown = Signal(
        str,
        str,
        "qint64",  # type: ignore[arg-type]
        "qint64",  # type: ignore[arg-type]
        "qint64",  # type: ignore[arg-type]
        "qint64",  # type: ignore[arg-type]
        bool,
        "qint64",  # type: ignore[arg-type]
        "qint64",  # type: ignore[arg-type]
        list,
    )
    # сервер, комната запроса, приговор: SILENT, GONE или MISMATCH
    unreachable = Signal(str, str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        # Независимые VPS спрашиваются параллельно: один выключенный сервер
        # не должен задерживать карточки остальных на свой 15-секундный
        # timeout. Четыре потока ограничивают и дескрипторы, и нагрузку.
        self._pool.setMaxThreadCount(4)
        self._busy: set[str] = set()
        self._active: dict[str, _Ask] = {}
        self._pending: dict[str, tuple[str, str, str, str]] = {}
        self._workers: set[_Ask] = set()
        self._closing = False

    def check(
        self,
        server_id: str,
        server_url: str,
        fingerprint: str,
        token: str = "",
        room_code: str = "",
    ) -> None:
        """Спросить сервер о нагрузке. Повторный вопрос не задаётся."""
        if self._closing:
            return
        address = watch_http_url(server_url, "healthz")
        if not address:
            return
        request = (server_url, fingerprint, token, room_code)
        if server_id in self._busy:
            # Ручное обновление или смена комнаты во время запроса не
            # теряются: хранится только самый свежий вопрос этому серверу.
            if self._active[server_id].request != request:
                self._pending[server_id] = request
            else:
                self._pending.pop(server_id, None)
            return
        self._busy.add(server_id)
        # Ответ возвращается в поток ServerLoad очередью Qt: занятые и
        # отложенные вопросы меняет только он, а ответ удалённому объекту
        # Qt просто не доставит.
        signals = _AskSignals()
        signals.answered.connect(self._answered, Qt.ConnectionType.QueuedConnection)
        signals.silent.connect(self._silent, Qt.ConnectionType.QueuedConnection)
        signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        worker = _Ask(signals, server_id, address, fingerprint, token, room_code, request)
        self._active[server_id] = worker
        self._workers.add(worker)
        self._pool.start(worker)

    def cancel(self, server_id: str) -> None:
        """Забыть поколение и прервать только свои вопросы этому серверу."""
        self._active.pop(server_id, None)
        self._busy.discard(server_id)
        self._pending.pop(server_id, None)
        for worker in tuple(self._workers):
            if worker.server_id != server_id:
                continue
            self._cancel_worker(worker)

    def _cancel_worker(self, worker: _Ask) -> None:
        worker.stop.set()
        if take_queued(self._pool, worker):
            self._workers.discard(worker)
            worker.discard_signals()

    def shutdown(self) -> None:
        """Отменить I/O и снять ожидающие задания до разрушения Qt-пула."""
        self._closing = True
        self._active.clear()
        self._busy.clear()
        self._pending.clear()
        for worker in tuple(self._workers):
            self._cancel_worker(worker)

    def _current(self, server_id: str, worker: _Ask) -> bool:
        return (not self._closing and not worker.stop.is_set()
                and self._active.get(server_id) is worker)

    def _finished(self, worker: _Ask) -> None:
        self._workers.discard(worker)
        worker.discard_signals()
        if self._active.get(worker.server_id) is worker:
            self._active.pop(worker.server_id, None)
            self._busy.discard(worker.server_id)
            pending = self._pending.pop(worker.server_id, None)
            self._repeat(worker.server_id, pending, worker)

    def _answered(
        self, server_id: str, room_code: str, health: dict[str, Any], worker: _Ask,
    ) -> None:
        if not self._current(server_id, worker):
            return
        self._busy.discard(server_id)
        self._active.pop(server_id, None)
        pending = self._pending.pop(server_id, None)
        if whole_number(health, "version") != protocol.PROTOCOL_VERSION:
            # Сторона расхождения не важна: числа чужой версии мы не
            # понимаем в обе. Подставить ноль значило бы написать
            # «свободно 0 Б» на работающей машине — отказ вместо
            # подстановки, правило проекта и здесь тоже.
            log.info("Версия сервера не совпадает с приложением: %s", server_id)
            self.unreachable.emit(server_id, room_code, MISMATCH)
            self._repeat(server_id, pending, worker)
            return
        people, rooms = people_and_rooms(health)
        free, total, share, room_limit = our_space(health)
        room_known, room_used, room_available = room_usage(health)
        self.updated.emit(server_id, people, rooms)
        if self._closing or worker.stop.is_set():
            return
        self.roomsKnown.emit(server_id, public_rooms(health))
        if self._closing or worker.stop.is_set():
            return
        self.spaceKnown.emit(
            server_id, room_code, free, total, share, room_limit,
            room_known, room_used, room_available, storage_items(health),
        )
        self._repeat(server_id, pending, worker)

    def _silent(self, server_id: str, room_code: str, verdict: str, worker: _Ask) -> None:
        if not self._current(server_id, worker):
            return
        self._busy.discard(server_id)
        self._active.pop(server_id, None)
        pending = self._pending.pop(server_id, None)
        self.unreachable.emit(server_id, room_code, verdict)
        self._repeat(server_id, pending, worker)

    def _repeat(
        self, server_id: str, pending: tuple[str, str, str, str] | None, worker: _Ask,
    ) -> None:
        # An external signal callback may remove/replace this server or issue
        # a newer request. Never revive the older pending question afterward.
        if (pending is not None and not self._closing and not worker.stop.is_set()
                and server_id not in self._busy):
            self.check(server_id, *pending)


class _AskSignals(QObject):
    """Без родителя: живёт, пока жив вопрос, и не умирает вместе с ServerLoad."""

    answered = Signal(str, str, object, object)
    silent = Signal(str, str, str, object)
    finished = Signal(object)


class _Ask(QRunnable):
    def __init__(
        self,
        signals: _AskSignals,
        server_id: str,
        url: str,
        pin: str,
        token: str,
        room_code: str,
        request: tuple[str, str, str, str],
    ) -> None:
        super().__init__()
        # Qt удаляет задачу после run(); ссылку держит ``_workers``.
        # С False PySide держал её ребёнком пула навсегда (utils/threads.py).
        self.setAutoDelete(True)
        self.stop = threading.Event()
        self.server_id = server_id
        self.request = request
        self._signals = signals
        self._id = server_id
        self._url = url
        self._pin = pin
        self._token = token
        self._room_code = room_code

    def run(self) -> None:
        try:
            self._ask()
        finally:
            try:
                self._signals.finished.emit(self)
            except RuntimeError:
                log.debug("Вопрос серверу %s завершён после выхода приложения", self._id)

    def discard_signals(self) -> None:
        try:
            self._signals.deleteLater()
        except RuntimeError:
            log.debug("Объект ответа сервера %s уже освобождён", self._id)

    def _ask(self) -> None:
        try:
            if self.stop.is_set():
                return
            if self._token:
                health = pinned_http.read_json(
                    self._url,
                    self._pin,
                    timeout=TIMEOUT_SEC,
                    headers={"Authorization": f"Bearer {self._token}"},
                    stopped=self.stop.is_set,
                )
            else:
                health = pinned_http.read_json(
                    self._url, self._pin, timeout=TIMEOUT_SEC, stopped=self.stop.is_set,
                )
        except Exception as error:
            if self.stop.is_set():
                return
            # Приговор берётся у того, кто разговаривал с машиной. Ловим
            # всё: неучтённый отказ оставил бы сервер в списке занятых
            # навсегда, и больше его не спросили бы ни разу.
            gone = (
                isinstance(error, DownloadError) and error.code is ErrorCode.SERVER_GONE
            )
            detail = error.details if isinstance(error, DownloadError) else repr(error)
            log.debug("Сервер не ответил о нагрузке: %s (%s)", error, detail)
            self._deliver(self._signals.silent, GONE if gone else SILENT)
            return
        self._deliver(self._signals.answered, health)

    def _deliver(self, signal: Any, answer: object) -> None:
        if self.stop.is_set():
            return
        try:
            signal.emit(self._id, self._room_code, answer, self)
        except RuntimeError:
            # Процесс завершается, и PySide уже удалил объект ответа: слушать
            # некому, а исключение в рабочем потоке ушло бы мимо журнала.
            log.debug("Ответ сервера %s пришёл после выхода приложения", self._id)
