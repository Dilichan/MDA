"""Модель состояния локальной конвертации медиафайла."""

from __future__ import annotations

import uuid
from enum import StrEnum

from pydantic import BaseModel, Field


class ConversionStatus(StrEnum):
    IDLE = "idle"
    ANALYZING = "analyzing"
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ConversionTask(BaseModel):
    """Одна локальная задача без привязки к очереди сетевых загрузок."""

    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    source_path: str = ""
    output_path: str = ""
    output_format: str = "mp3"
    audio_bitrate: str = "192"
    status: ConversionStatus = ConversionStatus.IDLE
    stage: str = ""
    progress: float = 0.0

    source_size: int = 0
    duration: float = 0.0
    container: str = ""
    has_video: bool = False
    has_audio: bool = False
    audio_codec: str = ""
    source_audio_kbps: int | None = None
    sample_rate: int | None = None
    channels: int | None = None

    warning: str = ""
    error: str = ""
    error_details: str = ""
    error_code: str = ""
