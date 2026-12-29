"""Определение доступного аппаратного кодирования (раздел 27 ТЗ).

Приложение спрашивает у FFmpeg список энкодеров и проверяет их реальную
работоспособность коротким тестовым кодированием. Если выбранный энкодер
недоступен, происходит переход на программное кодирование с предупреждением.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Event

from mediadl.config.defaults import ENCODER_NAMES, HARDWARE_ENCODERS
from mediadl.utils import paths, processes

log = logging.getLogger(__name__)

# Порядок предпочтения при режиме «Автоматически».
_PRIORITY = ("nvenc", "qsv", "amf", "cpu")

# Подписи берутся из того же списка, что показан в настройках: два
# словаря с одинаковыми словами разошлись бы на первом же переименовании,
# и человек прочёл бы в отчёте одно, а в настройках другое.
_LABELS = dict(HARDWARE_ENCODERS)


@dataclass(slots=True)
class EncoderCapability:
    kind: str
    h264: str
    h265: str
    available: bool
    verified: bool = False

    @property
    def label(self) -> str:
        return _LABELS.get(self.kind, self.kind)


# Одна строка на все повторы после отказа аппаратного кодировщика: у
# масштабирования, наложения субтитров и подготовки ролика для комнаты.
CPU_FALLBACK_NOTE = "Аппаратное кодирование не удалось, повтор на процессоре"


class HardwareEncoderDetector:
    """Обнаружение и проверка аппаратных энкодеров."""

    def __init__(self, ffmpeg_path: Path | None = None) -> None:
        self._ffmpeg = ffmpeg_path or paths.find_binary("ffmpeg")

    @property
    def available(self) -> bool:
        return self._ffmpeg is not None

    def detect(self, *, stop: Event | None = None) -> list[EncoderCapability]:
        """Список энкодеров, о которых сообщает FFmpeg (без проверки запуском)."""
        if self._ffmpeg is None:
            return [EncoderCapability("cpu", "libx264", "libx265", True)]

        listed = self.encoders(stop=stop)
        result: list[EncoderCapability] = []

        for kind in _PRIORITY:
            h264, h265 = ENCODER_NAMES[kind]
            available = h264 in listed or h265 in listed
            result.append(EncoderCapability(kind, h264, h265, available))

        return result

    @lru_cache(maxsize=1)  # noqa: B019 — детектор живёт всё время работы приложения
    def encoders(self, *, stop: Event | None = None) -> frozenset[str]:
        """Имена кодировщиков этого FFmpeg. Одно место на этот разбор.

        Им же проверяют годность обновлённого FFmpeg: поиск подстроки в
        сыром выводе находил «aac» в описании любого декодера и «libx264»
        в «libx264rgb» — и пропускал сборку, которой нечем собрать ролик.
        """
        # Строки вида " V....D h264_nvenc  NVIDIA NVENC H.264 encoder":
        # шесть флагов, первый — вид потока.
        return self._names_from_table(
            "-encoders", lambda flags: len(flags) == 6 and flags[0] in "VAS", stop=stop,
        )

    @lru_cache(maxsize=1)  # noqa: B019 — см. encoders
    def filters(self, *, stop: Event | None = None) -> frozenset[str]:
        """Имена фильтров этого FFmpeg. Тот же разбор таблицы."""
        # Строки вида " T.C subtitles  V->V  Render text subtitles": флаги из
        # точек и букв. До FFmpeg 9 их было три, с девятой версии — два
        # (" .. subtitles"). Пока разбор ждал ровно три, FFmpeg 9 «терял»
        # все фильтры, и обновление компонентов отвергало каждую его сборку.
        return self._names_from_table(
            "-filters", lambda flags: len(flags) in (2, 3) and set(flags) <= set(".TSC"),
            stop=stop,
        )

    def _run(
        self, command: list[str], *, timeout: float, stop: Event | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return processes.run_owned(
            command, timeout=timeout,
            cancelled=stop.is_set if stop is not None else None,
            text=True, encoding="utf-8", errors="replace", **processes.quiet_kwargs(),
        )

    def _names_from_table(
        self, key: str, is_row, *, stop: Event | None = None,
    ) -> frozenset[str]:
        if self._ffmpeg is None:
            return frozenset()
        try:
            completed = self._run(
                [str(self._ffmpeg), "-hide_banner", key],
                timeout=30,
                stop=stop,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("Не удалось получить список %s у FFmpeg: %s", key, exc)
            return frozenset()

        names: set[str] = set()
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and is_row(parts[0]):
                names.add(parts[1])
        return frozenset(names)

    @lru_cache(maxsize=16)  # noqa: B019 — детектор один на процесс, см. detector_for
    def verify(
        self, encoder: str, *, timeout: float = 20.0, stop: Event | None = None,
    ) -> bool:
        """Проверить энкодер коротким кодированием тестового сигнала.

        Ответ запоминается: пробное кодирование — доли секунды, а при
        недоступном аппаратном — до двадцати, и раньше оно шло на каждое
        уменьшение разрешения и каждое наложение субтитров.
        """
        if self._ffmpeg is None:
            return False

        command = [
            str(self._ffmpeg), "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=0.4",
            "-c:v", encoder,
            "-f", "null", "-",
        ]
        try:
            completed = self._run(command, timeout=timeout, stop=stop)
        except (OSError, subprocess.SubprocessError) as exc:
            log.debug("Проверка энкодера %s не удалась: %s", encoder, exc)
            return False

        ok = completed.returncode == 0
        if not ok:
            log.debug("Энкодер %s недоступен: %s", encoder, completed.stderr[:200])
        return ok

    def resolve(
        self, preference: str, codec: str = "h264", *, stop: Event | None = None,
    ) -> tuple[str, str]:
        """Выбрать энкодер под настройку пользователя.

        Возвращает ``(имя_энкодера, предупреждение)``. Предупреждение пустое,
        если выбор пользователя удалось выполнить.
        """
        capabilities = {cap.kind: cap for cap in self.detect(stop=stop)}
        use_h265 = codec in {"h265", "hevc"}

        def encoder_of(kind: str) -> str:
            cap = capabilities.get(kind)
            if cap is None:
                return "libx265" if use_h265 else "libx264"
            return cap.h265 if use_h265 else cap.h264

        if preference == "cpu":
            return encoder_of("cpu"), ""

        if preference == "auto":
            for kind in _PRIORITY:
                cap = capabilities.get(kind)
                if cap is None or not cap.available:
                    continue
                encoder = encoder_of(kind)
                if kind == "cpu" or self.verify(encoder, stop=stop):
                    return encoder, ""
            return encoder_of("cpu"), ""

        cap = capabilities.get(preference)
        if cap is not None and cap.available:
            encoder = encoder_of(preference)
            if self.verify(encoder, stop=stop):
                return encoder, ""
            return (
                encoder_of("cpu"),
                f"{cap.label} не запускается на этом компьютере. "
                f"Используется программное кодирование.",
            )

        label = _LABELS.get(preference, preference)
        return (
            encoder_of("cpu"),
            f"{label} недоступен. Используется программное кодирование.",
        )

    @staticmethod
    def is_software(encoder: str) -> bool:
        """Программный кодировщик: на нём повторяют после отказа аппаратного."""
        return encoder.startswith("libx26")

    @staticmethod
    def bitrate_args(encoder: str, video_kbps: int) -> list[str]:
        """Параметры под заданный битрейт — для ролика, который должен влезть в комнату.

        Потолок задаёт средний битрейт; пик в четверть выше и буфер в два
        битрейта одинаковы у всех кодировщиков, а способ их задать — свой.
        """
        rate = [
            "-b:v", f"{video_kbps}k",
            "-maxrate", f"{max(video_kbps, int(video_kbps * 1.25))}k",
            "-bufsize", f"{video_kbps * 2}k",
        ]
        if HardwareEncoderDetector.is_software(encoder):
            return ["-preset", "veryfast", *rate]
        if "nvenc" in encoder:
            return ["-rc", "vbr", "-preset", "p5", *rate]
        if "qsv" in encoder:
            return ["-preset", "medium", *rate]
        if "amf" in encoder:
            return ["-quality", "balanced", "-rc", "vbr_peak", *rate]
        return rate

    @staticmethod
    def quality_args(encoder: str, quality: int = 23) -> list[str]:
        """Параметры качества под конкретный энкодер."""
        if HardwareEncoderDetector.is_software(encoder):
            return ["-crf", str(quality), "-preset", "medium"]
        if "nvenc" in encoder:
            return ["-rc", "vbr", "-cq", str(quality), "-preset", "p5", "-b:v", "0"]
        if "qsv" in encoder:
            return ["-global_quality", str(quality), "-preset", "medium"]
        if "amf" in encoder:
            return ["-quality", "balanced", "-rc", "cqp", "-qp_i", str(quality), "-qp_p", str(quality)]
        return ["-crf", str(quality)]


@lru_cache(maxsize=4)
def detector_for(ffmpeg: Path | None) -> HardwareEncoderDetector:
    """Один детектор на путь к FFmpeg — на всё время работы приложения.

    Кеш списка кодировщиков и проверок висит на экземпляре, а экземпляр
    заводили на каждую задачу: плейлист из двухсот роликов с уменьшением
    разрешения — двести запусков ``-encoders`` и двести пробных кодирований
    в потоках, которые в это время не качают.
    """
    return HardwareEncoderDetector(ffmpeg)
