"""Удержание нескольких плееров на одной секунде.

Задача разбита на две независимые части, и обе — чистые функции без Qt и без
сети, поэтому проверяются тестами целиком.

**Часы.** Собственным часам доверять нельзя: у двух компьютеров они
расходятся на секунды, а иногда на минуты. Смещение оценивается по обмену
``PING``/``PONG`` тем же способом, что и в NTP, и берётся по замеру с
наименьшей задержкой — он меньше всех искажён сетью.

**Решение.** Рывок заметен всегда, а небольшая разница в скорости — нет.
Поэтому отставание до секунды выправляется скоростью, а всё, что больше, —
перемоткой: догонять секунду темпом пришлось бы почти полминуты, и всё это
время люди смотрели бы вразнобой.
"""

from __future__ import annotations

import logging
import math
import statistics
from dataclasses import dataclass, field
from typing import Literal

log = logging.getLogger(__name__)

# Расхождение, ниже которого ничего не делаем. Полтора десятка миллисекунд
# не замечает никто, а дёргать ради них плеер вреднее, чем оставить как есть.
HOLD_THRESHOLD = 0.15

# Выше этого порога догонять скоростью слишком долго — только перемотка.
#
# Порог выбран по живой проверке: при пределе в 2 секунды расхождение
# в полторы секунды выправлялось больше полуминуты, и всё это время люди
# смотрели вразнобой. Один короткий рывок переносится легче.
SEEK_THRESHOLD = 1.0

# Десять процентов допустимы только как краткая аварийная подгонка, когда
# перемотка невозможна или ждёт окончания cooldown. Обычная коррекция тише.
MAX_SPEED_ADJUST = 0.10
NORMAL_SPEED_ADJUST = 0.025
# Доля скорости за секунду: на штатной сверке 500 мс это не больше 0,6%.
SPEED_SLEW_PER_SECOND = 0.012

# За сколько секунд рассчитываем выбрать накопившееся расхождение.
CATCH_UP_SECONDS = 4.0

# Сколько замеров задержки храним для оценки смещения часов.
CLOCK_SAMPLES = 9

SyncAction = Literal["hold", "nudge", "seek"]


@dataclass(frozen=True, slots=True)
class SyncDecision:
    """Что сделать с локальным плеером, чтобы догнать комнату."""

    action: SyncAction
    speed: float = 1.0
    seek_to: float | None = None
    drift: float = 0.0

    @property
    def description(self) -> str:
        """Строка для журнала и для отладочной панели."""
        if self.action == "seek":
            return f"перемотка на {self.seek_to:.1f} с (расхождение {self.drift:+.2f} с)"
        if self.action == "nudge":
            return f"скорость {self.speed:.3f} (расхождение {self.drift:+.2f} с)"
        return f"в норме (расхождение {self.drift:+.2f} с)"


@dataclass(frozen=True, slots=True)
class BufferSample:
    """Непрерывный запас медиа и монотонное время его измерения на устройстве."""

    ahead_seconds: float
    measured_at: float


@dataclass(slots=True)
class AdaptiveSpeed:
    """Локальный регулятор темпа; сеть и Qt ему не требуются.

    Динамика ошибки уменьшает разгон, когда плеер уже догоняет комнату.
    Неопределённость вычитается из измеренной ошибки, чтобы не исправлять
    сетевой шум. Ограничитель действует и при возвращении к 1.00×.
    """

    speed: float = 1.0
    target: float = 1.0
    last_at: float | None = None
    last_error: float | None = None
    last_error_at: float | None = None
    error_rate: float = 0.0
    buffer_limited: bool = False
    needs_buffer: bool = False
    last_buffer: BufferSample | None = None
    arrival_rate: float | None = None
    buffer_speed: float = 1.0

    def reset(self) -> None:
        self.speed = 1.0
        self.target = 1.0
        self.last_at = None
        self.last_error = None
        self.last_error_at = None
        self.error_rate = 0.0
        self.buffer_limited = False
        self.needs_buffer = False
        self.last_buffer = None
        self.arrival_rate = None
        self.buffer_speed = 1.0

    def advance(
        self, error: float, uncertainty: float, now: float, *,
        active: bool = True, emergency: bool = False,
        buffer: BufferSample | None = None, complete: bool = False,
        command_latency: float = 0.0,
    ) -> float:
        elapsed = 0.5 if self.last_at is None else max(0.0, now - self.last_at)
        self.last_at = now
        # После задержанного таймера нельзя одним вызовом перескочить всю
        # рампу: реальное состояние плеера за время сна могло измениться.
        slew = SPEED_SLEW_PER_SECOND * min(elapsed, 1.0)

        target = 1.0
        if active:
            if self.last_error_at is not None and self.last_error is not None:
                sample_span = now - self.last_error_at
                if 0.25 <= sample_span <= 2.0:
                    measured = max(-0.1, min(0.1, (error - self.last_error) / sample_span))
                    self.error_rate = 0.75 * self.error_rate + 0.25 * measured
                elif sample_span > 2.0:
                    self.error_rate = 0.0
            if self.last_error_at is None or now - self.last_error_at >= 0.25:
                self.last_error = error
                self.last_error_at = now
            projected = error + 0.8 * self.error_rate
            credible = max(0.0, abs(projected) - 1.5 * max(0.0, uncertainty))
            limit = MAX_SPEED_ADJUST if emergency else NORMAL_SPEED_ADJUST
            adjustment = min(limit, credible / CATCH_UP_SECONDS)
            target += adjustment if projected > 0 else -adjustment
        else:
            self.last_error = None
            self.last_error_at = None
            self.error_rate = 0.0

        self.buffer_limited = False
        self.needs_buffer = False
        if (
            not complete and buffer is not None
            and math.isfinite(buffer.ahead_seconds) and buffer.ahead_seconds >= 0
            and math.isfinite(buffer.measured_at) and 0 <= now - buffer.measured_at <= 1.0
        ):
            previous = self.last_buffer
            if previous is not None:
                span = buffer.measured_at - previous.measured_at
                if 0.1 <= span <= 2.0:
                    # db/dt = arrival - playback; запас уже выражен во времени,
                    # поэтому средний битрейт VBR здесь не подменяет измерение.
                    measured = max(0.0, (buffer.ahead_seconds - previous.ahead_seconds)
                                   / span + self.buffer_speed)
                    self.arrival_rate = (
                        measured if self.arrival_rate is None else
                        min(measured, 0.8 * self.arrival_rate + 0.2 * measured)
                    )
                elif span < 0 or span > 2.0:
                    self.arrival_rate = None
            self.last_buffer = buffer
            arrival = 1.0 if self.arrival_rate is None else self.arrival_rate
            latency = command_latency if math.isfinite(command_latency) else 0.0
            reaction = max(0.5, min(elapsed, 1.0)) + max(0.0, latency)
            reaction += now - buffer.measured_at
            # Запас на текущий тик/исполнение и площадь плавного торможения.
            excess = max(0.0, self.speed - 1.0)
            reserve = 0.05 + excess * reaction + excess * excess / (2 * SPEED_SLEW_PER_SECOND)
            budget = max(0.0, buffer.ahead_seconds - reserve)
            cap = max(1.0, arrival + budget / CATCH_UP_SECONDS)
            self.buffer_limited = target > cap
            target = min(target, cap)
            # Порционная загрузка даёт arrival=0 между порциями. Горизонт
            # коррекции темпа не предсказывает срок следующей порции.
            # Общий барьер нужен при угрозе исчерпания за время доставки
            # и исполнения паузы; cap выше уже ограничивает ускорение.
            self.needs_buffer = (
                buffer.ahead_seconds <= 0.01
                or (self.arrival_rate is not None and arrival < 1.0
                    and buffer.ahead_seconds <= reserve + (1.0 - arrival)
                    * reaction)
            )
        else:
            self.last_buffer = None
            self.arrival_rate = None

        self.target = target
        self.speed += max(-slew, min(slew, target - self.speed))
        if abs(self.speed - 1.0) < 0.00001:
            self.speed = 1.0
        self.buffer_speed = self.speed
        return self.speed


@dataclass(slots=True)
class ClockSample:
    """Один обмен ``PING``/``PONG``."""

    offset_ms: float
    round_trip_ms: float
    local_at_ms: float = 0.0
    processing_ms: float = 0.0


@dataclass(slots=True)
class ServerClock:
    """Оценка смещения местных часов относительно серверных."""

    samples: list[ClockSample] = field(default_factory=list)

    def observe(self, sent_at_ms: int, server_ms: int, received_at_ms: int) -> None:
        """Старый трёхметочный замер для локальных сценариев и совместимости."""
        self.observe_four(sent_at_ms, server_ms, server_ms, received_at_ms)

    def observe_four(self, t1: int, t2: int, t3: int, t4: int) -> bool:
        """Учесть четыре монотонные метки, исключив обработку на сервере.

        Возврат ``False`` означает невозможный или слишком старый обмен.
        Время одной стороны нельзя вычитать из времени другой напрямую:
        только интервалы внутри каждой шкалы имеют смысл.
        """
        elapsed = t4 - t1
        processing = t3 - t2
        network = elapsed - processing
        if elapsed < 0 or processing < 0 or network < 0 or elapsed > 10_000:
            return False
        midpoint = (t1 + t4) / 2.0
        offset = ((t2 - t1) + (t3 - t4)) / 2.0
        self.samples.append(ClockSample(offset, float(network), midpoint, float(processing)))
        if len(self.samples) > CLOCK_SAMPLES:
            del self.samples[0]
        return True

    def reset(self) -> None:
        """После нового соединения прежние серверные часы недействительны."""
        self.samples.clear()

    @property
    def ready(self) -> bool:
        return bool(self.samples)

    @property
    def offset_ms(self) -> float:
        """Смещение по самому быстрому обмену.

        Медиана здесь хуже: задержка искажает оценку только в одну сторону,
        поэтому лучший замер точнее середины набора.
        """
        if not self.samples:
            return 0.0
        return min(self.samples, key=lambda sample: sample.round_trip_ms).offset_ms

    @property
    def round_trip_ms(self) -> float:
        if not self.samples:
            return 0.0
        return min(sample.round_trip_ms for sample in self.samples)

    @property
    def jitter_ms(self) -> float:
        """Робастный разброс последних оценок без выбросов очереди сети."""
        if len(self.samples) < 2:
            return 0.0
        offsets = [sample.offset_ms for sample in self.samples]
        centre = statistics.median(offsets)
        return 1.4826 * statistics.median(abs(value - centre) for value in offsets)

    @property
    def drift_ppm(self) -> float:
        """Осторожная оценка хода часов по длинной серии хороших обменов."""
        if len(self.samples) < 3:
            return 0.0
        best_rtt = self.round_trip_ms
        good = [
            sample for sample in self.samples
            if sample.round_trip_ms <= best_rtt + max(5.0, 2.0 * self.jitter_ms)
        ]
        if len(good) < 3 or good[-1].local_at_ms - good[0].local_at_ms < 60_000:
            return 0.0
        slopes = [
            (later.offset_ms - earlier.offset_ms)
            / (later.local_at_ms - earlier.local_at_ms) * 1_000_000
            for index, earlier in enumerate(good)
            for later in good[index + 1:]
            if later.local_at_ms > earlier.local_at_ms
        ]
        if not slopes:
            return 0.0
        return max(-100.0, min(100.0, statistics.median(slopes)))

    def uncertainty_ms(self, local_ms: int) -> float:
        """Консервативная погрешность: асимметрия, джиттер и возраст."""
        if not self.samples:
            return float("inf")
        best = min(self.samples, key=lambda sample: sample.round_trip_ms)
        age = max(0.0, local_ms - best.local_at_ms)
        return best.round_trip_ms / 2.0 + self.jitter_ms + age * 100.0 / 1_000_000

    def to_server(self, local_ms: int) -> float:
        """Местное время → серверное."""
        if not self.samples:
            return float(local_ms)
        best = min(self.samples, key=lambda sample: sample.round_trip_ms)
        return local_ms + best.offset_ms + (local_ms - best.local_at_ms) * self.drift_ppm / 1_000_000

    def to_local(self, server_ms: float) -> float:
        """Серверное время → местное."""
        if not self.samples:
            return server_ms
        best = min(self.samples, key=lambda sample: sample.round_trip_ms)
        skew = self.drift_ppm / 1_000_000
        return (server_ms - best.offset_ms + best.local_at_ms * skew) / (1.0 + skew)


def expected_position(
    anchor_position: float,
    anchor_server_ms: int,
    now_server_ms: float,
    *,
    paused: bool,
    speed: float = 1.0,
) -> float:
    """Где должно идти воспроизведение сейчас.

    ``anchor_position`` — позиция, о которой сообщил хозяин, и момент
    серверного времени, в который она была верна. На паузе позиция не
    движется, поэтому прошедшее время не учитывается.
    """
    if paused:
        return max(0.0, anchor_position)

    elapsed = max(0.0, (now_server_ms - anchor_server_ms) / 1000.0)
    return max(0.0, anchor_position + elapsed * max(0.0, speed))


def decide(
    local_position: float,
    target_position: float,
    *,
    hold_threshold: float = HOLD_THRESHOLD,
) -> SyncDecision:
    """Выбрать действие по расхождению между «где я» и «где надо».

    Положительное расхождение означает отставание — надо ускориться.
    """
    drift = target_position - local_position

    if abs(drift) >= SEEK_THRESHOLD:
        return SyncDecision(action="seek", seek_to=max(0.0, target_position), drift=drift)

    if abs(drift) < hold_threshold:
        return SyncDecision(action="hold", speed=1.0, drift=drift)

    # Выбрать расхождение за CATCH_UP_SECONDS, но не выходя за предел скорости.
    adjust = drift / CATCH_UP_SECONDS
    adjust = max(-MAX_SPEED_ADJUST, min(MAX_SPEED_ADJUST, adjust))
    return SyncDecision(action="nudge", speed=1.0 + adjust, drift=drift)


def catch_up_speed(drift: float) -> float:
    """Догоняющая скорость, когда перемотать нельзя: предел по знаку расхождения."""
    return 1.0 + MAX_SPEED_ADJUST if drift > 0 else 1.0 - MAX_SPEED_ADJUST


def lag_summary(positions: dict[str, float], target: float) -> str:
    """Кто насколько отстал — строка для интерфейса хозяина.

    Пустой словарь означает, что участников нет: в этом случае показывать
    нечего, и вызывающий сам решает, скрыть панель или написать «никого».
    """
    if not positions:
        return ""

    parts: list[str] = []
    for name, position in sorted(positions.items()):
        drift = target - position
        if abs(drift) < HOLD_THRESHOLD:
            parts.append(f"{name}: в ногу")
        else:
            parts.append(f"{name}: {drift:+.1f} с")
    return " · ".join(parts)
