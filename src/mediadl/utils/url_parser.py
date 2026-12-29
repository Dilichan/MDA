"""Извлечение и нормализация ссылок из произвольного текста (раздел 7 ТЗ).

Задачи модуля:

* найти все URL внутри текста любого вида (сообщение, многострочный список);
* обрезать окружающую пунктуацию и скобки, не ломая сам адрес;
* убрать дубликаты, сохранив порядок;
* определить платформу по домену;
* построить нормализованный вид ссылки для дедупликации задач.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Разрешённые схемы. Всё остальное (file:, javascript:, data:) отбрасывается.
ALLOWED_SCHEMES = frozenset({"http", "https"})

# Пустую строку вместо ссылки отвергают двое: очередь при добавлении и
# разбор при анализе. Слова одни — человек видит их в одном и том же поле.
EMPTY_URL = "Пустая ссылка"

# Основной поиск: http(s)://... либо www.домен/... либо голый домен известной длины.
_URL_RE = re.compile(
    r"""(?xi)
    \b
    (?:
        (?:https?://)                    # явная схема
        |
        (?:www\.)                        # www без схемы
    )
    [^\s<>"'`«»“”‘’]+
    """
)

# Голые домены без схемы и без www: youtu.be/xxx, pin.it/xxx, vk.cc/xxx …
_BARE_RE = re.compile(
    r"""(?xi)
    (?<![\w./@-])
    (
        (?:[\w-]+\.)+                    # поддомены
        (?:com|net|org|ru|tv|be|it|me|io|tw|co|gl|app|fm|cc|video|watch|live|to|by|ua|kz|de|fr|jp|cn|uk)
        (?::\d{2,5})?
        (?:/[^\s<>"'`«»“”‘’]*)?
    )
    (?![\w-])
    """
)

# Символы, которые почти никогда не являются частью адреса, если стоят в конце.
_TRAILING_PUNCT = ".,;:!?"
_QUOTES = "\"'`«»“”‘’"
_BRACKET_PAIRS = {")": "(", "]": "[", "}": "{", ">": "<"}

# Параметры трекинга, которые не влияют на содержимое и мешают дедупликации.
_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_name",
    "feature", "si", "pp", "fbclid", "gclid", "igshid", "igsh", "ref", "ref_src",
    "ref_url", "source", "share_id", "sender_device", "sender_web_id", "is_from_webapp",
    "web_id", "_r", "_t", "spm", "referrer", "share_app_id", "tt_from", "app_id",
    "utm_id", "trk", "trkCampaign", "rdt", "share_source", "__twitter_impression",
})

PLATFORM_DOMAINS: dict[str, tuple[str, ...]] = {
    "YouTube": ("youtube.com", "youtu.be", "youtube-nocookie.com", "m.youtube.com", "music.youtube.com"),
    "Instagram": ("instagram.com", "instagr.am", "ddinstagram.com"),
    "TikTok": ("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"),
    "Pinterest": ("pinterest.com", "pin.it", "pinterest.ru", "pinterest.co.uk", "pinterest.de"),
    "VK Видео": ("vk.com", "vkvideo.ru", "vk.ru", "vk.cc", "m.vk.com"),
    "Rutube": ("rutube.ru",),
    "Дзен": ("dzen.ru", "zen.yandex.ru"),
    "Одноклассники": ("ok.ru", "odnoklassniki.ru"),
    "X/Twitter": ("twitter.com", "x.com", "t.co", "fxtwitter.com", "vxtwitter.com"),
    "Facebook": ("facebook.com", "fb.watch", "fb.com", "m.facebook.com"),
    "Vimeo": ("vimeo.com", "player.vimeo.com"),
    "Reddit": ("reddit.com", "redd.it", "v.redd.it"),
    "Twitch": ("twitch.tv", "clips.twitch.tv"),
    "Kick": ("kick.com",),
    "SoundCloud": ("soundcloud.com", "on.soundcloud.com"),
    "Bandcamp": ("bandcamp.com",),
    "Tumblr": ("tumblr.com",),
    "Dailymotion": ("dailymotion.com", "dai.ly"),
    "Streamable": ("streamable.com",),
    "LinkedIn": ("linkedin.com", "lnkd.in"),
    "Bilibili": ("bilibili.com", "b23.tv"),
    "Likee": ("likee.video", "l.likee.video"),
    "Telegram": ("t.me", "telegram.me"),
    "Coub": ("coub.com",),
    "Mail.ru Видео": ("my.mail.ru",),
}

_DOMAIN_TO_PLATFORM: dict[str, str] = {
    domain: platform for platform, domains in PLATFORM_DOMAINS.items() for domain in domains
}


@dataclass(frozen=True, slots=True)
class ParsedUrl:
    """Результат разбора одной ссылки."""

    url: str
    normalized: str
    platform: str
    domain: str

    @property
    def is_known_platform(self) -> bool:
        return self.platform != "Неизвестный источник"


def _strip_wrappers(raw: str) -> str:
    """Обрезать кавычки, пунктуацию и непарные закрывающие скобки на концах."""
    text = raw.strip()

    # Кавычки и скобки в начале.
    while text and (text[0] in _QUOTES or text[0] in "([{<"):
        text = text[1:]

    changed = True
    while text and changed:
        changed = False

        # Хвостовая пунктуация: "смотри https://ya.ru/видео." → без точки.
        while text and text[-1] in _TRAILING_PUNCT + _QUOTES:
            text = text[:-1]
            changed = True

        # Непарная закрывающая скобка: "(https://pin.it/abc)" → без ")".
        if text and text[-1] in _BRACKET_PAIRS:
            closing = text[-1]
            opening = _BRACKET_PAIRS[closing]
            if text.count(opening) < text.count(closing):
                text = text[:-1]
                changed = True

        # Хвостовые emoji / служебные символы Unicode.
        while text and (
            not text[-1].isalnum()
            and text[-1] not in "/=-_~%+&#"
            and ord(text[-1]) > 0x2000
        ):
            text = text[:-1]
            changed = True

    return text


def _ensure_scheme(url: str) -> str:
    if "://" not in url:
        return "https://" + url
    return url


def _is_acceptable(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        return False
    host = parts.hostname or ""
    if not host or "." not in host:
        return False
    if host.endswith("."):
        host = host[:-1]
    # Домен верхнего уровня должен быть буквенным и не короче двух символов.
    tld = host.rsplit(".", 1)[-1]
    return len(tld) >= 2 and tld.isalpha()


def extract_urls(text: str, *, include_bare: bool = True) -> list[str]:
    """Найти все ссылки в тексте, сохранив порядок и убрав дубликаты."""
    if not text:
        return []

    found: list[tuple[int, str]] = []
    covered: list[tuple[int, int]] = []

    for match in _URL_RE.finditer(text):
        cleaned = _strip_wrappers(match.group(0))
        if not cleaned:
            continue
        candidate = _ensure_scheme(cleaned)
        if _is_acceptable(candidate):
            found.append((match.start(), candidate))
            covered.append((match.start(), match.start() + len(match.group(0))))

    if include_bare:
        for match in _BARE_RE.finditer(text):
            start = match.start()
            if any(cs <= start < ce for cs, ce in covered):
                continue
            cleaned = _strip_wrappers(match.group(0))
            if not cleaned:
                continue
            candidate = _ensure_scheme(cleaned)
            if _is_acceptable(candidate):
                found.append((start, candidate))

    found.sort(key=lambda item: item[0])

    seen: set[str] = set()
    result: list[str] = []
    for _, url in found:
        key = normalize_url(url)
        if key in seen:
            continue
        seen.add(key)
        result.append(url)
    return result


def extract_first_url(text: str) -> str | None:
    urls = extract_urls(text)
    return urls[0] if urls else None


def domain_of(url: str) -> str:
    try:
        host = (urlsplit(_ensure_scheme(url)).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def detect_platform(url: str) -> str:
    """Человеческое имя платформы по домену. Не ограничивает список источников."""
    host = domain_of(url)
    if not host:
        return "Неизвестный источник"
    if host in _DOMAIN_TO_PLATFORM:
        return _DOMAIN_TO_PLATFORM[host]
    parts = host.split(".")
    for index in range(len(parts) - 1):
        suffix = ".".join(parts[index:])
        if suffix in _DOMAIN_TO_PLATFORM:
            return _DOMAIN_TO_PLATFORM[suffix]
    # Региональные поддомены Pinterest: ru.pinterest.com, www.pinterest.co.uk …
    if "pinterest" in host:
        return "Pinterest"
    if "youtube" in host:
        return "YouTube"
    return "Неизвестный источник"


# Пути YouTube, за которыми стоит один ролик: приводятся к ``watch?v=ID`` и
# считаются одиночными. Список один: пока их было два, ``/live/`` считался
# одиночным, но не приводился — ссылка на трансляцию и на её запись давали
# два разных ключа, и одна запись попадала в очередь дважды.
YOUTUBE_VIDEO_PATH_PREFIXES = ("/shorts/", "/embed/", "/v/", "/live/")

# Только известные варианты одного сервиса. Произвольные www./m. —
# самостоятельные origin, а нестандартный порт может обслуживать иной сайт.
_NORMALIZE_HOST_ALIASES = {
    "www.youtube.com": "youtube.com",
    "m.youtube.com": "youtube.com",
    "music.youtube.com": "youtube.com",
    "youtube-nocookie.com": "youtube.com",
    "www.youtube-nocookie.com": "youtube.com",
    "www.youtu.be": "youtu.be",
    "www.vimeo.com": "vimeo.com",
    "www.instagram.com": "instagram.com",
    "www.tiktok.com": "tiktok.com",
    "www.pinterest.com": "pinterest.com",
    "www.vk.com": "vk.com",
    "m.vk.com": "vk.com",
    "www.vkvideo.ru": "vkvideo.ru",
    "www.rutube.ru": "rutube.ru",
    "www.ok.ru": "ok.ru",
    "www.twitter.com": "twitter.com",
    "www.x.com": "x.com",
    "www.facebook.com": "facebook.com",
    "m.facebook.com": "facebook.com",
    "www.reddit.com": "reddit.com",
    "www.twitch.tv": "twitch.tv",
    "www.soundcloud.com": "soundcloud.com",
    "www.dailymotion.com": "dailymotion.com",
}


def normalize_url(url: str) -> str:
    """Каноническая форма ссылки для дедупликации задач.

    Сохраняет origin, userinfo, path и query произвольного HTTPendpoint,
    убирая только якорь. Для известных сервисов на стандартном порту
    применяется их канонизация: ``youtu.be/ID`` и
    ``youtube.com/watch?v=ID`` — один ролик.
    """
    if not url:
        return ""
    try:
        parts = urlsplit(_ensure_scheme(url.strip()))
        port = parts.port
    except ValueError:
        return url.strip().lower()

    host = (parts.hostname or "").lower()
    scheme = parts.scheme.lower()
    default_port = {"http": 80, "https": 443}.get(scheme)
    service_origin = (port is None or port == default_port) and (
        host in _DOMAIN_TO_PLATFORM or host in _NORMALIZE_HOST_ALIASES
    )
    if service_origin:
        host = _NORMALIZE_HOST_ALIASES.get(host, host)
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        authority += f":{port}"
    userinfo, separator, _address = parts.netloc.rpartition("@")
    if separator:
        authority = f"{userinfo}@{authority}"
    if not service_origin:
        return urlunsplit((scheme, authority, parts.path, parts.query, ""))

    path = parts.path or "/"
    query_items = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]

    # youtu.be/ID → youtube.com/watch?v=ID
    if service_origin and host == "youtu.be":
        video_id = path.strip("/").split("/")[0]
        if video_id:
            host = "youtube.com"
            path = "/watch"
            query_items = [("v", video_id)]

    if service_origin and host == "youtube.com":
        host = "youtube.com"
        for prefix in YOUTUBE_VIDEO_PATH_PREFIXES:
            if path.startswith(prefix):
                video_id = path[len(prefix):].strip("/").split("/")[0]
                if video_id:
                    path = "/watch"
                    query_items = [("v", video_id)]
                break
        # Временные метки не влияют на идентичность файла.
        query_items = [(k, v) for k, v in query_items if k not in {"t", "start", "time_continue"}]
        # Ролик, открытый внутри плейлиста, — тот же самый файл. Если оставить
        # `list`, одна и та же запись попадёт в очередь дважды.
        if any(k == "v" for k, _ in query_items):
            query_items = [(k, v) for k, v in query_items if k != "list"]

    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    query = urlencode(sorted(query_items))
    # YouTube short aliases can change the host above. Rebuild that part
    # without dropping the authentication identity from the original URL.
    authority = f"[{host}]" if ":" in host else host
    if port is not None and port != default_port:
        authority += f":{port}"
    if separator:
        authority = f"{userinfo}@{authority}"
    return urlunsplit((scheme, authority, path, query, ""))


def parse(url: str) -> ParsedUrl:
    canonical = _ensure_scheme(url.strip())
    return ParsedUrl(
        url=canonical,
        normalized=normalize_url(canonical),
        platform=detect_platform(canonical),
        domain=domain_of(canonical),
    )


def parse_many(text: str) -> list[ParsedUrl]:
    return [parse(u) for u in extract_urls(text)]


def looks_like_playlist(url: str) -> bool:
    """Быстрая эвристика до обращения к сети — нужна для подсказок в интерфейсе."""
    lowered = url.lower()
    markers = ("list=", "/playlist", "/sets/", "/album/", "/channel/", "/@", "/user/", "/c/")
    return any(marker in lowered for marker in markers)


def is_single_video_url(url: str) -> bool:
    """Ссылка указывает на один ролик, даже если несёт параметр плейлиста.

    YouTube отдаёт ``watch?v=ID&list=RD…`` для «Микса» — бесконечной
    автоподборки из соседних роликов. Вставляя такую ссылку, пользователь
    просит именно тот ролик, который открыл, а не двести соседних.
    """
    if detect_platform(url) != "YouTube":
        return False

    try:
        parts = urlsplit(_ensure_scheme(url.strip()))
    except ValueError:
        return False

    path = (parts.path or "").rstrip("/")

    if domain_of(url) == "youtu.be":
        return bool(path.strip("/"))

    for prefix in YOUTUBE_VIDEO_PATH_PREFIXES:
        if path.startswith(prefix):
            return bool(path[len(prefix):])

    if path == "/watch":
        return any(key == "v" and value for key, value in parse_qsl(parts.query))

    return False


def is_supported_scheme(url: str) -> bool:
    """Запрет опасных схем (``file:``, ``javascript:``) — требование раздела 32."""
    try:
        scheme = urlsplit(url.strip()).scheme.lower()
    except ValueError:
        return False
    if not scheme:
        return True  # схема будет подставлена как https
    return scheme in ALLOWED_SCHEMES
