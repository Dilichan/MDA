"""Защита от повторных загрузок (раздел 18 ТЗ).

Одна и та же ссылка не может оказаться в очереди дважды одновременно.
Учитывается нормализованный адрес и параметры загрузки: та же ссылка в
другом формате — это уже другая задача.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from mediadl.core.models import DownloadOptions, DownloadTask
from mediadl.utils.languages import language_tag
from mediadl.utils.url_parser import normalize_url

log = logging.getLogger(__name__)

# Окно защиты от быстрых повторных нажатий.
_RAPID_CLICK_WINDOW = 1.5


@dataclass(frozen=True, slots=True)
class DuplicateMatch:
    task_id: str
    title: str
    same_options: bool

    @property
    def message(self) -> str:
        if self.same_options:
            return "Эта ссылка уже находится в очереди."
        return "Эта ссылка уже в очереди, но с другими параметрами."


class Deduplicator:
    """Индекс активных задач по нормализованной ссылке."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._by_url: dict[str, list[tuple[str, str]]] = {}   # url → [(task_id, ключ_опций)]
        self._url_by_task: dict[str, str] = {}                # task_id → url
        self._titles: dict[str, str] = {}                     # task_id → заголовок
        self._recent_submits: dict[str, float] = {}           # url → время последнего добавления

    # ------------------------------------------------------------ проверки

    def find_duplicate(self, url: str, options: DownloadOptions) -> DuplicateMatch | None:
        """Найти активную задачу с той же ссылкой."""
        key = normalize_url(url)
        options_key = build_options_key(options)

        with self._lock:
            entries = self._by_url.get(key)
            if not entries:
                return None

            for task_id, existing_key in entries:
                if existing_key == options_key:
                    return DuplicateMatch(task_id, self._titles.get(task_id, url), True)

            task_id, _ = entries[0]
            return DuplicateMatch(task_id, self._titles.get(task_id, url), False)

    def note_submit(self, url: str) -> None:
        """Запомнить, что ссылку только что поставили в очередь."""
        key = normalize_url(url)
        now = time.monotonic()
        with self._lock:
            self._recent_submits[key] = now
            if len(self._recent_submits) > 200:
                threshold = now - 60
                self._recent_submits = {
                    k: v for k, v in self._recent_submits.items() if v > threshold
                }

    def is_rapid_repeat(self, url: str) -> bool:
        """Ссылку поставили в очередь за доли секунды до этого: второе срабатывание кнопки.

        Время запоминается только у удачного добавления (`note_submit`). Пока
        его ставила каждая попытка, повтор после отказа или после удалённой
        задачи молча пропадал.
        """
        key = normalize_url(url)
        with self._lock:
            last = self._recent_submits.get(key)
        return last is not None and (time.monotonic() - last) < _RAPID_CLICK_WINDOW

    # ------------------------------------------------------------ учёт

    def register(self, task: DownloadTask) -> None:
        key = task.normalized_url or normalize_url(task.url)
        options_key = build_options_key(task.options)
        with self._lock:
            self._by_url.setdefault(key, []).append((task.id, options_key))
            self._url_by_task[task.id] = key
            self._titles[task.id] = task.title

    def update_title(self, task_id: str, title: str) -> None:
        with self._lock:
            if task_id in self._titles:
                self._titles[task_id] = title

    def unregister(self, task_id: str) -> None:
        with self._lock:
            self._titles.pop(task_id, None)
            url = self._url_by_task.pop(task_id, None)
            if url is None:
                return
            entries = self._by_url.get(url)
            if entries is None:
                return
            remaining = [item for item in entries if item[0] != task_id]
            if remaining:
                self._by_url[url] = remaining
            else:
                self._by_url.pop(url, None)

    def clear(self) -> None:
        with self._lock:
            self._by_url.clear()
            self._url_by_task.clear()
            self._titles.clear()
            self._recent_submits.clear()

    def contains(self, url: str) -> bool:
        with self._lock:
            return normalize_url(url) in self._by_url

    @property
    def active_urls(self) -> int:
        with self._lock:
            return len(self._by_url)


def build_options_key(options: DownloadOptions) -> str:
    """Ключ, различающий загрузки одной ссылки в разных вариантах."""
    subtitle_key = ""
    if options.mode.value != "audio_only" and options.subtitles_enabled:
        subtitle_key = ":".join([
            ",".join(options.subtitle_languages),
            ",".join(options.subtitle_manual_languages),
            ",".join(options.subtitle_automatic_languages),
            "manual" if options.subtitle_write_manual else "",
            "auto" if options.subtitle_write_automatic else "",
            options.subtitle_format,
            "embed" if options.subtitle_embed else "",
            "burn" if options.subtitle_burn_in else "",
        ])
    parts = [
        options.mode.value,
        options.video_format_id or ("orig" if options.original_quality else ""),
        options.audio_format_id,
        language_tag(options.audio_language) if options.mode.value != "video_only" else "",
        str(options.target_height or 0),
        options.container,
        options.audio_format if options.mode.value == "audio_only" else "",
        options.audio_bitrate if options.mode.value == "audio_only" else "",
        subtitle_key,
    ]
    return "|".join(parts)
