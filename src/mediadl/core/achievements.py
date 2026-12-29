"""Versioned achievement conditions. No Qt, storage, logging or side effects."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class Achievement:
    id: str
    condition_version: int
    title: str
    hint: str
    scope: str
    group: int
    required: str
    goals: tuple[tuple[str, float], ...]
    hidden: bool = False
    advanced: bool = False

    def definition(self) -> dict[str, Any]:
        return asdict(self)


# Catalogue IDs are used only where the actual condition agrees. Existing
# opening/room milestones must not masquerade as unique/group completions.
DEFINITIONS = (
    Achievement("download.first", 1, "Первый кадр", "Завершите первую загрузку", "downloads", 0, "", (("downloads", 1),)),
    Achievement("download.collection", 1, "Своя коллекция", "Завершите десять загрузок", "downloads", 0, "", (("downloads", 10),)),
    Achievement("download.library", 1, "Большая медиатека", "Завершите сто загрузок", "downloads", 0, "", (("downloads", 100),)),
    Achievement("download.gigabyte", 1, "Первый гигабайт", "Сохраните 1 ГиБ файлов", "downloads", 0, "", (("bytes", 1024**3),)),
    Achievement("download.audio", 1, "На любой вкус", "Сохраните десять аудиозаписей", "downloads", 0, "", (("audio", 10),)),
    Achievement("download.keeper", 1, "Хранитель", "Сохраните 10 ГиБ файлов", "downloads", 0, "", (("bytes", 10 * 1024**3),)),
    Achievement("watch.minute", 1, "Начало истории", "Посмотрите минуту видео", "playback", 1, "INFO", (("watched", 60),)),
    Achievement("A01", 1, "Минута одной истории", "Посмотрите минуту в одном открытии ролика", "playback", 1, "INFO", (("longest_opening", 60),)),
    Achievement("A02", 1, "Час историй", "Накопите час реального просмотра", "playback", 1, "INFO", (("watched", 3600),)),
    Achievement("A03", 1, "Десять часов", "Накопите десять часов просмотра", "playback", 1, "INFO", (("watched", 36000),)),
    Achievement("A04", 1, "Сто часов историй", "Накопите сто часов реального просмотра", "playback", 1, "INFO", (("watched", 360000),)),
    Achievement("A05", 2, "До титров", "Досмотрите ролик с покрытием не менее 90%", "playback", 1, "INFO", (("any_completed", 1),)),
    Achievement("watch.ten_final_openings", 1, "Десять финалов", "Завершите десять подтверждённых просмотров", "playback", 1, "INFO", (("completed", 10),)),
    Achievement("A06", 1, "Десять разных историй", "Досмотрите десять разных источников с покрытием не менее 90%", "playback", 1, "INFO", (("unique_completed", 10),)),
    Achievement("A07", 1, "Пятьдесят финалов", "Досмотрите пятьдесят разных источников с покрытием не менее 90%", "playback", 1, "INFO", (("unique_completed", 50),)),
    Achievement("A08", 1, "Продолжение следует", "Вернитесь к отложенному ролику и досмотрите его", "playback", 1, "INFO", (("resumed_completed", 1),)),
    Achievement("A09", 1, "Вернулся к истории", "Продолжите и досмотрите пять разных отложенных роликов", "playback", 1, "INFO", (("resumed_completed", 5),)),
    Achievement("A10", 1, "Любимый повтор", "Посмотрите не менее половины одного ролика в двух отдельных просмотрах", "playback", 1, "INFO", (("rewatched_sources", 1),)),
    Achievement("A11", 1, "Открывая новое", "Посмотрите по минуте десять разных источников", "playback", 1, "INFO", (("meaningful_sources", 10),)),
    Achievement("A12", 1, "Своя подборка", "Досмотрите три ролика из явно сохранённой подборки", "playback", 1, "INFO", (("collection_completed_max", 3),)),
    Achievement("A13", 1, "Звук выбран", "Накопите пять минут воспроизведения подтверждённой выбранной аудиодорожки", "playback", 1, "INFO", (("explicit_audio_seconds", 300),)),
    Achievement("A14", 1, "Субтитры помогают", "Накопите тридцать минут с явно включёнными субтитрами", "playback", 1, "INFO", (("explicit_subtitles_seconds", 1800),)),
    Achievement("A15", 1, "Месяц историй", "Откройте итоги месяца с пятью существенными просмотрами", "playback", 1, "INFO", (("recap_sources", 5),)),
    Achievement("A16", 1, "Разные форматы", "Посмотрите по минуте локальный файл и видео по ссылке", "playback", 1, "INFO", (("substantial_local", 60), ("substantial_url", 60))),
    Achievement("watch.repeated", 1, "Любимый момент", "Повторно посмотрите пять минут участков видео", "playback", 1, "INFO", (("repeated", 300),)),
    Achievement("room.ten_minutes", 1, "Просмотр в комнате", "Посмотрите десять минут в комнате", "playback", 2, "INFO", (("room", 600),)),
    Achievement("room.hour", 1, "Час в комнате", "Накопите час просмотра в комнатах", "playback", 2, "INFO", (("room", 3600),)),
    Achievement("A17", 1, "Не в одиночку", "Накопите десять минут подтверждённого совместного просмотра", "playback", 2, "INFO", (("confirmed_together_ms", 600_000),)),
    Achievement("A18", 1, "Час вместе", "Накопите час подтверждённого совместного просмотра", "playback", 2, "INFO", (("confirmed_together_ms", 3_600_000),)),
    Achievement("A19", 1, "Общая история", "Накопите десять часов подтверждённого совместного просмотра", "playback", 2, "INFO", (("confirmed_together_ms", 36_000_000),)),
    Achievement("A20", 1, "Компания собралась", "Посмотрите не менее десяти минут втроём или большей компанией в одном сеансе", "playback", 2, "INFO", (("confirmed_population_ge_3_max_ms", 600_000),)),
    Achievement("A21", 1, "Большая компания", "Посмотрите не менее десяти минут впятером или большей компанией в одном сеансе", "playback", 2, "INFO", (("confirmed_population_ge_5_max_ms", 600_000),)),
    Achievement("A22", 1, "Полная комната", "Посмотрите не менее пяти минут вдесятером в одном сеансе", "playback", 2, "INFO", (("confirmed_population_ge_10_max_ms", 300_000),)),
    Achievement("A23", 1, "Общий финал", "Досмотрите ролик вместе с другим участником с реальным покрытием", "playback", 2, "INFO", (("confirmed_group_finals", 1),)),
    Achievement("A25", 1, "Хозяин вечера", "Создайте комнату, в которой состоится двадцать минут совместного просмотра", "playback", 2, "INFO", (("confirmed_hosted_shared_max_ms", 1_200_000),)),
    Achievement("A26", 1, "Надёжный организатор", "Создайте пять комнат с двадцатью минутами совместного просмотра", "playback", 2, "INFO", (("confirmed_hosted_sessions", 5),)),
    Achievement("A27", 1, "Мой выбор", "Ваш ролик из очереди проигран компанией не менее пяти минут", "playback", 2, "INFO", (("confirmed_queue_substantial", 1),)),
    Achievement("A28", 1, "Куратор", "Десять ваших роликов из очереди сыграны компанией по пять минут", "playback", 2, "INFO", (("confirmed_queue_substantial", 10),)),
    Achievement("sync.half_hour", 1, "В одном ритме", "Накопите 30 минут подтверждённого синхрона", "playback", 3, "DEBUG", (("sync_good", 1800),), advanced=True),
    Achievement("A53", 1, "Уже на месте", "Используйте готовую копию без скачивания", "playback", 4, "INFO", (("cache_hits", 1),)),
    Achievement("A54", 1, "Запас пригодился", "Повторно используйте 1 ГиБ готовых копий", "playback", 4, "INFO", (("cache_reused_bytes", 1024**3),)),
    Achievement("recovery.sleep", 1, "После сна", "Восстановите движение видео после пробуждения", "playback", 4, "INFO", (("sleep_recoveries", 1),)),
    Achievement("recovery.reconnect", 1, "Связь вернулась", "Вернитесь в прежнюю комнату после обрыва", "playback", 4, "INFO", (("reconnect_restores", 1),)),
    Achievement("recovery.handoff", 1, "Два режима", "Восстановите комнату при смене режима SteamOS", "playback", 4, "INFO", (("handoff_restores", 1),)),
    Achievement("owner.checked", 1, "Сервер под контролем", "Получите проверенный SSH-снимок работающего сервера MDA", "playback", 5, "INFO", (("owner_servers", 1),)),
    Achievement("A65", 1, "Сервер отвечает", "Подтвердите готовность своего сервера и успешную внешнюю пробу", "playback", 5, "INFO", (("owner_external_ready", 1),)),
    Achievement("A66", 1, "Первый общий сеанс", "Ваш сервер обслужил десять минут подтверждённого совместного просмотра", "playback", 5, "INFO", (("owner_shared_ms", 600_000),)),
    Achievement("A67", 1, "Час для компании", "Ваш сервер обслужил час подтверждённого зрительского времени", "playback", 5, "INFO", (("owner_viewer_ms", 3_600_000),)),
    Achievement("A68", 1, "Десять часов вместе", "Ваш сервер обслужил десять часов подтверждённого зрительского времени", "playback", 5, "INFO", (("owner_viewer_ms", 36_000_000),)),
    Achievement("A69", 1, "Сто часов историй", "Ваш сервер обслужил сто часов подтверждённого зрительского времени", "playback", 5, "INFO", (("owner_viewer_ms", 360_000_000),)),
    Achievement("A71", 1, "Первый приём", "Ваш сервер подтвердил первую публикацию с проверенной целостностью", "playback", 5, "INFO", (("owner_uploads_committed", 1),)),
    Achievement("A72", 1, "Десять публикаций", "Ваши серверы подтвердили десять уникальных завершённых публикаций", "playback", 5, "INFO", (("owner_uploads_committed", 10),)),
    Achievement("secret.watch.encore", 1, "Ещё один кадр", "Повторно посмотрите пятнадцать минут участков видео", "playback", 1, "INFO", (("repeated", 900),), hidden=True),
    Achievement("secret.cache.return", 1, "Невидимая страховка", "Используйте готовую копию и восстановите видео после сна", "playback", 4, "INFO", (("cache_hits", 1), ("sleep_recoveries", 1)), hidden=True),
)


def counters_with_derived(counters: dict[str, float]) -> dict[str, float]:
    return {**counters, "repeated": max(0.0, counters.get("media", 0) - counters.get("covered", 0)),
            "any_completed": max(counters.get("completed", 0), counters.get("unique_completed", 0))}


def evaluate(item: Achievement, counters: dict[str, float]) -> tuple[float, dict[str, float]]:
    values = {key: counters.get(key, 0.0) for key, _ in item.goals}
    if any(not math.isfinite(value) or value < 0 for value in values.values()):
        raise ValueError("Invalid achievement counter")
    return min(1.0, min(values[key] / threshold for key, threshold in item.goals)), values


def inferred_records(scope: str, counters: dict[str, float]) -> list[dict[str, Any]]:
    """Read projection for legacy counter-only snapshots; never writes a DB."""
    counters = counters_with_derived(counters)
    result = []
    for item in DEFINITIONS:
        if item.scope == scope:
            progress, _ = evaluate(item, counters)
            result.append({"id": item.id, "definition": item.definition(),
                           "condition_version": item.condition_version, "progress": progress,
                           "earned": progress >= 1, "earned_at": None, "inferred": True})
    return result


def achievement_views(records: list[dict[str, Any]], level: str) -> list[dict[str, Any]]:
    """Public UI projection: locked secrets never include condition/evidence."""
    by_id = {row["id"]: row for row in records}
    definitions = {item.id: item.definition() for item in DEFINITIONS}
    # Retired earned IDs remain visible with the condition they actually won.
    for row in records:
        if row["earned"]:
            definitions[row["id"]] = row["definition"]
    result = []
    for identity, definition in definitions.items():
        row = by_id.get(identity, {})
        earned = bool(row.get("earned", False))
        hidden = bool(definition["hidden"])
        required = definition["required"]
        enabled = not required or level in ({"DEBUG", "INFO"} if required == "INFO" else {"DEBUG"})
        concealed = hidden and not earned
        result.append({"id": identity, "title": definition["title"],
                       "hint": "Условие скрыто" if concealed else definition["hint"],
                       "group": definition["group"], "advanced": definition["advanced"],
                       "hidden": hidden, "concealed": concealed, "earned": earned,
                       "enabled": enabled, "required": required,
                       "progress": None if concealed else row.get("progress", 0.0),
                       "condition_version": row.get("condition_version", definition["condition_version"]),
                       "earned_at": row.get("earned_at"), "inferred": bool(row.get("inferred", False))})
    return result
