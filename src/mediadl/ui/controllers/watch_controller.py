"""Мост между QML и совместным просмотром.

Всё, что не про сервер — плеер, окно, горячие клавиши, громкость, — живёт
в :class:`~mediadl.ui.controllers.playback_controller.PlaybackController`
и общее с одиночным просмотром. Здесь остаётся комната: связь, участники,
очередь роликов и сеанс синхронизации.

Проигрыватель запускается не при старте приложения, а при входе в комнату:
это отдельный процесс, и держать его ради вкладки, в которую могут не
зайти, незачем.
"""

from __future__ import annotations

import logging
import random
import time
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.settings import DEFAULT_SERVER_NAME, AppSettings, ServerEntry
from mediadl.services import diagnostics, statistics
from mediadl.services.cookies import CookieService
from mediadl.ui.controllers.playback_controller import NO_PLAYER, PlaybackController
from mediadl.utils import paths
from mediadl.utils.formatting import format_seconds, format_size
from mediadl.watch import handoff, playlist, protocol, room_client, server_load
from mediadl.watch import servers as server_list
from mediadl.watch.analytics import PlaybackSample, content_identity
from mediadl.watch.room_client import RoomClient
from mediadl.watch.room_motion import RoomMotionContext, RoomMotionProducer
from mediadl.watch.server_load import ServerLoad
from mediadl.watch.session import WatchSession
from mediadl.watch.upload_queue import UploadQueue
from mediadl.watch.waiting import WaitList

log = logging.getLogger(__name__)

# Как часто докладывать комнате о своей загрузке. Качают все сразу, и
# каждый доклад — это кадр каждому участнику.
DOWNLOAD_REPORT_INTERVAL_MS = 1000

# Доклад о загрузке уходит, когда доля сдвинулась на процент, а при
# медленной сети — не реже чем раз в десять секунд, если сдвинулась хоть
# немного. Комната перестаёт ждать того, чья доля не менялась
# `waiting.STALL_LIMIT_SEC`, и докладывать реже значит выглядеть вставшим,
# продолжая качать. Шаг в пять пунктов так и вышел: у человека на трёх
# мегабитах пять процентов фильма шли дольше полутора минут, и комната
# запускала просмотр, когда у него не было и пяти процентов.
DOWNLOAD_REPORT_STEP = 0.01
DOWNLOAD_REPORT_EVERY_SEC = 10.0

# Ролик, который владелец ещё делает: пережимает у себя, ждёт, пока сервер
# примет, или отправляет. Пока он в этих состояниях, качать всей комнате
# нечего — файла на сервере нет.
_MAKING_STATES = frozenset({
    protocol.ITEM_PREPARING, protocol.ITEM_UPLOADING,
}) | protocol.ITEM_WAITS

# Что происходит с роликом очереди — словами. Два словаря на одни и те же
# состояния разъезжаются в первый же вечер: у строки очереди ролик
# «готовится», а у подписи участника тот же ролик «загружается».
#
# Подписи две, потому что и подлежащих два: строка очереди говорит про
# ролик, подпись участника — про человека. Но живут они рядом и меняются
# вместе.
#
# Почему готовый ролик ещё не на сервере, называет сервер, и у каждой
# причины свои слова. Пока слова были одни, человек читал «ждёт места на
# сервере» рядом с десятью свободными гигабайтами на полосе комнаты.
_ITEM_WORDS = {
    protocol.ITEM_WAITING: "ждёт очереди",
    protocol.ITEM_PREPARING: "готовится",
    protocol.ITEM_NO_SPACE: "ждёт места на сервере",
    protocol.ITEM_NO_SLOT: "загрузится, когда досмотрят текущий",
    protocol.ITEM_WAITS_TURN: "загрузится после ролика впереди",
    protocol.ITEM_UPLOADING: "загружается",
    protocol.ITEM_READY: "готов",
    protocol.ITEM_FAILED: "не удалось",
}

_MEMBER_WORDS = {
    protocol.ITEM_PREPARING: "готовит файл",
    protocol.ITEM_NO_SPACE: "ждёт места на сервере",
    protocol.ITEM_NO_SLOT: "ждёт, пока досмотрят текущий",
    protocol.ITEM_WAITS_TURN: "ждёт, пока загрузится ролик впереди",
    protocol.ITEM_UPLOADING: "отправляет файл",
}

# Состояния, у которых доля имеет смысл: только у них идёт работа с
# процентами. У «ждёт очереди» процентов нет и быть не может.
_STATES_WITH_SHARE = frozenset({protocol.ITEM_PREPARING, protocol.ITEM_UPLOADING})

# Что с сервером в списке — словами. Разница не в вежливости: молчащую
# машину ждут, а снятый сервер ставят заново, и человек должен знать,
# который из двух случаев у него.
# Сервера ещё нет: одни слова на предупреждение и на пустую страницу.
# Разметка отправляла человека в «Настройки», где поля адреса давно нет.
NO_SERVER_WORDS = (
    "Сервера комнат ещё нет — добавьте его в разделе «Серверы»: "
    "по ссылке-приглашению или установкой в один клик."
)

# Каким тоном показать состояние участника: решение здесь, разметка лишь
# красит. Сравнение с protocol.DOWNLOAD_* в QML пережило бы переименование
# константы молча.
_MEMBER_TONES = {
    protocol.DOWNLOAD_FAILED: "warning",
    protocol.DOWNLOAD_READY: "success",
    protocol.DOWNLOAD_PLAYABLE: "success",
}

_SERVER_WORDS = {
    server_load.SILENT: "сервер не отвечает",
    server_load.GONE: (
        "сервера комнат на этой машине нет: поставьте заново или уберите из списка"
    ),
}

# Версия сервера разошлась с версией приложения. Сторона расхождения в
# совете ничего не меняет: сервер приезжает в комплекте приложения, и
# переустановка приводит его ровно к той версии, которая нужна этой
# сборке. «Сервер старее» было неправдой в одну из двух сторон и звало
# откатить машину, на которой у кого-то работает приложение свежее.
_VERSION_WORDS = {
    True: (
        "версия сервера не совпадает с приложением: откройте раздел "
        "«Серверы» и нажмите «Обновить» — адрес и имя сохранятся"
    ),
    False: (
        "версия сервера не совпадает с приложением: попросите хозяина "
        "переустановить его"
    ),
}


def _version_words(entry: Any | None) -> str:
    """Совет при расхождении версий: свой сервер человек ставит сам.

    Одни слова на оба экрана — карточку сервера и отказ комнаты. Копий
    было две, и они уже говорили по-разному об одном и том же.
    """
    return _VERSION_WORDS[bool(entry is not None and entry.mine)]


def _as_sentence(words: str) -> str:
    """Те же слова отдельным сообщением.

    На карточке они идут строкой в ряду таких же и начинаются со строчной,
    в уведомлении стоят сами по себе. Второй копии для этого заводить
    нельзя: разойдутся — и человек получит два разных совета об одном.
    """
    return words[:1].upper() + words[1:]

# Как часто перепроверять ожидание. Зависший участник новых сообщений не
# шлёт, и заметить его можно только по часам. Таймер работает, лишь пока
# комната кого-то ждёт.
WAIT_WATCH_INTERVAL_MS = 2000

# Discovery — лёгкий публичный health-запрос. 30 секунд достаточно, чтобы
# список жил без действий человека, и не превращает каждый открытый клиент
# в заметную нагрузку на VPS. Ручное обновление остаётся мгновенным.
ROOM_DISCOVERY_INTERVAL_MS = 30_000

# Двадцать различимых цветов для отдельных файлов на полосе хранилища.
# Порядок перемешивается один раз на запуск, а назначение закрепляется за
# файлом: обновление раз в тридцать секунд не должно перекрашивать всё под
# глазами. После двадцатого цвета пул используется повторно.
STORAGE_COLORS = (
    "#42A5F5", "#26C6DA", "#26A69A", "#66BB6A", "#9CCC65",
    "#D4E157", "#FFCA28", "#FFA726", "#FF7043", "#EF5350",
    "#EC407A", "#AB47BC", "#7E57C2", "#5C6BC0", "#29B6F6",
    "#8D6E63", "#78909C", "#D81B60", "#00ACC1", "#7CB342",
)
STORAGE_OTHER_COLOR = "#6B7280"
STORAGE_UNAVAILABLE_COLOR = "#374151"


@dataclass(frozen=True, slots=True)
class _ServerSpace:
    free: int
    total: int
    room_share: int
    room_limit: int
    room_known: bool = False
    room_used: int = 0
    room_available: int = 0
    items: tuple[dict[str, Any], ...] = ()



def _server_of(entry: Any) -> server_list.Server:
    """Запись настроек — в сервер. Всё, что сервер знает о себе (шифруется
    ли связь, свой ли сертификат), спрашивают у него, а не пересчитывают
    строкой в контроллере."""
    return server_list.Server(url=entry.url, name=entry.name, fingerprint=entry.fingerprint)


class WatchController(PlaybackController):
    """Совместный просмотр для интерфейса."""


    connectionChanged = Signal()
    roomChanged = Signal()
    membersChanged = Signal()
    publishingChanged = Signal()
    queueChanged = Signal()
    declineChanged = Signal()
    retryChanged = Signal()
    serversChanged = Signal()
    diagnosticsChanged = Signal()
    diagnosticsRevoked = Signal(str)
    diagnosticSendRequested = Signal()
    diagnosticReportDelivered = Signal(str)
    diagnosticReportSaved = Signal(str, bool)
    diagnosticSendStatusChanged = Signal()
    roomsChanged = Signal()
    folderOrderChanged = Signal()
    # Перенос файла кончился: свой ролик уехал на сервер или чужой скачался
    # к нам. Этого человек ждёт молча и обычно занят чем-то другим —
    # показать такое в окне, которого не видно, значит не показать вовсе.
    # Куда показывать, решает разметка: только она знает, видно ли окно.
    transferNotice = Signal(str, str, str)   # заголовок, подробность, вид
    # Свои сигналы, а не унаследованные: свойство обязано указывать на сигнал
    # своего класса, иначе QML роняет процесс при разборе контроллера.
    driftChanged = Signal()
    nowPlayingChanged = Signal()
    roomRunningChanged = Signal()
    withoutClipChanged = Signal()
    browserPlayerUrlChanged = Signal()

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService,
        boot: BootstrapResult,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(settings, cookies, boot, parent, remote_sources=True)
        # «Комната идёт» зависит и от своего плеера, и от решения сервера.
        self.playbackChanged.connect(self.roomRunningChanged)
        self.playbackChanged.connect(self.browserPlayerUrlChanged)
        # Управлять по часам комнаты можно, пока свой плеер не готов, а
        # ролик в комнате есть: зависит и от плеера, и от ролика.
        self.playbackChanged.connect(self.withoutClipChanged)
        self.sourceChanged.connect(self.withoutClipChanged)

        self._room = RoomClient(self)
        self._room_motion = RoomMotionProducer(self._room.submit_analytics_interval, gap=self._room_motion_gap)
        self._room_motion_load: tuple[tuple[Any, ...], int, tuple[str, str, str, int, int], str] | None = None
        self._analytics_consent_key: tuple[Any, ...] | None = None
        self._room_summary_receipt: tuple[Any, ...] | None = None
        self._room_motion_gap_at = 0.0
        self._room.analyticsChanged.connect(self._on_room_analytics)
        self._room.credentialsChanged.connect(self.diagnosticsChanged)
        self._room.connectionChanged.connect(self.diagnosticsChanged)
        self._room.roomChanged.connect(self.diagnosticsChanged)
        self.serversChanged.connect(self.diagnosticsChanged)
        self.diagnosticReportDelivered.connect(self._on_diagnostic_report_delivered)
        self.diagnosticReportSaved.connect(self._on_diagnostic_report_saved)
        self._manual_diagnostic_id = ""
        self._diagnostic_send_status = ""
        self._session: WatchSession | None = None
        self._sleeping = False
        self._copy_scope = 1
        self._uploads = UploadQueue(
            self._room,
            getattr(boot, "ffmpeg_path", None),
            getattr(boot, "ffprobe_path", None),
            self._subtitles.subtitles_of,
            self._subtitles.audio_of,
            self,
        )
        self._uploads.hardware_of = lambda: self._settings.video.hardware_acceleration
        self._deferred_upload_source: tuple[str, str] | None = None
        self._uploads.allow_1440p_of = lambda: self._settings.watch.allow_1440p
        self._uploads.copy_scope_of = lambda: self._copy_scope
        self._copy.height_of = lambda: 1440 if self._settings.watch.allow_1440p else 1080

        # Ролик, от загрузки которого участник отказался. Пока он здесь,
        # комната участника не ждёт, а он видит кнопку вернуться.
        self._declined_url = ""

        # Ролик, который скачать не удалось, и текст отказа. Ссылку не
        # вставить заново — она уже стоит в очереди комнаты, и второй такой
        # же ролик качали бы все. Значит, повтор обязан быть отдельным
        # действием, которое в комнату ничего не добавляет.
        self._failed_url = ""
        self._failed_text = ""

        # Повтор при уже идущем просмотре: комната нас не ждёт, и доклад
        # «качаю» вернул бы её в ожидание — с запертой у хозяина паузой.
        self._catching_up = False

        self._members: list[dict[str, Any]] = []
        # Кого ждём. Правило живёт отдельно от контроллера: оно проверяется
        # тестами без Qt и без сети.
        self._waiting = WaitList()
        self._wait_watch = QTimer(self)
        self._wait_watch.setInterval(WAIT_WATCH_INTERVAL_MS)
        self._wait_watch.timeout.connect(self._refresh_waiting)
        # Ожидание пересчитывали без связи: часы зависаний надо пустить
        # заново, когда связь вернётся.
        self._waited_offline = False
        self._queue: list[dict[str, Any]] = []
        self._drift = 0.0
        self._status = "не подключено"

        # Доклад о своей загрузке: реже раза в секунду и по сдвигу доли —
        # качают все одновременно, а каждый доклад это кадр всей комнате.
        self._reported_share = -2.0
        # Что и когда докладывали в последний раз.
        self._reported_state = ""
        # Что хотели доложить в последний раз, даже если связи не было:
        # после обрыва это повторяется новому соединению.
        self._wanted_state = ""
        self._reported_intent = -1
        self._reported_at = 0.0
        self._report_gate = QTimer(self)
        self._report_gate.setSingleShot(True)
        self._report_gate.setInterval(DOWNLOAD_REPORT_INTERVAL_MS)

        self._room.connectionChanged.connect(self._on_connection)
        self._room.roomChanged.connect(self._on_room_changed)
        self._room.membersChanged.connect(self._on_members)
        self._room.peersStateReceived.connect(self._on_peers_state)
        self._room.queueChanged.connect(self._on_queue)
        self._room.failed.connect(self._on_room_error)
        self._room.handoffRestored.connect(self._on_handoff_restored)
        self._room.handoffFailed.connect(self._on_handoff_failed)
        self._handoff_saved = False
        self._handoff_in_progress = False
        self._handoff_ticket: dict[str, str] | None = None
        self._handoff_recovery_active = False
        self._handoff_generation = 0
        self._handoff_restore_revision = -1
        self._handoff_restore_identity: dict[str, str] | None = None
        self._handoff_file = handoff.HandoffFile(self)
        self._handoff_file.loaded.connect(self._on_handoff_loaded)
        self._handoff_file.written.connect(self._on_handoff_written)

        # Место, нагрузка и открытые комнаты всех сохранённых серверов.
        # Discovery обновляется раз в 30 с и вручную; квота дополнительно
        # спрашивается сразу после отправки своего ролика, потому что место
        # тогда меняется на целый файл.
        self._load = ServerLoad(self)
        self._load.updated.connect(self._on_server_load)
        self._load.roomsKnown.connect(self._on_public_rooms)
        self._load.spaceKnown.connect(self._on_server_space)
        self._load.unreachable.connect(self._on_server_silent)
        self._server_load: dict[str, tuple[int, int]] = {}
        self._public_rooms: dict[str, tuple[dict[str, Any], ...]] = {}
        # Свободно, всего, доля комнаты и заданный предел — в байтах,
        # по ответу сервера. Считает их он, приложение только показывает.
        self._server_space: dict[str, _ServerSpace] = {}
        # Отдельный генератор не сдвигает глобальный random-state приложения:
        # цвета интерфейса не должны влиять на поведение других подсистем.
        self._storage_random = random.Random()
        self._storage_palette = list(STORAGE_COLORS)
        self._storage_random.shuffle(self._storage_palette)
        self._storage_item_colors: dict[str, str] = {}
        # Почему сервер не ответил в последний раз. Пусто — ответил или
        # ещё не спрашивали.
        self._server_state: dict[str, str] = {}
        # Сервер, у которого мы прямо сейчас спрашиваем, почему нет связи.
        self._explaining = ""
        # Приложение закрывается: место серверов больше никому не покажут.
        self._closing = False

        self._room_discovery = QTimer(self)
        self._room_discovery.setInterval(ROOM_DISCOVERY_INTERVAL_MS)
        self._room_discovery.timeout.connect(self.refreshServerLoad)
        self._sync_room_discovery(immediate=True)

        self._uploads.changed.connect(self.publishingChanged)
        self._uploads.notice.connect(self.notice)
        self._uploads.published.connect(self._on_published)
        self._uploads.failed.connect(self._on_upload_failed)
        self.serversChanged.connect(self.refreshAnalyticsConsent)
        self.refreshAnalyticsConsent()

    # ------------------------------------------------------------ состояние

    @Property(bool, notify=connectionChanged)
    def connected(self) -> bool:
        return self._room.connected

    @Property(str, notify=connectionChanged)
    def status(self) -> str:
        return self._status

    @Property(str, notify=roomChanged)
    def roomCode(self) -> str:
        return self._room.room_code

    @Property(bool, notify=roomChanged)
    def inRoom(self) -> bool:
        return self._room.in_room

    @Property(bool, notify=roomChanged)
    def roomReserved(self) -> bool:
        return self._room.room_reserved

    @Property(bool, notify=roomChanged)
    def isHost(self) -> bool:
        return self._room.is_host

    @Property(str, constant=True)
    def noServerWords(self) -> str:
        return NO_SERVER_WORDS

    @Property("QVariantList", notify=membersChanged)
    def members(self) -> list[dict[str, Any]]:
        """Участники комнаты с подписью о том, чем каждый занят."""
        return [
            {
                **member,
                "statusText": self._member_status(member),
                "statusTone": _MEMBER_TONES.get(str(member.get("download") or ""), "muted"),
            }
            for member in self._members
        ]

    def _member_status(self, member: dict[str, Any]) -> str:
        """Чем человек занят прямо сейчас — словами.

        Слова собирала разметка, и «скачивает» доставалось всем, кто ещё
        не начал. А не начать можно по единственной причине: качать
        нечего — хозяин ещё пережимает файл у себя, и на сервере его нет.
        Человек читал «скачивает» про себя и про соседа, глядя на полосу
        «Подготовка видео на этом компьютере · 40 %».
        """
        state = str(member.get("download") or protocol.DOWNLOAD_IDLE)
        share = float(member.get("downloadShare", -1.0))

        if state == protocol.DOWNLOAD_READY:
            return "готов смотреть"
        if state == protocol.DOWNLOAD_PLAYABLE:
            # Окно на диске, остальное докачивается фоном — человек уже
            # смотрит. «Ещё не качает» про него держалось весь фильм.
            if share < 0:
                return "готов смотреть · докачивает"
            return f"готов смотреть · докачивает, {round(share * 100)} %"
        if state == protocol.DOWNLOAD_FAILED:
            return "не смог скачать — его не ждём"
        if state == protocol.DOWNLOAD_RUNNING:
            if share < 0:
                return "скачивает"
            return f"скачивает · {round(share * 100)} %"

        # Дальше — «ещё не начинал». Почему именно, видно по очереди:
        # свой файл человек готовит у себя, и это не загрузка.
        own = self._item_being_made(str(member.get("id") or ""))
        if own is not None:
            return self._making_text(own)
        if not self._clip_ready():
            return "ждёт ролик"
        return "ещё не качает"

    def _item_being_made(self, peer_id: str) -> dict[str, Any] | None:
        """Ролик, который этот человек прямо сейчас готовит для комнаты."""
        if not peer_id:
            return None
        for item in self._queue:
            if item.get("owner") == peer_id and item.get("state") in _MAKING_STATES:
                return item
        return None

    def _making_text(self, item: dict[str, Any]) -> str:
        """Подпись владельцу готовящегося ролика — та же для него и для всех."""
        state = str(item.get("state") or "")
        word = _MEMBER_WORDS.get(state, "готовит файл")
        return word + self._share_text(item)

    def _share_text(self, item: dict[str, Any]) -> str:
        """Проценты к подписи — там, где они есть и что-то значат.

        Про свой ролик мы знаем точнее сервера: доклад комнате нарочно
        редкий, и строка отставала от полосы над ней на целых пять
        процентов.
        """
        if str(item.get("state") or "") not in _STATES_WITH_SHARE:
            return ""
        share = (
            self._uploads.progress
            if item.get("id") and item.get("id") == self._uploads.active_id
            else float(item.get("progress", -1.0))
        )
        return f" · {round(share * 100)} %" if share >= 0 else ""

    @Property(int, notify=membersChanged)
    def memberCount(self) -> int:
        return len(self._members)

    @Property(str, notify=browserPlayerUrlChanged)
    def browserPlayerUrl(self) -> str:
        """Защищённая loopback-страница ролика для BrowserView Steam."""
        return str(getattr(self._player, "page_url", "") or "")

    @Property(int, notify=browserPlayerUrlChanged)
    def fullscreenExitRevision(self) -> int:
        """Номер принятого жеста выхода из BrowserView для Decky."""
        return int(getattr(self._player, "fullscreen_exit_revision", 0))

    # ------------------------------------------------- ждём всех перед стартом

    def _awaited(self) -> list[dict[str, Any]]:
        """Кого ещё ждём — со слов сервера (`WaitList`).

        Пока в комнате ничего не включено, не ждут никого: ждать можно
        только тех, кто качает нынешний ролик. Иначе «Начать не
        дожидаясь» предлагалось на пустом экране — начинать было нечего,
        и кнопка не делала ничего.
        """
        if not self._clip_ready():
            return []
        return self._waiting.awaited

    def _refresh_waiting(self) -> None:
        """Пересчитать ожидание; у хозяина — отпустить вставших.

        Ждёт барьер сервера, поэтому «больше не ждём» — это «не ждать»,
        сказанное серверу. Пока приложение переставало ждать молча, у
        хозяина пропадали и строка ожидания, и кнопка «Начать не
        дожидаясь», а сервер ждал дальше: «Играть» не запускало ничего.
        Сказать может только хозяин; остальные видят ответ сервера.

        Без связи зависаний не считаем и никого не отпускаем: «не ждать»
        не дошло бы до сервера, человеку уже сказали бы «больше не ждём»,
        и повторить было бы нечем. Застывшие без связи доли выглядели бы
        вставшими у всех, кто качает, поэтому по возвращении отсчёт
        идёт заново.
        """
        online = self._room.connected
        if online and self._waited_offline:
            self._waiting.restart_clocks(time.monotonic())
        self._waited_offline = not online
        self._waiting.update(
            self._members, time.monotonic(), clip_ready=self._clip_ready(),
            me=self._room.peer_id, counting=online,
            barrier=self._session.anchor.intent if self._session is not None else 0,
        )
        if (
            online and self._room.is_host and self._session is not None
            and self._waiting.release_due
            # Отпущенными считаем, только если «не ждать» ушло: между
            # приветствием и комнатой клиент его не шлёт вовсе.
            and self._room.buffer_override(self._session.anchor.intent)
        ):
            for name in self._waiting.release():
                self.notice.emit(
                    f"Больше не ждём {name}: загрузка стоит на месте", "warning"
                )
            log.info("Комната перестала ждать участников: загрузка стоит")
        if self._waiting.awaited:
            self._wait_watch.start()
        else:
            self._wait_watch.stop()
        self.membersChanged.emit()

    @Property(bool, notify=membersChanged)
    def canStartAnyway(self) -> bool:
        """Право продолжить решает сервер, в том числе при спящем хозяине."""
        return (
            self._room.connected and self._room.in_room and self._clip_ready()
            and any(member.get("id") == self._room.peer_id and member.get("canStartAnyway")
                    for member in self._members)
        )

    @Slot(result=bool)
    def startAnyway(self) -> bool:
        """Продолжить без ожидания одной серверной операцией, сохранив комнату."""
        if not self.canStartAnyway or self._session is None:
            self.notice.emit("Сейчас нельзя продолжить без ожидания", "warning")
            return False
        # Сервер исключает отстающих и назначает общий старт атомарно.
        # Отдельный PLAY мог бы опоздать к новой паузе или перемотке.
        return self._room.buffer_override(self._session.anchor.intent, start=True)

    @Property("QVariantList", notify=membersChanged)
    def waitingNames(self) -> list[str]:
        return [str(member.get("name") or protocol.DEFAULT_NAME) for member in self._awaited()]

    @Property(bool, notify=membersChanged)
    def everyoneReady(self) -> bool:
        return not self._awaited()

    @Property(bool, notify=roomRunningChanged)
    def roomRunning(self) -> bool:
        """Комната идёт или запустится сама — кнопка тогда «Пауза».

        Пока комната ждёт окон после перемотки, свой плеер стоит, но
        остановить надо не его, а назначенный сервером запуск.
        """
        if self._session is None:
            return bool(self.playing)
        if self._player is None or not self._player.ready_to_play:
            # Своего плеера нет — комната идёт по своим часам.
            return self._session.room_running
        return bool(self.playing) or self._session.start_armed

    def _steer_by_room(self) -> bool:
        """Ролик в комнате есть, а своего готового плеера нет — управляем по её часам.

        Не важно почему: не скачалось, отказались или ещё качается.
        Раньше годились только первые два, и хозяин, чья копия качалась
        заново или просто медленнее, не мог ни запустить, ни остановить
        комнату, где у остальных всё готово.
        """
        return (
            self._session is not None
            and self._clip_ready()
            and (self._player is None or not self._player.ready_to_play)
        )

    @Property(bool, notify=withoutClipChanged)
    def controlWithoutClip(self) -> bool:
        """Управлять комнатой можно и без своего плеера — по её часам."""
        return self._steer_by_room()

    @Property(str, notify=membersChanged)
    def waitText(self) -> str:
        """Кого ждём и сколько примерно. Считаем по самому отстающему."""
        names = [str(member.get("name") or protocol.DEFAULT_NAME) for member in self._awaited()]
        if not names:
            return ""
        if len(names) == 1:
            who = f"Ждём {names[0]}"
        elif len(names) <= 3:
            who = "Ждём " + ", ".join(names)
        else:
            who = f"Ждём участников: {len(names)}"

        slowest = min(
            (float(member.get("downloadShare") or 0.0) for member in self._awaited()),
            default=-1.0,
        )
        if slowest < 0:
            return who
        return f"{who} · скачано {round(slowest * 100)} %"

    @Property(bool, notify=membersChanged)
    def canControl(self) -> bool:
        """Можно ли нам управлять просмотром комнаты.

        Управление — это старт, стоп и перемотка: всё, что двигает
        просмотр всем сразу. Хозяину всегда, остальным — по галочке от
        него.
        """
        if self._room.is_host:
            return True
        mine = self._room.peer_id
        return any(
            member.get("id") == mine and member.get("canControl") for member in self._members
        )

    @Slot(str, bool)
    def grantControl(self, peer_id: str, allowed: bool) -> None:
        """Выдать или отобрать право управлять просмотром. Только хозяин."""
        if not self._room.is_host or not self._room.connected:
            return
        self._room.set_control_right(peer_id, allowed)

    @Property(int, constant=True)
    def maxMembers(self) -> int:
        return protocol.MAX_ROOM_MEMBERS

    @Property(bool, notify=publishingChanged)
    def publishing(self) -> bool:
        return self._uploads.busy

    @Property(float, notify=publishingChanged)
    def publishingProgress(self) -> float:
        return self._uploads.progress

    @Property(str, notify=publishingChanged)
    def publishingStage(self) -> str:
        return self._uploads.stage

    @Property(str, notify=publishingChanged)
    def publishingItemId(self) -> str:
        """Чью строку очереди рисовать по своим числам, а не по серверным.

        Доклад комнате нарочно редкий — раз в секунду и только на пять
        процентов сдвига, — иначе полсотни кадров в минуту от каждого
        участника. Себе же можно показать точную долю: строка отставала
        от полосы над ней и выглядела застрявшей.
        """
        return self._uploads.active_id

    @Property("QVariantList", notify=queueChanged)
    def queue(self) -> list[dict[str, Any]]:
        """Очередь комнаты с готовой подписью к каждой строке."""
        return [
            {
                **item,
                "detailText": self._item_detail(item),
                "isLink": item.get("kind") != protocol.ITEM_PERSONAL,
            }
            for item in self._queue
        ]

    def _item_detail(self, item: dict[str, Any]) -> str:
        """Подпись строки очереди: чей ролик и что с ним происходит."""
        who = "вы" if item.get("mine") else str(item.get("ownerName") or protocol.DEFAULT_NAME)
        state = str(item.get("state") or "")
        what = _ITEM_WORDS.get(state, state)
        return f"{who} · {what}{self._share_text(item)}"

    @Property(int, notify=queueChanged)
    def queueCount(self) -> int:
        return len(self._queue)

    @Property(bool, notify=queueChanged)
    def hasNext(self) -> bool:
        """Есть ли готовый ролик, который можно включить прямо сейчас."""
        return any(item.get("state") == protocol.ITEM_READY for item in self._queue)

    @Property(bool, notify=nowPlayingChanged)
    def nowPlaying(self) -> bool:
        """Выбран ли сейчас ролик комнаты.

        Первый готовый ролик сервер выбирает сам, чтобы участники сразу
        начали скачивание. Хозяин всё равно отдельно нажимает «Играть»;
        здесь решается лишь, есть ли текущий ролик перед «Следующим».
        """
        return self._clip_ready()

    def _clip_ready(self) -> bool:
        """Есть ли что качать: ролик комнаты уже лежит на сервере.

        Одно место на три вопроса — что написано у участника, кого ждём и
        можно ли переходить к следующему. Пока владелец пережимает файл у
        себя, источника у комнаты нет: качать нечего никому.
        """
        return bool(self._session is not None and self._session.source_url)

    @Property(str, notify=driftChanged)
    def driftText(self) -> str:
        """Расхождение с комнатой — про ролик, который смотрят.

        Нет ролика — нет и строки: «Что смотрим» держит место и без него,
        и под «Пока ничего не смотрим» оставалось расхождение убранного.
        """
        session = self._session
        if session is None or not self._clip_ready() or not session.anchor.known:
            return ""
        if abs(self._drift) < 0.1:
            return "в ногу с комнатой"
        return f"расхождение {format_seconds(self._drift, signed=True)}"

    @Property(str, notify=roomChanged)
    def lastRoomCode(self) -> str:
        return self._settings.watch.last_room_code

    # ------------------------------------------------------------ серверы

    def _server_entry(self, server_id: str) -> Any:
        """Запись списка по её номеру. Нет такой — ``None``."""
        return next(
            (item for item in self._settings.watch.servers if item.id == server_id),
            None,
        )

    def _current_server(self) -> Any:
        """Выбранный сервер или ``None``. Список пуст — смотреть негде."""
        watch = self._settings.watch
        for entry in watch.servers:
            if entry.id == watch.current_server:
                return entry
        return watch.servers[0] if watch.servers else None

    @Property("QVariantList", notify=serversChanged)
    def servers(self) -> list[dict[str, Any]]:
        """Список для главного меню: имя, адрес и чем этот сервер особенный."""
        chosen = self._current_server()
        return [
            {
                "id": entry.id,
                "name": entry.name or server_list.name_from_url(entry.url),
                "url": entry.url,
                # Узел отдельно от адреса: снятие идёт по SSH на ту же
                # машину, и спрашивать её адрес у человека незачем.
                "host": server_list.host_of(entry.url),
                # Что с сервером — готовой строкой. Разметка её показывает,
                # а не собирает: собранная в двух местах, она разъедется.
                "stateText": self._server_state_text(entry.id),
                "stateBad": entry.id in self._server_state,
                # Старый протокол нельзя использовать для комнат, но свой
                # VPS нельзя прятать вместе с ним: иначе обновить сервер до
                # нынешнего протокола уже неоткуда.
                "protocolMismatch": (
                    self._server_state.get(entry.id) == server_load.MISMATCH
                ),
                "needsUpdate": (
                    entry.mine
                    and self._server_state.get(entry.id) == server_load.MISMATCH
                ),
                # Место на сервере: по нему выбирают размер комнаты.
                "freeText": self._space_text(entry.id),
                # Подробности только текущей комнаты. На остальных
                # серверах никакой условной «чужой комнаты» не рисуем.
                "storage": self._storage_of(entry.id),
                # Нынешний предел числом — им заполняется поле в настройках
                # сервера. −1 значит «сервер ещё не ответил».
                "roomLimitMb": self._room_limit_mb(entry.id),
                "mine": entry.mine,
                "diagnosticsConsent": entry.diagnostics_consent,
                "analyticsConsent": self._bound_analytics_consent(entry),
                "analyticsPseudonym": entry.analytics_pseudonym,
                "diagnosticsSelected": (
                    entry.id == self._settings.watch.diagnostics_server
                ),
                # Открытая связь бывает: сервер по IP без сертификата. Врать
                # про это нельзя — человек должен видеть, что его видно.
                "secure": _server_of(entry).secure,
                "current": chosen is not None and entry.id == chosen.id,
            }
            for entry in self._settings.watch.servers
        ]

    @staticmethod
    def _bound_analytics_consent(entry: ServerEntry | None) -> bool:
        return bool(entry is not None and entry.analytics_consent and _server_of(entry).secure
                    and entry.analytics_destination == handoff.server_binding(entry.url, entry.fingerprint))

    def _analytics_enabled(self) -> bool:
        entry = self._current_server()
        return bool(not self._closing and not self._sleeping and self._bound_analytics_consent(entry)
                    and entry.url == self._room.server_url
                    and server_list.clean_fingerprint(entry.fingerprint) == self._room.fingerprint
                    and self._settings.advanced.log_level in {"INFO", "DEBUG"})

    @Slot(str, bool)
    def setAnalyticsConsent(self, server_id: str, enabled: bool) -> None:
        enabled = enabled is True
        entry = self._server_entry(server_id)
        if entry is None or (enabled and not _server_of(entry).secure):
            return
        destination = handoff.server_binding(entry.url, entry.fingerprint)
        if enabled and entry.analytics_destination != destination:
            entry.analytics_pseudonym = ""
        entry.analytics_consent = enabled
        entry.analytics_destination = destination if enabled else ""
        if not enabled:
            entry.analytics_pseudonym = ""
        self._settings.request_save()
        self.refreshAnalyticsConsent()
        self.serversChanged.emit()

    @Slot(str, str)
    def setAnalyticsPseudonym(self, server_id: str, text: str) -> None:
        entry = self._server_entry(server_id)
        text = text.strip()
        if (not self._bound_analytics_consent(entry) or len(text) > 64
                or (text and not text.isprintable())):
            return
        if entry.analytics_pseudonym == text:
            return
        entry.analytics_pseudonym = text
        self._settings.request_save()
        self.refreshAnalyticsConsent()
        self.serversChanged.emit()

    @Slot()
    def refreshAnalyticsConsent(self) -> None:
        entry = self._current_server()
        enabled = self._analytics_enabled()
        pseudonym = entry.analytics_pseudonym if enabled and entry is not None else ""
        key = (entry.id, entry.url, entry.fingerprint, enabled, pseudonym) if entry is not None else (False,)
        if key == self._analytics_consent_key:
            return
        # Cut adjacency before the HTTP owner can change consent or destination.
        self._room_motion.boundary("consent", discard=True)
        self._analytics_consent_key = key
        self._room.set_analytics_consent(enabled, pseudonym)

    @Slot()
    def sync_player_logging(self) -> None:
        super().sync_player_logging()
        self.refreshAnalyticsConsent()

    def diagnostic_destination(self) -> diagnostics.Destination | None:
        """Снимок адресата и живого токена: вызывать только в потоке Qt."""
        entry = self._server_entry(self._settings.watch.diagnostics_server)
        if entry is None:
            return None
        same_server = self._room.server_url == entry.url
        return diagnostics.Destination(
            entry.id, entry.url, entry.fingerprint,
            token=self._room.upload_token if same_server else "",
            consent=entry.diagnostics_consent,
            connected=same_server and self._room.connected,
            in_room=same_server and self._room.in_room,
            debug_logs=self._settings.advanced.diagnostic_logging,
        )

    @Slot(str)
    def selectDiagnosticServer(self, server_id: str) -> None:
        """Закрепить согласованный защищённый сервер независимо от комнаты."""
        entry = self._server_entry(server_id)
        if entry is None or not entry.diagnostics_consent or not _server_of(entry).secure:
            self.notice.emit("Сначала разрешите отчёты для защищённого сервера", "warning")
            return
        watch = self._settings.watch
        if watch.diagnostics_server == server_id:
            return
        previous = watch.diagnostics_server
        watch.diagnostics_server = server_id
        self._manual_diagnostic_id = ""
        self._diagnostic_send_status = ""
        self.diagnosticSendStatusChanged.emit()
        self._settings.request_save()
        log.info("Сервер диагностики выбран")
        self.serversChanged.emit()
        if previous:
            self.diagnosticsRevoked.emit(previous)

    @Property(str, notify=serversChanged)
    def diagnosticServerId(self) -> str:
        return self._settings.watch.diagnostics_server

    @Property(str, notify=serversChanged)
    def diagnosticServerName(self) -> str:
        entry = self._server_entry(self._settings.watch.diagnostics_server)
        return entry.name or entry.url if entry is not None else ""

    @Property(str, notify=diagnosticSendStatusChanged)
    def diagnosticSendStatus(self) -> str:
        return self._diagnostic_send_status

    @Slot()
    def sendDiagnosticNow(self) -> None:
        """Запросить один свежий снимок через общую очередь диагностики."""
        self.diagnosticSendRequested.emit()

    def diagnostic_submission(self, report_id: str) -> None:
        self._manual_diagnostic_id = report_id
        self._diagnostic_send_status = (
            "Собираю отчёт…" if report_id else "Не удалось сохранить отчёт"
        )
        self.diagnosticSendStatusChanged.emit()

    @Slot(str, bool)
    def _on_diagnostic_report_saved(self, report_id: str, saved: bool) -> None:
        if report_id == self._manual_diagnostic_id and report_id:
            self._diagnostic_send_status = (
                "Сохранено. Можно закрыть MDA; отправится при свободной сети."
                if saved else "Не удалось сохранить отчёт"
            )
            if not saved:
                self._manual_diagnostic_id = ""
            self.diagnosticSendStatusChanged.emit()

    @Slot(str)
    def _on_diagnostic_report_delivered(self, report_id: str) -> None:
        if report_id == self._manual_diagnostic_id and report_id:
            self._manual_diagnostic_id = ""
            self._diagnostic_send_status = "Отчёт отправлен"
            self.diagnosticSendStatusChanged.emit()

    @Slot()
    def clearDiagnosticServer(self) -> None:
        """Убрать адресат и отозвать его согласие вместе с очередью."""
        server_id = self._settings.watch.diagnostics_server
        if not server_id:
            return
        self._manual_diagnostic_id = ""
        self._diagnostic_send_status = ""
        self.diagnosticSendStatusChanged.emit()
        entry = self._server_entry(server_id)
        self._settings.watch.diagnostics_server = ""
        if entry is not None:
            entry.diagnostics_consent = False
        self._settings.request_save()
        log.info("Сервер диагностики удалён из выбора; согласие отозвано")
        self.serversChanged.emit()
        self.diagnosticsRevoked.emit(server_id)

    @Slot(str, bool)
    def setDiagnosticConsent(self, server_id: str, enabled: bool) -> None:
        entry = self._server_entry(server_id)
        if entry is None:
            return
        if enabled and not _server_of(entry).secure:
            self.notice.emit(
                "Отчёты можно отправлять только на сервер с шифрованием", "warning"
            )
            return
        if entry.diagnostics_consent == enabled:
            return
        entry.diagnostics_consent = enabled
        if not enabled and self._settings.watch.diagnostics_server == server_id:
            self._settings.watch.diagnostics_server = ""
            self._manual_diagnostic_id = ""
            self._diagnostic_send_status = ""
            self.diagnosticSendStatusChanged.emit()
        self._settings.request_save()
        self.serversChanged.emit()
        if not enabled:
            self.diagnosticsRevoked.emit(server_id)

    @Property(int, notify=serversChanged)
    def serverCount(self) -> int:
        """Количество сохранённых серверов для значка бокового меню."""
        return len(self._settings.watch.servers)

    @Property("QVariantList", notify=roomsChanged)
    def publicRooms(self) -> list[dict[str, Any]]:
        """Открытые комнаты всех сохранённых серверов, готовые для QML."""
        rows: list[dict[str, Any]] = []
        for server in self._settings.watch.servers:
            server_name = server.name or server_list.name_from_url(server.url)
            for room in self._public_rooms.get(server.id, ()):
                used = max(0, int(room.get("usedBytes", 0)))
                allocated = max(0, int(room.get("allocatedBytes", 0)))
                available = max(0, int(room.get("availableBytes", 0)))
                storage = (
                    f"занято {format_size(used)} из {format_size(allocated)} · "
                    f"доступно {format_size(available)}"
                    if allocated > 0
                    else "место ещё не рассчитано"
                )
                rows.append(
                    {
                        **room,
                        "key": f"{server.id}:{room.get('code', '')}",
                        "serverId": server.id,
                        "serverName": server_name,
                        "participantText": (
                            f"{int(room.get('participants', 0))} из "
                            f"{int(room.get('maxParticipants', protocol.MAX_ROOM_MEMBERS))}"
                        ),
                        "storageText": storage,
                        "full": int(room.get("participants", 0)) >= int(
                            room.get("maxParticipants", protocol.MAX_ROOM_MEMBERS)
                        ),
                    }
                )
        return rows

    @Property(int, notify=roomsChanged)
    def publicRoomCount(self) -> int:
        saved = {server.id for server in self._settings.watch.servers}
        return sum(
            len(rooms)
            for server_id, rooms in self._public_rooms.items()
            if server_id in saved
        )

    @Property(bool, notify=roomChanged)
    def roomPrivate(self) -> bool:
        if self._room.in_room:
            return self._room.room_private
        return self._settings.watch.room_private

    @Slot(bool)
    def setRoomPrivate(self, private: bool) -> None:
        """Задать режим следующей комнаты или изменить нынешнюю."""
        value = bool(private)
        if self._room.in_room:
            if not self._room.is_host:
                self.notice.emit("Приватность меняет только хозяин комнаты", "warning")
                return
            self._settings.watch.room_private = value
            self._settings.request_save()
            self._room.set_room_private(value)
            return
        if self._settings.watch.room_private == value:
            return
        self._settings.watch.room_private = value
        self._settings.request_save()
        self.roomChanged.emit()

    @Slot(str, str)
    def joinPublicRoom(self, server_id: str, code: str) -> None:
        """Одной кнопкой выбрать сервер и войти в открытую комнату."""
        if self._room.room_reserved:
            return
        self.selectServer(server_id)
        self.joinRoom(code)

    @Property("QVariantMap", notify=serversChanged)
    def serverStorage(self) -> dict[str, Any]:
        """Сегменты квоты текущей комнаты на выбранном сервере."""
        entry = self._current_server()
        return self._storage_of(entry.id if entry is not None else "")

    def _storage_of(self, server_id: str) -> dict[str, Any]:
        """Квота одной своей комнаты, без данных каких-либо соседей."""
        current = self._current_server()
        known = self._server_space.get(server_id)
        if (
            known is None
            or not known.room_known
            or known.room_share <= 0
            or not self._room.in_room
            or current is None
            or current.id != server_id
        ):
            return {
                "known": False,
                "totalText": "",
                "freeText": "",
                "items": [],
            }

        total = max(0, known.room_share)
        used = max(0, known.room_used)
        free = min(max(0, total - used), max(0, known.room_available))
        left = min(total, used)
        cursor = 0
        rows: list[dict[str, Any]] = []
        for item in known.items:
            size = min(left, max(0, int(item.get("bytes", 0))))
            if size <= 0:
                continue
            rows.append(
                {
                    **item,
                    "bytes": size,
                    "sizeText": format_size(size),
                    "start": cursor / total,
                    "share": size / total,
                }
            )
            cursor += size
            left -= size

        # Повреждённый остаток или файл прежней сборки тоже относится только
        # к этой комнате. Его размер показываем, не подменяя чужими данными.
        if left > 0:
            rows.append(
                {
                    "id": "unclassified",
                    "title": "Прочие данные этой комнаты",
                    "bytes": left,
                    "sizeText": format_size(left),
                    "start": cursor / total,
                    "share": left / total,
                    "mine": True,
                    "uploading": False,
                    "color": STORAGE_OTHER_COLOR,
                }
            )
            cursor += left

        unavailable = max(0, total - min(total, used) - free)
        if unavailable > 0:
            rows.append(
                {
                    "id": "unavailable",
                    "title": "Временно недоступно на сервере",
                    "bytes": unavailable,
                    "sizeText": format_size(unavailable),
                    "start": cursor / total,
                    "share": unavailable / total,
                    "mine": True,
                    "uploading": False,
                    "color": STORAGE_UNAVAILABLE_COLOR,
                }
            )

        return {
            "known": True,
            "totalText": f"Всего {format_size(total)}",
            "freeText": f"Доступно в комнате · {format_size(free)}",
            "freeShare": free / total,
            "items": rows,
        }

    @Property(str, notify=serversChanged)
    def serverUrl(self) -> str:
        entry = self._current_server()
        return entry.url if entry is not None else ""

    @Property(str, notify=serversChanged)
    def serverName(self) -> str:
        return self._server_title()

    def _server_title(self) -> str:
        """Имя выбранного сервера. Отдельно от свойства: внутри f-строки
        свойство Qt превращается в сам объект, а не в своё значение."""
        entry = self._current_server()
        if entry is None:
            return ""
        return entry.name or server_list.name_from_url(entry.url)

    @Property(str, notify=serversChanged)
    def serverLink(self) -> str:
        """Ссылка на выбранный сервер — её копируют и отдают друзьям.

        Кода комнаты в ней нет: сервер добавляют один раз, а комнату
        создают каждый вечер заново, и её код летит отдельно.
        """
        entry = self._current_server()
        if entry is None:
            return ""
        return server_list.invite(_server_of(entry))

    @Property(str, notify=serversChanged)
    def serverFingerprint(self) -> str:
        """Отпечаток сертификата. Пусто — сертификат обычный, доверенный."""
        entry = self._current_server()
        return entry.fingerprint if entry is not None else ""

    @Slot(str)
    def selectServer(self, server_id: str) -> None:
        """Переключиться на другой сервер.

        Из комнаты при этом выходим: тихая подмена сервера под ногами
        оставила бы на экране чужую комнату с чужими правами.
        """
        watch = self._settings.watch
        if server_id == watch.current_server:
            return
        if not any(entry.id == server_id for entry in watch.servers):
            return

        diagnostics.record_action("server.select")

        if self._room.room_reserved or self._room.connected:
            self.cancel_handoff()
            self._room.close()
            self._stop_session()
        watch.current_server = server_id
        self._settings.request_save()
        self.serversChanged.emit()
        self.roomChanged.emit()
        self.notice.emit(f"Сервер: {self._server_title()}", "info")

    @Slot(str, result=bool)
    def addServer(self, text: str) -> bool:
        """Добавить сервер по ссылке-приглашению или по адресу."""
        server = server_list.parse_invite(text)
        if server is None:
            self.notice.emit(
                "Это не похоже на ссылку сервера. Попросите хозяина прислать её "
                "кнопкой «Поделиться» из приложения",
                "warning",
            )
            return False

        watch = self._settings.watch
        for entry in watch.servers:
            if server_list.same_server(_server_of(entry), server):
                self.selectServer(entry.id)
                self.notice.emit("Этот сервер уже есть в списке", "info")
                return True

        watch.servers.append(_entry_of(server))
        watch.current_server = server.id
        self._settings.request_save()
        self._sync_room_discovery(immediate=True)
        self.serversChanged.emit()
        self.roomChanged.emit()
        self.notice.emit(f"Сервер добавлен: {self._server_title()}", "success")
        return True

    @Slot(str)
    def removeServer(self, server_id: str) -> None:
        watch = self._settings.watch
        remaining = [entry for entry in watch.servers if entry.id != server_id]
        if len(remaining) == len(watch.servers):
            return
        if server_id == watch.current_server:
            # close() нужен и до установления транспорта: RoomClient уже мог
            # поставить reconnect, хотя connected/in_room ещё оба False.
            self.cancel_handoff()
            self._room.close()
            self._stop_session()
        watch.servers = remaining
        if watch.diagnostics_server == server_id:
            watch.diagnostics_server = ""
        if watch.current_server == server_id:
            watch.current_server = remaining[0].id if remaining else ""
        self._load.cancel(server_id)
        self._settings.request_save()
        self.serversChanged.emit()
        self.diagnosticsRevoked.emit(server_id)
        if self._public_rooms.pop(server_id, None) is not None:
            self.roomsChanged.emit()
        self._sync_room_discovery(immediate=False)
        self.roomChanged.emit()

    @Slot()
    def refreshServerLoad(self) -> None:
        """Обновить discovery всех серверов и квоту текущей комнаты.

        Публичные комнаты нужны у каждого сохранённого сервера. Действующий
        bearer-токен добавляется только к выбранному и открывает подробности
        собственной комнаты; соседние комнаты при этом всё равно анонимны.
        """
        if self._closing or self._sleeping:
            return
        current = self._current_server()
        current_id = current.id if current is not None else ""
        room_code = self._room.room_code if self._room.in_room else ""
        token = self._room.upload_token if room_code else ""
        for entry in self._settings.watch.servers:
            self._load.check(
                entry.id,
                entry.url,
                entry.fingerprint,
                token if entry.id == current_id else "",
                room_code if entry.id == current_id else "",
            )

    def _sync_room_discovery(self, *, immediate: bool) -> None:
        """Запустить опрос ровно тогда, когда есть что опрашивать."""
        if self._sleeping:
            self._room_discovery.stop()
            return
        if self._settings.watch.servers:
            if not self._room_discovery.isActive():
                self._room_discovery.start()
            if immediate:
                QTimer.singleShot(0, self.refreshServerLoad)
        else:
            self._room_discovery.stop()

    def _on_public_rooms(
        self, server_id: str, rooms: list[dict[str, Any]]
    ) -> None:
        # Сервер могли удалить, пока его HTTP-ответ был в очереди сигнала Qt.
        # Такой снимок нельзя возвращать ни в список, ни в badge бокового меню.
        if not any(entry.id == server_id for entry in self._settings.watch.servers):
            self._public_rooms.pop(server_id, None)
            return
        snapshot = tuple(rooms)
        if self._public_rooms.get(server_id) == snapshot:
            return
        self._public_rooms[server_id] = snapshot
        self.roomsChanged.emit()

    def _server_state_text(self, server_id: str) -> str:
        """Что с сервером — одной готовой строкой для карточки.

        Пусто, пока сервер не спрашивали: пустая карточка честнее, чем
        «не отвечает» у сервера, которому ещё не задали вопрос.
        """
        verdict = self._server_state.get(server_id, "")
        if verdict == server_load.MISMATCH:
            return _version_words(self._server_entry(server_id))
        if verdict:
            return _SERVER_WORDS.get(verdict, _SERVER_WORDS[server_load.SILENT])
        known = self._server_load.get(server_id)
        if known is None:
            return ""
        people, rooms = known
        line = f"сейчас на сервере: {people} · комнат {rooms}"
        # Когда ниже есть подробная шкала текущей комнаты, её общий размер
        # написан под шкалой. Повторять здесь «на комнату …» незачем.
        tail = self._space_line(
            server_id, include_share=not self._storage_of(server_id)["known"]
        )
        return f"{line} · {tail}" if tail else line

    def _space_line(self, server_id: str, *, include_share: bool = True) -> str:
        """Место на сервере одной строкой — для карточки и для комнаты.

        Экрана два, строка одна: собранная дважды, она разъедется, а
        человек увидит на них разные числа об одном и том же сервере.
        """
        return " · ".join(
            part
            for part in (
                self._space_text(server_id),
                self._share_of_room_text(server_id) if include_share else "",
                self._room_limit_text(server_id),
            )
            if part
        )

    def _space_text(self, server_id: str) -> str:
        """Сколько на сервере свободно роликам — не сколько на диске.

        Диск тома делят с системой, журналами и файлом подкачки: на машине
        со свободными 3,48 ГБ роликам достаётся 2,05. Пока карточка писала
        диск, полтора гигабайта разницы человек видел как «место есть» —
        ровно до отказа при загрузке.
        """
        known = self._server_space.get(server_id)
        if known is None or known.total <= 0:
            return ""
        return f"свободно {format_size(known.free)} из {format_size(known.total)}"

    def _share_of_room_text(self, server_id: str) -> str:
        """Сколько достанется одной комнате при нынешнем их числе.

        Место делится поровну: одна комната берёт всё, две — пополам. Без
        этой строки хозяин видит общее место и удивляется отказу, когда
        комнат несколько.
        """
        known = self._server_space.get(server_id)
        if known is None or known.room_share <= 0:
            return ""
        return f"на комнату {format_size(known.room_share)}"

    def _room_limit_text(self, server_id: str) -> str:
        """Предел на один ролик, если хозяин задал его сам.

        Не задан — говорить нечего: сколько достанется, уже написано
        долей. «Комната без ограничения» было неправдой — предел есть
        всегда, его считает сервер.
        """
        known = self._server_space.get(server_id)
        if known is None or known.room_limit <= 0:
            return ""
        return f"на ролик не больше {format_size(known.room_limit)}"

    def _room_limit_mb(self, server_id: str) -> int:
        """Заданный хозяином предел на ролик в мегабайтах. −1 — не спрашивали."""
        known = self._server_space.get(server_id)
        if known is None:
            return -1
        return int(known.room_limit) // (1024 * 1024)

    def _on_server_space(
        self,
        server_id: str,
        requested_room: str,
        free: int,
        total: int,
        share: int,
        room_limit: int,
        room_known: bool,
        room_used: int,
        room_available: int,
        items: list[dict[str, Any]],
    ) -> None:
        current = self._current_server()
        current_room = self._room.room_code if self._room.in_room else ""
        stale_room = (
            current is not None
            and current.id == server_id
            and requested_room != current_room
            and bool(requested_room or current_room)
        )
        retry_current = (
            stale_room
            and bool(current_room)
            and current is not None
            and current.id == server_id
        )
        if stale_room:
            # Запрос ушёл из A, пока пользователь уже перешёл в B. Общие
            # числа сервера всё ещё годятся, но ни байт, ни название A не
            # должны на миг стать данными B.
            room_known = False
            room_used = 0
            room_available = 0
            items = []
        prefix = f"{server_id}:"
        active = {
            prefix + str(item.get("id") or "")
            for item in items
            if item.get("id")
        }
        self._storage_item_colors = {
            key: color
            for key, color in self._storage_item_colors.items()
            if not key.startswith(prefix) or key in active
        }
        decorated = tuple(
            {
                **item,
                "color": self._storage_color(
                    server_id, str(item.get("id") or "")
                ),
            }
            for item in items
            if item.get("id")
        )
        self._server_space[server_id] = _ServerSpace(
            max(0, int(free)),
            max(0, int(total)),
            max(0, int(share)),
            max(0, int(room_limit)),
            bool(room_known),
            max(0, int(room_used)),
            max(0, int(room_available)),
            decorated,
        )
        self.serversChanged.emit()
        if retry_current:
            # ServerLoad уже снял флаг busy перед сигналом. Поэтому новый
            # запрос B не потеряется вслед за пропущенным при переходе.
            self.refreshServerLoad()

    def _storage_color(self, server_id: str, item_id: str) -> str:
        """Случайный цвет из пула, стабильный до исчезновения файла."""
        key = f"{server_id}:{item_id}"
        known = self._storage_item_colors.get(key)
        if known:
            return known
        prefix = f"{server_id}:"
        occupied = {
            color
            for stored_key, color in self._storage_item_colors.items()
            if stored_key.startswith(prefix)
        }
        choices = [color for color in self._storage_palette if color not in occupied]
        color = self._storage_random.choice(choices or self._storage_palette)
        self._storage_item_colors[key] = color
        return color

    def _on_server_load(self, server_id: str, people: int, rooms: int) -> None:
        self._server_load[server_id] = (people, rooms)
        self._server_state.pop(server_id, None)
        if self._explaining == server_id:
            # Машина жива и отвечает: объяснять нечего, а несказанный
            # приговор нельзя оставлять висеть до следующего обрыва.
            self._explaining = ""
        self.serversChanged.emit()

    def _on_server_silent(
        self, server_id: str, requested_room: str, verdict: str
    ) -> None:
        current = self._current_server()
        current_room = self._room.room_code if self._room.in_room else ""
        stale_room = (
            current is not None
            and current.id == server_id
            and requested_room != current_room
            and bool(requested_room or current_room)
        )
        if stale_room:
            if current_room:
                self.refreshServerLoad()
            return
        self._server_load.pop(server_id, None)
        self._server_space.pop(server_id, None)
        self._server_state[server_id] = verdict
        if self._public_rooms.pop(server_id, None) is not None:
            self.roomsChanged.emit()
        self.serversChanged.emit()
        if self._explaining == server_id:
            self._explaining = ""
            # Про молчание уже сказано отказом связи — второй раз незачем.
            # А вот «сервера там нет» отказ связи знать не мог: это ответ
            # самой машины, и он меняет совет с «подождите» на «поставьте
            # заново».
            if verdict == server_load.GONE:
                self.notice.emit(_as_sentence(_SERVER_WORDS[verdict]), "error")

    @Slot(str)
    def disconnectFrom(self, server_id: str) -> None:
        """Отойти от сервера перед тем, как его снимать.

        Иначе служба умирает под ногами у живого соединения, и человек
        получает «нет связи с сервером комнат» ровно в ту секунду, когда
        сам это и затеял. Ошибка настоящая, но пугает зря.
        """
        entry = self._current_server()
        if entry is None or entry.id != server_id:
            return
        log.info("Отключаюсь от сервера перед его снятием")
        # Отменяет также первоначальное подключение и отложенный reconnect,
        # у которых ещё нет флагов connected/in_room.
        self.cancel_handoff()
        self._room.close()
        self._stop_session()
        self.roomChanged.emit()

    @Slot(str)
    def forgetInstalled(self, server_id: str) -> None:
        """Сервер снят с машины — значит, и в списке ему делать нечего.

        Отдельно от «Убрать»: там сервер остаётся жить на VPS и его можно
        добавить обратно ссылкой, здесь его больше нет.
        """
        self.removeServer(server_id)
        self.notice.emit("Сервер снят с VPS и убран из списка", "success")

    @Slot(str)
    def forgetServer(self, server_id: str) -> None:
        """Убрать свой сервер из списка, не трогая машину.

        Снятие идёт по SSH, и до сих пор это был единственный способ
        расстаться со своим сервером. Но машины может не быть вовсе: VPS
        не продлили, отдали под другое, сервер снесли руками мимо
        приложения — тогда запись оставалась в списке навсегда и не
        указывала уже ни на что.

        Ключ SSH этой машины остаётся в памяти приложения намеренно: он
        защищает от подмены при следующей установке, и стирать его
        заодно — значит снимать защиту тихо и не спросив.
        """
        self.removeServer(server_id)
        self.notice.emit(
            "Сервер убран из списка. На машине, если она жива, он остался работать",
            "info",
        )

    # Байты — «qint64»: слот, объявленный как int, 32-битный, и вызов из
    # QML превращает предел 4 ГБ в −294 967 296 (проверено запуском).
    @Slot(str, "qint64")  # type: ignore[arg-type]
    def serverConfigured(self, server_id: str, room_bytes: int) -> None:
        """Сервер принял новый размер комнаты.

        Спрашиваем его заново: на карточке написан прежний предел, и
        человек должен увидеть новый там же, где менял, а не после
        следующего опроса через четверть минуты.
        """
        entry = self._server_entry(server_id)
        if entry is not None:
            self._load.check(entry.id, entry.url, entry.fingerprint)
        size = format_size(room_bytes) if room_bytes else "без ограничения"
        self.notice.emit(f"Размер комнаты на сервере: {size}", "success")

    @Slot(str, str, str)
    def rememberInstalled(self, address: str, fingerprint: str, name: str) -> None:
        """Сервер, который приложение только что поставило само."""
        self.remember_server(address, fingerprint, name or DEFAULT_SERVER_NAME)

    @Slot(str, str, str, str)
    def rememberReinstalled(
        self, previous_id: str, address: str, fingerprint: str, name: str
    ) -> None:
        """Заменить именно обновлённый сервер, даже если сменился его порт.

        Очень старые службы ещё не хранили порт в нынешнем unit-файле.
        Установщик в таком случае вправе выбрать другой свободный порт, а
        сравнение только нового URL оставило бы в списке и старую запись.
        """
        self._remember_server(
            address,
            fingerprint,
            name or DEFAULT_SERVER_NAME,
            replacing=previous_id,
        )

    def remember_server(self, address: str, fingerprint: str, name: str) -> None:
        """Записать сервер, который приложение только что поставило само."""
        self._remember_server(address, fingerprint, name)

    def _remember_server(
        self, address: str, fingerprint: str, name: str, *, replacing: str = ""
    ) -> None:
        """Записать свой сервер и забыть приговор прежней установке."""
        server = server_list.Server(
            url=address, name=name, fingerprint=fingerprint, mine=True
        )
        watch = self._settings.watch
        removed = {
            entry.id
            for entry in watch.servers
            if entry.id == replacing
            or server_list.same_server(server_list.Server(url=entry.url), server)
        }
        watch.servers = [
            entry
            for entry in watch.servers
            if entry.id not in removed
        ]
        watch.servers.append(_entry_of(server))
        watch.current_server = server.id
        # При том же URL номер записи остаётся прежним. Без явной очистки
        # карточка ещё четверть минуты называла только что обновлённый
        # сервер несовместимым и снова предлагала обновление.
        for server_id in removed | {server.id}:
            self._load.cancel(server_id)
            self._server_load.pop(server_id, None)
            self._server_space.pop(server_id, None)
            self._server_state.pop(server_id, None)
            self._public_rooms.pop(server_id, None)
        if self._explaining in removed:
            self._explaining = ""
        if watch.diagnostics_server in removed:
            watch.diagnostics_server = ""
        self._settings.request_save()
        self._sync_room_discovery(immediate=True)
        self.serversChanged.emit()
        for server_id in removed:
            self.diagnosticsRevoked.emit(server_id)
        self.roomsChanged.emit()
        self.roomChanged.emit()

    # ------------------------------------------------------------ комната

    @Slot()
    def connectToServer(self) -> None:
        if self._closing:
            return
        # Через свойство Qt, а не через него же как атрибут: у Property
        # разметке видно значение, а коду — сам объект свойства.
        entry = self._current_server()
        address = entry.url.strip() if entry is not None else ""
        if not address:
            self.notice.emit(
                "Сначала выберите сервер в меню слева: свой или чей-то по ссылке",
                "warning",
            )
            return

        self._status = "на связи" if self._room.connected else "подключение..."
        self.connectionChanged.emit()
        self._room.open(
            address,
            self._settings.watch.resolved_name(),
            entry.fingerprint if entry is not None else "",
        )

    @Slot(result=bool)
    def createRoom(self) -> bool:
        if self._closing:
            return False
        if self._room.room_reserved:
            self.notice.emit("Сначала выйдите из текущей комнаты", "warning")
            return False
        if not self.playerAvailable:
            self.notice.emit(
                NO_PLAYER,
                "error",
            )
            return False
        self.connectToServer()
        created = self._room.create_room(self._settings.watch.room_private)
        self.roomChanged.emit()
        return created

    @Slot(str)
    def joinRoom(self, code: str) -> None:
        if self._closing:
            return
        if self._room.room_reserved:
            self.notice.emit("Сначала выйдите из текущей комнаты", "warning")
            return
        if not self.playerAvailable:
            self.notice.emit(
                NO_PLAYER,
                "error",
            )
            return
        diagnostics.record_action("watch.join")
        self.connectToServer()
        self._room.join_room(code)
        self.roomChanged.emit()

    @Slot()
    def resumeLastRoom(self) -> None:
        """Вернуться в последнюю комнату только по явному действию пользователя."""
        watch = self._settings.watch
        if watch.last_room_code and not self._room.room_code:
            self.joinRoom(watch.last_room_code)

    @Slot()
    def leaveRoom(self) -> None:
        if self._closing:
            return
        diagnostics.record_action("watch.leave")
        self.cancel_handoff()
        self._uploads.cancel_all()
        watch = self._settings.watch
        watch.last_room_code = ""
        watch.auto_join_last = False
        self._settings.request_save()
        self._end_viewing_session()
        self._room.leave_room()
        self.notice.emit("Вы вышли из комнаты", "info")

    @Slot(str, result=bool)
    def setSource(self, url: str) -> bool:
        if not self._in_room("Смотреть ссылку"):
            return False
        if not self._room.is_host:
            self.notice.emit("Менять ролик может только хозяин комнаты", "warning")
            return False
        if self._session is None:
            self.notice.emit("Сначала войдите в комнату", "warning")
            return False
        cleaned = self._clean_link(url)
        if not cleaned:
            return False
        self._session.host_set_source(cleaned, "")
        return True

    @Slot(str)
    def uploadVideo(self, file_url: str) -> None:
        """Поставить свой файл в очередь комнаты.

        Пережимать его начнём сразу, а загрузим, когда на сервере
        освободится место, — обычно к концу текущего ролика.
        """
        if not self._in_room("Поставить ролик в очередь"):
            return
        source = paths.local_path(file_url)
        # Файл один: убранный в окне дорожек не доходит сюда вовсе.
        self._ask_about_tracks([source], lambda _kept: self._uploads.add_file(file_url))

    @Slot()
    def clearMyQueue(self) -> None:
        """Убрать свои ролики, включая текущий и ещё не предложенные.

        Передумавший смотреть свой сезон нажимает один раз, а не двенадцать.
        Остаток папки, который комнате ещё не предлагали, забывается здесь
        же: иначе серии продолжали бы приходить по одной после отмены.
        """
        if not self._in_room("Убрать свои ролики"):
            return
        self._forget_question()
        self._uploads.forget_folder()
        self._room.clear_my_queue()
        self.notice.emit("Ваши ролики убраны", "info")

    @Property(bool, notify=queueChanged)
    def hasMyItems(self) -> bool:
        """Есть ли свои ролики в очереди либо уже на экране."""
        return bool(
            self._room.peer_id and self._room.source_owner_id == self._room.peer_id
        ) or any(item.get("mine") for item in self._queue)

    @Slot(str)
    def uploadFolder(self, folder_url: str) -> None:
        """Поставить в очередь всю папку — по ролику на строку.

        Сезон виден комнате целиком и в том же порядке, что в проводнике.
        Готовится он всё равно по одному: место в комнате одно, и двенадцать
        серий разом её не займут.
        """
        if not self._in_room("Поставить папку в очередь"):
            return
        folder = paths.local_path(folder_url)
        def queue_them(kept: list[Path]) -> None:
            # Число — от очереди, а не от папки: отказ она объясняет сама,
            # а обрезку по пределу — своим сообщением с тем же числом.
            taken = self._uploads.add_folder(kept)
            if taken:
                self.notice.emit(f"Из папки в очередь: {taken}", "success")

        def scanned(files: list[Path]) -> None:
            if not files:
                self._no_video_here(folder)
                return
            self._ask_about_tracks(files, queue_them)
        self._scan_folder(folder, self.folderOrder, scanned)

    @Property("QVariantList", constant=True)
    def folderOrders(self) -> list[dict[str, str]]:
        """Чем сортировать папку. Тот же список, что у плеера."""
        return [{"value": value, "label": label} for value, label in playlist.ORDERS]

    @Property(str, notify=folderOrderChanged)
    def folderOrder(self) -> str:
        return self._settings.watch.folder_order

    @Slot(str)
    def setFolderOrder(self, order: str) -> None:
        """Запомнить порядок: его выбирают один раз, а папок за вечер много."""
        known = {value for value, _label in playlist.ORDERS}
        self._settings.watch.folder_order = (
            order if order in known else playlist.ORDER_NAME
        )
        self._settings.request_save()
        self.folderOrderChanged.emit()

    @Slot(str, result=bool)
    def queueLink(self, url: str) -> bool:
        """Поставить в очередь ссылку — она готова к показу сразу."""
        if not self._in_room("Поставить ссылку в очередь"):
            return False
        cleaned = self._clean_link(url)
        if not cleaned:
            return False
        self._room.queue_add_link(cleaned)
        return True

    @Slot(str)
    def removeFromQueue(self, item_id: str) -> None:
        if not self._room.in_room or not self._room.connected:
            return
        self._room.queue_remove(protocol.clean_id(item_id))

    @Slot()
    def clearSource(self) -> None:
        """Убрать то, что смотрим сейчас. Экран пустеет у всех.

        Ролик, включённый по ссылке, иначе убрать было нечем: в очереди
        его нет, «Следующий» на пустой очереди ничего не делает, и
        комната оставалась с ним до конца вечера.
        """
        if not self._in_room("Убрать ролик"):
            return
        if not self._room.is_host:
            self.notice.emit("Убрать ролик может только хозяин комнаты", "warning")
            return
        self._room.clear_source()
        self.notice.emit("Ролик убран", "info")

    @Slot()
    def playNext(self) -> None:
        """Включить следующий готовый ролик очереди."""
        if not self._in_room("Переключить ролик"):
            return
        if not self._room.is_host:
            self.notice.emit("Переключать ролики может только хозяин комнаты", "warning")
            return
        if not self.hasNext:
            self.notice.emit("В очереди нет готового ролика", "info")
            return
        self._room.play_next()

    def _in_room(self, action: str) -> bool:
        if self._closing:
            return False
        if not self._room.connected:
            self.notice.emit("Нет связи с сервером комнат", "warning")
            return False
        if self._session is None or not self._room.in_room:
            self.notice.emit(f"{action} можно только внутри комнаты", "warning")
            return False
        return True

    # ------------------------------------------------------------ управление

    @Slot()
    def togglePlayback(self) -> None:
        """Пауза и продолжение. Хозяину всегда, остальным — по праву.

        Право одно на всё: галочка «управление» у участника даёт и старт,
        и стоп, и перемотку. Пока она давала только перемотку, человек
        ставил галочку, участник жал пробел и получал отказ — а комната
        при этом обещала обратное словом «управление».
        """
        diagnostics.record_action("watch.play")
        if self._session is None or not self._room.in_room:
            return
        if not self.canControl:
            self.notice.emit(
                "Управлять просмотром может хозяин и тот, кому он разрешил",
                "warning",
            )
            return
        if not self._room.connected:
            self.notice.emit("Нет связи с сервером комнат", "warning")
            return
        if self._player is None or not self._player.ready_to_play:
            if not self._steer_by_room():
                self.notice.emit("Сначала дождитесь загрузки видео", "info")
                return
            # Своего плеера нет: управляем по часам комнаты.
            if self._session.room_running:
                self._session.room_pause()
                return
            if self._awaited():
                self.notice.emit(self.waitText, "info")
            self._session.room_play()
            return
        if self._session.start_armed:
            # Комната запустится сама, как только окна готовы: кнопка
            # показывает «Пауза», и нажатие снимает автозапуск. Раньше она
            # слала «играть» — то есть подтверждала запуск, и остановить
            # комнату после перемотки было нечем. Позицию барьера сервер
            # держит сам.
            self._session.host_pause()
            return
        # Решает то же, по чему решает сама сессия (`host_toggle`): уже
        # применённое состояние плеера. Иначе окно показывалось бы на паузу.
        resuming = self._player.paused
        if resuming and self._awaited():
            # Сервер запоминает желание продолжить, но единственный PLAY
            # отправит лишь после готовности нынешнего окна у всех — даже
            # если барьера ещё нет, а кто-то пришёл, пока комната стояла.
            self.notice.emit(self.waitText, "info")
            self._session.host_play(hold=True)
            return
        self._session.host_toggle()
        if resuming:
            self._reveal_for_play()

    @Slot(float)
    def seekTo(self, position: float) -> None:
        diagnostics.record_action("watch.seek")
        # Перематывает хозяин и тот, кому он выдал управление: сервер такой
        # же проверкой отбросит команду без права.
        if (
            self._session is None
            or not self.canControl
            or not self._room.connected
            or not self._room.in_room
            or self._player is None
            or not self._player.ready_to_play
            or not self.seekable
        ):
            return
        if not self._session.host_seek(position):
            log.debug("Комнатная перемотка отклонена: источник потерял seekable")

    def _on_playback_finished(self) -> None:
        """Ролик доигран.

        Окно обязано уйти само. Оно висит поверх всего и не ловит мышь,
        а горячая клавиша может быть занята чужой программой — тогда
        убрать его было бы нечем, кроме как закрыть приложение.
        """
        log.info("Ролик доигран до конца")

        # Сеанс должен узнать об этом первым. Иначе он продолжит подтягивать
        # позицию под часы комнаты, вернёт плеер к концу файла и запустит его
        # заново — при уже спрятанном окне, то есть звуком из ниоткуда.
        if self._session is not None:
            self._session.mark_finished()

        # Следующий готовый ролик включаем сразу: он уже лежит на сервере,
        # открывается за секунду, и ради этого вся очередь и затевалась.
        # Переключает только хозяин: у остальных это решение не спрашивают,
        # поэтому и настройка автоперехода читается его.
        if self._room.is_host and self.hasNext and self._settings.watch.autoplay_next:
            self._room.play_next()
            self.notice.emit("Включаю следующий ролик из очереди", "info")
            self.playbackChanged.emit()
            return

        # Дальше показывать нечего. Хозяин объявляет комнате паузу, иначе для
        # остальных она осталась бы «играющей» и каждый догонял бы конец
        # файла у себя.
        if self._room.is_host and self._session is not None:
            self._session.host_pause()

        # Окно обязано уйти само: оно висит поверх всего и не ловит мышь, а
        # горячая клавиша может быть занята чужой программой — тогда убрать
        # его было бы нечем.
        if self._player is not None:
            self._player.set_visible(False)
        self._overlay_visible = False

        self.notice.emit("Ролик закончился — окно убрано", "info")
        self.overlayChanged.emit()
        self.playbackChanged.emit()

    # ------------------------------------------------------------ жизненный цикл

    def _ensure_ready(self) -> bool:
        """Поднять плеер и сеанс синхронизации, если их ещё нет."""
        if self._session is not None:
            return True
        if not self._ensure_player(defer_native_start=True):
            return False

        assert self._player is not None
        self._session = WatchSession(self._room, self._player, self)
        self._session.driftChanged.connect(self._on_drift)
        self._session.sourceChanged.connect(self._on_session_source)
        self._session.openRequested.connect(self._on_open_requested)
        self._session.clipRestarted.connect(self._on_clip_restarted)
        self._session.playbackStarted.connect(self._reveal_for_play)
        self._session.stalled.connect(self._on_stalled)
        self._session.bufferRequested.connect(self._on_buffer_requested)
        self._session.anchorChanged.connect(self.roomRunningChanged)
        self._session.start()
        return True

    def _stop_session(self) -> None:
        self._room_motion.boundary("membership", discard=True)
        self._room_motion_load = None
        scope, self._copy_scope = self._copy_scope, self._copy_scope + 1
        self._forget_question()
        self._uploads.cancel_all()
        # После выхода комнаты больше нет, поэтому продолжать скачивать её
        # ролик бессмысленно. Особенно важно убрать отдельную .part докачки:
        # следующая комната к ней уже не вернётся.
        self._stop_download(discard_partial=True)
        # Свои ролики, которые так и не показали, эта комната уже не включит.
        self._copy.discard_unshown(scope)
        self._forget_choice()
        self._waiting.reset()
        self._wait_watch.stop()
        self._reported_share = -2.0
        self._reported_state = ""
        self._wanted_state = ""
        self._reported_intent = -1
        self._report_gate.stop()
        if self._session is not None:
            self._session.stop()
            self._session.deleteLater()
            self._session = None
        self._drift = 0.0
        # Без сигнала разметка оставила бы прежнее «расхождение +0,4 с».
        self.driftChanged.emit()
        self._stop_player()
        # Комната закрылась — кнопка «Следующий» должна исчезнуть.
        self.nowPlayingChanged.emit()

    def _analytics_context(self) -> dict[str, Any]:
        room = self._room.in_room and not self._sleeping
        context: dict[str, Any] = {"room": room}
        if (room and self._session is not None and self._player is not None
                and self._session.anchor.known):
            now_ms = time.monotonic_ns() // 1_000_000
            context["drift"] = self._session.room_position - self._player.position
            context["uncertainty"] = self._room.clock.uncertainty_ms(now_ms) / 1000
        return context

    def _load_analytics_media(self, source: str, audio: str = "", *,
                              content_id: str = "", kind: str = "unknown") -> bool:
        # loaded_revision is a protocol readiness promise, set before LOAD.
        # Only the base controller's exact physical binding proves this LOAD.
        self._room_motion.boundary("source")
        self._room_motion_load = None
        lease, revision = self._room.analytics_lease, self._room.source_revision
        session = self._session
        room_source = session.source_url if session is not None else ""
        loaded = super()._load_analytics_media(source, audio, content_id=content_id, kind=kind)
        binding = self._analytics_binding
        if (loaded and binding is not None and self._session is session and session is not None
                and lease == self._room.analytics_lease and revision == self._room.source_revision
                and self._room.in_room and revision > 0 and room_source
                and room_source == session.source_url == self._copy.source_url
                and source == self._copy.path):
            self._room_motion_load = (binding, revision, lease, room_source)
        return loaded

    def _invalidate_analytics_media(self) -> None:
        self._room_motion.boundary("stop", discard=True)
        self._room_motion_load = None
        super()._invalidate_analytics_media()

    def _renew_room_motion_load(self) -> None:
        """A confirmed reconnect/restart may retain the same physical LOAD.

        This is not inferred from loaded_revision: the immutable LOAD binding,
        logical room/peer and actual retained copy must still match. A different
        room/source can only obtain a binding through its own successful LOAD.
        """
        loaded = self._room_motion_load
        session = self._session
        if (loaded is not None and loaded[0] is self._analytics_binding
                and session is not None and self._room.in_room
                and loaded[2][:3] == self._room.analytics_lease[:3]
                and loaded[3] == session.source_url == self._copy.source_url
                and self._analytics_binding[1] == self._copy.path):
            current = (loaded[0], self._room.source_revision, self._room.analytics_lease, loaded[3])
            if loaded != current:
                self._room_motion.boundary("transport" if loaded[2] != current[2] else "source", discard=True)
                self._room_motion_load = current

    def _observe_playback(self) -> None:
        super()._observe_playback()
        if self._analytics_loading is not None:
            return
        if not self._analytics_enabled() or not self._room.analytics_ready:
            self._room_motion.boundary("disabled", discard=True)
            return
        loaded, player = self._room_motion_load, self._player
        sample = getattr(player, "analytics_sample", None)
        if not isinstance(sample, PlaybackSample):
            return
        session = self._session
        if (loaded is None or loaded[0] is not self._analytics_binding
                or loaded[0][0] is not player
                or loaded[0][1:4] != (sample.source, sample.generation, sample.backend)
                or loaded[1] != self._room.source_revision
                or loaded[2] != self._room.analytics_lease or session is None):
            self._room_motion.boundary("unbound_source", discard=True)
            return
        epoch, code, peer, membership, transport = self._room.analytics_lease
        server_sample = self._room.clock.to_server(sample.sampled_at_ms)
        anchor = session.anchor
        context = RoomMotionContext(
            scope_id=f"{epoch}:{code}:{peer}", connection_id=f"{epoch}:{peer}:{transport}",
            membership_generation=membership, transport_generation=transport,
            source_revision=loaded[1], playback_revision=self._room.playback_revision,
            loaded_revision=loaded[1], playing=bool(anchor.known and (
                not anchor.start_at_mono_ms or server_sample >= anchor.start_at_mono_ms)),
            paused=anchor.paused, pending=anchor.pending,
            server_sample_ms=server_sample,
            uncertainty_ms=self._room.clock.uncertainty_ms(sample.sampled_at_ms), admitted=True,
        )
        self._room_motion.observe(sample, context, now_ms=time.monotonic_ns() // 1_000_000)

    def _room_motion_gap(self, reason: str, seconds: float) -> None:
        now = time.monotonic()
        if now - self._room_motion_gap_at >= 30:
            self._room_motion_gap_at = now
            log.debug("Room analytics coverage gap: reason=%s seconds=%.3f", reason, seconds)

    @Slot(dict)
    def _on_room_analytics(self, snapshot: dict[str, Any]) -> None:
        if snapshot.get("local_lease") != self._room.analytics_lease:
            return
        if not self._analytics_enabled() or not self._room.analytics_ready:
            self._room_motion.boundary("consent", discard=True)
            return
        self._renew_room_motion_load()
        receipt = tuple(snapshot.get(key) for key in ("server_id", "scope_id", "epoch", "sequence"))
        if None in receipt or receipt == self._room_summary_receipt:
            return
        archive = statistics.get_archive()
        if archive is not None and archive.record_room_summary(snapshot):
            self._room_summary_receipt = receipt

    def system_suspend(self) -> None:
        """Остановить часы комнаты и отложить discovery до пробуждения."""
        if self._sleeping:
            return
        self._room_motion.boundary("sleep", discard=True)
        self._sleeping = True
        self.refreshAnalyticsConsent()
        self._room_discovery.stop()
        if self._session is not None:
            self._session.system_suspend()
        self._room.system_suspend()
        super().system_suspend()

    def system_resume(self) -> None:
        """Ожидать новую комнату и вернуть плеер из проверенного источника."""
        if not self._sleeping:
            return
        self._sleeping = False
        self.refreshAnalyticsConsent()
        super().system_resume()
        self._room.system_resume()
        self._sync_room_discovery(immediate=True)

    def seal_shutdown(self) -> None:
        self._room_motion.boundary("stop", discard=True)
        self._room_motion_load = None
        self._uploads.seal_shutdown()
        self._handoff_file.begin_shutdown(
            discard_pending=self._handoff_in_progress and not self._handoff_saved,
        )
        self._closing = True
        self.refreshAnalyticsConsent()
        super().seal_shutdown()

    @property
    def drained(self) -> bool:
        return super().drained and self._handoff_file.drained and self._uploads.drained

    @property
    def handoff_flushed(self) -> bool:
        return self._handoff_file.saved

    def _check_shutdown(self) -> None:
        # Retain the copy until the ticket writer and its latest clear have
        # physically exited. Only then may the base retire storage/player Qt.
        if self._shutdown_started and (not self._handoff_file.drained or not self._uploads.drained):
            return
        super()._check_shutdown()

    def preserve_handoff_copy(self) -> AbstractContextManager[None]:
        """Let Application retain the ready copy through every owner's drain."""
        ticket = self._handoff_file.snapshot if self._handoff_saved else None
        value = ticket.get("copy_dir", "") if ticket else ""
        copy_dir = value if isinstance(value, str) else ""
        return self._copy.preserve_for_handoff(copy_dir) if copy_dir else nullcontext()

    def shutdown(self) -> None:
        """Begin stop under Application's handoff lease; completion is drained."""
        # Выход из комнаты ниже меняет discovery, и без этого приложение на
        # выходе спрашивало бы место у каждого сохранённого сервера.
        self.seal_shutdown()
        self._room_discovery.stop()
        self._load.shutdown()
        # The application owns preservation through both controllers and
        # their asynchronous cleanup, beyond this method's return.
        self._stop_session()
        super().begin_shutdown()
        self._hotkeys.shutdown()
        if self._handoff_saved:
            self._room.close_for_handoff()
        else:
            self._room.close()

    def prepare_handoff(self) -> bool:
        """Подтвердить переход на сервере и сохранить билет для следующего режима."""
        if self._closing:
            return False
        if self._handoff_saved:
            return True
        if self._handoff_in_progress:
            return False
        if not self._room.room_reserved:
            return True
        entry = self._current_server()
        if (
            entry is None
            or entry.url != self._room.server_url
            or server_list.clean_fingerprint(entry.fingerprint) != self._room.fingerprint
        ):
            return False
        self._handoff_in_progress = True
        generation = self._handoff_generation
        try:
            identity = self._room.prepare_handoff()
            if identity is None or self._closing or generation != self._handoff_generation:
                return False
            ticket = {
                "protocol": protocol.PROTOCOL_VERSION,
                "server_id": entry.id,
                "server_binding": handoff.server_binding(entry.url, entry.fingerprint),
                **identity,
                **self._viewing_ticket(),
            }
            copy_dir = self._copy.handoff_copy_name()
            if copy_dir:
                ticket["copy_dir"] = copy_dir
            if not self._handoff_file.publish_wait(
                ticket,
                cancelled=lambda: self._closing or generation != self._handoff_generation,
                retain=self._copy.preserve_for_handoff(copy_dir),
            ):
                if not self._closing and generation == self._handoff_generation:
                    self._room.cancel_handoff()
                    self._handoff_recovery_active = False
                    self._handoff_file.publish(None)
                log.warning("Переход комнаты отменён: запись билета не подтверждена")
                return False
            self._handoff_saved = True
            log.info("Билет комнаты сохранён для следующего режима")
            return True
        finally:
            self._handoff_in_progress = False

    def cancel_handoff(self) -> None:
        """Отозвать билет при обычном выходе или явном действии человека."""
        if self._closing:
            return
        self._handoff_generation += 1
        self._handoff_restore_revision = -1
        self._handoff_restore_identity = None
        cancel_server = self._handoff_saved or self._handoff_recovery_active or self._handoff_in_progress
        restored = self._handoff_recovery_active
        self._handoff_saved = False
        self._handoff_recovery_active = False
        self._handoff_ticket = None
        self._viewing_restore = {}
        self._handoff_file.publish(None)
        if cancel_server:
            self._room.cancel_handoff(restored=restored)
            log.info("Передача комнаты отменена")

    def restore_handoff(self) -> None:
        """Вернуться как тот же участник, не входя по коду заново."""
        if self._closing or self._handoff_saved or self._handoff_in_progress:
            return
        self._handoff_file.load()

    @Slot(object)
    def _on_handoff_loaded(self, ticket: dict[str, str] | None) -> None:
        if ticket is None or self._closing or self._room.room_reserved:
            return
        generation = self._handoff_generation
        entry = self._server_entry(ticket["server_id"])
        if entry is None or ticket["server_binding"] != handoff.server_binding(
            entry.url, entry.fingerprint
        ):
            self._handoff_ticket = None
            self._viewing_restore = {}
            self._handoff_file.publish(None)
            self.notice.emit("Сервер комнаты изменился; войдите вручную", "warning")
            return
        if self._settings.watch.current_server != entry.id:
            self._settings.watch.current_server = entry.id
            self._settings.request_save()
            self.serversChanged.emit()
        if self._closing or generation != self._handoff_generation or self._room.room_reserved:
            return
        self._handoff_ticket = ticket
        self._restore_viewing_ticket(ticket)
        if not self._room.restore_handoff(
            entry.url, self._settings.watch.resolved_name(), entry.fingerprint,
            ticket["peer_id"], ticket["resume_token"], ticket["room_code"],
        ):
            self._handoff_ticket = None
            self._viewing_restore = {}
            self._handoff_file.publish(None)
            self.notice.emit("Комнату не удалось восстановить; войдите вручную", "warning")
            return
        log.info("Восстановление комнаты после смены режима запрошено")

    def _on_handoff_restored(self) -> None:
        if self._closing:
            return
        identity = self._room.handoff_identity()
        ticket = self._handoff_ticket
        self._handoff_ticket = None
        if ticket is not None and identity is not None:
            self._handoff_restore_identity = identity
            self._handoff_restore_revision = self._handoff_file.publish({
                "protocol": protocol.PROTOCOL_VERSION, **ticket, **identity,
            })
        else:
            log.warning("Комната восстановлена, но резервный билет не обновлён")

    @Slot(int, bool)
    def _on_handoff_written(self, revision: int, saved: bool) -> None:
        if self._closing or revision != self._handoff_restore_revision:
            return
        self._handoff_restore_revision = -1
        identity, self._handoff_restore_identity = self._handoff_restore_identity, None
        if saved and identity is not None and self._room.handoff_identity() == identity:
            self._handoff_recovery_active = True
            self._room.complete_handoff()
            log.info("Комната и роль подтверждены, резервный билет обновлён")
        else:
            log.warning("Комната восстановлена, но резервный билет не обновлён")

    def _on_handoff_failed(self) -> None:
        if self._closing:
            return
        self._handoff_generation += 1
        self._viewing_restore = {}
        self._handoff_restore_revision = -1
        self._handoff_restore_identity = None
        self._handoff_ticket = None
        self._handoff_recovery_active = False
        self._handoff_file.publish(None)
        self.notice.emit("Комната после смены режима недоступна; войдите вручную", "warning")

    # ------------------------------------------------------------ приём

    def _on_connection(self) -> None:
        if not self._room.connected:
            self._room_motion.boundary("transport", discard=True)
        self.refreshAnalyticsConsent()
        self._status = "на связи" if self._room.connected else "нет связи с сервером"
        if not self._room.connected:
            # Об обрыве знаем сразу, а не по таймеру ожидания: обрыв короче
            # его шага проходил незамеченным, и «не ждать», ушедшее в
            # умиравшее соединение, не повторялось никогда.
            self._waited_offline = True
        self.connectionChanged.emit()
        self.membersChanged.emit()

    def _on_members(self, members: list[dict[str, Any]]) -> None:
        self._members = members
        self._refresh_buffer_policy()
        self._refresh_waiting()

    def _on_peers_state(self, members: list[dict[str, Any]]) -> None:
        """Сводка принесла скорости — окно пересчитывается без перерисовки списка."""
        self._members = members
        self._refresh_buffer_policy()

    def _refresh_buffer_policy(self) -> None:
        """Окно по скорости самого медленного и длительности — для нынешнего барьера."""
        if self._session is None:
            return
        self._copy.set_buffer_policy(
            self._slowest_buffer_speed(self._copy.download_map.speed),
            self.duration,
            self._session.anchor.intent,
        )

    def _slowest_buffer_speed(self, own_speed: int) -> int:
        """Самая медленная скорость — только когда замер есть у каждого качающего.

        Из остальных считаются только те, кого комната ждёт (`awaited`).
        Пропущенный хозяином качает дальше, но барьер его не ждёт — а окно
        под его скорость держало бы всю комнату почти до конца фильма.
        Вставшие не считаются тоже: их скоро отпустят, а окно под их
        скорость не дало бы отпустить никого.
        """
        mine = self._room.peer_id
        stalled = self._waiting.stalled
        active = [
            member for member in self._members
            if (
                member.get("id") == mine
                or (member.get("awaited") and member.get("id") not in stalled)
            )
            and str(member.get("download") or "")
            not in {protocol.DOWNLOAD_READY, protocol.DOWNLOAD_FAILED}
        ]
        if not active:
            return max(0, int(own_speed))
        speeds: list[int] = []
        for member in active:
            speed = int(member.get("downloadSpeed") or 0)
            if member.get("id") == self._room.peer_id and own_speed > 0:
                speed = int(own_speed)
            if speed <= 0:
                return 0
            speeds.append(speed)
        return min(speeds, default=max(0, int(own_speed)))

    def _on_queue(self, items: list[dict[str, Any]]) -> None:
        self._queue = items
        self.queueChanged.emit()
        # Подпись участника читает и очередь: пока человек пережимает свой
        # файл, там его проценты. Без этого сигнала строка «готовит файл ·
        # 40 %» замерла бы на сорока процентах до следующей смены состава.
        self.membersChanged.emit()

    def _on_room_changed(self) -> None:
        if self._closing:
            return
        # Данные подробной полосы относятся к конкретной комнате. При любом
        # входе/выходе забываем их до авторизованного ответа, иначе на миг
        # можно показать ролики предыдущей комнаты того же сервера.
        self._server_space = {
            server_id: replace(
                known, room_known=False, room_used=0, room_available=0, items=()
            )
            for server_id, known in self._server_space.items()
        }
        self.serversChanged.emit()
        code = self._room.room_code
        if code:
            # Процесс mpv создаём только после подтверждённого входа. Ошибка
            # кода или недоступная комната больше не оставляют скрытый
            # процесс и глобальные горячие клавиши.
            returned = self._session is not None
            if not self._ensure_ready():
                self._room.leave_room()
                self.roomChanged.emit()
                return
            if returned:
                self._report_again()
            watch = self._settings.watch
            if watch.last_room_code != code or watch.auto_join_last:
                watch.last_room_code = code
                # Старые сборки использовали этот флаг для автоматического
                # входа при каждом запуске. Теперь код только подставляется
                # в поле: подключение всегда остаётся явным действием.
                watch.auto_join_last = False
                self._settings.request_save()
            # Timer мог впервые сработать сразу после WELCOME, когда сервер
            # ещё не подтвердил комнату и подробности закономерно не отдал.
            # После ROOM токен уже относится к участнику — спрашиваем снова,
            # чтобы все увидели сегменты сразу, а не через тридцать секунд.
            self.refreshServerLoad()
            if self._room.is_host:
                private = self._room.room_private
                if watch.room_private != private:
                    watch.room_private = private
                    self._settings.request_save()
        elif self._session is not None or self._player is not None:
            self._stop_session()
        # Появление, выход и смена приватности меняют discovery немедленно,
        # не заставляя остальных ждать следующего 30-секундного тика.
        self.refreshServerLoad()
        self.roomChanged.emit()

    def _on_room_error(self, title: str, message: str, details: str) -> None:
        message = message.strip() or protocol.UNKNOWN_ERROR
        log.info("Комната отказала: %s — %s", title, (details.strip() or message)[:200])
        if title == room_client.FAILED_VERSION:
            message = self._version_advice()
        elif title == room_client.FAILED_NO_CONNECTION:
            self._ask_what_is_wrong()
        if not self._room.room_code and (self._session is not None or self._player is not None):
            self._stop_session()
        self.roomChanged.emit()
        self.notice.emit(message, "error")

    def _ask_what_is_wrong(self) -> None:
        """Связи нет — спросить у самой машины, почему.

        Сокет знает только то, что не дозвонился, и «проверьте интернет»
        после этого — догадка. Машина отвечает сама за себя: молчит она
        или сервера комнат на ней уже нет, приложение спрашивает у неё, а
        не выводит из времени и кода ошибки.

        Вопрос один на один отказ: сам отказ приходит один раз за обрыв
        (`_outage_notified` у клиента), а повторный вопрос тому же серверу
        `ServerLoad` не задаёт, пока не ответил прежний.

        Спрашивается и чужой сервер — в отличие от опроса нагрузки, где
        только свои. Опрашивать чужую машину раз в четверть минуты
        незачем, а один вопрос той машине, к которой человек только что
        стучался, стоит меньше самого подключения.
        """
        entry = self._current_server()
        if entry is None:
            return
        self._explaining = entry.id
        self._load.check(entry.id, entry.url, entry.fingerprint)

    def _version_advice(self) -> str:
        """Отказ по версии — теми же словами, что стоят на карточке.

        «Обновитесь» само по себе непонятно: обновлять приложение или
        сервер? Ответ один на оба экрана, и он называет действие.
        """
        return _as_sentence(_version_words(self._current_server()))

    def _on_session_source(self, url: str, title: str) -> None:
        if self._deferred_upload_source is not None and self._deferred_upload_source[0] != url:
            self._deferred_upload_source = None
        loaded = self._room_motion_load
        if loaded is not None and (loaded[3] != url or loaded[1] != self._room.source_revision):
            self._room_motion.boundary("source")
            if loaded[3] != url:
                self._room_motion_load = None
        self._renew_room_motion_load()
        if not url:
            self._drop_room_copy()
        self._source_title = title or url
        self.sourceChanged.emit()
        # Выбранный ролик уже вышел из очереди, но его владелец всё ещё
        # может убрать его; при смене источника обновляем кнопку «Убрать мои».
        self.queueChanged.emit()
        self.nowPlayingChanged.emit()
        # Строка расхождения зависит от того, есть ли ролик.
        self.driftChanged.emit()
        # Ожидание считается от нынешнего ролика: пока его нет, не ждут
        # никого, а как появился — ждут всех, кто его качает.
        self.membersChanged.emit()

    # ------------------------------------------------- скачивание для комнаты

    def _drop_room_copy(self) -> None:
        """Комната осталась без ролика — своя копия больше не нужна.

        Загрузка иначе шла дальше и по окончании открывала убранный ролик:
        окно видео выскакивало поверх игры, а название возвращалось на
        страницу. Отказ и неудача относились к нему же.

        Хозяину не говорим: убрал он сам и уже слышал «Ролик убран», а два
        сообщения об одном событии читаются как два события.
        """
        stopped = self._downloading
        # Ролик убран — и недокачанное ему больше не понадобится. Worker
        # удалит его после закрытия дескриптора, а не наперегонки с записью.
        self._stop_download(discard_partial=True)
        self._forget_choice()
        if stopped and not self._room.is_host:
            self.notice.emit("Ролик убрали из комнаты — загрузку остановили", "info")

    def _on_clip_restarted(self) -> None:
        """Тот же ролик включили заново: окно — к новой позиции, доклад — снова.

        Сервер забыл нашу загрузку, а у готового файла не бывает ни
        прогресса, ни новой копии — сказать «ролик у меня» было бы некому.
        """
        self._renew_room_motion_load()
        self._waiting.reset()
        if self._session is not None:
            self._copy.prioritize(
                self._session.room_position, self.duration, self._session.anchor.intent
            )
        self._report_again()

    def _start_download(self, url: str) -> None:
        """Скачивать ролик комнаты — окно сразу у позиции комнаты.

        Путей начать загрузку несколько: новый ролик, «Попробовать снова»,
        «Вернуться к ролику». Копия, начиная заново, забывает окно, и оно
        вставало у начала файла; по такому окну сервер решал, что человека
        дождались, и запускал всех там, где у него нет ни фрагмента.
        """
        super()._start_download(url)
        if self._session is not None:
            self._copy.prioritize(
                self._session.room_position, 0.0, self._session.anchor.intent
            )

    def _on_open_requested(self, url: str, _title: str) -> None:
        """Комната сменила ролик — качаем свою копию в своём качестве."""
        if (self._room.source_owner_id == self._room.peer_id
                and (self._uploads.confirm_source_publication(self._room.source_item_id, url, _title)
                     or (not self._room.source_item_id and self._uploads.awaiting_source_ack))):
            # SOURCE can beat its HTTP ACK. Publish the prepared copy first;
            # starting a network worker here would download our own bytes.
            self._deferred_upload_source = (url, _title)
            log.info("upload_local_copy_wait item=%s", self._room.source_item_id)
            return
        self._begin_room_download(url)

    def _begin_room_download(self, url: str) -> None:
        # Отказ и неудача относились к прежнему ролику: новый качаем как
        # обычно, и комната снова ждёт нас.
        self._forget_choice()
        # Новый ролик — новый отсчёт ожидания: прошлые зависания не должны
        # лишать человека права быть дождавшимся.
        self._waiting.reset()
        # Новый ролик — новый отсчёт докладов. Иначе пауза после недавнего
        # «готов» проглатывала бы первый доклад о новой загрузке.
        self._reported_share = -2.0
        self._report_gate.stop()
        self._start_download(url)
        self._report_download(protocol.DOWNLOAD_RUNNING, 0.0)
        # Скачивание идёт минутами, а на экране в это время ничего не
        # происходит: без слов человек решает, что комната зависла.
        self.notice.emit(
            "Комната включила ролик — качаем его вам. Просмотр начнётся, "
            "когда скачают все",
            "info",
        )

    def _pinned_server(self, url: str) -> str | None:
        """Отпечаток сервера, если ролик лежит на нём самом.

        Самоподписанному сертификату доверять больше нечему: чужим
        корневым центрам он неизвестен. С отпечатком приложение забирает
        файл само, без yt-dlp — тому свой корень подсунуть нечем, и
        личное видео с такого сервера у него всегда кончается отказом
        проверки сертификата.

        Ролик сервера с обычным сертификатом тоже забирается напрямую:
        только так его можно докачать после обрыва — yt-dlp в копии
        докачку не ведёт. Отпечатка у такого сервера нет, и сертификат
        проверяет система.
        """
        if not server_list.same_host(url, self._room.server_url):
            return None
        return self._room.fingerprint or ""

    def _on_published(self, url: str, title: str, cached: bool) -> None:
        """Server and local publication ACKs are separate; no filesystem I/O here."""
        if self._closing:
            return
        deferred = self._deferred_upload_source
        if deferred is not None:
            self._deferred_upload_source = None
            self._begin_room_download(deferred[0])
        # Комната включает готовый ролик сама, и сервер рассылает это раньше,
        # чем отвечает на загрузку: к этому мгновению мы уже качаем свой же
        # файл с сервера. Начатая заново загрузка отдаёт копию сразу.
        elif cached and self._downloading and self._pending_url == url:
            self._start_download(url)
        # Место на сервере только что уменьшилось на целый ролик. Ждать
        # очередного опроса значит показывать прежнее число там, где по
        # нему решают, влезет ли следующий.
        self.refreshServerLoad()
        self.transferNotice.emit(
            "Ролик на сервере", f"«{title}» готов к показу", "success"
        )

    def _on_upload_failed(self, message: str) -> None:
        """Ролик не доехал. Комната ждёт его, а человек может быть не здесь."""
        self.transferNotice.emit("Ролик не готов", message, "error")
        deferred, self._deferred_upload_source = self._deferred_upload_source, None
        if deferred is not None and not self._closing:
            self._begin_room_download(deferred[0])

    def _on_copy_ready(self, path: str, title: str) -> None:
        """Нужное окно ролика на диске — можно готовить плеер.

        Скачивание идёт минутами, и всё это время человек занят чем-то
        другим. Сказать об окончании нужно там, где он сейчас, а не в окне,
        которое он свернул.
        """
        self._download_stalled = False
        if not self._source_title:
            self._source_title = title
            self.sourceChanged.emit()
        complete = self._copy.download_map.complete
        if complete:
            self._downloading = False
            self._pending_url = ""
            self._download_share = 1.0
            self.downloadChanged.emit()
        self._play_local(path)
        self.transferNotice.emit(
            "Ролик готов к просмотру",
            (
                f"«{title or self.sourceTitle}» скачан полностью"
                if complete
                else f"«{title or self.sourceTitle}» продолжает скачиваться в фоне"
            ),
            "success",
        )

    def _on_copy_progress(self, share: float, speed: float, left: float) -> None:
        super()._on_copy_progress(share, speed, left)
        intent = self._session.anchor.intent if self._session is not None else 0
        self._copy.set_buffer_policy(
            self._slowest_buffer_speed(max(0, int(speed))), self.duration, intent
        )
        if self._catching_up:
            return
        self._report_download(self._download_wire_state(), share)

    def _download_wire_state(self) -> str:
        if self._copy.download_map.complete:
            return protocol.DOWNLOAD_READY
        if self._copy.playable and self._copy.buffer_policy_ready:
            return protocol.DOWNLOAD_PLAYABLE
        return protocol.DOWNLOAD_RUNNING

    def _on_copy_playable(self, _ready: bool) -> None:
        if self._catching_up:
            return
        self._report_download(self._download_wire_state(), self._download_share)

    def _on_state_changed(self) -> None:
        """Узнать длительность раньше, чем объявить окно по скорости готовым."""
        super()._on_state_changed()
        if self._session is not None:
            self._session.set_media_complete(self._copy.download_map.complete)
        if self._session is None or self._copy.download_map.total <= 0:
            return
        self._refresh_buffer_policy()
        if not self._catching_up:
            self._report_download(self._download_wire_state(), self._download_share)

    def _on_copy_complete(self, path: str, _title: str) -> None:
        if self._session is not None:
            self._session.set_media_complete(True)
        self._downloading = False
        self._pending_url = ""
        self._download_share = 1.0
        self.downloadChanged.emit()
        self._report_download(protocol.DOWNLOAD_READY, 1.0)
        log.info("Ролик комнаты полностью скачан: %s", Path(path).name)

    def _on_buffer_requested(self, position: float) -> None:
        if self._session is None:
            return
        self._copy.prioritize(position, self.duration, self._session.anchor.intent)

    def _play_local(self, path: str) -> None:
        """Файл скачан: открываем, показываем окно и докладываем комнате.

        Окно показывается само: человек, нажавший «Играть», ждёт картинку,
        а не поиск кнопки «Показать окно». Спрятать его по-прежнему можно
        и кнопкой, и горячей клавишей.
        """
        if self._player is None:
            # Плеер уже погашен — показать файл некому, а комната не должна
            # ждать нас вечно.
            self._report_download(protocol.DOWNLOAD_FAILED, -1.0)
            return
        if self._session is not None:
            self._session.set_media_complete(self._copy.download_map.complete)
        original_url = self._copy.source_url if path == self._copy.path else ""
        if not self._load_analytics_media(path, content_id=content_identity("url", original_url), kind="url"):
            return
        self._show_overlay()
        self._catching_up = False
        state = self._download_wire_state()
        self._report_download(
            state, 1.0 if state == protocol.DOWNLOAD_READY else self._download_share
        )
        self.playbackChanged.emit()

    def _on_download_failed(self, url: str, message: str) -> None:
        """Не скачали — комната не ждёт, но человек не остаётся в тупике.

        Раньше на этом всё и заканчивалось: ролик не скачался, а повторить
        было нечем. Единственный доступный путь — вставить ссылку заново —
        добавлял в очередь комнаты второй такой же ролик, и качали бы его
        снова все.
        """
        if self._player is not None:
            self._player.unload()
            self._sync_overlay()
        self._failed_url = url
        self._failed_text = message
        self.retryChanged.emit()
        self._report_download(protocol.DOWNLOAD_FAILED, -1.0)

    @Property(bool, notify=retryChanged)
    def downloadFailed(self) -> bool:
        """Скачать не вышло, и попытку можно повторить."""
        return self._failed_url != ""

    @Property(str, notify=retryChanged)
    def downloadErrorText(self) -> str:
        """Почему не вышло. Всплывающее сообщение уходит, а кнопка остаётся."""
        return self._failed_text

    @Property(bool, notify=declineChanged)
    def downloadDeclined(self) -> bool:
        """Участник отказался качать этот ролик и ждёт своего решения."""
        return self._declined_url != ""

    @Slot()
    def cancelDownload(self) -> None:
        """Отказаться качать ролик, который включила комната.

        Комната ждёт всех, кто ещё качает, — и один человек, у которого
        медленный интернет или просто нет желания смотреть эту серию,
        останавливал бы просмотр для всех. Отказ выводит его из ожидания:
        остальные смотрят, а он может вернуться, когда захочет.
        """
        if not self._downloading:
            return
        self._declined_url = self._pending_url
        # Пока загрузка идёт, играть может только её же частичная копия, а
        # поток к ней закрывается вместе с загрузкой. Плеер на закрытом
        # адресе доигрывал свой буфер и обрывался, а у хозяина обрыв читался
        # бы концом ролика. Отказ — значит, этот ролик мы не смотрим.
        if self._player is not None:
            self._player.unload()
            self._sync_overlay()
            self.playbackChanged.emit()
        self._stop_download()
        self._report_download(protocol.DOWNLOAD_FAILED, -1.0)
        self.declineChanged.emit()
        self.notice.emit(
            "Загрузка отменена — комната вас не ждёт. Вернуться к ролику "
            "можно в любой момент",
            "info",
        )

    @Slot()
    def resumeDownload(self) -> None:
        """Вернуться к ролику, от которого отказались."""
        url = self._declined_url
        if not url:
            return
        self._declined_url = ""
        self.declineChanged.emit()
        self._restart_download(url)

    @Slot()
    def retryDownload(self) -> None:
        """Повторить загрузку ролика, которую отбил источник.

        Качается тот же самый источник комнаты: очередь не трогаем совсем.
        Это личное дело участника, остальным его повтор не виден никак.
        """
        url = self._failed_url
        if not url:
            return
        self._failed_url = ""
        self._failed_text = ""
        self.retryChanged.emit()
        self._restart_download(url)

    def _restart_download(self, url: str) -> None:
        """Заново скачать ролик комнаты, ничего в неё не добавляя.

        В ожидание возвращаемся, только пока комната не начала смотреть.
        Иначе один участник, нажимающий «Попробовать снова», ставил бы всю
        комнату на паузу — и хозяин не смог бы даже остановить просмотр:
        кнопка ждёт, когда все скачают.
        """
        # Отсчёт докладов сбрасывается: прошлый доклад был «не смог», и без
        # сброса первый шаг новой загрузки комната бы не увидела.
        self._reported_share = -2.0
        self._report_gate.stop()
        self._catching_up = self._room_watching()
        self._start_download(url)
        if self._catching_up:
            self.notice.emit(
                "Качаем ролик заново. Комната уже смотрит — включим, как "
                "только скачается",
                "info",
            )
            return
        self._report_download(protocol.DOWNLOAD_RUNNING, 0.0)
        self.notice.emit("Качаем ролик заново — комната снова вас ждёт", "info")

    def _room_watching(self) -> bool:
        """Комната уже смотрит: вставать в очередь ожидания поздно."""
        if self._session is None:
            return False
        anchor = self._session.anchor
        return anchor.known and not anchor.paused

    def _forget_choice(self) -> None:
        """Забыть отказ и неудачу — они относились к прежнему ролику."""
        self._declined_url = ""
        self._failed_url = ""
        self._failed_text = ""
        self._catching_up = False
        self.declineChanged.emit()
        self.retryChanged.emit()

    def _report_download(self, state: str, share: float) -> None:
        """Доложить комнате: не чаще раза в секунду, по шагу или по времени.

        Чаще нельзя: доклад — это кадр каждому участнику, а качают все
        одновременно. Реже тоже нельзя — см. `DOWNLOAD_REPORT_EVERY_SEC`.
        """
        # Что хотели сказать, помним и без связи: доклад, не ушедший при
        # обрыве, повторит `_report_again`.
        self._wanted_state = state
        if not self._room.connected or not self._room.in_room:
            return
        now = time.monotonic()
        moved = abs(share - self._reported_share)
        due = moved > 0 and now - self._reported_at >= DOWNLOAD_REPORT_EVERY_SEC
        intent = self._session.anchor.intent if self._session is not None else 0
        # Смена состояния и готовность окна новой позиции уходят сразу, мимо
        # ограничения частоты: по ним сервер запускает комнату. Готовность
        # после перемотки совпадала по слову с готовностью прежнего окна и
        # отсеивалась как повтор — комната ждала до следующего процента.
        # Повтор полной готовности окончательным не считается: готовую копию
        # сервер сам считает готовой у каждой новой позиции, а доклады
        # плеера зовут нас пять раз в секунду весь фильм.
        final = (
            state == protocol.DOWNLOAD_FAILED
            or state != self._reported_state
            or (state == protocol.DOWNLOAD_PLAYABLE and intent != self._reported_intent)
        )
        if not final and (
            self._report_gate.isActive() or not (moved >= DOWNLOAD_REPORT_STEP or due)
        ):
            return
        self._reported_share = share
        self._reported_state = state
        self._reported_intent = intent
        self._reported_at = now
        self._report_gate.start()
        snapshot = self._copy.download_map
        self._room.report_download(
            state,
            share,
            downloaded=snapshot.downloaded,
            total=snapshot.total,
            speed=snapshot.speed,
            intent=intent,
        )

    def _report_again(self) -> None:
        """Повторить комнате доклад о загрузке — нынешний, а не отправленный.

        После обрыва сервер мог принять нас новым участником, и о нашей
        загрузке он ничего не знает: для него мы «ещё не начинали». Уже
        скачанный ролик держал бы всю комнату, а медленная загрузка
        молчала бы до следующего процента.

        Пока связи не было, копия могла докачаться или сдвинуть окно, а
        доклад об этом не ушёл. Повтор последнего отправленного «качает»
        держал комнату при полном файле. Поэтому состояние копии
        спрашиваем заново; отказ — не состояние копии, он повторяется.
        """
        if not self._wanted_state:
            return
        if self._wanted_state == protocol.DOWNLOAD_FAILED:
            state, share = protocol.DOWNLOAD_FAILED, -1.0
        else:
            state = self._download_wire_state()
            share = 1.0 if state == protocol.DOWNLOAD_READY else self._download_share
        self._reported_share = -2.0
        self._report_gate.stop()
        self._report_download(state, share)

    def _on_stalled(self) -> None:
        """Плеер встал, догонять комнату бесполезно — сказать об этом прямо."""
        self.notice.emit(
            "Видео встало и не догоняет комнату. Перемотка ничего не даст — "
            "попросите хозяина перезапустить ролик.",
            "warning",
        )
        self.playbackChanged.emit()

    def _on_drift(self, drift: float) -> None:
        self._drift = drift
        self.driftChanged.emit()
        self.playbackChanged.emit()


def _entry_of(server: server_list.Server) -> ServerEntry:
    """Сервер из разбора ссылки — в запись настроек."""
    return ServerEntry(
        id=server.id,
        name=server.name,
        url=server.url,
        fingerprint=server.fingerprint,
        mine=server.mine,
    )
