"""Справочники значений по умолчанию и наборы вариантов для интерфейса."""

from __future__ import annotations

from typing import Final

from mediadl.utils.filename import ConflictPolicy
from mediadl.utils.formatting import format_bitrate

# ------------------------------------------------------------------ контейнеры

VIDEO_CONTAINERS: Final[tuple[tuple[str, str], ...]] = (
    ("mp4", "MP4 — максимальная совместимость"),
    ("mkv", "MKV — сохраняет любые дорожки без потерь"),
    ("webm", "WebM — VP9/AV1 + Opus"),
    ("mov", "MOV — Apple / монтаж"),
    ("original", "Исходный контейнер"),
)

# Кодеки, которые допустимы внутри контейнера без перекодирования.
CONTAINER_VIDEO_CODECS: Final[dict[str, frozenset[str]]] = {
    "mp4": frozenset({"h264", "avc1", "avc", "hevc", "h265", "hvc1", "hev1", "av01", "mp4v"}),
    "mov": frozenset({"h264", "avc1", "avc", "hevc", "h265", "hvc1", "hev1", "prores"}),
    "webm": frozenset({"vp8", "vp9", "vp09", "av01"}),
    "mkv": frozenset(),  # MKV принимает всё
}

CONTAINER_AUDIO_CODECS: Final[dict[str, frozenset[str]]] = {
    "mp4": frozenset({"aac", "mp4a", "alac", "ac3", "eac3", "mp3", "opus"}),
    "mov": frozenset({"aac", "mp4a", "alac", "pcm_s16le"}),
    "webm": frozenset({"opus", "vorbis"}),
    "mkv": frozenset(),
}

# FFmpeg cannot infer the container from the inherited Linux output descriptor.
VIDEO_MUXER_FOR_FORMAT: Final[dict[str, str]] = {
    "mp4": "mp4", "mkv": "matroska", "webm": "webm", "mov": "mov",
}

# ------------------------------------------------------------------ аудио

AUDIO_FORMATS: Final[tuple[tuple[str, str], ...]] = (
    ("original", "Original — без перекодирования"),
    ("m4a", "M4A (AAC)"),
    ("mp3", "MP3"),
    ("opus", "Opus"),
    ("ogg", "OGG (Vorbis)"),
    ("wav", "WAV — без сжатия"),
    ("flac", "FLAC — без потерь"),
    ("aac", "AAC"),
)

# Подпись «как в исходнике» встречается и в списке битрейтов, и у задачи
# конвертации по умолчанию. Слово одно: человек видит его в одном окне.
ORIGINAL_QUALITY: Final[str] = "Оригинальное качество"

# Подписи — через format_bitrate: единица пишется в одном месте, иначе в
# выпадающем списке было «Кбит/с», а строкой ниже — «кбит/с».
AUDIO_BITRATES: Final[tuple[tuple[str, str], ...]] = (
    ("original", ORIGINAL_QUALITY),
    *((value, format_bitrate(int(value))) for value in ("320", "256", "192", "128", "96")),
)

LOSSLESS_AUDIO_FORMATS: Final[frozenset[str]] = frozenset({"wav", "flac", "original"})

AUDIO_CODEC_FOR_FORMAT: Final[dict[str, str]] = {
    "mp3": "libmp3lame",
    "m4a": "aac",
    "aac": "aac",
    "opus": "libopus",
    "ogg": "libvorbis",
    "wav": "pcm_s16le",
    "flac": "flac",
}

AUDIO_MUXER_FOR_FORMAT: Final[dict[str, str]] = {
    "mp3": "mp3", "m4a": "ipod", "aac": "adts", "opus": "opus", "ogg": "ogg", "wav": "wav", "flac": "flac",
    "mp4": "mp4", "webm": "webm",
}

# ------------------------------------------------------------------ разрешения

# Готовые профили уменьшения (раздел 12 ТЗ).
VERTICAL_PROFILES: Final[tuple[tuple[int, int], ...]] = (
    (1080, 1920), (720, 1280), (540, 960), (360, 640),
)

HORIZONTAL_PROFILES: Final[tuple[tuple[int, int], ...]] = (
    (3840, 2160), (2560, 1440), (1920, 1080), (1280, 720), (854, 480), (640, 360),
)

SQUARE_PROFILES: Final[tuple[tuple[int, int], ...]] = (
    (1080, 1080), (720, 720), (540, 540),
)


def profiles_for_orientation(orientation: str) -> tuple[tuple[int, int], ...]:
    if orientation == "vertical":
        return VERTICAL_PROFILES
    if orientation == "square":
        return SQUARE_PROFILES
    return HORIZONTAL_PROFILES


# ------------------------------------------------------------------ субтитры

# Чем yt-dlp кладёт субтитры и обложку рядом с роликом. Списки одни на поиск
# результата, сбор субтитров и обложку: пока наборов было три, .ttml и .json3
# считались субтитрами при поиске файла и мусором при сборе — файл, который
# человек просил, удалялся вместе с временным каталогом без единого слова.
SUBTITLE_SUFFIXES: Final[tuple[str, ...]] = (
    ".srt", ".vtt", ".ass", ".lrc", ".ttml", ".json3", ".srv3",
)
COVER_SUFFIXES: Final[tuple[str, ...]] = (".jpg", ".jpeg", ".png", ".webp")

SUBTITLE_FORMATS: Final[tuple[tuple[str, str], ...]] = (
    ("srt", "SRT"),
    ("vtt", "VTT"),
)

# ------------------------------------------------------------------ кодирование

HARDWARE_ENCODERS: Final[tuple[tuple[str, str], ...]] = (
    ("auto", "Автоматически"),
    ("nvenc", "NVIDIA NVENC"),
    ("amf", "AMD AMF"),
    ("qsv", "Intel Quick Sync"),
    ("cpu", "Процессор"),
)

# Соответствие: тип ускорителя → (H.264-энкодер, H.265-энкодер).
ENCODER_NAMES: Final[dict[str, tuple[str, str]]] = {
    "nvenc": ("h264_nvenc", "hevc_nvenc"),
    "amf": ("h264_amf", "hevc_amf"),
    "qsv": ("h264_qsv", "hevc_qsv"),
    "cpu": ("libx264", "libx265"),
}

# ------------------------------------------------------------------ прочее

BROWSERS: Final[tuple[tuple[str, str], ...]] = (
    ("", "Не использовать"),
    ("chrome", "Google Chrome"),
    ("edge", "Microsoft Edge"),
    ("firefox", "Mozilla Firefox"),
    ("brave", "Brave"),
    ("opera", "Opera"),
    ("vivaldi", "Vivaldi"),
    ("chromium", "Chromium"),
)

# Пределы окна плеера поверх игры. Одни на приложение, процесс проигрывателя
# (через player_ipc) и настройки: разошедшийся минимум заставлял окно
# «усыхать» при каждом запуске — процесс ставил одно, приложение запоминало
# другое.
OVERLAY_MIN_WIDTH: Final = 240
OVERLAY_MIN_HEIGHT: Final = 135
OVERLAY_MAX_WIDTH: Final = 7680
OVERLAY_MAX_HEIGHT: Final = 4320

# Действие, поле настроек, подпись на странице настроек и короткая подпись
# для подсказки поверх окна. Одна таблица на регистрацию клавиш, подсказки
# и страницу: пока связка «действие → поле» была переписана трижды, новая
# клавиша требовала правки в трёх словарях.
HOTKEY_ACTIONS: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("toggle", "hotkey_play_pause", "Пауза и продолжение", "Пауза"),
    ("seek_back", "hotkey_seek_back", "Назад на 10 секунд", "Назад {step} с"),
    ("seek_forward", "hotkey_seek_forward", "Вперёд на 10 секунд", "Вперёд {step} с"),
    ("volume_up", "hotkey_volume_up", "Громче", "Громче"),
    ("volume_down", "hotkey_volume_down", "Тише", "Тише"),
    ("full_screen", "hotkey_full_screen", "Во весь экран и обратно", "Во весь экран"),
    ("overlay", "hotkey_toggle_overlay", "Показать или спрятать окно", "Спрятать окно"),
    ("clicks", "hotkey_toggle_clicks", "Сквозные клики", "Сквозные клики"),
)


def hotkey_fields() -> dict[str, str]:
    """Действие → поле настроек, в порядке таблицы."""
    return {action: field for action, field, _label, _short in HOTKEY_ACTIONS}

CONFLICT_POLICIES: Final[tuple[tuple[str, str], ...]] = (
    (ConflictPolicy.ASK, "Спросить"),
    (ConflictPolicy.RENAME, "Переименовать автоматически"),
    (ConflictPolicy.OVERWRITE, "Перезаписать"),
    (ConflictPolicy.SKIP, "Пропустить"),
)

CLOSE_ACTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("tray", "Сворачивать в трей"),
    ("exit", "Полностью закрывать"),
    ("ask", "Всегда спрашивать"),
)

THEMES: Final[tuple[tuple[str, str], ...]] = (
    ("system", "Как в Windows"),
    ("light", "Светлая"),
    ("dark", "Тёмная"),
)

LANGUAGES: Final[tuple[tuple[str, str], ...]] = (
    ("ru", "Русский"),
    ("en", "English"),
)

# Допустимые значения — из тех же списков, что показывает страница настроек.
# Отдельное множество в валидаторе отстаёт от списка на первой же добавке:
# страница предлагает новую тему, а настройки молча возвращают прежнюю.
THEME_VALUES: Final[frozenset[str]] = frozenset(key for key, _ in THEMES)
LANGUAGE_VALUES: Final[frozenset[str]] = frozenset(key for key, _ in LANGUAGES)

LOG_LEVELS: Final[tuple[str, ...]] = ("DEBUG", "INFO", "WARNING", "ERROR")

# Что делает акцентный цвет. Обычный стоит на месте и не стоит ни кадра;
# остальные два перерисовывают интерфейс, пока окно на экране.
ACCENT_MODES: Final[tuple[tuple[str, str], ...]] = (
    ("static", "Постоянный"),
    ("rgb", "Перелив"),
    ("pulse", "Пульсация"),
)

# Границы времени пульсации. Быстрее половины секунды это уже мигание, а
# дольше двадцати — движение, которого не заметить.
PULSE_SECONDS_MIN: Final[float] = 0.5
PULSE_SECONDS_MAX: Final[float] = 20.0

ACCENT_MODE_VALUES: Final[frozenset[str]] = frozenset(value for value, _ in ACCENT_MODES)

# Как приложение качает. Этих значений на странице настроек нет: выставить
# их осмысленно можно, только зная устройство yt-dlp, а неудачное значение
# оборачивается отказом, который пользователю не с чем связать.

# Одновременных задач. Больше не всегда быстрее: видеосервисы ограничивают
# частоту запросов, и третья очередь чаще упирается в отказ, чем ускоряет.
MAX_CONCURRENT_DOWNLOADS: Final[int] = 2

# Повторов больше, чем показывала прежняя настройка. Лишняя попытка при
# плохой сети дешевле отказа, и ждать её пользователю не приходится —
# она идёт внутри уже начатой задачи.
DOWNLOAD_RETRIES: Final[int] = 5
FRAGMENT_RETRIES: Final[int] = 10

# Сколько ждать ответа сервиса. Меньше — обрывы на медленном подключении,
# больше — зависшая задача выглядит работающей.
SOCKET_TIMEOUT_SECONDS: Final[int] = 30

# Имя скачанного файла — название ролика. Остальные подстановки остаются в
# `utils/filename.py`: ими пользуется перенос файла, а выбирать их негде.
FILENAME_TEMPLATE: Final[str] = "{title}"

LEGAL_NOTICE: Final[str] = (
    "Используйте приложение с соблюдением авторских прав, "
    "условий сервисов и законодательства вашей страны."
)
