"""Планировщик своих роликов: подготовка заранее, отправка по месту.

Проверяется именно порядок шагов и поведение при отказах: пережатие и сеть
подменены, потому что ценность здесь в решениях, а не в FFmpeg.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal

from mediadl.watch import protocol, upload_queue
from mediadl.watch.upload_queue import UploadQueue


class FakeRoom(QObject):
    itemAdded = Signal(str)
    queueItemAdded = Signal(str, str)
    queueAddRejected = Signal(str, str, str)
    queueChanged = Signal(list)
    connectionChanged = Signal()
    credentialsChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.connected = True
        self.server_url = "wss://host.test/watch/ws"
        self.upload_token = "token"
        self.peer_id = "me"
        self.source_owner_id = ""
        self.queue: list[dict[str, Any]] = []
        self.added: list[str] = []
        self.reports: list[tuple[str, str, float]] = []
        self.removed: list[str] = []
        # Сервер прежних версий не знает о номере запроса и не возвращает его.
        self.echo_request_id = True
        self._counter = 0

    # --- то, что вызывает планировщик

    def queue_add_personal(self, title: str, request_id: str = "") -> None:
        self.added.append(title)
        self._counter += 1
        item_id = f"{self._counter:012x}"
        self.queue.append({
            "id": item_id,
            "kind": protocol.ITEM_PERSONAL,
            "owner": "me",
            "ownerName": "Аня",
            "title": title,
            "state": protocol.ITEM_WAITING,
            "progress": -1.0,
            "size": 0,
            "mine": True,
            **({"requestId": request_id} if self.echo_request_id else {}),
        })
        # Настоящий сервер рассылает очередь всем — и делает это раньше,
        # чем доходит личное подтверждение. Заглушка, которая молчала,
        # прятала целую ветку: ту, что подхватывает свой ролик из рассылки.
        self.queueChanged.emit(list(self.queue))
        self.itemAdded.emit(item_id)
        self.queueItemAdded.emit(item_id, request_id if self.echo_request_id else "")

    def queue_report(self, item_id: str, state: str, progress: float = -1.0) -> None:
        assert state in protocol.OWNER_REPORTED_STATES
        self.reports.append((item_id, state, progress))
        for item in self.queue:
            if item["id"] == item_id:
                item["state"] = state
                item["progress"] = progress

    def queue_remove(self, item_id: str) -> None:
        self.removed.append(item_id)
        self.queue = [item for item in self.queue if item["id"] != item_id]
        self.queueChanged.emit(self.queue)


class FakePublisher(QObject):
    limits = Signal(int, int, str)
    progress = Signal(float, str)
    prepared = Signal(str)
    uploadProgress = Signal(float)
    sent = Signal(str, str)
    published = Signal(str, str, bool)
    settled = Signal()
    mustWait = Signal(str)
    retryable = Signal()
    failed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.asked = 0
        self.asked_about: list[str] = []
        self.prepare_calls: list[tuple[Path, int]] = []
        self.subtitle_calls: list[int | None] = []
        self.audio_calls: list[int | None] = []
        self.sends: list[str] = []
        self.cancelled = False
        self.network_pauses = 0
        self.awaiting_final_reply = False
        self.prepared_path: Path | None = None
        self.prepared_size = 0
        # Файл сделали мы — значит, владелец вправе оставить его себе.
        self.prepared_is_ours = True
        self.copy_scope = None
        self.terminal = False

    @property
    def drained(self):
        # This planner double performs no native work. The separate ownership
        # journeys hold real pool epilogues and queued storage ACKs.
        return self.terminal

    def preserve_as_copy(self, scope):
        self.copy_scope = scope

    def complete_upload(self, url, title):
        self.sent.emit(url, title)
        assert self.copy_scope is not None
        self.published.emit(url, title, True)
        self._settle()

    def _settle(self):
        if not self.terminal:
            self.terminal = True
            self.settled.emit()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)

    def ask_limits(self, _url: str, _token: str, item_id: str = "") -> None:
        self.asked += 1
        # Про какой ролик спрашивали: место в комнате достаётся тому, кто
        # ближе к показу, и без номера сервер ответит «мест нет» всем.
        self.asked_about.append(item_id)

    def prepare(
        self,
        source: Path,
        ceiling: int,
        subtitle_track: int | None = None,
        audio_track: int | None = None,
        hardware: str = "auto",
        allow_1440p: bool = False,
    ) -> None:
        self.hardware = hardware
        self.allow_1440p = allow_1440p
        # Договор повторяется целиком: настоящий издатель получает ещё и
        # ответы про дорожки, и без них заглушка приняла бы вызов, о
        # котором проверка ничего не узнает.
        self.prepare_calls.append((source, ceiling))
        self.subtitle_calls.append(subtitle_track)
        self.audio_calls.append(audio_track)

    def send(self, _url: str, _token: str, item_id: str) -> None:
        self.sends.append(item_id)

    def cancel(self) -> None:
        self.cancelled = True
        self._settle()

    def pause_network(self) -> None:
        self.network_pauses += 1


class Queue(UploadQueue):
    """Тот же планировщик, но с подменённым издателем."""

    def __init__(
        self,
        room: FakeRoom,
        ffmpeg: object = None,
        ffprobe: object = None,
        subtitle_of: object = None,
        audio_of: object = None,
    ) -> None:
        super().__init__(room, ffmpeg, ffprobe, subtitle_of, audio_of)
        self.publishers: list[FakePublisher] = []

    def _new_publisher(self):  # type: ignore[override]
        publisher = FakePublisher()
        publisher.limits.connect(self._on_limits)
        publisher.progress.connect(self._on_prepare_progress)
        publisher.prepared.connect(self._on_prepared)
        publisher.uploadProgress.connect(self._on_upload_progress)
        publisher.sent.connect(self._on_sent)
        publisher.published.connect(self._on_published)
        publisher.settled.connect(self._on_settled, Qt.ConnectionType.QueuedConnection)
        publisher.mustWait.connect(self._on_must_wait)
        publisher.retryable.connect(self._on_retryable)
        publisher.failed.connect(self._on_failed)
        self.publishers.append(publisher)
        return publisher


@pytest.fixture(autouse=True)
def application():
    """Таймерам планировщика нужен объект приложения, экран — нет."""
    instance = QCoreApplication.instance() or QCoreApplication([])
    yield instance


@pytest.fixture
def video(tmp_path: Path) -> Path:
    path = tmp_path / "Серия 01.mkv"
    path.write_bytes(b"video")
    return path


@pytest.fixture
def room() -> FakeRoom:
    return FakeRoom()


@pytest.fixture
def queue(room: FakeRoom) -> Queue:
    return Queue(room)


class TestPreparingAhead:
    def test_1440_preference_reaches_preparation(self, queue, room, video):
        queue.allow_1440p_of = lambda: True
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        assert publisher.allow_1440p is True

    def test_file_starts_preparing_as_soon_as_it_is_queued(self, queue, room, video):
        """Смысл очереди в том, чтобы пережатие шло, пока смотрят предыдущее."""
        queue.add_file(str(video))

        assert room.added == ["Серия 01"]
        assert queue.publishers[0].asked == 1
        assert room.reports[0][1] == protocol.ITEM_PREPARING

    def test_ceiling_from_server_decides_the_target_size(self, queue, room, video):
        queue.add_file(str(video))
        queue.publishers[0].limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert queue.publishers[0].prepare_calls == [(video, 800 * 1024 * 1024)]

    def test_a_full_server_puts_the_clip_in_line(self, queue, room, video):
        """Ключевое требование: занято — это очередь, а не потеря файла.

        Место сервера делится между комнатами, и потолок в ноль означает
        «сейчас всё занято». Раньше ролик на этом проваливался, а файл
        забывался насовсем — человеку оставалось добавить его заново и
        угадать момент, когда сосед досмотрит своё.
        """
        queue.add_file(str(video))
        queue.publishers[0].limits.emit(0, 0, protocol.ITEM_NO_SPACE)

        assert room.reports[-1][1] == protocol.ITEM_NO_SPACE
        assert queue.busy, "ролик выпал из очереди вместо ожидания"
        assert queue.stage == upload_queue.NO_SPACE_STAGE

    def test_the_clip_goes_up_by_itself_when_the_place_frees(
        self, queue, room, video
    ):
        """Сосед досмотрел — ролик уходит готовиться сам, без человека.

        Ожидание, из которого нельзя выйти без повторного добавления, —
        то же самое, что отказ, только дольше.
        """
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 0, protocol.ITEM_NO_SPACE)

        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.prepare_calls == [(video, 800 * 1024 * 1024)]

    def test_missing_file_never_reaches_the_room(self, queue, room, tmp_path):
        queue.add_file(str(tmp_path / "нет.mkv"))

        assert room.added == []

    def test_lost_added_ack_is_recovered_from_room_snapshot(self, queue, room, video):
        queue._awaiting_id = video
        queue._awaiting_request = "a" * 32
        item_id = "fedcba987654"
        room.queue = [{
            "id": item_id,
            "kind": protocol.ITEM_PERSONAL,
            "owner": "me",
            "ownerName": "Аня",
            "title": "Серия 01",
            "state": protocol.ITEM_WAITING,
            "progress": -1.0,
            "size": 0,
            "mine": True,
            "requestId": "a" * 32,
        }]

        room.queueChanged.emit(room.queue)

        assert queue._awaiting_id is None
        assert queue._files[item_id] == video
        assert queue._active == item_id
        assert len(queue.publishers) == 1

    def test_queue_add_not_received_by_server_is_retried_after_room_snapshot(
        self, queue, room, video
    ):
        queue._awaiting_id = video
        queue._awaiting_request = "b" * 32
        room.queue = []
        room.queueChanged.emit([])

        room.credentialsChanged.emit()

        assert room.added == ["Серия 01"]
        assert queue._awaiting_id is None
        assert queue._active == room.queue[0]["id"]


class TestOwnProgressIsShownExactly:
    """Своя строка очереди берёт своё число, а не докатившееся до сервера.

    Доклад комнате нарочно редкий: не чаще раза в секунду и только когда
    доля сдвинулась на пять пунктов — иначе каждый участник заливал бы
    комнату кадрами. Для чужих это единственный источник, а про свой ролик
    известно точнее: без этого полоса над списком показывала 5 %, а строка
    под ней ноль, и загрузка выглядела застрявшей.
    """

    def test_planner_names_the_item_it_works_on(self, queue, room, video):
        queue.add_file(video.as_uri())

        assert queue.active_id == room.queue[0]["id"]

    def test_idle_planner_has_no_row_to_override(self, queue):
        assert queue.active_id == ""

    def test_report_to_the_room_stays_rare(self, queue, room, video):
        """Ключевое требование: точность себе не оплачивается трафиком комнаты."""
        queue.add_file(video.as_uri())
        room.reports.clear()
        queue._report_gate.stop()          # прошла секунда с прошлого доклада

        queue._report(protocol.ITEM_UPLOADING, 0.20)
        queue._report(protocol.ITEM_UPLOADING, 0.21)
        queue._report(protocol.ITEM_UPLOADING, 0.22)

        assert len(room.reports) == 1

    def test_row_reads_the_local_number_for_our_own_item(self, monkeypatch, settings):
        """Ключевое требование: своя строка показывает своё число.

        Подпись строки собирает контроллер — там же, где подпись
        участника. Раньше её собирала разметка, и проверка смотрела на
        разметку; теперь смотрит на саму подпись.
        """
        from .test_watch_controller_lifecycle import make_controller

        controller = make_controller(monkeypatch, settings)
        try:
            uploads = controller._uploads
            monkeypatch.setattr(type(uploads), "active_id",
                                property(lambda _self: "aa11"))
            monkeypatch.setattr(type(uploads), "progress",
                                property(lambda _self: 0.42))
            controller._on_queue([{
                "id": "aa11", "mine": True, "ownerName": "Аня",
                "state": protocol.ITEM_UPLOADING, "progress": 0.05,
            }])

            assert controller.queue[0]["detailText"] == "вы · загружается · 42 %"
        finally:
            controller.shutdown()


class TestServerThatSaysNothing:
    """Молчание сервера не должно выглядеть как молчание приложения.

    Подтверждение и отказ узнаются по номеру запроса, а сервер прежних
    версий его не возвращает вовсе. Оба сообщения проходили мимо: ролик
    ждал вечно, пользователь не видел ни ошибки, ни прогресса, а вторая
    попытка получала «дождитесь предыдущего». Так и случилось на боевом
    сервере после обновления приложения.
    """

    def test_old_server_leaves_the_file_unlinked(self, queue, room, video):
        """Сначала убедимся, что воспроизводим именно ту поломку."""
        room.echo_request_id = False

        queue.add_file(video.as_uri())

        assert queue._awaiting_id == video      # файл ни к чему не привязан
        assert not queue.publishers             # подготовка не началась
        assert queue._confirm.isActive()        # сторож ждёт подтверждения

    def test_user_is_told_instead_of_waiting_forever(self, queue, room, video):
        room.echo_request_id = False
        said: list[tuple[str, str]] = []
        queue.notice.connect(lambda text, kind: said.append((text, kind)))
        queue.add_file(video.as_uri())

        queue._on_add_unconfirmed()

        assert said and said[-1][1] == "error"
        assert "не подтвердил" in said[-1][0]

    def test_next_attempt_is_not_blocked_by_the_stuck_one(self, queue, room, video):
        """Иначе кнопка отвечает «дождитесь предыдущего» до перезапуска."""
        room.echo_request_id = False
        queue.add_file(video.as_uri())
        queue._on_add_unconfirmed()

        queue.add_file(video.as_uri())

        assert queue._awaiting_id == video
        assert room.added == ["Серия 01", "Серия 01"]

    def test_normal_server_never_sees_the_warning(self, queue, room, video):
        """Сторож обязан молчать, когда всё прошло как надо."""
        said: list[tuple[str, str]] = []
        queue.notice.connect(lambda text, kind: said.append((text, kind)))

        queue.add_file(video.as_uri())

        assert not queue._confirm.isActive()
        assert queue._awaiting_id is None
        assert not said


class TestWaitingForSpace:
    def prepared(self, queue, room, video, size: int = 100):
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.prepared_path = video
        publisher.prepared_size = size
        publisher.prepared.emit(str(video))
        return publisher

    def test_the_server_is_asked_about_this_very_clip(self, queue, room, video):
        """Ключевое требование: место спрашивается под конкретный ролик.

        Место в комнате достаётся тому, кто ближе к показу, и ответ зависит
        от того, кто спрашивает. Вопрос без номера сервер понимает
        единственным способом — «мест нет», — и уступать становится некому:
        клиент до конца вечера переспрашивает, вместо того чтобы грузить.
        """
        queue.add_file(str(video))
        publisher = queue.publishers[0]

        assert publisher.asked_about == [room.queue[0]["id"]]

    def test_ready_file_waits_when_the_server_is_full(self, queue, room, video):
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.sends == []
        assert room.reports[-1][1] == protocol.ITEM_NO_SPACE
        assert queue.stage == "Ждём места на сервере"

    def test_upload_starts_once_the_space_appears(self, queue, room, video):
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.sends == [room.queue[0]["id"]]
        assert room.reports[-1][1] == protocol.ITEM_UPLOADING

    def test_file_bigger_than_the_free_space_keeps_waiting(self, queue, room, video):
        """Место освободится, когда досмотрят текущий, — это не ошибка."""
        publisher = self.prepared(queue, room, video, size=1000)
        publisher.limits.emit(999, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.sends == []
        assert room.reports[-1][1] == protocol.ITEM_NO_SPACE

    def test_a_ready_file_is_never_squeezed_into_the_leftovers(
        self, queue, room, video
    ):
        """Ключевое требование: качество важнее мгновенного перехода.

        В остаток от предыдущего ролика готовый файл не пережимают заново:
        подождать, пока досмотрят, дешевле, чем смотреть кашу вместо
        фильма. Ждём — и уезжаем целым, когда место освободится.
        """
        publisher = self.prepared(queue, room, video, size=1000)
        prepared_once = list(publisher.prepare_calls)

        publisher.limits.emit(200, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.prepare_calls == prepared_once, "файл пережали под остаток"
        assert publisher.sends == []
        assert room.reports[-1][1] == protocol.ITEM_NO_SPACE

    def test_server_refusal_during_upload_is_not_a_failure(self, queue, room, video):
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.mustWait.emit(protocol.ITEM_NO_SPACE)

        assert room.reports[-1][1] == protocol.ITEM_NO_SPACE
        assert queue.busy

    def test_two_clips_in_the_room_are_not_called_a_lack_of_space(
        self, queue, room, video
    ):
        """Ключевое требование: два ролика в комнате — не нехватка места.

        Сервер держит текущий и следующий, третий ждёт, сколько бы места ни
        было. Раньше этот случай назывался «ждём места на сервере», и
        человек читал это рядом с десятью свободными гигабайтами на полосе
        комнаты, не понимая, чего ждать.
        """
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SLOT)

        assert publisher.sends == []
        assert room.reports[-1][1] == protocol.ITEM_NO_SLOT
        assert queue.stage == upload_queue.NO_SLOT_STAGE
        assert queue.busy, "ролик выпал из очереди вместо ожидания"

    def test_a_clip_behind_another_says_it_waits_for_its_turn(
        self, queue, room, video
    ):
        """Место занимает ближний к показу — дальний ждёт черёда, а не места."""
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_WAITS_TURN)

        assert publisher.sends == []
        assert room.reports[-1][1] == protocol.ITEM_WAITS_TURN
        assert queue.stage == upload_queue.TURN_STAGE

    def test_refusal_at_reception_keeps_the_servers_reason(self, queue, room, video):
        """Отказ на приёме называет причину тем же словом, что и ответ о месте.

        Между вопросом и загрузкой в комнату мог приехать чужой ролик:
        сервер отказывает, и ждать приходится уже двух роликов, а не места.
        """
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        publisher.mustWait.emit(protocol.ITEM_NO_SLOT)

        assert room.reports[-1][1] == protocol.ITEM_NO_SLOT
        assert queue.stage == upload_queue.NO_SLOT_STAGE
        assert queue.busy

    def test_no_reason_is_named_before_the_server_answers(self, queue, room, video):
        """Готовый файл ещё без ответа сервера — «ждём места» было бы догадкой."""
        publisher = self.prepared(queue, room, video)

        assert queue.stage == upload_queue.ASKING_STAGE
        assert publisher.asked == 2, "о месте под готовый файл не спросили"

    def test_disconnect_keeps_prepared_file_and_aborts_only_http(self, queue, room, video):
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        assert publisher.sends

        room.connected = False
        room.upload_token = ""
        room.connectionChanged.emit()

        assert queue.busy
        assert publisher.cancelled is False
        assert publisher.network_pauses == 1
        assert publisher.prepared_path == video
        assert queue.stage == "Ждём восстановления соединения"

    def test_rotated_credentials_retry_prepared_upload(self, queue, room, video):
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        room.connected = False
        room.upload_token = ""
        room.connectionChanged.emit()

        asked_before = publisher.asked
        room.connected = True
        room.upload_token = "rotated"
        room.connectionChanged.emit()
        room.credentialsChanged.emit()

        assert publisher.asked == asked_before + 1
        assert publisher.cancelled is False

    def test_retryable_auth_or_network_error_does_not_mark_item_failed(
        self, queue, room, video
    ):
        publisher = self.prepared(queue, room, video)
        reports_before = list(room.reports)

        publisher.retryable.emit()

        assert queue.busy
        assert publisher.cancelled is False
        assert publisher.prepared_path == video
        assert not any(
            state == protocol.ITEM_FAILED
            for _item, state, _progress in room.reports[len(reports_before):]
        )

    def test_prepare_finishing_offline_waits_for_welcome(self, queue, room, video):
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        room.connected = False
        room.upload_token = ""
        room.connectionChanged.emit()
        publisher.prepared_path = video
        publisher.prepared_size = 100
        asked_before = publisher.asked

        publisher.prepared.emit(str(video))

        assert publisher.asked == asked_before
        assert queue.stage == "Ждём восстановления соединения"

        room.connected = True
        room.upload_token = "rotated"
        room.credentialsChanged.emit()
        assert publisher.asked == asked_before + 1


class TestFinishingAndFailing:
    def prepared(self, queue, video):
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.prepared_path = video
        publisher.prepared_size = 10
        publisher.prepared.emit(str(video))
        return publisher

    def test_accepted_video_frees_the_planner_for_the_next_one(self, queue, room, video):
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.complete_upload("https://host/media", "Серия 01")

        assert not queue.busy
        assert queue.stage == ""

    def test_queue_promotion_before_last_http_ack_keeps_the_local_copy(
        self, queue, room, video,
    ):
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        item_id = room.queue[0]["id"]
        publisher.awaiting_final_reply = True
        published = []
        queue.published.connect(lambda *args: published.append(args))

        # Сервер уже принял байты и сменил источник. QUEUE приходит раньше
        # HTTP-ответа финального PATCH, который только и подтверждает успех.
        room.queue_remove(item_id)
        assert queue.active_id == item_id
        assert queue._publisher is publisher
        assert not publisher.cancelled
        assert item_id not in queue._files
        assert published == []

        publisher.complete_upload("https://host/media/ready", "Серия 01")
        assert published == [
            ("https://host/media/ready", "Серия 01", True)
        ]
        assert video.is_file()
        assert publisher.terminal and not publisher.cancelled
        assert queue.active_id == ""
        assert not queue.busy

    @pytest.mark.parametrize(
        "ending", ["retryable", "failed", "must_wait", "connection_lost"]
    )
    def test_missing_item_after_final_patch_does_not_leave_a_stuck_publisher(
        self, queue, room, video, ending,
    ):
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.awaiting_final_reply = True
        room.queue_remove(room.queue[0]["id"])
        assert not publisher.cancelled

        if ending == "retryable":
            publisher.retryable.emit()
        elif ending == "failed":
            publisher.failed.emit("HTTP отказ")
        elif ending == "must_wait":
            publisher.mustWait.emit(protocol.ITEM_NO_SPACE)
        else:
            room.connected = False
            room.upload_token = ""
            room.connectionChanged.emit()

        if ending != "failed":
            # A promoted queue item can disappear before its HTTP ACK. A
            # temporary network/token/storage refusal cannot discard the
            # uploader's only prepared copy while status remains ambiguous.
            assert not publisher.cancelled
            assert queue._publisher is publisher
            assert queue.busy
            publisher.failed.emit("Проверка не завершилась до общего срока")

        assert publisher.cancelled
        assert queue._publisher is None
        assert queue.active_id == ""
        assert not queue.busy
        assert not queue._retry.isActive()

    def test_removal_before_final_patch_progress_cancels_immediately(
        self, queue, room, video,
    ):
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        assert publisher.sends
        assert publisher.awaiting_final_reply is False

        room.queue_remove(room.queue[0]["id"])

        assert publisher.cancelled
        assert queue._publisher is None
        assert queue.active_id == ""

    def test_the_yielded_clip_is_uploaded_again(self, queue, room, video):
        """Ключевое требование: уступивший место ролик не потерян.

        Сервер держит два файла на комнату и отдаёт место тому, кто ближе
        к показу. Наш уже загруженный ролик может уступить и вернуться в
        состояние «ждёт места». Забыв путь к файлу после первой удачной
        загрузки, приложение больше никогда бы его не отправило — ролик
        навсегда остался бы в очереди, который нельзя включить.
        """
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.complete_upload("https://host/media", "Серия 01")
        assert not queue.busy

        # Сервер отдал место соседу впереди: ролик снова ждёт своего черёда.
        room.queue[0]["state"] = protocol.ITEM_WAITS_TURN
        room.queueChanged.emit(room.queue)

        assert queue.busy, "уступивший ролик больше никто не загрузит"
        assert queue.active_id == room.queue[0]["id"]

    def test_a_played_clip_is_forgotten(self, queue, room, video):
        """Ролик ушёл из очереди — путь к файлу держать незачем."""
        publisher = self.prepared(queue, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.complete_upload("https://host/media", "Серия 01")

        room.queue.clear()
        room.queueChanged.emit(room.queue)

        assert queue._files == {}

    def test_failure_releases_the_planner_and_marks_the_item(self, queue, room, video):
        publisher = self.prepared(queue, video)
        publisher.failed.emit("FFmpeg не смог подготовить видео.")

        assert room.reports[-1][1] == protocol.ITEM_FAILED
        assert not queue.busy

    def test_removed_item_stops_the_work_in_progress(self, queue, room, video):
        """Ключевое требование: не готовить и не грузить то, что уже убрали."""
        self.prepared(queue, video)
        item_id = room.queue[0]["id"]

        room.queue_remove(item_id)

        assert queue.publishers[0].cancelled
        assert not queue.busy

    def test_leaving_the_room_cancels_everything(self, queue, room, video):
        self.prepared(queue, video)

        queue.cancel_all()

        assert queue.publishers[0].cancelled
        assert not queue.busy
        assert queue.stage == ""

    def test_two_files_are_prepared_one_after_another(self, queue, room, video, tmp_path):
        """Два пережатия сразу забили бы процессор и замедлили оба."""
        second = tmp_path / "Серия 02.mkv"
        second.write_bytes(b"video")

        queue.add_file(str(video))
        queue.add_file(str(second))

        assert len(queue.publishers) == 1


class TestAWholeFolder:
    """Папка встаёт в очередь целиком, но предлагается по одному ролику.

    Комната отвечает на каждое добавление своим номером, и без ответа на
    предыдущее следующее получило бы «дождитесь, пока предыдущий встанет
    в очередь». Двенадцать серий разом так и не доехали бы — доехала бы
    первая, а остальные молча пропали.
    """

    def season(self, tmp_path: Path, count: int = 3) -> list[Path]:
        made = []
        for number in range(1, count + 1):
            path = tmp_path / f"Серия {number:02d}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def test_every_clip_of_the_folder_reaches_the_room(self, queue, room, tmp_path):
        """Ключевое требование: доезжает вся папка, а не первая серия."""
        queue.add_folder(self.season(tmp_path))

        assert room.added == ["Серия 01", "Серия 02", "Серия 03"]

    def test_they_go_one_after_another(self, queue, room, tmp_path):
        """Следующая уходит только после ответа комнаты на предыдущую."""
        room.echo_request_id = False
        queue.add_folder(self.season(tmp_path))

        assert room.added == ["Серия 01"], "папку вывалили не дожидаясь ответа"

    def test_a_refusal_stops_the_rest(self, queue, room, tmp_path):
        """Двенадцать одинаковых отказов подряд ничего не объясняют."""
        queue.add_folder(self.season(tmp_path))
        room.added.clear()

        queue._on_add_rejected(queue._awaiting_request or "нет", "limit", "Очередь полна")

        assert room.added == []

    def test_an_empty_folder_says_so(self, queue, room, tmp_path):
        said: list[tuple[str, str]] = []
        queue.notice.connect(lambda text, kind: said.append((text, kind)))

        queue.add_folder([])

        assert room.added == []
        assert said and said[-1][1] == "warning"

    def test_leaving_the_room_forgets_the_rest(self, queue, room, tmp_path):
        """Вышли из комнаты — остаток папки предлагать некому."""
        room.echo_request_id = False
        queue.add_folder(self.season(tmp_path))

        queue.cancel_all()
        room.echo_request_id = True
        queue._on_item_added("ffffffffffff", "чужой")

        assert room.added == ["Серия 01"]


class TestOneAtATime:
    """Пережимается один ролик, а не весь сезон разом.

    Двенадцать FFmpeg на одной машине — это не «быстрее», это вечер без
    компьютера. Да и место в комнате одно: подготовленные заранее серии
    всё равно ждали бы своей очереди, занимая диск владельца.
    """

    def season(self, tmp_path: Path, count: int = 3) -> list[Path]:
        made = []
        for number in range(1, count + 1):
            path = tmp_path / f"Серия {number:02d}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def test_only_one_clip_is_prepared(self, queue, room, tmp_path):
        """Ключевое требование: издатель заводится один на всю папку."""
        queue.add_folder(self.season(tmp_path))

        assert len(room.added) == 3, "не вся папка доехала до комнаты"
        assert len(queue.publishers) == 1
        assert room.reports[-1][1] == protocol.ITEM_PREPARING

    def test_the_next_one_starts_after_the_first_is_sent(self, queue, room, tmp_path):
        """Первый уехал — берёмся за второй, и только тогда."""
        queue.add_folder(self.season(tmp_path))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.prepared_path = tmp_path / "Серия 01.mkv"
        publisher.prepared_size = 10
        publisher.prepared.emit(str(publisher.prepared_path))
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        publisher.complete_upload("https://s/media/x.mp4", "Серия 01")

        assert len(queue.publishers) == 2, "за следующую серию не взялись"


class TestChangingYourMind:
    """Передумал смотреть свой сезон — убирает его одним действием.

    Двенадцать нажатий «убрать» подряд упрутся в предел сообщений, а
    комната получит двенадцать рассылок вместо одной.
    """

    def test_the_rest_of_the_folder_is_not_offered(self, queue, room, tmp_path):
        """Ключевое требование: после отмены серии не продолжают приходить.

        Остаток папки живёт у нас, а не в комнате: убрать из очереди то,
        чего там ещё нет, невозможно — значит, забыть его должны мы сами.
        """
        room.echo_request_id = False
        paths = [tmp_path / f"Серия {n:02d}.mkv" for n in range(1, 4)]
        for path in paths:
            path.write_bytes(b"video")
        queue.add_folder(paths)
        room.added.clear()

        queue.forget_folder()
        room.echo_request_id = True
        queue._on_item_added("ffffffffffff", queue._awaiting_request)

        assert room.added == [], "серии продолжают приходить после отмены"


class TestCarryingTheChosenTrack:
    """Очередь везёт ту дорожку, которую выбрали у этого файла.

    Спрашивают человека до того, как файл попал в очередь: список роликов
    и выбор у каждого. Здесь очередь только берёт ответ — по файлу, а не
    один на всю папку: у сезона дорожки обычно одинаковые, но выбирает их
    всё равно человек, и у каждой серии свой ответ.
    """

    def season(self, tmp_path: Path, count: int = 2) -> list[Path]:
        made = []
        for number in range(1, count + 1):
            path = tmp_path / f"Серия {number:02d}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def test_the_chosen_track_reaches_the_publisher(self, room, video, tmp_path):
        """Ключевое требование: готовим с той дорожкой, что выбрали."""
        queue = Queue(room, None, None, lambda path: 2 if path == video else None)
        queue.add_file(str(video))
        publisher = queue.publishers[0]

        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.subtitle_calls == [2]

    def test_every_clip_carries_its_own_answer(self, room, tmp_path):
        """У каждой серии свой ответ, а не один на всю папку."""
        files = self.season(tmp_path)
        answers = {files[0]: 1, files[1]: None}
        queue = Queue(room, None, None, answers.get)
        queue.add_folder(files)

        first = queue.publishers[0]
        first.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        first.prepared_path = files[0]
        first.prepared_size = 10
        first.prepared.emit(str(first.prepared_path))
        first.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        first.complete_upload("https://s/media/x.mp4", "Серия 01")

        second = queue.publishers[1]
        second.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert first.subtitle_calls == [1]
        assert second.subtitle_calls == [None]

    def test_without_an_answer_nothing_is_carried(self, room, video):
        """Никто не спрашивал — значит, дорожку не везём."""
        queue = Queue(room, None, None)
        queue.add_file(str(video))
        publisher = queue.publishers[0]

        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.subtitle_calls == [None]
        assert publisher.audio_calls == [None]

    def test_the_chosen_sound_reaches_the_publisher(self, room, video):
        """Ключевое требование: готовим с той озвучкой, что выбрали.

        В комнате у всех один файл: дорожку в нём выбирает тот, кто его
        принёс, и выбор обязан доехать до FFmpeg.
        """
        queue = Queue(
            room, None, None,
            lambda _path: None,
            lambda path: 1 if path == video else None,
        )
        queue.add_file(str(video))
        publisher = queue.publishers[0]

        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        assert publisher.audio_calls == [1]


class TestTellingAboutTheTransfer:
    """Про уехавший и про сорвавшийся ролик говорит контроллер, а не очередь.

    Перенос идёт минутами, и человек в это время занят другим: играет,
    работает, свернул окно. Куда показать сообщение — в окно или системным
    уведомлением, — знает только разметка, поэтому очередь его не
    показывает, а докладывает.
    """

    def test_a_sent_clip_is_not_announced_twice(self, queue, room, video):
        """Ключевое требование: сообщение об уехавшем ролике одно.

        Очередь говорила своё, контроллер добавил бы своё — человек читал
        бы два сообщения об одном событии.
        """
        said: list[tuple[str, str]] = []
        published: list[tuple] = []
        queue.notice.connect(lambda text, kind: said.append((text, kind)))
        queue.published.connect(lambda *args: published.append(args))
        publisher = self.prepared(queue, room, video)
        publisher.limits.emit(500, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)

        publisher.complete_upload("https://s/media/x.mp4", "Серия 01")

        assert len(published) == 1
        assert not any("готов к показу" in text for text, _kind in said)

    def prepared(self, queue, room, video, size: int = 100):
        queue.add_file(str(video))
        publisher = queue.publishers[0]
        publisher.limits.emit(0, 800 * 1024 * 1024, protocol.ITEM_NO_SPACE)
        publisher.prepared_path = video
        publisher.prepared_size = size
        publisher.prepared.emit(str(video))
        return publisher

    def test_a_failure_is_reported_not_shown(self, queue, room, video):
        """Сорвавшийся ролик — тоже событие переноса: комната его ждёт."""
        failures: list[str] = []
        said: list[tuple[str, str]] = []
        queue.failed.connect(failures.append)
        queue.notice.connect(lambda text, kind: said.append((text, kind)))
        queue.add_file(str(video))

        queue.publishers[0].failed.emit("Видео слишком длинное")

        assert failures == ["Видео слишком длинное"]
        assert said == [], "очередь показала отказ сама"


class TestTheFolderSaysHowManyItTook:
    """Очередь отвечает, сколько роликов папки взяла, — ноль при отказе.

    Вызывающий говорил «Из папки в очередь: 3» по длине папки, и отказ
    «Дождитесь, пока предыдущий ролик встанет в очередь» тут же
    сопровождался сообщением об успехе.
    """

    def season(self, tmp_path: Path, count: int = 3) -> list[Path]:
        made = []
        for number in range(1, count + 1):
            path = tmp_path / f"Серия {number:02d}.mkv"
            path.write_bytes(b"video")
            made.append(path)
        return made

    def test_a_whole_folder_is_counted(self, queue, room, tmp_path):
        assert queue.add_folder(self.season(tmp_path)) == 3

    def test_a_refusal_takes_nothing(self, queue, room, tmp_path):
        """Ключевое требование: отказ — ноль, а не длина папки."""
        room.echo_request_id = False
        queue.add_folder(self.season(tmp_path))

        assert queue.add_folder(self.season(tmp_path)) == 0

    def test_an_empty_folder_takes_nothing(self, queue, room, tmp_path):
        assert queue.add_folder([]) == 0

    def test_the_limit_is_counted_as_taken(self, queue, room, tmp_path):
        """Обрезали по пределу — взято столько, сколько поместилось."""
        # Свои ролики — полной строкой, как их рассылает комната: заглушка
        # с одним полем `mine` роняла планировщик на первом же докладе.
        room.queue = [
            {"id": f"{index:012x}", "kind": protocol.ITEM_PERSONAL, "owner": "me",
             "ownerName": "Аня", "title": f"Прежний {index}",
             "state": protocol.ITEM_READY, "progress": -1.0, "size": 0, "mine": True}
            for index in range(protocol.MAX_QUEUE_PER_PEER - 2)
        ]

        assert queue.add_folder(self.season(tmp_path, count=5)) == 2


class TestFolderCountsTheCurrentPersonalSource:
    """A playing personal item still uses its owner's 30-item server quota."""

    @staticmethod
    def waiting(room: FakeRoom, count: int) -> None:
        room.queue = [
            {
                "id": f"{index:012x}", "kind": protocol.ITEM_PERSONAL,
                "owner": room.peer_id, "ownerName": "Аня",
                "title": f"Прежний {index}", "state": protocol.ITEM_READY,
                "progress": -1.0, "size": 0, "mine": True,
            }
            for index in range(count)
        ]

    @staticmethod
    def folder(tmp_path: Path) -> list[Path]:
        files = [tmp_path / f"Новый {index}.mkv" for index in (1, 2)]
        for file in files:
            file.write_bytes(b"video")
        return files

    @pytest.mark.parametrize(
        ("queued", "owner", "taken"),
        [(29, "me", 0), (28, "me", 1), (29, "other", 1)],
    )
    def test_folder_offer_matches_server_quota_with_current_source(
        self, queue, room, tmp_path, queued, owner, taken,
    ):
        self.waiting(room, queued)
        room.source_owner_id = owner

        offered = queue.add_folder(self.folder(tmp_path))

        assert offered == taken
        assert len(room.added) == taken

    @pytest.mark.parametrize("next_owner", ["", "other"])
    def test_clearing_or_changing_source_releases_personal_slot_immediately(
        self, queue, room, tmp_path, next_owner,
    ):
        self.waiting(room, 29)
        room.source_owner_id = room.peer_id
        folder = self.folder(tmp_path)
        assert queue.add_folder(folder) == 0
        assert room.added == []

        room.source_owner_id = next_owner

        assert queue.add_folder(folder) == 1
        assert len(room.added) == 1
