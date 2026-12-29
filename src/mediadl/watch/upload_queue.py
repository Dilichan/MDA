"""Планировщик своих роликов в очереди комнаты.

Порядок работы устроен так, чтобы переход между роликами был незаметным:

1. Как только наш файл встал в очередь, он **сразу** начинает пережиматься —
   не дожидаясь своей очереди и не дожидаясь места на сервере. Это самая
   долгая часть, и она идёт, пока все смотрят предыдущий ролик. Готовится
   при этом один ролик: двенадцать FFmpeg на одной машине — это не
   «быстрее», а вечер без компьютера.
2. Если в ролике нашлись субтитры, работа останавливается и человека
   спрашивают, везти их или нет. Ответ помнится на всю папку: спрашивать
   про каждую серию сезона значит превратить вопрос в допрос.
3. Готовый файл ждёт, пока сервер его примет. Сервер держит по два ролика
   на комнату, поэтому очередь доходит до файла, как только предыдущий
   досмотрели и все перешли дальше.
4. Как только сервер отвечает, что примет файл, идёт загрузка.

Папка ставится в очередь целиком, но предлагается комнате по одной серии:
сервер отвечает на каждое добавление своим номером, и без ответа на
предыдущее следующее получило бы отказ.

Ожидание нигде не крутится в цикле: сервер спрашивают повторно по таймеру, а
между попытками участник видит причину, которую назвал сервер.

Модуль знает про сеть и файлы, но ничего не знает про Qt-интерфейс: наружу
он отдаёт подпись этапа и долю выполнения, а показывает их контроллер.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThreadPool, QTimer, Signal

from mediadl.utils import paths
from mediadl.watch import protocol
from mediadl.watch.personal_video import PREPARING_STAGE, PersonalVideoPublisher
from mediadl.watch.room_client import RoomClient

log = logging.getLogger(__name__)

# Как часто переспрашивать сервер, не освободилось ли место.
RETRY_INTERVAL_MS = 15_000

# Реже одного раза в секунду доклад о ходе подготовки не нужен: сервер
# ограничивает частоту сообщений, а глазу и этого много.
REPORT_INTERVAL_MS = 1000

# Сколько ждём от сервера подтверждения, что место в очереди занято.
# Подтверждение и отказ узнаются по номеру запроса; не пришло ни то, ни
# другое — связь оборвалась между отправкой и ответом. Без этого срока
# файл оставался висеть навсегда, приложение молчало, а вторая попытка
# получала «дождитесь предыдущего ролика». Срок идёт только пока связь есть:
# без связи ответа нет по известной причине, и после переподключения
# добавление повторяется (`_on_credentials_changed`) — с новым сроком.
ADD_CONFIRM_TIMEOUT_MS = 20_000

# Состояния, из которых элемент можно взять в работу. Сюда же возвращается
# ролик, уступивший место более близкому к показу: его загрузят заново,
# когда очередь дойдёт до него.
RESUMABLE = frozenset({protocol.ITEM_WAITING}) | protocol.ITEM_WAITS

# Что видит хозяин ролика, пока сервер его не принимает. Ожидание тут не
# ошибка и не тупик: ролик уйдёт сам, как только сервер скажет «влезет».
# Причину называет сервер, и слова у каждой свои: два ролика в комнате и
# черёд — не нехватка места, а «ждём места» рядом с десятью свободными
# гигабайтами на полосе комнаты было неправдой.
NO_SPACE_STAGE = "Ждём места на сервере"
NO_SLOT_STAGE = "Ждём, пока досмотрят текущий"
TURN_STAGE = "Ждём, пока загрузится ролик впереди"

WAIT_STAGES = {
    protocol.ITEM_NO_SPACE: NO_SPACE_STAGE,
    protocol.ITEM_NO_SLOT: NO_SLOT_STAGE,
    protocol.ITEM_WAITS_TURN: TURN_STAGE,
}

# Файл готов, ответа сервера ещё нет — причину ожидания знать пока неоткуда.
ASKING_STAGE = "Спрашиваем сервер"

class UploadQueue(QObject):
    """Готовит свои ролики заранее и отправляет их, когда появится место."""

    # Изменилось то, что показывается пользователю (этап, доля).
    changed = Signal()
    # В ролике нашлись субтитры: спросить человека один раз на папку.
    # Короткое сообщение: текст и вид (info / success / warning / error).
    notice = Signal(str, str)
    # Сервер принял ролик; локальная публикация подтверждена отдельно.
    published = Signal(str, str, bool)
    # Работа над роликом кончилась ничем. Сообщение готовое; показать его в
    # окне или системным уведомлением, решает контроллер: человек, пока
    # ролик готовится, обычно занят чем-то другим.
    failed = Signal(str)

    def __init__(
        self,
        room: RoomClient,
        ffmpeg_path: Path | None,
        ffprobe_path: Path | None,
        subtitle_of: Callable[[Path], int | None] | None = None,
        audio_of: Callable[[Path], int | None] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)

        self._room = room
        self._ffmpeg_path = ffmpeg_path
        self._ffprobe_path = ffprobe_path
        # Какой кодировщик просить у подготовки — настройка человека, та же,
        # что у конвертера. Читается в момент запуска: настройку меняют на ходу.
        self.hardware_of: Callable[[], str] = lambda: "auto"
        self.allow_1440p_of: Callable[[], bool] = lambda: False
        self.copy_scope_of: Callable[[], int] = lambda: 0
        # Какие дорожки везти у этого файла. Спрашивают человека до того,
        # как файл попал в очередь, — здесь только берут ответ.
        self._subtitle_of = subtitle_of or (lambda _path: None)
        self._audio_of = audio_of or (lambda _path: None)

        # Файлы, выбранные пользователем: номер элемента очереди → путь.
        self._files: dict[str, Path] = {}
        # Файл выбран, а номер от сервера ещё не пришёл.
        self._awaiting_id: Path | None = None
        # Остаток выбранной папки: комнате они предлагаются по одному, и
        # следующий уходит только после ответа на предыдущий.
        self._folder: list[Path] = []
        # Потолок последнего ответа сервера.
        self._ceiling = 0
        self._awaiting_request = ""
        # Запросы, от которых отказался сторож подтверждения: сервер мог
        # принять их позже, когда связь вернулась.
        self._abandoned: set[str] = set()

        self._active = ""
        self._publisher: PersonalVideoPublisher | None = None
        self._retiring: PersonalVideoPublisher | None = None
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)
        self._closing = False
        self._copy_scope = 0
        self._phase = ""
        self._stage = ""
        self._progress = -1.0
        self._reported_progress = -2.0

        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(RETRY_INTERVAL_MS)
        self._retry.timeout.connect(self._resume)

        self._report_gate = QTimer(self)
        self._report_gate.setSingleShot(True)
        self._report_gate.setInterval(REPORT_INTERVAL_MS)

        self._confirm = QTimer(self)
        self._confirm.setSingleShot(True)
        self._confirm.setInterval(ADD_CONFIRM_TIMEOUT_MS)
        self._confirm.timeout.connect(self._on_add_unconfirmed)

        room.queueItemAdded.connect(self._on_item_added)
        room.queueAddRejected.connect(self._on_add_rejected)
        room.queueChanged.connect(self._on_queue_changed)
        room.connectionChanged.connect(self._on_connection_changed)
        room.credentialsChanged.connect(self._on_credentials_changed)

    # ------------------------------------------------------------ состояние

    @property
    def busy(self) -> bool:
        return bool(self._active)

    @property
    def drained(self) -> bool:
        return self._publisher is None and self._retiring is None and self._pool.waitForDone(0)

    def seal_shutdown(self) -> None:
        self._closing = True

    def begin_shutdown(self) -> None:
        self.seal_shutdown()
        self.cancel_all()

    def _from_current(self) -> bool:
        sender = self.sender()
        return sender is None or sender is self._publisher

    @property
    def active_id(self) -> str:
        """Номер ролика, над которым идёт работа прямо сейчас."""
        return self._active

    @property
    def stage(self) -> str:
        return self._stage

    @property
    def progress(self) -> float:
        return self._progress

    # ------------------------------------------------------------ действия

    def add_file(self, value: str) -> None:
        """Поставить свой файл в очередь комнаты."""
        if self._closing:
            return
        source = paths.local_path(value)
        if not source.is_file():
            self.notice.emit("Выбранный видеофайл не найден.", "error")
            return
        if self._awaiting_id is not None:
            self.notice.emit("Дождитесь, пока предыдущий ролик встанет в очередь.", "warning")
            return

        self._offer(source)

    def add_folder(self, paths: list[Path]) -> int:
        """Поставить в очередь всю папку — по ролику на строку.

        Возвращает, сколько роликов взято: ноль — отказ, и о нём уже сказано
        здесь. Вызывающий говорит «Из папки в очередь: N» по этому числу, а
        не по длине папки: раньше отказ «Дождитесь, пока предыдущий ролик
        встанет в очередь» тут же сопровождался «Из папки в очередь: 3».

        Отправляются они по одному: сервер отвечает на каждое добавление
        своим номером, и без ответа на предыдущее следующее получило бы
        «дождитесь, пока предыдущий встанет в очередь». Двенадцать серий
        разом так и не доехали бы — доехала бы первая.
        """
        if self._closing:
            return 0
        if self._awaiting_id is not None:
            self.notice.emit("Дождитесь, пока предыдущий ролик встанет в очередь.", "warning")
            return 0
        waiting = [path for path in paths if path.is_file()]
        if not waiting:
            self.notice.emit("В папке нет подходящих видеофайлов.", "warning")
            return 0

        # Оба предела сервера — на человека и на всю очередь — считаем
        # заранее и говорим о них сразу. Иначе серии уезжают одна за другой,
        # а на шестой приходит отказ — и человек не понимает, доехала папка
        # или нет.
        mine = sum(1 for item in self._room.queue if item.get("mine"))
        # Другой объект комнаты без нового поля сохраняет прежний подсчёт;
        # у основного RoomClient владелец приходит с состоянием источника.
        owner = getattr(self._room, "source_owner_id", "")
        current_mine = bool(owner and owner == getattr(self._room, "peer_id", ""))
        if current_mine:
            # Выбранный ролик уже вышел из очереди, но сервер продолжает
            # считать его личным слотом до следующей смены источника.
            mine += 1
        personal = max(0, protocol.MAX_QUEUE_PER_PEER - mine)
        shared = max(0, protocol.MAX_QUEUE_ITEMS - len(self._room.queue))
        room_for = min(personal, shared)
        log.debug(
            "Места для папки: файлов %s, своих с текущим %s, всего в очереди %s, "
            "личных мест %s, общих мест %s",
            len(waiting), mine, len(self._room.queue), personal, shared,
        )
        if personal <= 0:
            self.notice.emit(
                f"В очереди уже ваши {protocol.MAX_QUEUE_PER_PEER} роликов — "
                "уберите лишние и добавьте папку снова.",
                "warning",
            )
            return 0
        if shared <= 0:
            self.notice.emit(
                f"В очереди комнаты уже {protocol.MAX_QUEUE_ITEMS} роликов — "
                "добавьте папку, когда что-нибудь досмотрят.",
                "warning",
            )
            return 0
        if len(waiting) > room_for:
            self.notice.emit(
                f"В очередь помещается ещё {room_for} — берём первые {room_for}.",
                "info",
            )
            waiting = waiting[:room_for]

        self._folder = waiting[1:]
        self._offer(waiting[0])
        return len(waiting)

    def _offer(self, source: Path) -> None:
        """Отдать комнате один файл и ждать её ответа."""
        self._awaiting_id = source
        self._awaiting_request = uuid.uuid4().hex
        log.info("Свой ролик отдан в очередь комнаты: %s", source.name)
        # Сторож заводится до отправки: ответ может прийти и синхронно.
        if self._room.connected:
            self._confirm.start()
        self._room.queue_add_personal(
            self._personal_title(source),
            self._awaiting_request,
        )

    def forget_folder(self) -> None:
        """Передумали смотреть свою папку: остаток комнате не предлагаем."""
        self._forget_folder()

    def _accepted(self, item_id: str, source: Path) -> None:
        """Комната приняла ролик: слот свободен, предлагаем следующий.

        Путей сюда два, и оба настоящие. Обычно приходит личное
        подтверждение, но рассылка очереди всей комнате часто опережает
        его — тогда свой ролик узнаётся в ней по номеру запроса. Пока
        «предложить следующий» висело только на первом пути, папка
        замирала после первой серии: живая проверка на настоящем сезоне
        встала именно здесь, а заглушка молчала, потому что рассылку не
        повторяла.
        """
        self._files[item_id] = source
        self._awaiting_id = None
        self._awaiting_request = ""
        self._confirm.stop()
        self._offer_next_of_folder()

    def _offer_next_of_folder(self) -> None:
        """Следующий ролик папки — после того, как принят предыдущий."""
        while self._folder:
            source = self._folder.pop(0)
            if source.is_file():
                self._offer(source)
                return

    def _forget_folder(self) -> None:
        """Комната не приняла ролик — остаток папки не предлагаем.

        Двенадцать одинаковых отказов подряд ничего не объясняют, а
        причина у них одна: место в очереди кончилось или сервер молчит.
        """
        if self._folder:
            log.info("Остаток папки не предложен комнате: %s", len(self._folder))
            self._folder.clear()

    def cancel_all(self) -> None:
        """Забыть всё своё при выходе из комнаты или закрытии."""
        self._folder.clear()
        self._retry.stop()
        self._confirm.stop()
        # Commit revocation before external cancel/settled signals.
        self._active = ""
        self._files.clear()
        self._awaiting_id = None
        self._awaiting_request = ""
        self._abandoned.clear()
        if self._retiring is not None:
            self._retiring.cancel()
        self._finish_publisher()
        self._set_state("", -1.0)

    # ------------------------------------------------------------ приём

    def _on_item_added(self, item_id: str, request_id: str) -> None:
        if (
            self._awaiting_id is None
            or not request_id
            or request_id != self._awaiting_request
        ):
            return  # это была ссылка, файла под неё нет
        self._accepted(item_id, self._awaiting_id)
        self._start_next()

    def _on_add_rejected(self, request_id: str, _code: str, message: str) -> None:
        if not request_id or request_id != self._awaiting_request:
            return
        self._awaiting_id = None
        self._awaiting_request = ""
        self._confirm.stop()
        self._forget_folder()
        self.notice.emit(message, "error")

    def _on_add_unconfirmed(self) -> None:
        """Сервер промолчал о нашем месте в очереди.

        И подтверждение, и отказ узнаются по номеру запроса; не пришло ни
        то, ни другое — связь оборвалась между отправкой и ответом. Раньше
        файл оставался ждать вечно, пользователь не видел ни ошибки, ни
        прогресса, а следующая попытка получала «дождитесь предыдущего».
        Молчание — худший исход, поэтому говорим прямо.
        """
        if self._awaiting_id is None:
            return
        name = self._awaiting_id.name
        self._abandoned.add(self._awaiting_request)
        self._awaiting_id = None
        self._awaiting_request = ""
        self._forget_folder()
        log.warning("Сервер не подтвердил место в очереди для «%s»", name)
        self.notice.emit(
            "Сервер комнат не подтвердил, что ролик встал в очередь. Попробуйте ещё раз.",
            "error",
        )

    def _on_queue_changed(self, items: list[dict]) -> None:
        # Сначала разбираем присланный снимок, и только потом узнаём в нём
        # свой ролик. Порядок не косметический: узнавание предлагает
        # комнате следующую серию папки, та отвечает новой рассылкой — и
        # разбор идёт вложенно. Уборка по старому снимку в этот момент
        # вычёркивала серии, о которых он ещё не знал: из папки доезжала
        # первая, а остальные тихо забывались.
        known = {str(item.get("id") or "") for item in items}

        # Элемент убрали (сами или хозяин) — бросаем работу над ним.
        for item_id in list(self._files):
            if item_id not in known:
                self._files.pop(item_id, None)
                if item_id == self._active:
                    if (
                        self._publisher is not None
                        and (self._publisher.awaiting_final_reply or self._phase == "publishing")
                    ):
                        # Автовыбор источника убирает ролик из очереди до
                        # ответа последнего PATCH. Ответ ещё нужен для
                        # сохранения готовой локальной копии.
                        log.info("Ролик вышел из очереди, ждём подтверждения отправки")
                        continue
                    log.info("Ролик убрали из очереди, подготовка прекращена")
                    self._retry.stop()
                    self._finish_publisher()
                    self._active = ""
                    self._set_state("", -1.0)

        self._adopt_awaiting_item(items)
        self._withdraw_abandoned(items)
        self._start_next()

    def _on_connection_changed(self) -> None:
        if self._phase == "publishing" or self._closing:
            return
        if self._room.connected:
            return
        if self._clear_missing_active():
            return
        self._retry.stop()
        # Ответа о месте в очереди без связи не будет — по известной причине,
        # а не потому, что сервер промолчал.
        self._confirm.stop()
        if self._publisher is not None:
            # Не отменяем FFmpeg и не удаляем готовый temp: сервер держит item
            # на время grace. Незавершённый HTTP всё равно потерял старый token.
            self._publisher.pause_network()
        if self._active:
            self._set_state("Ждём восстановления соединения", -1.0)

    def _on_credentials_changed(self) -> None:
        """WELCOME: продолжить с новым upload-token после reconnect."""
        if self._closing or self._phase == "publishing" or not self._room.connected or not self._room.upload_token:
            return
        if self._awaiting_id is not None:
            # QUEUE_ADD мог попасть на сервер, а ответ с ``added`` — нет. Если
            # подтверждённый ROOM не содержал наш item, команда не дошла и её
            # можно повторить без создания дубля.
            self._confirm.start()
            self._room.queue_add_personal(
                self._personal_title(self._awaiting_id),
                self._awaiting_request,
            )
        if self._active and self._publisher is not None:
            self._resume()
        else:
            self._start_next()

    def _adopt_awaiting_item(self, items: list[dict]) -> None:
        """Связать файл с item, чей персональный ``added`` потерялся в сети."""
        source = self._awaiting_id
        if source is None:
            return
        for item in items:
            item_id = str(item.get("id") or "")
            if (
                item_id
                and item_id not in self._files
                and item.get("mine")
                and item.get("kind") == protocol.ITEM_PERSONAL
                and str(item.get("requestId") or "") == self._awaiting_request
            ):
                self._accepted(item_id, source)
                return

    def _withdraw_abandoned(self, items: list[dict]) -> None:
        """Ролик, о котором сказано «не подтвердил», убрать, если сервер его принял.

        Человеку уже сказано «попробуйте ещё раз», и файл забыт. Оставленный
        в очереди, такой ролик без файла стоял ничьим весь вечер и держал
        все личные ролики за собой — и повтор того же файла тоже.
        """
        for item in items:
            request_id = str(item.get("requestId") or "")
            if item.get("mine") and request_id in self._abandoned:
                self._abandoned.discard(request_id)
                log.info("Ролик, не подтверждённый вовремя, убран из очереди комнаты")
                self._room.queue_remove(str(item.get("id") or ""))

    @staticmethod
    def _personal_title(source: Path) -> str:
        return source.stem[:protocol.MAX_TITLE_LENGTH] or source.name

    # ------------------------------------------------------------ работа

    def _start_next(self) -> None:
        if self._closing or self._active or self._publisher is not None or self._retiring is not None or not self._room.connected:
            return

        item = self._claim()
        if item is None:
            return

        self._active = str(item["id"])
        self._copy_scope = self.copy_scope_of()
        self._publisher = self._new_publisher()
        publisher = self._publisher
        self._phase = "ceiling"
        self._set_state(PREPARING_STAGE, 0.0)
        if self._publisher is not publisher:
            return
        self._report(protocol.ITEM_PREPARING, 0.0, force=True)
        if self._publisher is publisher:
            publisher.ask_limits(self._room.server_url, self._room.upload_token, self._active)

    def _claim(self) -> dict | None:
        """Первый наш ролик, который ждёт подготовки."""
        for item in self._room.queue:
            if (
                item.get("mine")
                and item.get("kind") == protocol.ITEM_PERSONAL
                and item.get("state") in RESUMABLE
                and str(item.get("id")) in self._files
            ):
                return item
        return None

    def _new_publisher(self) -> PersonalVideoPublisher:
        publisher = PersonalVideoPublisher(self._ffmpeg_path, self._ffprobe_path, self, pool=self._pool)
        # Сервер может быть свой, с самоподписанным сертификатом: тогда
        # доверять ему можно только по отпечатку из ссылки.
        publisher.trust(self._room.fingerprint)
        publisher.limits.connect(self._on_limits)
        publisher.progress.connect(self._on_prepare_progress)
        publisher.prepared.connect(self._on_prepared)
        publisher.uploadProgress.connect(self._on_upload_progress)
        publisher.verifying.connect(self._on_verifying)
        publisher.sent.connect(self._on_sent)
        publisher.published.connect(self._on_published)
        publisher.settled.connect(self._on_settled, Qt.ConnectionType.QueuedConnection)
        publisher.mustWait.connect(self._on_must_wait)
        publisher.retryable.connect(self._on_retryable)
        publisher.failed.connect(self._on_failed)
        return publisher

    def _on_limits(self, available: int, ceiling: int, waits: str) -> None:
        if not self._from_current():
            return
        publisher = self._publisher
        if publisher is None or not self._active:
            return

        if self._phase == "ceiling":
            if ceiling <= 0:
                # Ноль — не отказ, а «сейчас занято». Место на сервере
                # делится между комнатами, и соседняя досмотрит своё:
                # ролик встаёт в очередь и уходит сам, когда место
                # появится. Провалить его здесь значило бы выбросить файл
                # человека ровно тогда, когда нужно просто подождать.
                self._on_must_wait(protocol.ITEM_NO_SPACE)
                return
            source = self._files.get(self._active)
            if source is None:
                return
            self._ceiling = ceiling
            publisher.prepare(
                source, ceiling, self._subtitle_of(source), self._audio_of(source),
                hardware=self.hardware_of(),
                allow_1440p=self.allow_1440p_of(),
            )
            return

        # Файл уже готов — решаем, влезет ли он прямо сейчас. Не влез —
        # ждём по той причине, которую назвал сервер.
        if available >= publisher.prepared_size > 0:
            self._set_state("Загрузка на сервер", 0.0)
            self._report(protocol.ITEM_UPLOADING, 0.0, force=True)
            publisher.send(self._room.server_url, self._room.upload_token, self._active)
        else:
            self._on_must_wait(waits)

    def _on_prepare_progress(self, value: float, stage: str) -> None:
        if not self._from_current():
            return
        publisher = self._publisher
        self._set_state(stage, value)
        if self._publisher is publisher:
            self._report(protocol.ITEM_PREPARING, value)

    def _on_prepared(self, _path: str) -> None:
        if not self._from_current() or self._publisher is None or not self._active:
            return
        publisher = self._publisher
        self._phase = "space"
        if not self._room.connected or not self._room.upload_token:
            self._set_state("Ждём восстановления соединения", -1.0)
            return
        self._set_state(ASKING_STAGE, -1.0)
        if self._publisher is publisher:
            publisher.ask_limits(self._room.server_url, self._room.upload_token, self._active)

    def _on_upload_progress(self, value: float) -> None:
        if not self._from_current():
            return
        publisher = self._publisher
        if publisher is not None:
            self._phase = "verifying" if publisher.awaiting_final_reply else "uploading"
        self._set_state("Проверка целостности" if self._phase == "verifying" else "Загрузка на сервер", value)
        if self._publisher is publisher:
            self._report(protocol.ITEM_UPLOADING, value)

    def _on_verifying(self) -> None:
        if not self._from_current() or not self._active:
            return
        self._phase = "verifying"
        self._set_state("Проверка целостности", 1.0)

    def confirm_source_publication(self, item_id: str, url: str, title: str) -> bool:
        """Only a source for the exact active upload may delay its local open."""
        publisher = self._publisher
        return bool(item_id and item_id == self._active and publisher is not None
                    and publisher.confirm_room_publication(item_id, url, title))

    @property
    def awaiting_source_ack(self) -> bool:
        """Legacy SOURCE has no item identity; wait for HTTP, never invent its ACK."""
        publisher = self._publisher
        queued = {str(item.get("id") or "") for item in self._room.queue}
        return bool(not self._closing and self._active and self._active not in queued
                    and publisher is not None and publisher.prepared_path is not None
                    and (publisher.awaiting_final_reply or self._phase == "publishing"))

    def _on_sent(self, _url: str, _title: str) -> None:
        publisher = self._publisher
        if not self._from_current() or publisher is None or not self._active:
            return
        log.info("Личное видео принято сервером")
        self._retry.stop()
        self._phase = "publishing"
        publisher.preserve_as_copy(self._copy_scope)

    def _on_published(self, url: str, title: str, cached: bool) -> None:
        publisher = self._publisher
        if not self._from_current() or publisher is None or not self._active:
            return
        self.published.emit(url, title, cached)
        if self._publisher is not publisher:
            return
        # Путь к файлу остаётся до тех пор, пока ролик стоит в очереди.
        # Сервер держит два файла на комнату и отдаёт место тому, кто ближе
        # к показу: наш ролик могут попросить уступить, и тогда он снова
        # ждёт своего черёда. Забыв путь, мы больше никогда бы его не
        # загрузили.
        self._finish_publisher(cancel=False)
        self._active = ""
        self._set_state("", -1.0)
        # Про уехавший ролик говорит контроллер: только он знает, видно ли
        # сейчас окно, а сказать об этом нужно в любом случае.
        self._start_next()

    def _on_must_wait(self, waits: str) -> None:
        """Сервер сейчас не примет: показать его причину и переспросить позже."""
        if not self._from_current() or not self._active or self._phase == "publishing":
            return
        if self._clear_missing_active():
            return
        publisher = self._publisher
        self._set_state(WAIT_STAGES[waits], -1.0)
        if self._publisher is not publisher:
            return
        self._report(waits, -1.0, force=True)
        if self._publisher is publisher:
            self._retry.start()

    def _on_retryable(self) -> None:
        """Сохранить результат подготовки до возврата сети/нового токена."""
        if not self._from_current() or not self._active or self._phase == "publishing":
            return
        if self._clear_missing_active():
            return
        publisher = self._publisher
        if self._room.connected and self._room.upload_token:
            self._set_state("Повторяем запрос к серверу", -1.0)
            if self._publisher is publisher:
                self._retry.start()
        else:
            self._retry.stop()
            self._set_state("Ждём восстановления соединения", -1.0)

    def _on_failed(self, message: str) -> None:
        if not self._from_current() or not self._active or self._phase == "publishing":
            return
        if self._clear_missing_active():
            return
        log.warning("Подготовка личного видео не удалась: %s", message)
        self._report(protocol.ITEM_FAILED, -1.0, force=True)
        self._files.pop(self._active, None)
        self._retry.stop()
        self._finish_publisher()
        self._active = ""
        self._set_state("", -1.0)
        self.failed.emit(message)

    def _resume(self) -> None:
        """Переспросить сервер о месте."""
        publisher = self._publisher
        if self._closing or self._phase == "publishing" or publisher is None or not self._active or not self._room.connected:
            return
        self._phase = "space" if publisher.prepared_path is not None else "ceiling"
        publisher.ask_limits(self._room.server_url, self._room.upload_token, self._active)

    # ------------------------------------------------------------ служебное

    def _clear_missing_active(self) -> bool:
        """Завершить ожидание ответа, когда элемента уже нет в очереди."""
        if self._phase == "publishing" or not self._active or self._active in self._files:
            return False
        if self._publisher is not None and self._publisher.awaiting_final_reply:
            return False
        log.info("Подтверждение отправки не получено после выхода из очереди")
        self._retry.stop()
        self._finish_publisher()
        self._active = ""
        self._set_state("", -1.0)
        self._start_next()
        return True

    def _finish_publisher(self, *, cancel: bool = True) -> None:
        if self._publisher is not None:
            publisher, self._publisher = self._publisher, None
            self._retiring = publisher
            if cancel:
                publisher.cancel()
        self._phase = ""
        self._reported_progress = -2.0

    def _on_settled(self) -> None:
        publisher = self._retiring
        if publisher is None or self.sender() is not publisher or not publisher.drained:
            return
        self._retiring = None
        publisher.deleteLater()
        self._start_next()

    def _report(self, state: str, progress: float, *, force: bool = False) -> None:
        """Доложить комнате. Мелкие шевеления доли не отправляем."""
        if not self._active or self._active not in self._files:
            return
        moved = abs(progress - self._reported_progress) >= 0.05
        if not force and (self._report_gate.isActive() or not moved):
            return
        self._reported_progress = progress
        self._report_gate.start()
        self._room.queue_report(self._active, state, progress)

    def _set_state(self, stage: str, progress: float) -> None:
        if (stage, progress) == (self._stage, self._progress):
            return
        self._stage = stage
        self._progress = progress
        self.changed.emit()
