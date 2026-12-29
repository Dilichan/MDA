"""Классификация ошибок и понятные сообщения для пользователя (раздел 29 ТЗ).

Сырой текст исключения yt-dlp никогда не показывается напрямую: он
разбирается по признакам, переводится в категорию и сопровождается
подсказкой, что делать. Технические сведения доступны отдельной кнопкой
и всегда проходят через маскирование секретов.
"""

from __future__ import annotations

import errno
import re
from dataclasses import dataclass
from enum import StrEnum

from mediadl.utils.logging import sanitize


class ErrorCode(StrEnum):
    INVALID_URL = "invalid_url"
    UNSUPPORTED_SITE = "unsupported_site"
    VIDEO_REMOVED = "video_removed"
    VIDEO_PRIVATE = "video_private"
    AUTH_REQUIRED = "auth_required"
    POST_UNAVAILABLE = "post_unavailable"
    SOURCE_REFUSED = "source_refused"
    GEO_RESTRICTED = "geo_restricted"
    AGE_RESTRICTED = "age_restricted"
    LIVE_NOT_FINISHED = "live_not_finished"
    FORMAT_UNAVAILABLE = "format_unavailable"
    NETWORK_ERROR = "network_error"
    SERVER_CERTIFICATE = "server_certificate"
    SERVER_GONE = "server_gone"
    ROOM_CLIP_GONE = "room_clip_gone"
    TIMEOUT = "timeout"
    NO_SPACE = "no_space"
    NO_WRITE_ACCESS = "no_write_access"
    OUTPUT_DIR_MISSING = "output_dir_missing"
    NAME_TOO_LONG = "name_too_long"
    FFMPEG_MISSING = "ffmpeg_missing"
    FFPROBE_MISSING = "ffprobe_missing"
    MERGE_FAILED = "merge_failed"
    TRANSCODE_FAILED = "transcode_failed"
    COOKIES_EXPIRED = "cookies_expired"
    COOKIES_UNREADABLE = "cookies_unreadable"
    SITE_CHANGED = "site_changed"
    RATE_LIMITED = "rate_limited"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    code: ErrorCode
    title: str
    message: str
    hint: str = ""
    retryable: bool = False


_CATALOG: dict[ErrorCode, ErrorInfo] = {
    ErrorCode.INVALID_URL: ErrorInfo(
        ErrorCode.INVALID_URL,
        "Некорректная ссылка",
        "Введённый текст не похож на ссылку на видео или аудио.",
        "Проверьте адрес: он должен начинаться с http:// или https://.",
    ),
    ErrorCode.UNSUPPORTED_SITE: ErrorInfo(
        ErrorCode.UNSUPPORTED_SITE,
        "Сайт не поддерживается",
        "Этот сервис не распознан модулем загрузки.",
        "Попробуйте обновить yt-dlp в разделе «Дополнительно» — возможно, "
        "поддержка появилась в новой версии.",
    ),
    ErrorCode.VIDEO_REMOVED: ErrorInfo(
        ErrorCode.VIDEO_REMOVED,
        "Видео удалено",
        "Публикация больше не существует на сервере.",
        "Проверьте ссылку — возможно, автор удалил запись.",
    ),
    ErrorCode.VIDEO_PRIVATE: ErrorInfo(
        ErrorCode.VIDEO_PRIVATE,
        "Приватная публикация",
        "Доступ к этой записи ограничен автором.",
        "Если у вас есть доступ, импортируйте cookies в разделе настроек.",
    ),
    ErrorCode.AUTH_REQUIRED: ErrorInfo(
        ErrorCode.AUTH_REQUIRED,
        "Требуется авторизация",
        "Сервис просит войти в аккаунт, чтобы открыть эту публикацию.",
        "Импортируйте cookies.txt или выберите браузер в разделе «Cookies».",
    ),
    ErrorCode.POST_UNAVAILABLE: ErrorInfo(
        ErrorCode.POST_UNAVAILABLE,
        "Публикация недоступна",
        "Видеосервис не открыл доступ к этой записи.",
        "Возможно, запись скрыта, перемещена или доступна только подписчикам.",
    ),
    ErrorCode.SOURCE_REFUSED: ErrorInfo(
        ErrorCode.SOURCE_REFUSED,
        "Видеосервис не отдал файл",
        "Сам ролик на месте, но видеохостинг отказался выдать его дорожки.",
        "Приложение уже повторило само, каждый раз прося формат попроще. "
        "Чаще всего такой отказ чинит новая версия приложения: видеохостинги "
        "регулярно меняют защиту, а свежий yt-dlp приходит вместе с MDA. "
        "Если и это не помогло — включите «Использовать cookies браузера» "
        "в настройках.",
    ),
    ErrorCode.GEO_RESTRICTED: ErrorInfo(
        ErrorCode.GEO_RESTRICTED,
        "Региональное ограничение",
        "Публикация недоступна в вашей стране.",
        "Попробуйте включить прокси в разделе «Сеть».",
    ),
    ErrorCode.AGE_RESTRICTED: ErrorInfo(
        ErrorCode.AGE_RESTRICTED,
        "Возрастное ограничение",
        "Сервис требует подтверждения возраста.",
        "Импортируйте cookies авторизованного аккаунта в разделе «Cookies».",
    ),
    ErrorCode.LIVE_NOT_FINISHED: ErrorInfo(
        ErrorCode.LIVE_NOT_FINISHED,
        "Трансляция ещё идёт",
        "Прямой эфир не завершён, полная запись пока недоступна.",
        "Дождитесь окончания трансляции и повторите попытку.",
    ),
    ErrorCode.FORMAT_UNAVAILABLE: ErrorInfo(
        ErrorCode.FORMAT_UNAVAILABLE,
        "Формат недоступен",
        "Выбранное сочетание качества и контейнера отсутствует у источника.",
        "Выберите другое качество или включите «Разрешить преобразование».",
    ),
    ErrorCode.NETWORK_ERROR: ErrorInfo(
        ErrorCode.NETWORK_ERROR,
        "Ошибка сети",
        "Не удалось связаться с сервером.",
        "Проверьте интернет. Если доступ к сервису ограничен у провайдера, "
        "включите VPN и повторите попытку.",
        retryable=True,
    ),
    ErrorCode.SERVER_CERTIFICATE: ErrorInfo(
        ErrorCode.SERVER_CERTIFICATE,
        "Сервер не тот",
        "Сертификат сервера комнат не совпадает с тем, о котором говорит ссылка.",
        "Так выглядит и переустановка сервера, и подмена по дороге. "
        "Попросите хозяина прислать ссылку заново.",
    ),
    ErrorCode.SERVER_GONE: ErrorInfo(
        ErrorCode.SERVER_GONE,
        "Сервера комнат на этой машине нет",
        "Машина отвечает, но сервера комнат на ней больше нет: его сняли, "
        "остановили или отдали машину под другое.",
        "Поставьте сервер заново кнопкой «Поставить свой» или уберите его "
        "из списка.",
    ),
    ErrorCode.ROOM_CLIP_GONE: ErrorInfo(
        ErrorCode.ROOM_CLIP_GONE,
        "Ролика на сервере уже нет",
        "Сервер комнат на связи, но этого ролика у него больше нет: его убрали "
        "из комнаты или сервер освободил под него место.",
        "Дождитесь, когда хозяин включит ролик заново, или попросите добавить его ещё раз.",
    ),
    ErrorCode.TIMEOUT: ErrorInfo(
        ErrorCode.TIMEOUT,
        "Превышено время ожидания",
        "Сервер слишком долго не отвечает.",
        "Повторите попытку. Если сервис без VPN не открывается в браузере, "
        "включите VPN.",
        retryable=True,
    ),
    ErrorCode.NO_SPACE: ErrorInfo(
        ErrorCode.NO_SPACE,
        "Недостаточно места на диске",
        "Для сохранения файла не хватает свободного пространства.",
        "Освободите место или выберите другую папку загрузок.",
    ),
    ErrorCode.NO_WRITE_ACCESS: ErrorInfo(
        ErrorCode.NO_WRITE_ACCESS,
        "Нет прав на запись",
        "Приложению запрещено сохранять файлы в выбранную папку.",
        "Выберите другую папку в настройках загрузки.",
    ),
    ErrorCode.OUTPUT_DIR_MISSING: ErrorInfo(
        ErrorCode.OUTPUT_DIR_MISSING,
        "Папка загрузок недоступна",
        "Папку, выбранную для сохранения, не удалось открыть или создать.",
        "Проверьте, подключён ли диск или флешка, либо выберите другую папку "
        "в настройках загрузки.",
    ),
    ErrorCode.NAME_TOO_LONG: ErrorInfo(
        ErrorCode.NAME_TOO_LONG,
        "Слишком длинное имя или путь",
        "Система не принимает такое длинное имя файла или путь к папке.",
        "Выберите папку ближе к корню диска, например «Загрузки», "
        "или сократите шаблон имени файла.",
    ),
    ErrorCode.FFMPEG_MISSING: ErrorInfo(
        ErrorCode.FFMPEG_MISSING,
        "FFmpeg не найден",
        "Без FFmpeg невозможно объединить видео и аудио или извлечь звук.",
        "Переустановите приложение или укажите путь к FFmpeg в разделе «Дополнительно».",
    ),
    ErrorCode.FFPROBE_MISSING: ErrorInfo(
        ErrorCode.FFPROBE_MISSING,
        "FFprobe не найден",
        "Без FFprobe невозможно проанализировать локальный медиафайл.",
        "Переустановите приложение — FFprobe входит в установщик.",
    ),
    ErrorCode.MERGE_FAILED: ErrorInfo(
        ErrorCode.MERGE_FAILED,
        "Ошибка объединения",
        "Не удалось соединить видеодорожку со звуковой.",
        "Попробуйте контейнер MKV — он принимает любые кодеки.",
    ),
    ErrorCode.TRANSCODE_FAILED: ErrorInfo(
        ErrorCode.TRANSCODE_FAILED,
        "Ошибка преобразования",
        "FFmpeg не смог перекодировать файл.",
        "Попробуйте выключить аппаратное ускорение в настройках видео.",
    ),
    ErrorCode.COOKIES_EXPIRED: ErrorInfo(
        ErrorCode.COOKIES_EXPIRED,
        "Cookies устарели",
        "Сохранённая сессия больше не действует.",
        "Повторно импортируйте cookies в разделе настроек.",
    ),
    ErrorCode.COOKIES_UNREADABLE: ErrorInfo(
        ErrorCode.COOKIES_UNREADABLE,
        "Cookies браузера не прочитались",
        "Открытый браузер не отдаёт свою базу cookies, а новое шифрование "
        "Chrome yt-dlp пока читать не умеет.",
        "Скачивание идёт без них: часть роликов, доступных только по входу "
        "в аккаунт, может не открыться. Закройте браузер или выключите "
        "cookies в настройках.",
    ),
    ErrorCode.SITE_CHANGED: ErrorInfo(
        ErrorCode.SITE_CHANGED,
        "Сервис изменил страницу",
        "Структура страницы отличается от ожидаемой.",
        "Обновите yt-dlp в разделе «Дополнительно».",
    ),
    ErrorCode.RATE_LIMITED: ErrorInfo(
        ErrorCode.RATE_LIMITED,
        "Слишком много запросов",
        "Сервис временно ограничил обращения с этого адреса.",
        "Подождите несколько минут и уменьшите число одновременных загрузок.",
        retryable=True,
    ),
    ErrorCode.CANCELLED: ErrorInfo(
        ErrorCode.CANCELLED,
        "Загрузка отменена",
        "Задача остановлена по запросу пользователя.",
    ),
    ErrorCode.UNKNOWN: ErrorInfo(
        ErrorCode.UNKNOWN,
        "Не удалось выполнить операцию",
        "Произошла непредвиденная ошибка.",
        "Откройте технические сведения или загляните в логи приложения.",
        retryable=True,
    ),
}


# Признаки в тексте ошибки → категория. Порядок важен: более точные раньше.
_PATTERNS: tuple[tuple[re.Pattern[str], ErrorCode], ...] = (
    (re.compile(r"(?i)unsupported url|no suitable extractor|is not a valid url"), ErrorCode.UNSUPPORTED_SITE),
    (re.compile(r"(?i)video unavailable.*removed|has been removed|deleted|no longer available|404 not found"), ErrorCode.VIDEO_REMOVED),
    (re.compile(r"(?i)private video|this video is private|private account"), ErrorCode.VIDEO_PRIVATE),
    (re.compile(r"(?i)sign in to confirm your age|age[- ]restricted|inappropriate for some users"), ErrorCode.AGE_RESTRICTED),
    (re.compile(r"(?i)sign in to confirm|login required|requires authentication|log in|use --cookies|authentication"), ErrorCode.AUTH_REQUIRED),
    # Отдельно от устаревших cookies: эти вообще не прочитались, и
    # человеку нужно другое — закрыть браузер, а не входить заново.
    (re.compile(r"(?i)could not copy .*cookie database|failed to decrypt with dpapi|could not (find|open) .*cookie"), ErrorCode.COOKIES_UNREADABLE),
    (re.compile(r"(?i)cookies.*(expired|invalid)|invalid.*cookies|session.*expired"), ErrorCode.COOKIES_EXPIRED),
    (re.compile(r"(?i)not available in your country|geo[- ]?restrict|blocked in your|region"), ErrorCode.GEO_RESTRICTED),
    (re.compile(r"(?i)live event will begin|premieres in|is still live|live stream.*not.*(over|finished)"), ErrorCode.LIVE_NOT_FINISHED),
    (re.compile(r"(?i)requested format (is )?not available|no video formats found|no formats found"), ErrorCode.FORMAT_UNAVAILABLE),
    (re.compile(r"(?i)http error 429|too many requests|rate.?limit"), ErrorCode.RATE_LIMITED),
    # Отказ на самих дорожках — не то же самое, что недоступная публикация.
    # Страница разобралась, форматы перечислены, а на скачивании прилетел 403:
    # видеохостинг придержал конкретный адрес. Ролик при этом на месте, и
    # повторная попытка обычно проходит. Правило стоит раньше общего 403,
    # иначе пользователь читал бы «публикация недоступна» про доступный ролик.
    (re.compile(r"(?i)unable to download video data|unable to download format"),
     ErrorCode.SOURCE_REFUSED),
    (re.compile(r"(?i)http error 40[13]|forbidden|unauthorized"), ErrorCode.POST_UNAVAILABLE),
    (re.compile(r"(?i)timed? ?out|timeout"), ErrorCode.TIMEOUT),
    (re.compile(r"(?i)no space left|not enough space|disk full|errno 28"), ErrorCode.NO_SPACE),
    (re.compile(r"(?i)permission denied|access is denied|errno 13"), ErrorCode.NO_WRITE_ACCESS),
    (re.compile(r"(?i)ffprobe.*not (found|installed)"), ErrorCode.FFPROBE_MISSING),
    (re.compile(r"(?i)ffmpeg.*not (found|installed)"), ErrorCode.FFMPEG_MISSING),
    (re.compile(r"(?i)unable to (download|open) (webpage|video data)|connection (reset|refused|aborted)|network is unreachable|getaddrinfo|name or service not known|ssl|certificate"), ErrorCode.NETWORK_ERROR),
    (re.compile(r"(?i)unable to extract|failed to parse|regex.*did not match|json.*(parse|decode)"), ErrorCode.SITE_CHANGED),
)


class DownloadError(Exception):
    """Ошибка приложения с классификацией и безопасными техническими сведениями."""

    def __init__(
        self,
        code: ErrorCode = ErrorCode.UNKNOWN,
        details: str = "",
        *,
        message: str | None = None,
        url: str = "",
    ) -> None:
        self.info = _CATALOG.get(code, _CATALOG[ErrorCode.UNKNOWN])
        self.code = code
        self.url = url
        self.details = sanitize(details)[:4000]
        self._custom_message = message
        super().__init__(self.user_message)

    @property
    def title(self) -> str:
        return self.info.title

    @property
    def user_message(self) -> str:
        return self._custom_message or self.info.message

    @property
    def hint(self) -> str:
        return self.info.hint

    @property
    def retryable(self) -> bool:
        return self.info.retryable

    @property
    def needs_cookies(self) -> bool:
        """Поможет ли раздел «Cookies»: окно ошибки показывает кнопку по этому признаку."""
        return self.code in COOKIE_CODES

    def to_dict(self) -> dict[str, str | bool]:
        return {
            "code": self.code.value,
            "title": self.title,
            "message": self.user_message,
            "hint": self.hint,
            "details": self.details,
            "retryable": self.retryable,
            "needsCookies": self.needs_cookies,
        }


class CancelledError(DownloadError):
    """Задача отменена пользователем — не является ошибкой."""

    def __init__(self) -> None:
        super().__init__(ErrorCode.CANCELLED)


def refine_with_cookies(error: DownloadError, has_cookies: bool) -> DownloadError:
    """Уточнить отказ, зная, подключены ли cookies.

    «Войдите в аккаунт» значит разное. Без cookies — их надо подключить;
    с подключёнными — они больше не действуют, и подключать нечего:
    выгрузить файл заново. Подсказки у этих случаев противоположные.
    """
    if not has_cookies or error.code is not ErrorCode.AUTH_REQUIRED:
        return error
    return DownloadError(ErrorCode.COOKIES_EXPIRED, error.details, url=error.url)


# ERROR_FILENAME_EXCED_RANGE: Windows так отвечает на слишком длинное имя
# или путь. Номер ошибки Windows — не признак платформы: его просто нет у
# исключений других систем.
_PATH_TOO_LONG = 206


def output_error(
    exc: OSError, url: str = "", *, when_unknown: ErrorCode = ErrorCode.NO_WRITE_ACCESS
) -> DownloadError:
    """Отказ при записи в папку человека: перенос, копия, проверка папки.

    Здесь, а не в ``classify``: «файл не найден» в общем разборе означал
    бы и отсутствие yt-dlp, а при записи — только пропавшую папку. Пока
    карта была переписана в воркере, отвалившийся сетевой диск получал
    «Нет прав на запись» с советом выбрать другую папку.
    """
    number = getattr(exc, "errno", None)
    # Раньше прав: Windows отдаёт слишком длинный путь (206) с errno ENOENT,
    # и человек читал «папка недоступна» или «нет прав» вместо настоящей
    # причины.
    if number == errno.ENAMETOOLONG or getattr(exc, "winerror", None) == _PATH_TOO_LONG:
        return DownloadError(ErrorCode.NAME_TOO_LONG, str(exc), url=url)
    if isinstance(exc, PermissionError):
        return DownloadError(ErrorCode.NO_WRITE_ACCESS, str(exc), url=url)
    if number == errno.ENOSPC:
        return DownloadError(ErrorCode.NO_SPACE, str(exc), url=url)
    if number in (errno.ENOENT, errno.ENOTDIR) or isinstance(exc, FileNotFoundError):
        return DownloadError(ErrorCode.OUTPUT_DIR_MISSING, str(exc), url=url)
    # Остальное решает место вызова: при проверке папки любой отказ — «папки
    # нет», при записи файла — «нет прав».
    return DownloadError(when_unknown, str(exc), url=url)


# Отказы, при которых человеку поможет раздел «Cookies». Список здесь, рядом
# с подсказками каталога: окно ошибки держало свою копию из четырёх кодов и
# уже отстало — подсказка про cookies была, а кнопки к ней не было.
COOKIE_CODES = frozenset({
    ErrorCode.AUTH_REQUIRED,
    ErrorCode.COOKIES_EXPIRED,
    ErrorCode.AGE_RESTRICTED,
    ErrorCode.VIDEO_PRIVATE,
    ErrorCode.COOKIES_UNREADABLE,
})


def classify(exc: BaseException | str, url: str = "") -> DownloadError:
    """Превратить произвольное исключение в понятную пользователю ошибку."""
    if isinstance(exc, DownloadError):
        return exc

    raw = str(exc)
    lowered = raw.lower()

    if isinstance(exc, PermissionError):
        return DownloadError(ErrorCode.NO_WRITE_ACCESS, raw, url=url)
    if isinstance(exc, TimeoutError):
        return DownloadError(ErrorCode.TIMEOUT, raw, url=url)
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return DownloadError(ErrorCode.NO_SPACE, raw, url=url)
    if isinstance(exc, FileNotFoundError) and "ffprobe" in lowered:
        return DownloadError(ErrorCode.FFPROBE_MISSING, raw, url=url)
    if isinstance(exc, FileNotFoundError) and "ffmpeg" in lowered:
        return DownloadError(ErrorCode.FFMPEG_MISSING, raw, url=url)

    for pattern, code in _PATTERNS:
        if pattern.search(raw):
            return DownloadError(code, raw, url=url)

    return DownloadError(ErrorCode.UNKNOWN, raw, url=url)


def error_info(code: ErrorCode) -> ErrorInfo:
    return _CATALOG.get(code, _CATALOG[ErrorCode.UNKNOWN])


def transcode_error(details: str) -> DownloadError:
    """Отказ FFmpeg с названной причиной, если её видно по тексту.

    Кончившееся место FFmpeg сообщает дословно, а человек видел «Не
    удалось перекодировать файл» без подсказки — при готовой категории
    «освободите место». Правило одно на оба воркера, загрузки и
    конвертера: пока их было два, конвертер на полном диске советовал
    выключить аппаратное ускорение.
    """
    known = classify(RuntimeError(details))
    if known.code in (ErrorCode.NO_SPACE, ErrorCode.NO_WRITE_ACCESS):
        return DownloadError(known.code, details)
    return DownloadError(ErrorCode.TRANSCODE_FAILED, details)
