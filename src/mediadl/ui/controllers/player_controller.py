"""Просмотр в одиночку: тот же плеер, но без комнаты и без сервера.

От совместного просмотра отличается ровно двумя вещами: список хранится
здесь, а не на сервере, и команды идут прямо проигрывателю, а не через
комнату. Всё остальное — процесс плеера, окно поверх игры, горячие клавиши,
громкость — общее и лежит в :mod:`playback_controller`.
"""

from __future__ import annotations

import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal, Slot

from mediadl.app.bootstrap import BootstrapResult
from mediadl.config.settings import AppSettings
from mediadl.core.viewing_history import hexadecimal, history_title
from mediadl.database.local_progress import ProgressEntry, ProgressPlan
from mediadl.services.cookies import CookieService
from mediadl.services.local_progress import LocalProgressOwner
from mediadl.services.statistics import feature_event, get_archive
from mediadl.ui.controllers.background import LatestJob
from mediadl.ui.controllers.playback_controller import PlaybackController
from mediadl.utils import paths
from mediadl.watch.analytics import PlaybackSample, content_identity
from mediadl.watch.playlist import (
    ITEM_FILE,
    ORDER_NAME,
    ORDERS,
    Playlist,
    PlaylistItem,
    sort_items,
)

log = logging.getLogger(__name__)


@dataclass
class _BookmarkState:
    """One opened source epoch; unconfirmed restoration forbids saving zero."""

    entry: ProgressEntry
    generation: tuple[int, str] | None = None
    sample: PlaybackSample | None = None
    target: float | None = None
    seek_sent: bool = False
    deadline: float = 0.0
    resumed_at: float | None = None
    event_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    completed: bool = False
    last_write: float = 0.0
    sample_floor_ms: int = field(default_factory=lambda: time.monotonic_ns() // 1_000_000)


@dataclass(frozen=True)
class _CollectionRequest:
    event: str
    collection: str
    name: str
    members: tuple[str, ...]
    selection: tuple[Any, ...]


class PlayerController(PlaybackController):
    """Плейлист из ссылок, файлов и папок — и один зритель."""

    playlistChanged = Signal()
    progressChanged = Signal()
    _sortReady = Signal(int, list)
    collectionChanged = Signal()
    collectionSaved = Signal()
    _collectionCommitted = Signal(str)

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService,
        boot: BootstrapResult,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(settings, cookies, boot, parent)

        self._playlist = Playlist()
        self._order = ORDER_NAME
        self._sort_jobs = LatestJob(self)
        self._sort_generation = 0
        self._sortReady.connect(self._on_sorted)
        # Файл всегда открывается на паузе: в комнате её снимает хозяин, а
        # здесь снимать некому. Флаг помнит, что зритель ждёт начала.
        self._autoplay = False
        self._progress_owner: LocalProgressOwner | None = None
        self._progress_serial = 0
        self._play_intent = 0
        self._pending_add: tuple[int, list[Path], Path | None, int] | None = None
        self._pending_play: tuple[int, str] | None = None
        self._progress_entries: dict[str, ProgressEntry] = {}
        self._bookmark: _BookmarkState | None = None
        self._last_folder = ""
        self._folder_loaded = False
        self._last_folder_token = 0
        self._progress_warning = False
        self._pending_collection: _CollectionRequest | None = None
        self._collection_waiting = False
        self._collection_message = ""
        self._remove_collection_listener = lambda: None
        self._collection_listening = False
        self._collectionCommitted.connect(self._on_collection_committed)
        self._collection_timer = QTimer(self)
        self._collection_timer.setSingleShot(True)
        self._collection_timer.setInterval(15_000)
        self._collection_timer.timeout.connect(self._on_collection_timeout)

    # ------------------------------------------------------------ состояние

    @Property("QVariantList", notify=playlistChanged)
    def playlist(self) -> list[dict[str, Any]]:
        return self._playlist.payload()

    @Property(int, notify=playlistChanged)
    def playlistCount(self) -> int:
        return len(self._playlist)

    @Property(bool, notify=playlistChanged)
    def hasNext(self) -> bool:
        return self._playlist.after(self._playlist.current_id) is not None

    @Property(bool, notify=playlistChanged)
    def hasPrevious(self) -> bool:
        return self._playlist.before(self._playlist.current_id) is not None

    @Property("QVariantList", constant=True)
    def orders(self) -> list[dict[str, str]]:
        return [{"value": value, "label": label} for value, label in ORDERS]

    @Property(str, notify=playlistChanged)
    def order(self) -> str:
        return self._order

    @Property(str, notify=progressChanged)
    def lastFolder(self) -> str:
        return QUrl.fromLocalFile(self._last_folder).toString() if self._last_folder else ""

    @Property(bool, notify=collectionChanged)
    def collectionBusy(self) -> bool:
        return self._collection_waiting

    @Property(str, notify=collectionChanged)
    def collectionMessage(self) -> str:
        return self._collection_message

    @Slot(str, result=bool)
    def savePlaylistCollection(self, name: str) -> bool:
        """Save only an explicit immutable playlist selection, without GUI disk reads."""
        if self._playback_closing or self._collection_waiting:
            return False
        clean_name = history_title(name.strip())
        if not clean_name or clean_name != name.strip() or len(clean_name) > 80:
            self._collection_message = "Введите название до 80 символов без ссылки или пути."
            self.collectionChanged.emit()
            return False
        members = []
        for item in self._playlist.items:
            if item.kind == ITEM_FILE:
                entry = self._progress_entries.get(item.id)
                if entry is None or not hexadecimal(entry.file_id, 32):
                    self._collection_message = "Файлы ещё распознаются. Повторите сохранение после добавления."
                    self.collectionChanged.emit()
                    return False
                content = content_identity("local", entry.file_id)
            else:
                content = content_identity("url", item.source)
            if content and content not in members:
                members.append(content)
        archive = get_archive()
        if not members or len(members) > 2000 or archive is None:
            self._collection_message = "Не удалось сохранить коллекцию. Проверьте, что плейлист не пуст."
            self.collectionChanged.emit()
            return False
        if not self._collection_listening:
            self._remove_collection_listener = archive.add_history_listener(self._collectionCommitted.emit)
            self._collection_listening = True
        request = self._pending_collection
        if request is None or (request.name, request.members) != (clean_name, tuple(members)):
            request = _CollectionRequest(uuid.uuid4().hex, uuid.uuid4().hex, clean_name,
                                         tuple(members), self._collection_selection())
        if not archive.record_history_action("collection", {"id": request.collection, "name": request.name,
                                                             "members": list(request.members)}, event_id=request.event):
            self._collection_message = "Не удалось поставить коллекцию в очередь. Возможно, плейлист слишком велик."
            self.collectionChanged.emit()
            return False
        self._pending_collection = request
        self._collection_waiting = True
        self._collection_message = "Сохраняем коллекцию…"
        self._collection_timer.start()
        self.collectionChanged.emit()
        return True

    def _collection_selection(self) -> tuple[Any, ...]:
        return (self._play_intent, self._playlist.current_id,
                tuple((item.id, item.kind, item.source,
                       self._progress_entries[item.id].file_id if item.id in self._progress_entries else "")
                      for item in self._playlist.items))

    @Slot(str)
    def _on_collection_committed(self, event: str) -> None:
        if (self._playback_closing or self._pending_collection is None
                or event != self._pending_collection.event):
            return
        if self._pending_collection.selection == self._collection_selection():
            self._viewing_collection = self._pending_collection.collection
        self._pending_collection = None
        self._collection_waiting = False
        self._collection_timer.stop()
        self._collection_message = "Коллекция сохранена"
        self.collectionChanged.emit()
        self.collectionSaved.emit()

    @Slot()
    def _on_collection_timeout(self) -> None:
        self._collection_waiting = False
        self._collection_message = "Сохранение занимает больше времени. Можно повторить запрос."
        self.collectionChanged.emit()

    def _progress(self) -> LocalProgressOwner:
        if self._progress_owner is None:
            self._progress_owner = LocalProgressOwner(parent=self)
            self._progress_owner.resolved.connect(self._on_progress_resolved)
            self._progress_owner.lastFolder.connect(self._on_last_folder)
            self._progress_owner.failed.connect(self._on_progress_failed)
            self._progress_owner.stopped.connect(self._check_shutdown)
        return self._progress_owner

    @Slot()
    def loadSavedFolder(self) -> None:
        if self._folder_loaded or self._playback_closing:
            return
        self._folder_loaded = True
        self._progress_serial += 1
        self._last_folder_token = self._progress_serial
        self._progress().last_folder(self._last_folder_token)

    @Slot(int, str)
    def _on_last_folder(self, token: int, folder: str) -> None:
        if not self._playback_closing and token == self._last_folder_token:
            self._last_folder = folder
            self.progressChanged.emit()

    # ------------------------------------------------------------ пополнение

    @Slot(str, result=bool)
    def addLink(self, url: str) -> bool:
        if self._playback_closing:
            return False
        cleaned = self._clean_link(url)
        if not cleaned:
            return False
        self._playlist.add_link(cleaned)
        self.playlistChanged.emit()
        self._start_if_idle()
        return True

    @Slot(str)
    def addFile(self, file_url: str) -> None:
        self._cancel_progress_add()
        intent = self._play_intent
        path = paths.local_path(file_url)

        # Файл один: убрать его в окне дорожек значит отменить добавление,
        # и тогда дело не зовут вовсе — список здесь всегда из этого файла.
        def add_it(kept: list[Path]) -> None:
            self._resolve_added(kept, intent=intent)

        self._ask_about_tracks([path], add_it)

    @Slot("QVariantList")
    def addFiles(self, file_urls: list[str]) -> None:
        self._cancel_progress_add()
        intent = self._play_intent
        chosen = [paths.local_path(str(value)) for value in file_urls]

        def add_them(kept: list[Path]) -> None:
            self._resolve_added(kept, intent=intent)

        self._ask_about_tracks(chosen, add_them)

    @Slot(str)
    def addFolder(self, folder_url: str) -> None:
        self._cancel_progress_add()
        intent = self._play_intent
        folder = paths.local_path(folder_url)

        def add_them(kept: list[Path]) -> None:
            self._resolve_added(kept, folder, intent)

        def scanned(files: list[Path]) -> None:
            if not files:
                self._no_video_here(folder)
                return
            self._ask_about_tracks(files, add_them)
        self._scan_folder(folder, self._order, scanned)

    def _cancel_progress_add(self) -> None:
        self._pending_add = None
        self._last_folder_token = 0
        self._folder_loaded = True
        if self._progress_owner is not None:
            self._progress_owner.cancel("folder")

    def _resolve_added(self, files: list[Path], folder: Path | None = None,
                       intent: int | None = None) -> None:
        if self._playback_closing:
            return
        self._folder_loaded = True
        self._last_folder_token = 0  # An old initial read cannot replace this selection.
        self._progress_serial += 1
        token = self._progress_serial
        self._pending_add = (token, files, folder, self._play_intent if intent is None else intent)
        if not self._progress().resolve("folder", token, folder, files):
            self._on_progress_failed("folder", token, "worker_error")

    def _append_progress_plan(self, plan: ProgressPlan, intent: int) -> None:
        added: list[tuple[PlaylistItem, ProgressEntry]] = []
        for entry in plan.entries:
            self._subtitles.alias(entry.requested_path or entry.path, entry.path)
            item = next((row for row in self._playlist.items if row.kind == ITEM_FILE and (
                row.source == entry.path or (self._progress_entries.get(row.id) is not None
                                            and self._progress_entries[row.id].file_id == entry.file_id))), None)
            if item is None:
                item = self._playlist.add_verified_file(Path(entry.path), entry.identity.size)
            else:
                item.source, item.title, item.size = entry.path, Path(entry.path).stem, entry.identity.size
            if item is not None:
                item.title = Path(entry.requested_path or entry.path).stem
                self._progress_entries[item.id] = entry
                added.append((item, entry))
        if plan.folder and added:
            self._last_folder = plan.folder
            self._progress().remember_folder(plan.folder)
            self.progressChanged.emit()
        self.playlistChanged.emit()
        if not added:
            self.notice.emit("Ни один из выбранных файлов не подошёл", "warning")
            return
        self.notice.emit(f"В списке роликов: {len(added)}", "success")
        if self._playlist.current is not None or intent != self._play_intent:
            return
        chosen_path = plan.entries[plan.selected_index].path if plan.selected_index >= 0 else added[0][1].path
        index = next((i for i, (_, entry) in enumerate(added) if entry.path == chosen_path), 0)
        if added[index][1].completed:
            if index + 1 >= len(added):
                self.notice.emit("Последняя серия уже завершена. Можно начать её сначала", "info")
                return
            index += 1
        self.playItem(added[index][0].id)

    @Slot(str, int, object)
    def _on_progress_resolved(self, kind: str, token: int, plan: object) -> None:
        if self._playback_closing or not isinstance(plan, ProgressPlan):
            return
        if kind == "folder" and self._pending_add is not None and self._pending_add[0] == token:
            intent = self._pending_add[3]
            self._pending_add = None
            self._append_progress_plan(plan, intent)
        elif kind == "file" and self._pending_play is not None and self._pending_play[0] == token:
            item = self._playlist.item(self._pending_play[1])
            self._pending_play = None
            if item is not None and item.id == self._playlist.current_id:
                entry = plan.entries[0] if plan.entries else None
                self._load_file(item, entry)

    @Slot(str, int, str)
    def _on_progress_failed(self, kind: str, token: int, _code: str) -> None:
        if self._playback_closing:
            return
        if not self._progress_warning:
            self._progress_warning = True
            self.notice.emit("Не удалось сохранить или восстановить место просмотра", "warning")
        if kind == "worker":
            if self._pending_play is not None:
                self._on_progress_failed("file", self._pending_play[0], _code)
            if self._pending_add is not None:
                self._on_progress_failed("folder", self._pending_add[0], _code)
            return
        if kind == "file" and self._pending_play is not None and self._pending_play[0] == token:
            item = self._playlist.item(self._pending_play[1])
            self._pending_play = None
            if item is not None and item.id == self._playlist.current_id:
                self._load_file(item, None)
        elif kind == "folder" and self._pending_add is not None and self._pending_add[0] == token:
            _, files, _folder, intent = self._pending_add
            self._pending_add = None
            # Already scanned/track-accepted paths remain playable if storage
            # failed. No extra GUI stat or guessed historical position.
            ids = [item.id for path in files
                   if (item := self._playlist.add_verified_file(path, 0)) is not None]
            self.playlistChanged.emit()
            if ids and self._playlist.current is None and intent == self._play_intent:
                self.playItem(ids[0])

    # ------------------------------------------------------------ правка списка

    @Slot(str)
    def removeItem(self, item_id: str) -> None:
        playing = item_id == self._playlist.current_id
        if not self._playlist.remove(item_id):
            return
        self._progress_entries.pop(item_id, None)
        self.playlistChanged.emit()
        if not playing:
            return

        # Убрали то, что идёт прямо сейчас: включаем следующее или молчим.
        current = self._playlist.current
        if current is not None:
            self._play(current)
        else:
            self._stop_playing()

    @Slot()
    def clearPlaylist(self) -> None:
        self._play_intent += 1
        self._pending_add = None
        if self._progress_owner is not None:
            self._progress_owner.cancel("folder")
        self._cancel_sort()
        # «Очистить всё» относится и к папке, дорожки которой ещё разбирает
        # FFprobe. Иначе её текущий файл оставался открыт, а поздний ответ
        # мог снова показать вопрос уже поверх новой папки.
        self._forget_question()
        self._playlist.clear()
        self._stop_playing()
        self._progress_entries.clear()
        self.playlistChanged.emit()

    @Slot(str)
    def setOrder(self, order: str) -> None:
        """Сменить порядок и сразу пересортировать список."""
        if self._playback_closing:
            return
        known = {value for value, _label in ORDERS}
        self._order = order if order in known else ORDER_NAME
        self._cancel_sort()
        generation = self._sort_generation
        items, chosen = list(self._playlist.items), self._order

        def work(stop: Event) -> None:
            try:
                ordered = sort_items(items, chosen, stopped=stop.is_set)
            except InterruptedError:
                return
            if not stop.is_set():
                self._sortReady.emit(generation, [entry.id for entry in ordered])
        self._sort_jobs.submit(work)
        self.playlistChanged.emit()

    def _on_sorted(self, generation: int, item_ids: list[str]) -> None:
        if self._playback_closing or generation != self._sort_generation:
            return
        current = {entry.id: entry for entry in self._playlist.items}
        ordered = [current.pop(item_id) for item_id in item_ids if item_id in current]
        self._playlist.items = ordered + list(current.values())
        self.playlistChanged.emit()

    def _cancel_sort(self) -> None:
        self._sort_generation += 1
        self._sort_jobs.cancel()

    def seal_shutdown(self) -> None:
        if not self._playback_closing:
            self._remove_collection_listener()
            self._collection_timer.stop()
            self._checkpoint(force=True)
            self._pending_add = self._pending_play = None
            if self._progress_owner is not None:
                self._progress_owner.seal_shutdown()
            self._cancel_sort()
            self._sort_jobs.shutdown()
        super().seal_shutdown()

    @property
    def drained(self) -> bool:
        return (super().drained and self._sort_jobs.idle
                and (self._progress_owner is None or self._progress_owner.drained))

    def begin_shutdown(self) -> None:
        super().begin_shutdown()
        if self._progress_owner is not None:
            self._progress_owner.begin_shutdown()

    def shutdown(self) -> None:
        self.begin_shutdown()

    @Slot(str, int)
    def moveItem(self, item_id: str, position: int) -> None:
        self._cancel_sort()
        if self._playlist.move(item_id, position):
            self.playlistChanged.emit()

    # ------------------------------------------------------------ управление

    @Slot(str)
    def playItem(self, item_id: str) -> None:
        if self._playback_closing:
            return
        item = self._playlist.item(item_id)
        if item is None:
            return
        self._play_intent += 1
        self._playlist.start(item_id)
        self._play(item)

    @Slot()
    def playNext(self) -> None:
        if self._playback_closing:
            return
        self._play_intent += 1
        following = self._playlist.advance()
        if following is None:
            self.notice.emit("Плейлист закончился", "info")
            self._stop_playing()
            return
        self._play(following)

    @Slot()
    def playPrevious(self) -> None:
        if self._playback_closing:
            return
        self._play_intent += 1
        previous = self._playlist.retreat()
        if previous is not None:
            self._play(previous)

    @Slot()
    def togglePlayback(self) -> None:
        if self._playback_closing:
            return
        if self._pending_play is not None:
            return
        state = self._bookmark
        if state is not None and state.target is not None and state.deadline >= 0:
            if self._player is not None and self._player.ready_to_play and not self._player.paused:
                self._autoplay = False
                self._player.set_paused(True)
            else:
                self._autoplay = True
                self._start_when_open()
            return
        if state is not None and state.deadline < 0:
            state.target = None  # Explicit play accepts the current position.
            state.resumed_at = None
        if self._player is None or not self._player.ready_to_play:
            if self._player is not None and self._playlist.current_id:
                current = self._playlist.current
                # mpv forgets a source it could not open. In that state there
                # is no future stateChanged that could consume `_autoplay`, so
                # «Играть» must explicitly try the same playlist row again.
                # A source that is merely opening and an active link download
                # are left alone: restarting either would lose their progress.
                if (
                    current is not None
                    and not self._player.has_source
                    and not self._downloading
                ):
                    if current.kind != ITEM_FILE and self._copy.path:
                        self._play_local(self._copy.path)
                    else:
                        self._play(current)
                    return
                # Серия открывается, качается или проигрыватель поднимается
                # после падения — «не готов» здесь не значит «ничего не
                # открыто». Играла пятая серия, человек жал «Играть» в эту
                # секунду, и открывалась первая, а восстановление «с того же
                # места» терялось. Здесь «Играть» — «пусть идёт, как только
                # сможет»: снимет паузу `_start_when_open`.
                self._autoplay = True
                return
            # Ничего не открыто — начинаем с начала списка.
            if self._playlist.items:
                self.playItem(self._playlist.items[0].id)
            return
        resuming = self._player.paused
        self._player.set_paused(not resuming)
        if not resuming:
            self._checkpoint(force=True)
        if resuming:
            self._reveal_for_play()
        self.playbackChanged.emit()

    @Slot(float)
    def seekTo(self, position: float) -> None:
        if self._pending_play is not None:
            return
        if self._player is None or not self._player.ready_to_play or not self.seekable:
            return
        if not math.isfinite(position):
            return
        state = self._bookmark
        if state is not None:
            previous = state.target, state.resumed_at, state.sample, state.sample_floor_ms
            state.target, state.resumed_at, state.sample = None, None, None
            state.sample_floor_ms = time.monotonic_ns() // 1_000_000
        if not self._player.seek(max(0.0, float(position))):
            if state is not None and self._bookmark is state:
                state.target, state.resumed_at, state.sample, state.sample_floor_ms = previous
            log.debug("Плеер отклонил перемотку: источник потерял seekable")

    @Slot()
    def stop(self) -> None:
        self._play_intent += 1
        self._playlist.current_id = ""
        self._stop_playing()
        self.playlistChanged.emit()

    # ------------------------------------------------------------ внутреннее

    def _start_if_idle(self) -> None:
        """Первый добавленный ролик начинает играть сам.

        Пользователь пришёл сюда смотреть, а не нажимать «играть» после
        каждого добавления. Пополнять список это не мешает: играющий
        остаётся играть.
        """
        if self._playlist.current is None and self._playlist.items:
            self.playItem(self._playlist.items[0].id)

    def _on_state_changed(self) -> None:
        """Publish state and autoplay through the same current-player guard."""
        player = self._player
        super()._on_state_changed()
        if self._player is player:
            self._check_resume_deadline()
            self._start_when_open()

    def _observe_playback(self) -> None:
        super()._observe_playback()
        state = self._bookmark
        sample = getattr(self._player, "analytics_sample", None)
        if (state is None or not isinstance(sample, PlaybackSample)
                or sample.source != state.entry.path
                or (sample.generation, sample.backend) != state.generation
                or sample.sampled_at_ms < state.sample_floor_ms
                or not sample.ready or sample.seeking or sample.buffering or sample.pending
                or not math.isfinite(sample.position) or sample.position < 0
                or not math.isfinite(sample.duration) or sample.duration <= 0
                or not 0 <= time.monotonic_ns() // 1_000_000 - sample.sampled_at_ms <= 1000):
            return
        if state.target is not None:
            if not state.seek_sent or abs(sample.position - state.target) > 1:
                self._check_resume_deadline()
                return
            # A locally optimistic seek value has sample_mono_ms=0 and cannot
            # reach here. Only an accepted backend report releases the guard.
            state.target = None
            state.deadline = 0
            state.resumed_at = sample.position
            log.info("local_progress restore=confirmed file=%s", state.entry.file_id)
        elif state.resumed_at is not None and not sample.paused:
            if 0 < sample.position - state.resumed_at <= 3:
                feature_event("local_resume", event_id=state.event_id)
                state.resumed_at = None
            elif sample.position != state.resumed_at:
                state.resumed_at = sample.position
        previous = state.sample
        state.sample = sample
        state.sample_floor_ms = sample.sampled_at_ms + 1
        self._checkpoint(force=sample.ended or (previous is not None and previous.paused != sample.paused))

    def _checkpoint(self, *, force: bool = False) -> None:
        state = self._bookmark
        if state is None or state.sample is None or state.target is not None:
            return
        sample = state.sample
        now = time.monotonic()
        if not force and now - state.last_write < 10:
            return
        if self._progress().save(state.entry, sample.position, sample.duration, state.completed or sample.ended):
            state.last_write = now

    def _check_resume_deadline(self) -> None:
        state = self._bookmark
        if state is None or state.target is None or state.deadline <= 0 or time.monotonic() < state.deadline:
            return
        state.deadline = -1
        self._autoplay = False
        if self._player is not None:
            self._player.set_paused(True)
        self.notice.emit("Не удалось перейти к сохранённому месту. Выберите позицию или нажмите «Играть»", "warning")

    def system_suspend(self) -> None:
        self._checkpoint(force=True)
        super().system_suspend()

    def _start_when_open(self) -> None:
        """Снять паузу, как только файл открылся.

        Открытие асинхронное: в момент команды mpv ещё ничего не знает о
        файле, и снимать паузу тогда бесполезно — он поставит её обратно.
        """
        if self._playback_closing or not self._autoplay or self._player is None:
            return
        if not self._player.ready_to_play:
            return
        state = self._bookmark
        if state is not None and state.target is not None and not state.seek_sent:
            if not state.deadline:
                state.deadline = time.monotonic() + 5
            if not self.seekable:
                self._check_resume_deadline()
                return
            player = self._player
            state.seek_sent = True
            state.sample_floor_ms = time.monotonic_ns() // 1_000_000
            if not player.seek(min(state.target, player.duration), exact=True):
                state.seek_sent = False
                self._check_resume_deadline()
                return
            if self._player is not player or self._bookmark is not state or self._playback_closing:
                return
        self._autoplay = False
        if self._player.paused:
            self._player.set_paused(False)
        self.playbackChanged.emit()

    def _play(self, item: PlaylistItem) -> None:
        if self._playback_closing:
            return
        self._checkpoint(force=True)
        self._bookmark = None
        self._pending_play = None
        if self._progress_owner is not None:
            self._progress_owner.cancel("file")
        if item.kind == ITEM_FILE:
            self._autoplay = False
            self._stop_download()
            if self._player is not None and self._player.ready_to_play:
                self._player.set_paused(True)
            self._progress_serial += 1
            token = self._progress_serial
            self._pending_play = (token, item.id)
            known = self._progress_entries.get(item.id)
            folder = Path(known.folder_path) if known and known.folder_path else None
            if not self._progress().resolve("file", token, folder, [Path(item.source)]):
                self._on_progress_failed("file", token, "worker_error")
            return
        if not self._ensure_player():
            return

        assert self._player is not None
        self._source_title = item.title

        if item.kind != ITEM_FILE:
            # Ссылка сначала скачивается целиком: потоковое чтение источник
            # душит, и просмотр превращался в непрерывную буферизацию.
            # Окно покажем, когда будет что показывать.
            #
            # «Играть, как откроется» ставит `_play_local`, когда ссылка
            # скачается. Поставленное здесь, оно доставалось прежнему,
            # давно открытому файлу: первый же его доклад снимал паузу, и
            # серия на паузе сама начинала играть, пока ссылка качалась.
            self._autoplay = False
            self._start_download(item.source)

        self.sourceChanged.emit()
        self.playlistChanged.emit()
        self.playbackChanged.emit()

    def _load_file(self, item: PlaylistItem, entry: ProgressEntry | None) -> None:
        if self._playback_closing or not self._ensure_player():
            return
        assert self._player is not None
        source = entry.path if entry is not None else item.source
        if entry is not None:
            self._progress_entries[item.id] = entry
        state = self._bookmark = _BookmarkState(
            entry, target=entry.position if entry.position > 0 and not entry.completed else None,
        ) if entry is not None else None
        log.info("local_progress source_open file=%s resume=%s",
                 entry.file_id if entry is not None else "unknown", state.target is not None if state else False)
        self._autoplay = True
        self._source_title = item.title
        player = self._player
        if not self._load_analytics_media(
            source, content_id=content_identity("local", entry.file_id) if entry is not None else "", kind="local",
        ):
            return
        if self._player is not player or self._bookmark is not state or self._playback_closing:
            return
        sample = getattr(player, "analytics_sample", None)
        if state is not None and isinstance(sample, PlaybackSample):
            state.generation = sample.generation, sample.backend
        self._play_chosen_tracks_of(item.source)
        self._show_overlay()
        self.sourceChanged.emit()
        self.playlistChanged.emit()
        self.playbackChanged.emit()

    def _play_local(self, path: str) -> None:
        """Скачанный ролик открывается как обычный файл."""
        if self._playback_closing or self._player is None:
            return
        self._autoplay = True
        original_url = self._copy.source_url if path == self._copy.path else ""
        if not self._load_analytics_media(path, content_id=content_identity("url", original_url), kind="url"):
            return
        self._show_overlay()
        self.playbackChanged.emit()

    def _on_download_failed(self, _url: str, _message: str) -> None:
        """Не скачался — плейлист не должен на этом останавливаться.

        Повторять нечего: в плейлисте ролик остался, и включить его заново
        можно строкой списка.
        """
        if self._playback_closing:
            return
        following = self._playlist.advance()
        self.playlistChanged.emit()
        if following is not None:
            self._play(following)
            return
        self._stop_playing()

    def _stop_playing(self) -> None:
        # Полная остановка освобождает отдельный mpv-процесс и глобальные
        # горячие клавиши. Иначе после «Стоп»/конца плейлиста невидимый
        # процесс оставался до закрытия приложения и продолжал будить CPU.
        # _stop_player заодно инвалидирует уже запущенный yt-dlp, поэтому его
        # поздний результат не сможет самопроизвольно снова открыть ролик.
        self._checkpoint(force=True)
        self._pending_play = None
        if self._progress_owner is not None:
            self._progress_owner.cancel("file")
        self._bookmark = None
        self._autoplay = False
        self._stop_player()
        self._end_viewing_session()

    def _on_playback_finished(self) -> None:
        """Ролик доигран — включаем следующий сам, как и положено плейлисту."""
        if self._playback_closing:
            return
        if self._bookmark is not None:
            self._bookmark.completed = True
        self._checkpoint(force=True)
        if not self._settings.watch.autoplay_next:
            log.info("Ролик доигран, автопереход выключен")
            self._stop_playing()
            self.notice.emit("Ролик доигран. Автопереход выключен в настройках", "info")
            return

        log.info("Ролик доигран, перехожу к следующему")
        following = self._playlist.advance()
        self.playlistChanged.emit()
        if following is not None:
            self._play(following)
            return

        self._stop_playing()
        self.notice.emit("Плейлист закончился — окно убрано", "info")
