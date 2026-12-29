"""Dashboard reads run off the GUI thread and only while it is presented."""

from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, date, datetime
from threading import Event
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.core.achievements import achievement_views, inferred_records
from mediadl.core.statistics_periods import PERIODS, daily_history, period_rows
from mediadl.core.viewing_history import hexadecimal, history_title
from mediadl.database.statistics_repository import StatisticsRepository
from mediadl.services.statistics import RAW_ROWS, ArchiveHandler, get_archive
from mediadl.ui.controllers.background import LatestJob
from mediadl.utils.formatting import (
    format_duration,
    format_eta,
    format_seconds,
    format_size,
    plural,
)

log = logging.getLogger(__name__)


class StatisticsController(QObject):
    changed = Signal()
    _ready = Signal(object, object, str)
    _historyCommitted = Signal(str)

    def __init__(self, settings: AppSettings, archive: ArchiveHandler | None = None,
                 repository: StatisticsRepository | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._archive = archive if archive is not None else get_archive()
        self._repository = repository or StatisticsRepository()
        self._jobs = LatestJob(self)
        self._token = object()
        self._presented = False
        self._closing = False
        self._busy = False
        self._error = ""
        self._snapshot: dict[str, Any] = {"cards": [], "achievements": [], "days": []}
        self._data: dict[str, Any] | None = None
        self._last_level = settings.advanced.log_level
        self._pending_action = ""
        self._action_message = ""
        self._historyCommitted.connect(self._on_history_committed)
        listen = getattr(self._archive, "add_history_listener", None)
        self._remove_history_listener = listen(self._historyCommitted.emit) if listen else lambda: None
        self._action_timer = QTimer(self)
        self._action_timer.setSingleShot(True)
        self._action_timer.setInterval(15_000)
        self._action_timer.timeout.connect(self._on_action_timeout)
        self._ready.connect(self._on_ready)
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.refresh)

    @Property("QVariantMap", notify=changed)
    def snapshot(self) -> dict[str, Any]:
        return self._snapshot

    @Property(bool, notify=changed)
    def busy(self) -> bool:
        return self._busy

    @Property(str, notify=changed)
    def error(self) -> str:
        return self._error

    @Property(bool, notify=changed)
    def actionBusy(self) -> bool:
        return bool(self._pending_action)

    @Property(str, notify=changed)
    def actionMessage(self) -> str:
        return self._action_message

    def _history_action(self, kind: str, data: dict[str, Any]) -> bool:
        if (self._closing or not self._presented or self._pending_action or self._archive is None
                or self._settings.advanced.log_level not in {"INFO", "DEBUG"}):
            return False
        event = uuid.uuid4().hex
        if not self._archive.record_history_action(kind, data, event_id=event):
            self._action_message = "Не удалось поставить изменение в очередь. Повторите позже."
            self.changed.emit()
            return False
        self._pending_action = event
        self._action_message = "Сохраняем изменение…"
        self._action_timer.start()
        self.changed.emit()
        return True

    @Slot(str, bool, result=bool)
    def setHistoryFavorite(self, content: str, favorite: bool) -> bool:
        rows = self._snapshot.get("viewingHistory", {}).get("history", [])
        if not any(row["id"] == content for row in rows):
            return False
        return self._history_action("favorite", {"id": content, "value": favorite})

    @Slot(str, result=bool)
    def removeHistoryCollection(self, collection: str) -> bool:
        rows = self._snapshot.get("viewingHistory", {}).get("collections", [])
        if not any(row["id"] == collection for row in rows):
            return False
        return self._history_action("remove_collection", {"id": collection})

    @Slot(str, result=bool)
    def recordRecapOpened(self, month: str) -> bool:
        rows = self._snapshot.get("viewingHistory", {}).get("months", [])
        if not any(row["month"] == month for row in rows):
            return False
        return self._history_action("recap", {"month": month})

    @Slot(str)
    def _on_history_committed(self, event: str) -> None:
        if self._closing:
            return
        if event == self._pending_action:
            self._pending_action = ""
            self._action_timer.stop()
            self._action_message = "Изменение сохранено"
            self.changed.emit()
        if self._presented:
            self.refresh()

    @Slot()
    def _on_action_timeout(self) -> None:
        self._pending_action = ""
        self._action_message = "Сохранение пока не подтверждено. Обновите статистику перед повтором."
        self.changed.emit()

    @Slot(bool)
    def setPresented(self, presented: bool) -> None:
        if self._closing or self._presented == presented:
            return
        self._presented = presented
        if presented:
            self._timer.start()
            self.refresh()
        else:
            self._timer.stop()
            self._token = object()
            self._jobs.cancel()
            self._busy = False
            self.changed.emit()

    @Slot()
    def updatePresentation(self) -> None:
        """Settings change the cached view, never schedule a dashboard read."""
        level = self._settings.advanced.log_level
        if level == self._last_level:
            return
        self._last_level = level
        if self._presented and self._data is not None and not self._closing:
            self._snapshot = self._view(self._data)
            self.changed.emit()

    @Slot()
    def refresh(self) -> None:
        if self._closing or not self._presented:
            return
        token = self._token = object()
        repository, archive = self._repository, self._archive
        self._busy = True
        self.changed.emit()

        def read(stop: Event) -> None:
            try:
                if stop.is_set():
                    return
                result = repository.snapshot()
                if stop.is_set():
                    return
                result["archive"] = archive.snapshot() if archive is not None else {}
            except Exception:
                log.exception("Не удалось прочитать статистику")
                if not stop.is_set():
                    self._ready.emit(token, None, "Не удалось обновить статистику")
            else:
                if not stop.is_set():
                    self._ready.emit(token, result, "")

        self._jobs.submit(read)

    @Slot(object, object, str)
    def _on_ready(self, token: object, data: object, error: str) -> None:
        if self._closing or not self._presented or token is not self._token:
            return
        self._busy = False
        self._error = error
        if isinstance(data, dict):
            self._data = data
            self._last_level = self._settings.advanced.log_level
            self._snapshot = self._view(data)
        self.changed.emit()

    def _view(self, data: dict[str, Any]) -> dict[str, Any]:
        result = dict(data)
        count, size = data["downloads"], data["bytes"]
        archive = data.get("archive", {})
        level = self._settings.advanced.log_level

        def card(title: str, value: str, hint: str, required: str = "", *, advanced: bool = False) -> dict[str, Any]:
            enabled = not required or level in ({"INFO", "DEBUG"} if required == "INFO" else {"DEBUG"})
            return {"title": title, "value": value, "hint": hint if enabled else "Доступно при " + required,
                    "enabled": enabled, "advanced": advanced}

        cpu, rss = archive.get("cpu_percent"), archive.get("rss_bytes")
        result["cards"] = [
            card("Завершено загрузок", str(count), "С начала сбора и из сохранённой истории"),
            card("Медиатека", format_size(size), "Объём успешно сохранённых файлов"),
            card("Видео и музыка", format_duration(data["duration"]), "Суммарная длительность файлов"),
            card("Время с MDA", format_duration(archive.get("uptime_seconds", 0)), "Без сна устройства · с начала сбора", "INFO"),
            card("Средняя нагрузка CPU", f"{cpu:.1f}%" if cpu is not None else "—", "Дерево MDA · 100% = одно ядро", "DEBUG", advanced=True),
            card("Средняя память", format_size(int(rss)) if rss is not None else "—", "Сумма RSS дерева MDA, общие страницы могут повторяться", "DEBUG", advanced=True),
        ]
        playback = archive.get("playback", {})

        def amount(key: str) -> float:
            return max(0.0, float(playback.get(key, 0)))

        watched, media, room = amount("watched"), amount("media"), amount("room")
        covered, buffered = amount("covered"), amount("buffered")
        observed, good = amount("sync_observed"), amount("sync_good")
        debug_watched = amount("debug_watched")
        content = archive.get("content", {})
        history = archive.get("viewing_history", {})
        counters = history.get("counters", {})

        def percent(value: float, total: float) -> str:
            return f"{min(100.0, 100 * value / total):.1f}%" if total > 0 else "—"

        view_cards = [
            card("Время просмотра", format_duration(watched), "Подтверждённое движение видео · без пауз и сна", "INFO"),
            card("Время в новой истории", format_duration(counters.get("logical_watched", 0)),
                 "Логические просмотры с устойчивой связью между открытиями · с начала нового учёта", "INFO", advanced=True),
            card("Продолжено видео", str(int(counters.get("continued_sources", 0))),
                 "Возвращение к ранее начатому видео в новом логическом просмотре", "INFO"),
            card("Пересмотрено видео", str(int(counters.get("rewatched_sources", 0))),
                 "Не менее половины одного источника в двух логических просмотрах", "INFO"),
            card("Активных дней", str(int(history.get("active_days", 0))),
                 "Дни с подтверждённым движением · местная дата в момент просмотра", "INFO"),
            card("Логических сеансов", str(int(history.get("sessions", 0))),
                 "Один сеанс может продолжаться после передачи между режимами", "INFO", advanced=True),
            card("Типичный сеанс · p50", format_duration(history.get("session_p50")) if history.get("session_p50") is not None else "—",
                 "Половина наблюдавшихся сеансов короче этого времени", "INFO", advanced=True),
            card("Длинные сеансы · p95", format_duration(history.get("session_p95")) if history.get("session_p95") is not None else "—",
                 "95% наблюдавшихся сеансов не длиннее этого времени", "INFO", advanced=True),
            card("Финалы без длительности", str(int(counters.get("unknown_duration_finals", 0))),
                 "Подтверждённый финал при неизвестной длительности · отдельно от точного процента", "INFO", advanced=True),
            card("Без местной даты", format_duration(counters.get("calendar_unknown_seconds", 0)),
                 "Просмотр сохранён, дата неизвестна из-за разрыва наблюдений или смены часов", "INFO", advanced=True),
            card("Просмотров начато", str(int(amount("started"))), "Открытия с фактическим воспроизведением", "INFO", advanced=True),
            card("Досмотрено", str(int(amount("completed"))), "Финал и не менее 90% реального покрытия", "INFO"),
            card("Медиавремя", format_duration(media), "Пройдено по таймлайну с учётом скорости", "INFO", advanced=True),
            card("Покрыто в просмотрах", format_duration(covered), "Повторы участков одного открытия не удваиваются", "INFO", advanced=True),
            card("Повторы в одном открытии", format_duration(max(0, media - covered)),
                 "Повторы внутри открытий · прежняя методика без связи между ними", "INFO", advanced=True),
            card("Продолжений просмотра", str(int(amount("local_resumes"))),
                 "Подтверждённое воспроизведение после возврата к сохранённой позиции", "INFO", advanced=True),
            card("На паузе", format_duration(amount("paused")), "Наблюдавшиеся паузы готового плеера", "INFO", advanced=True),
            card("Ошибки плеера", str(int(amount("failures"))), "Подтверждённые отказы и аварийные завершения", "INFO", advanced=True),
            card("Разных источников", str(int(content.get("sources", 0))),
                 "Подтверждённый просмотр с устойчивым ID · с начала нового учёта", "INFO", advanced=True),
            card("Уникальное покрытие", format_duration(content.get("covered", 0)),
                 "Объединение участков источника, включая прежние открытия · нижняя граница при пропусках", "INFO"),
            card("Повторные участки", format_duration(content.get("repeated", 0)),
                 "Повторно пройденные участки распознанных источников · включая прежние открытия", "INFO"),
            card("Разных досмотров", str(int(content.get("completions", 0))),
                 "Финал и не менее 90% покрытия источника · каждый считается один раз", "INFO"),
            card("Повторно открыто", str(int(content.get("returned", 0))),
                 "Источники с воспроизведением в двух и более открытиях", "INFO", advanced=True),
            card("Без точного учёта повторов", format_duration(content.get("unknown_media", 0)),
                 "Медиавремя без устойчивого ID или полного покрытия · не считается повтором", "INFO", advanced=True),
            card("Неполное покрытие", str(int(content.get("limited_sources", 0))),
                 "Источники с ограниченной детализацией · их покрытие является нижней границей", "INFO", advanced=True),
        ]
        room_cards = [
            card("Просмотр в комнатах", format_duration(room), "Ваш плеер действительно играет во время членства", "INFO"),
            card("Доля просмотра в комнате", percent(room, watched), "От всего измеренного времени воспроизведения", "INFO"),
            card("Наблюдалась синхронизация", format_duration(observed), "Только свежие данные с достоверной оценкой часов", "DEBUG", advanced=True),
            card("В выбранном допуске", percent(good, observed), "Расхождение до 0,2 с · среди достоверных замеров", "DEBUG", advanced=True),
        ]
        confirmed = archive.get("confirmed_rooms", {})
        room_counters = confirmed.get("counters", {})
        has_room_evidence = confirmed.get("scopes", 0) > 0
        room_coverage = "Только подтверждённые интервалы участников, давших согласие · остальные неизвестны"

        def room_amount(key: str) -> int | None:
            value = room_counters.get(key)
            return value if has_room_evidence and type(value) is int and value >= 0 else None

        def room_duration(key: str) -> str:
            value = room_amount(key)
            return format_duration(value / 1000) if value is not None else "—"

        def room_count(key: str) -> str:
            value = room_amount(key)
            return str(value) if value is not None else "—"

        populations = [(size, room_amount("own_population_ms:" + str(size))) for size in range(1, 11)]
        population_time = sum(value for _, value in populations if value is not None)
        population_work = sum(size * value for size, value in populations if value is not None)
        room_cards.extend([
            card("Подтверждено вместе", room_duration("together_ms"), room_coverage, "INFO"),
            card("Совместных сеансов", room_count("shared_sessions"),
                 "Не менее минуты подтверждённого просмотра вместе в одной комнате · с начала нового учёта", "INFO"),
            card("Средний размер компании", f"{population_work / population_time:.1f}" if population_time else "—",
                 "С подтверждённым просмотром, включая вас · взвешено вашим временем · " + room_coverage, "INFO"),
            card("Моя очередь · играли", room_count("queue_played"),
                 "Ваши добавления, у которых подтверждено воспроизведение", "INFO"),
            card("Моя очередь · вместе", room_count("queue_substantial"),
                 "Ваши добавления с не менее чем пятью минутами подтверждённого просмотра вместе", "INFO"),
            card("Подготовлено вечеров", room_count("hosted_sessions"),
                 "Созданные вами комнаты с не менее чем 20 минутами подтверждённого просмотра вместе", "INFO"),
            card("Совместные финалы · по комнатам", room_count("group_finals"),
                 "Сумма подтверждённых финалов в разных комнатах · один ролик может учитываться несколько раз", "INFO", advanced=True),
        ])
        for role, title in (("host", "Хозяин комнаты"), ("member", "Участник комнаты"),
                            ("controller", "Управляющий комнатой")):
            room_cards.append(card(title, room_duration("role_ms:" + role),
                                   "Время участия в этой роли · включает паузы просмотра", "INFO", advanced=True))
        confirmed_observed = room_amount("sync_observed_ms")
        confirmed_good = room_amount("sync_in_budget_ms")
        if confirmed_observed:
            room_cards.extend([
                card("Подтверждённая синхронизация", room_duration("sync_observed_ms"),
                     "Время достоверных технических наблюдений · " + room_coverage, "DEBUG", advanced=True),
                card("В допуске · подтверждено", percent(confirmed_good, confirmed_observed)
                     if confirmed_good is not None else "—",
                     "Доля подтверждённых технических наблюдений в допуске", "DEBUG", advanced=True),
            ])
        quality_cards = [
            card("Остановки буфера", str(int(amount("buffer_events"))), "После начала просмотра · при DEBUG", "DEBUG"),
            card("Ожидание буфера", format_duration(buffered), "Наблюдавшиеся интервалы буферизации", "DEBUG"),
            card("Доля буферизации", percent(buffered, debug_watched + buffered), "Только время, измеренное при DEBUG", "DEBUG"),
            card("Среднее рассогласование", f"{1000 * amount('drift_work') / observed:.0f} мс" if observed else "—",
                 "Абсолютная ошибка · взвешено временем валидных замеров", "DEBUG"),
            card("Время коррекции скорости", format_duration(amount("correction_time")), "Скорость отличается от 1× более чем на 0,1%", "DEBUG"),
            card("Объём коррекции", f"{amount('correction_work'):.2f} с", "Изменение медиавремени относительно 1×", "DEBUG"),
            card("Охват синхронизации", percent(observed, room), "Достоверные DEBUG-замеры / просмотр в комнате", "DEBUG"),
            card("Измерено при DEBUG", format_duration(debug_watched), "Технические данные не достраиваются за другие уровни", "DEBUG"),
        ]
        recoveries = amount("sleep_recoveries")
        cache_cards = [
            card("Готовые копии", str(int(amount("cache_hits"))), "Подтверждённое повторное использование копии", "INFO"),
            card("Использовано повторно", format_size(int(amount("cache_reused_bytes"))),
                 "Размер готовых копий, переданных плееру без скачивания", "INFO"),
            card("Возвращения после сна", str(int(recoveries)), "Подтверждённое движение видео после пробуждения", "INFO"),
            card("Среднее восстановление", format_duration(amount("sleep_recovery_seconds") / recoveries) if recoveries else "—",
                 "От пробуждения до подтверждённого движения видео", "INFO", advanced=True),
            card("Возвраты между режимами", str(int(amount("handoff_restores"))),
                 "Подтверждённое восстановление прежнего участника и комнаты", "INFO"),
            card("После обрыва связи", str(int(amount("reconnect_restores"))),
                 "Прежняя комната восстановлена после переподключения", "INFO", advanced=True),
        ]
        owner_statistics = archive.get("owner_statistics", {})
        owner_rows = owner_statistics.get("servers", [])
        owner_counters = owner_statistics.get("counters", {})

        def owner_number(value: Any) -> int | float | None:
            return value if type(value) in {int, float} and 0 <= value < 2**63 and math.isfinite(value) else None

        def owner_amount(name: str) -> int | float | None:
            return owner_number(owner_counters.get(name)) if owner_rows else None

        def measurement(metrics: dict[tuple[str, str], dict[str, Any]], name: str,
                        field: str = "value") -> int | float | None:
            return owner_number(metrics.get((name, ""), {}).get(field))

        viewer_ms, shared_ms = owner_amount("viewer_ms"), owner_amount("shared_ms")
        publications = owner_amount("uploads_committed")
        owner_coverage = ("Подтверждённые интервалы согласившихся участников · пропуски неизвестны"
                          if owner_rows else "Нет сохранённых снимков владельца · получите снимок в разделе серверов")
        owner_cards = [
            card("Серверы под контролем", str(int(amount("owner_servers"))),
                 "Разные подтверждённые SSH-ключи с работающей службой MDA", "INFO"),
            card("Зрительские часы", f"{viewer_ms / 3_600_000:.1f} ч" if viewer_ms is not None else "—",
                 "Сумма времени всех подтверждённо играющих · " + owner_coverage, "INFO"),
            card("Вместе на моих серверах", format_duration(shared_ms / 1000) if shared_ms is not None else "—",
                 "Время комнат с совместным воспроизведением · " + owner_coverage, "INFO"),
            card("Принято публикаций", str(int(publications)) if publications is not None else "—",
                 "Уникальные публикации с подтверждённой целостностью · с начала сохранённого учёта", "INFO"),
        ]
        result["ownerServers"] = []
        result["ownerServerListHint"] = ("Список последних снимков ограничен; общие итоги учитывают все сохранённые серверы."
                                         if owner_statistics.get("servers_truncated") is True else "")
        for server in owner_rows[:100]:
            latest = server.get("snapshot", {})
            analytics = latest.get("analytics", {})
            period_days = analytics.get("period_days")
            period_hint = f"За {period_days} дней последнего снимка" if type(period_days) is int else "За период последнего снимка"
            metrics = {(row["metric"], row["label"]): row for row in analytics.get("metrics", [])}

            matched = any((name, "") in metrics for name in (
                "eligible_cpu_seconds", "eligible_sample_seconds",
                "eligible_socket_seconds", "eligible_reserved_peer_seconds"))
            gap_seconds = owner_number(analytics.get("coverage", {}).get("observation_gap_seconds"))
            legacy_complete = gap_seconds is not None and gap_seconds == 0
            if matched:
                cpu_seconds = measurement(metrics, "eligible_cpu_seconds")
                uptime_seconds = measurement(metrics, "eligible_sample_seconds")
                socket_seconds = measurement(metrics, "eligible_socket_seconds")
                reserved_seconds = measurement(metrics, "eligible_reserved_peer_seconds")
            elif legacy_complete:
                cpu_seconds, uptime_seconds = measurement(metrics, "cpu_seconds"), measurement(metrics, "uptime_seconds")
                socket_seconds = measurement(metrics, "socket_seconds")
                reserved_seconds = measurement(metrics, "reserved_peer_seconds")
            else:
                cpu_seconds = uptime_seconds = socket_seconds = reserved_seconds = None
            cpu_percent = owner_number(cpu_seconds / uptime_seconds * 100) if cpu_seconds is not None and uptime_seconds else None
            ratio_hint = period_hint + " · только согласованные наблюдавшиеся интервалы"
            memory = owner_number(latest.get("process_rss_bytes"))
            memory_title, memory_hint = "RSS процесса", "Последний SSH-снимок · RSS не равна уникальной физической памяти"
            if memory is None:
                rss_total, rss_count = measurement(metrics, "rss_bytes"), measurement(metrics, "rss_bytes", "count")
                memory = rss_total / rss_count if rss_total is not None and rss_count else None
                memory_title, memory_hint = "Средняя RSS процесса", period_hint + " · среднее наблюдавшихся замеров"
            lag = measurement(metrics, "loop_lag_ms", "p95_upper_ms")
            median_lag = measurement(metrics, "loop_lag_ms", "p50_upper_ms")
            available_total = measurement(metrics, "system_available_bytes")
            available_count = measurement(metrics, "system_available_bytes", "count")
            available_memory = available_total / available_count if available_total is not None and available_count else None
            disk_free = owner_number(latest.get("disk_free_bytes"))
            cost = analytics.get("cost", {})
            estimate = owner_number(cost.get("estimated_cost")) if cost.get("available") is True else None
            cost_days = cost.get("period_days")
            cost_hint = (f"По тарифу владельца за {cost_days} дней" if type(cost_days) is int else "По тарифу владельца за период")
            cost_hint += " · оценка по байтам приложения, не счёт провайдера"
            probe = latest.get("external_probe", {})
            probe_label = {"success": "Ответил", "failed": "Не ответил", "cancelled": "Отменена"}.get(probe.get("outcome"), "—")
            uptime = owner_number(latest.get("uptime_seconds"))
            unique_bytes = measurement(metrics, "upload_unique_bytes")
            transport_bytes = measurement(metrics, "upload_transport_bytes")
            physical = latest.get("media", {})
            physical_bytes = owner_number(physical.get("bytes"))
            played_rooms = owner_number(server.get("lifetime", {}).get("rooms_with_shared_play"))
            restarts = owner_number(latest.get("restarts"))
            current_epoch = next((row for row in analytics.get("epochs", [])
                                  if row.get("id") == analytics.get("epoch")), None)
            ready_label = ("Подтверждена" if current_epoch.get("ready") else "Не подтверждена") if current_epoch else "—"
            details = [
                card("Время работы процесса", format_duration(uptime) if uptime is not None else "—",
                     "Последний SSH-снимок · перезапуски и пробелы учитываются отдельно", "INFO"),
                card("Готовность текущего запуска", ready_label,
                     "Подтверждение готовности службы в текущем запуске · не заменяет внешнюю пробу", "INFO"),
                card("Перезапуски службы", str(int(restarts)) if restarts is not None else "—",
                     "Счётчик systemd последнего снимка · не число всех аварий за историю", "INFO"),
                card("Пропуски наблюдения", format_duration(gap_seconds) if gap_seconds is not None else "—",
                     period_hint + " · неизвестные интервалы не считаются нулевой нагрузкой", "INFO"),
                card("Комнат с совместным просмотром", str(int(played_rooms)) if played_rooms is not None else "—",
                     "Не менее минуты подтверждённого просмотра вместе · за сохранённую историю", "INFO"),
                card("Активных соединений · среднее", f"{socket_seconds / uptime_seconds:.2f}"
                     if socket_seconds is not None and uptime_seconds else "—",
                     ratio_hint + " · активные sockets; резерв членства не включён", "INFO"),
                card("Резерв участников · среднее", f"{reserved_seconds / uptime_seconds:.2f}"
                     if reserved_seconds is not None and uptime_seconds else "—",
                     ratio_hint + " · восстановимое членство без активного socket", "INFO"),
                card("CPU службы · среднее", f"{cpu_percent:.1f}%" if cpu_percent is not None else "—",
                     ratio_hint + " · 100% = одно ядро", "DEBUG"),
                card(memory_title, format_size(int(memory)) if memory is not None else "—", memory_hint, "DEBUG"),
                card("Доступная память системы · среднее", format_size(int(available_memory)) if available_memory is not None else "—",
                     period_hint + " · среднее наблюдавшихся замеров всей машины", "DEBUG"),
                card("Цикл событий · p50", f"≤ {median_lag:g} мс" if median_lag is not None else "—",
                     period_hint + " · верхняя граница корзины гистограммы", "DEBUG"),
                card("Цикл событий · p95", f"≤ {lag:g} мс" if lag is not None else "—",
                     period_hint + " · верхняя граница корзины гистограммы", "DEBUG"),
                card("Свободное место", format_size(int(disk_free)) if disk_free is not None else "—",
                     "Последний SSH-снимок · свободное место всего файлового раздела", "INFO"),
                card("Медиа на диске", ("Не менее " if physical.get("incomplete") else "")
                     + format_size(int(physical_bytes)) if physical_bytes is not None else "—",
                     "Последний SSH-снимок · готовые и частичные файлы", "INFO"),
                card("Принятые уникальные байты", format_size(int(unique_bytes)) if unique_bytes is not None else "—",
                     period_hint + " · завершённые публикации с проверенной целостностью", "INFO"),
                card("Получено при отправке", format_size(int(transport_bytes)) if transport_bytes is not None else "—",
                     period_hint + " · байты транспорта, включая повторные попытки", "INFO"),
                card("Внешняя проба", probe_label,
                     "Одна проверка с этого компьютера · неизвестные интервалы не оцениваются", "INFO"),
                card("Расчёт по тарифу", f"{estimate:.2f} {cost.get('currency', '')}" if estimate is not None else "—",
                     cost_hint if estimate is not None else "Тариф или измеренные данные недоступны", "INFO"),
            ]
            captured = server.get("captured_utc")
            try:
                stamp = datetime.fromisoformat(captured.replace("Z", "+00:00")) if isinstance(captured, str) else None
                captured_label = stamp.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC") if stamp is not None and stamp.tzinfo is not None else "Время снимка неизвестно"
            except ValueError:
                captured_label = "Время снимка неизвестно"
            coverage_hint = "Только наблюдавшиеся данные · пропуски не равны нулю"
            observed_days = server.get("observed_days")
            if type(observed_days) is int:
                coverage_hint += f" · дней наблюдений: {observed_days}"
            restore_gaps = server.get("coverage", {}).get("restore_gaps", 0)
            if restore_gaps:
                coverage_hint += f" · разрывов после восстановления: {restore_gaps}"
            coverage = analytics.get("coverage", {})
            if any(coverage.get("truncated", {}).values()):
                coverage_hint += " · детализация снимка ограничена"
            if coverage.get("invalid_fields") or any(coverage.get("invalid_rows", {}).values()):
                coverage_hint += " · часть показателей недоступна"
            result["ownerServers"].append({"id": server["id"], "label": server.get("label") or "Сохранённый сервер",
                "capturedLabel": captured_label, "coverageHint": coverage_hint,
                "enabled": level in {"INFO", "DEBUG"}, "rows": details})
        # Preserve the old flat projection for consumers; groups own display.
        result["groups"] = [{"title": "Загрузки", "cards": result["cards"][:3]},
                            {"title": "Мой просмотр", "cards": view_cards},
                            {"title": "Комнаты", "cards": room_cards},
                            {"title": "Качество", "cards": quality_cards, "advanced": True},
                            {"title": "Кеш и возврат", "cards": cache_cards},
                            {"title": "Мои серверы", "cards": owner_cards},
                            {"title": "Общее", "cards": result["cards"][3:]}]
        # IDs belong to metrics/awards, not to their navigation position.
        for group_id, group in enumerate(result["groups"]):
            group["id"] = group_id
        result["groups"].insert(0, result["groups"].pop())
        result["watchEnabled"] = level in {"INFO", "DEBUG"}
        result["viewingHistory"] = self._history_view(history)
        result["insights"] = [
            {"text": "В комнатах прошло " + percent(room, watched) + " вашего измеренного просмотра",
             "enabled": level in {"INFO", "DEBUG"}, "required": "INFO", "group": 2},
            {"text": "Повторные участки составили " + percent(max(0, media - covered), media)
                     + " медиавремени в этих открытиях",
             "enabled": level in {"INFO", "DEBUG"}, "required": "INFO", "group": 1},
            {"text": "В допуске синхронизации " + percent(good, observed)
                     + "; охват достоверными замерами " + percent(observed, room),
             "enabled": level == "DEBUG", "required": "DEBUG", "advanced": True, "group": 3},
        ]
        awards = data.get("achievements")
        if awards is None:
            awards = inferred_records("downloads", data)
        view_awards = archive.get("achievements")
        if view_awards is None:
            view_awards = inferred_records("playback", playback)
        result["achievements"] = achievement_views([*awards, *view_awards], level)
        # Public snapshots must not carry raw secret conditions/evidence in a
        # nested archive after the top-level rows have been redacted.
        result["archive"] = {key: value for key, value in archive.items() if key != "achievements"}
        today = date.today()
        def download_label(value: int) -> str:
            return f"{value} " + plural(value, "загрузка", "загрузки", "загрузок")

        result["days"] = []
        for row in daily_history(data["days"], today):
            day = date.fromisoformat(row["day"])
            daily_count, daily_bytes = int(row.get("count", 0)), int(row.get("bytes", 0))
            result["days"].append({"key": day.isoformat(), "day": day.strftime("%d.%m"),
                "dateLabel": day.strftime("%d.%m.%Y"), "count": daily_count, "bytes": daily_bytes,
                "valueLabel": download_label(daily_count), "detail": "Сохранено: " + format_size(daily_bytes)})
        maximum = max(1, max(row["count"] for row in result["days"]))
        for row in result["days"]:
            row["fraction"] = row["count"] / maximum
        watch_days = {row["day"]: row["seconds"] for row in archive.get("playback_days", [])}
        utc_today = datetime.now(UTC).date()

        def watch_label(seconds: float) -> str:
            if seconds <= 0:
                return "0 секунд"
            return format_seconds(seconds) if seconds < 60 else format_eta(seconds)

        result["watchDays"] = [
            {"key": day.isoformat(), "day": day.strftime("%d.%m"), "dateLabel": day.strftime("%d.%m.%Y"),
             "count": watch_days.get(day.isoformat(), 0) / 60,
             "seconds": watch_days.get(day.isoformat(), 0),
             "valueLabel": watch_label(watch_days.get(day.isoformat(), 0)),
             "detail": format_seconds(watch_days.get(day.isoformat(), 0)) + " подтверждённого просмотра · UTC"}
            for day in (date.fromisoformat(row["day"]) for row in daily_history(
                [{"day": key} for key in watch_days], utc_today))
        ]
        maximum_seconds = max(1.0, max(row["seconds"] for row in result["watchDays"]))
        for row in result["watchDays"]:
            row["fraction"] = row["seconds"] / maximum_seconds
        result["downloadTotals"] = {
            str(period): "За период: " + download_label(sum(
                row["count"] for row in period_rows(result["days"], period, today)))
            + " · " + format_size(sum(row["bytes"] for row in period_rows(result["days"], period, today)))
            for period in PERIODS
        }
        result["watchTotals"] = {}
        for period in PERIODS:
            seconds = sum(row["seconds"] for row in period_rows(result["watchDays"], period, utc_today))
            exact = " · " + format_duration(seconds) if seconds >= 60 else ""
            result["watchTotals"][str(period)] = "За период: " + watch_label(seconds) + " просмотра" + exact
        result["downloadReferenceDay"] = today.isoformat()
        result["watchReferenceDay"] = utc_today.isoformat()
        result["storage"] = ("Журнал: " + str(archive.get("raw_rows", 0)) + " / "
                             + str(archive.get("raw_limit", RAW_ROWS)) + " записей · "
                             + format_size(archive.get("raw_bytes", 0))
                             + " · Сводок: " + str(archive.get("rollup_rows", 0))
                             + " · Событий в сводках: " + str(archive.get("rolled_events", 0)))
        result["dropped"] = archive.get("dropped", 0)
        result["archiveError"] = archive.get("error", "")
        return result

    def _history_view(self, history: dict[str, Any]) -> dict[str, Any]:
        """Project one bounded cached snapshot; controls never query the archive."""
        counters = history.get("counters", {})
        rows: list[dict[str, Any]] = []
        for source in history.get("history", [])[:100]:
            content = source.get("id", "")
            if not hexadecimal(content, 64):
                continue
            title = history_title(str(source.get("title", ""))) or "Видео " + content[:8]
            duration = max(0.0, float(source.get("duration") or 0))
            covered = max(0.0, float(source.get("covered") or 0))
            limited = bool(source.get("limited") or source.get("history_limited"))
            coverage = ("Не менее " if limited else "") + f"{min(100, covered / duration * 100):.1f}%" if duration else "Длительность неизвестна"
            flags = [label for key, label in (("completed", "Досмотрено"), ("continued", "Продолжено"),
                     ("repeated", "Пересмотрено"), ("unknown_final", "Финал без известной длительности")) if source.get(key)]
            last = source.get("last", 0)
            try:
                last_label = datetime.fromtimestamp(last).astimezone().strftime("%d.%m.%Y %H:%M") if last else "Дата неизвестна"
            except (ValueError, OverflowError, OSError):
                last_label = "Дата неизвестна"
            rows.append({"id": content, "title": title, "favorite": bool(source.get("favorite")),
                         "coverage": coverage, "coverageFraction": min(1.0, covered / duration) if duration else 0,
                         "durationKnown": duration > 0, "limited": limited,
                         "detail": "Просмотрено " + format_duration(source.get("watched", 0))
                             + " · открытий: " + str(int(source.get("visits", 0))),
                         "coverageDetail": "Покрыто " + format_duration(covered)
                             + (" из " + format_duration(duration) if duration else " · процент не рассчитывается")
                             + (" · сохранённая нижняя граница" if limited else ""),
                         "lastLabel": last_label, "status": " · ".join(flags) or "В процессе"})
        today = date.today()
        days: list[dict[str, Any]] = []
        for row in daily_history(history.get("days", []), today):
            day = date.fromisoformat(row["day"])
            seconds = max(0.0, float(row.get("seconds", 0)))
            days.append({"key": day.isoformat(), "day": day.strftime("%d.%m"),
                         "dateLabel": day.strftime("%d.%m.%Y"), "count": seconds / 60, "seconds": seconds,
                         "valueLabel": format_seconds(seconds) if seconds < 60 else format_eta(seconds),
                         "detail": "В комнате: " + format_duration(row.get("room", 0))
                             + " · местная дата в момент просмотра"})
        maximum = max(1.0, max((row["seconds"] for row in days), default=0))
        for row in days:
            row["fraction"] = row["seconds"] / maximum
        totals = {}
        for period in PERIODS:
            seconds = sum(row["seconds"] for row in period_rows(days, period, today))
            totals[str(period)] = "За период: " + format_duration(seconds) + " · новый учёт местных дат"
        months = []
        month_rows = history.get("months", [])
        month_lookup = {row["month"]: row for row in month_rows}
        for row in month_rows:
            month = row["month"]
            year, number = map(int, month.split("-"))
            previous = f"{year if number > 1 else year - 1:04d}-{number - 1 if number > 1 else 12:02d}"
            prior = month_lookup.get(previous)
            comparison = "Нет наблюдений за " + previous + "; сравнение неизвестно"
            if prior is not None:
                difference = float(row["seconds"]) - float(prior["seconds"])
                comparison = ("На " + format_duration(abs(difference))
                              + (" больше" if difference >= 0 else " меньше") + ", чем за " + previous)
                if prior["seconds"] > 0:
                    comparison += f" ({difference / prior['seconds'] * 100:+.1f}%)"
            months.append({"month": month, "label": f"{number:02d}.{year:04d}",
                           "watched": format_duration(row["seconds"]), "activeDays": int(row["active_days"]),
                           "sources": int(row["sources"]), "comparison": comparison,
                           "hint": "Только наблюдавшиеся местные даты с начала нового учёта. Неполные месяцы не достраиваются; видео считается после минуты просмотра."})
        collections = [{"id": row["id"], "name": history_title(str(row["name"])) or "Коллекция",
                        "detail": f"Видео: {int(row['size'] or 0)} · досмотрено: {int(row['completed'] or 0)} · начато без финала: {int(row['pending'] or 0)}"}
                       for row in history.get("collections", []) if hexadecimal(row.get("id"), 32)]
        tracks = [{"label": ("Аудио" if row["channel"] == "audio" else "Субтитры")
                   + " · " + ("выключены" if row["language"] == "off" else row["language"] or "язык неизвестен")
                   + (" · выбраны явно" if row["explicit"] else " · наблюдались"),
                   "detail": format_duration(row["seconds"])} for row in history.get("tracks", [])]
        hours = []
        for row in history.get("hours", []):
            offset = int(row["offset"])
            hours.append({"label": f"{int(row['hour']):02d}:00 · UTC{'+' if offset >= 0 else '-'}{abs(offset) // 60:02d}:{abs(offset) % 60:02d}",
                          "detail": format_duration(row["seconds"])})
        return {"history": rows, "days": days, "totals": totals, "referenceDay": today.isoformat(),
                "months": months, "collections": collections, "tracks": tracks, "hours": hours,
                "calendarHint": "Без достоверной местной даты: " + format_duration(counters.get("calendar_unknown_seconds", 0))
                    + ". Старый график UTC показан отдельно."}

    def seal_shutdown(self) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._remove_history_listener()
        self._action_timer.stop()
        self._timer.stop()
        self._token = object()
        self._busy = False
        self._jobs.shutdown()
