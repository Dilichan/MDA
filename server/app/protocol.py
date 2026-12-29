"""Формат сообщений комнаты совместного просмотра.

Модуль общий для приложения и для сервера, поэтому не зависит ни от Qt, ни
от pydantic, ни от чего-либо за пределами стандартной библиотеки: на VPS
ставится только aiohttp.

Копия лежит в ``server/app/protocol.py`` и обязана совпадать байт в байт —
это проверяет ``scripts/check_conventions.py``. Разъехавшийся протокол даёт
самые неприятные ошибки: клиент и сервер работают, а понять друг друга не
могут.

Транспорт — WebSocket, одно сообщение JSON на кадр. Общее поле ``t`` задаёт
тип; остальные поля зависят от типа.

Время везде — целые миллисекунды по часам **сервера**. Клиент не доверяет
своим часам: он оценивает смещение через ``PING``/``PONG`` и переводит
серверное время в местное. Иначе рассинхрон в пару секунд возникал бы просто
от разницы системных часов.
"""

from __future__ import annotations

import json
import math
import re
import secrets
import unicodedata
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

# Версия протокола. Клиент старее сервера получает понятный отказ, а не
# загадочное молчание.
#
# Поднимайте номер при любом изменении смысла сообщений, а не только при
# добавлении новых. Продукт в бете, обратной совместимости нет и заводить
# её незачем: старое приложение обязано наткнуться на отказ и обновиться.
# Иначе обе стороны обрастают ветками «а вдруг там прежняя версия», и
# каждая такая ветка — это молчаливое неверное поведение вместо ошибки.
#
# 3 — доклад о скачивании и право перемотки. Приложение версии 2 не
#     докладывает вовсе, и комната ждала бы его вечно.
# 4 — правила ожидания и место под ролик. Комната останавливается ради
#     пришедшего и сбрасывает его прежнюю готовность, а место на сервере
#     достаётся тому, кто ближе к показу, — приложение версии 3 спрашивает
#     место, не называя ролик, и получает вечное «мест нет».
# 6 — право участника называется управлением и даёт старт и стоп, а не
#     одну перемотку. Прежний сервер команду «пауза» от участника с этим
#     правом отвергает: человек нажимает кнопку и получает отказ.
# 8 — участник убирает всё своё из очереди одним сообщением
#     (`queue_clear_mine`). Прежний сервер такого не знает и молча его
#     отбрасывает: человек нажимает «убрать мои» и не видит ничего.
# 7 — сервер говорит, сколько места наше и что достаётся комнате
#     (`space_total_bytes`, `space_free_bytes`, `room_share_bytes`
#     в `/healthz`). Прежний сервер этих чисел не присылает, и хозяин
#     видел бы место диска вместо доступного роликам — почти вдвое
#     больше, чем сервер примет.
# 10 — свой ролик уходит на сервер кусками, и сервер помнит, сколько
#     принял (`POST`, `GET`, `PATCH`, `DELETE` на `/upload`). Прежний
#     сервер ждёт весь файл одним запросом и на пустой `POST` отвечает
#     «файл пустой»: ролик хозяина не уехал бы вовсе.
# 11 — новый транспорт по одноразовому resume-token вытесняет прежний и
#     CREATE подтверждается request_id. Сервер версии 10 оставлял при
#     смене Ethernet/Wi-Fi двух одинаковых участников.
# 12 — готовый ролик ждёт отправки с причиной, и называет её сервер:
#     места не хватает (`no_space`), в комнате уже два ролика (`no_slot`)
#     или первым грузится ролик впереди (`waits_turn`). Прежний сервер
#     причины не называет, и человек видел «ждёт места на сервере» рядом
#     с десятью свободными гигабайтами на полосе комнаты.
# 13 — ролик комнаты качается фрагментами, а запуск и перемотку держит
#     серверный барьер: доклад несёт байты, скорость и номер барьера
#     (`intent`), появилось состояние «окно готово» (`playable`) и хозяйское
#     «не ждать» (`buffer_override` с номером барьера, который отпускают).
#     Кого ждёт барьер, называет сервер —
#     поле `awaited` у участника. Прежнее приложение не докладывает окно,
#     и барьер ждал бы его вечно.
# 14 — публичные комнаты обнаруживаются без ручного кода, а хозяин может
#     скрыть комнату и превратить её код в пароль (`set_room_private`,
#     `room_privacy`). Прежний сервер раскрыл бы скрытую комнату в списке,
#     а прежний клиент не смог бы изменить или показать её приватность.
# 16 — в комнате до десяти участников. Клиент версии 15 обрезал состав до
#     пяти и показывал бы неполную комнату без явного отказа.
# 17 — монотонные метки ping и опорной точки воспроизведения. Старый клиент
#     трактовал бы опорную точку как системное время и ошибся при коррекции.
# 18 — владелец текущего источника в ROOM/SOURCE. Без него папка обещала
#     лишний личный слот, когда свой ролик уже вышел из очереди на экран.
# 19 — QUEUE_CLEAR_MINE убирает и текущий личный ролик отправителя.
#     Старый сервер оставил бы его на экране, хотя клиент сообщил об отмене.
# 20 — подтверждённая передача логического участника между Desktop и Gaming.
#     Старый сервер удалял хозяина через 20 с во время смены сеанса.
# 21 — PLAYBACK получает порядковый номер каждого изменения и ревизию
#     источника. Клиент отбрасывает поздний кадр прежней команды/ролика.
# 22 — участник просит общий барьер при истощении сетевого буфера;
#      позицию и возобновление по-прежнему определяет сервер.
# 23 — BUFFER_OVERRIDE привязан к room/source_revision/revision/intent;
#      start=True атомарно исключает неготовых и назначает общий запуск.
#      canStartAnyway в составе комнаты разрешает готовому участнику
#      продолжить при недоступном хозяине, без передачи роли и управления.
PROTOCOL_VERSION = 23

# Optional HTTP extension. Legacy clients retain the synchronous final PATCH.
UPLOAD_FINALIZE_HEADER = "Upload-Finalize"
UPLOAD_FINALIZE_ASYNC = "async-v1"

# Ролик комнаты забирается ограниченными диапазонами. Размер один на все
# клиенты: по нему сервер и приложения одинаково считают запас до старта,
# а смена платформы не превращает карту скачанного в другую карту.
MEDIA_FRAGMENT_BYTES = 4 * 1024 * 1024
MIN_BUFFER_FRAGMENTS = 2
MIN_BUFFER_SECONDS = 12.0
BUFFER_SPEED_RESERVE = 0.75

# Контейнеры личного видео: сервер их принимает, приложение отдаёт как есть.
# Набор один на обе стороны — пока их было два, они совпадали случайно, и
# расширение, убранное на сервере, означало бы минуты подготовки и отказ 415.
PERSONAL_VIDEO_SUFFIXES = frozenset({".mp4", ".webm", ".mkv", ".mov", ".m4v"})

# ---------------------------------------------------------------- свой ролик
#
# Свой ролик уходит на сервер кусками, и сервер помнит, сколько принял.
# Оборвалась связь — приложение спрашивает, сколько дошло, и продолжает с
# этого места. Раньше ролик шёл одним запросом, и обрыв на середине
# выбрасывал и принятое сервером, и пережатый файл — до десяти минут
# работы FFmpeg.
#
# `POST /upload?name=&item=` заводит приём: размер и хеш в заголовках, тело
# пустое. `GET /upload?item=` говорит, сколько принято. `PATCH
# /upload?item=` с `Upload-Offset` дописывает кусок. `DELETE` бросает
# приём. Ответ — JSON с `offset` и `size`, а на последний кусок — с `url`.
UPLOAD_LENGTH_HEADER = "Upload-Length"
UPLOAD_OFFSET_HEADER = "Upload-Offset"
UPLOAD_DIGEST_HEADER = "Upload-Digest"
UPLOAD_DIGEST_PREFIX = "sha-256="

# Кусок одного `PATCH`. Обрыв стоит не больше куска, а на трёх мегабитах
# кусок идёт меньше двух минут.
UPLOAD_PIECE_BYTES = 32 * 1024 * 1024

# Почему сервер отказал — словом, а не только кодом HTTP: 409 бывает и
# «нет места», и «кусок не с того места», и путать их нельзя. Пока
# различать было нечем, любой 409 показывался как «ждём места на сервере».
#
# Отказ «подождите» называет причину тем же словом, что и ответ о месте, —
# одним из `ITEM_WAITS`.
UPLOAD_BUSY = "busy"              # прежний кусок ещё принимается — чуть позже
UPLOAD_OFFSET = "offset"          # не с того места — продолжить с `offset`
UPLOAD_NO_SESSION = "no_session"  # приёма нет — завести заново
UPLOAD_DIGEST = "digest"          # файл не сошёлся с заявленным
UPLOAD_GONE = "gone"              # ролика в очереди больше нет
UPLOAD_REFUSED = "refused"        # отказ, который повтором не лечится

_SHA256 = re.compile(r"[0-9a-f]{64}")


def clean_digest(value: Any) -> str:
    """Хеш ролика из заголовка `sha-256=<hex>`. Пусто — заголовок негодный."""
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    if not text.startswith(UPLOAD_DIGEST_PREFIX):
        return ""
    digest = text[len(UPLOAD_DIGEST_PREFIX):]
    return digest if _SHA256.fullmatch(digest) else ""


# Меньше этого комната не бывает: под такой потолок серия пережимается до
# каши. Число одно на приложение и сервер; скрипты развёртывания отказывают
# тем же порогом.
MIN_ROOM_MB = 1024

# Личных роликов у комнаты на сервере сразу: текущий и подготовленный
# следующий. Третий не нужен — очередь готовит ролики по одному, а место
# дороже. Тем же числом приложение ограничивает свои непоказанные копии:
# больше роликов ждать показа в комнате не может.
MAX_FILES_PER_ROOM = 2

# Одно сообщение не может быть больше: защита от мусора и от попытки
# занять память сервера длинной строкой.
MAX_MESSAGE_BYTES = 64 * 1024

# Ограничения на пользовательские строки.
MAX_NAME_LENGTH = 32
MAX_TITLE_LENGTH = 200
MAX_URL_LENGTH = 2048

# Повреждённый/подменённый сервер не должен отправить mpv к секунде 1e308
# или переполнить вычисления времени. Месяц покрывает и очень длинные
# записи/трансляции, а 10^13 мс — календарные даты далеко за 2200 годом.
MAX_POSITION_SECONDS = 31 * 24 * 60 * 60
MAX_TIMESTAMP_MS = 10_000_000_000_000
# Размеры и счётчики имеют конечный домен: общий кадр десяти участников
# и типы получателя не зависят от длины целого в чужом JSON.
MAX_COUNT = (1 << 63) - 1

# Сколько человек помещается в комнату; предел общий для всех клиентов.
MAX_ROOM_MEMBERS = 10

# Очередь. Общий предел бережёт память сервера и размер рассылки, личный —
# не даёт одному участнику занять её целиком.
#
# Числа выросли под папки: сезон ставится в очередь целиком, а прежние пять
# роликов на человека не вмещали и половины.
#
# Общий предел держит кадр в MAX_MESSAGE_BYTES: снимок ROOM несёт всю
# очередь. Строка очереди в худшем случае — название из 200 эмодзи и имя
# владельца из 32 — весит около 1100 байт UTF-8, и при 90 строках снимок
# доходил до 103 КБ: клиент рвал связь у всей комнаты, и снова при каждом
# переподключении. Пятьдесят строк — около 60 КБ вместе с источником.
MAX_QUEUE_ITEMS = 50
MAX_QUEUE_PER_PEER = 30

# Идентификаторы элементов очереди сервер выдаёт сам: шестнадцатеричная
# строка. Клиент возвращает их обратно, поэтому проверяются как чужой ввод.
MAX_ID_LENGTH = 32
ID_ALPHABET = frozenset("0123456789abcdef")

# ---------------------------------------------------------------- типы сообщений

# Клиент → сервер
HELLO = "hello"
CREATE_ROOM = "create_room"
JOIN_ROOM = "join_room"
LEAVE_ROOM = "leave_room"
HANDOFF_PREPARE = "handoff_prepare"
HANDOFF_CANCEL = "handoff_cancel"
HANDOFF_COMPLETE = "handoff_complete"
SET_SOURCE = "set_source"
# Хозяин убирает то, что комната смотрит сейчас: экран пустеет у всех.
CLEAR_SOURCE = "clear_source"
CONTROL = "control"
REPORT_STATE = "report_state"
PING = "ping"
QUEUE_ADD = "queue_add"
QUEUE_REMOVE = "queue_remove"
# Убрать из очереди всё своё разом. Одним сообщением, а не двенадцатью
# удалениями подряд: передумавший смотреть свой сезон не должен упираться
# в предел сообщений, а комната — получать двенадцать рассылок.
QUEUE_CLEAR_MINE = "queue_clear_mine"
QUEUE_MOVE = "queue_move"
QUEUE_PROGRESS = "queue_progress"
NEXT = "next"
# Участник докладывает, как идёт скачивание ролика к себе на диск.
DOWNLOAD_REPORT = "download_report"
BUFFER_NEEDED = "buffer_needed"
# Хозяин сознательно перестал ждать отставших в нынешнем барьере. Решение
# хранит сервер: локальная галочка расходилась после переподключения.
BUFFER_OVERRIDE = "buffer_override"
# Хозяин выдаёт или отбирает право управлять просмотром — каждому
# отдельно. Управление это старт, стоп и перемотка: всё, что двигает
# просмотр всей комнаты.
CONTROL_RIGHT = "control_right"
# Хозяин скрывает комнату из публичного списка. Код остаётся секретом для
# прямого входа и потому выполняет роль пароля приватной комнаты.
SET_ROOM_PRIVATE = "set_room_private"

# Сервер → клиент
WELCOME = "welcome"
ROOM = "room"
PEER_JOINED = "peer_joined"
PEER_LEFT = "peer_left"
SOURCE = "source"
PLAYBACK = "playback"
PEERS_STATE = "peers_state"
QUEUE = "queue"
PONG = "pong"
ERROR = "error"
ROOM_PRIVACY = "room_privacy"
HANDOFF_READY = "handoff_ready"

# Всё, что сервер принимает. Список — договор, а не справка: сервер
# сверяет с ним таблицу обработчиков тестом, приложение — то, что шлёт.
# Забытое здесь сообщение роняет тест, а не человека. До проверки список
# молча отстал на два сообщения.
CLIENT_MESSAGES = frozenset({
    HELLO, CREATE_ROOM, JOIN_ROOM, LEAVE_ROOM, HANDOFF_PREPARE, HANDOFF_CANCEL,
    HANDOFF_COMPLETE,
    SET_SOURCE, CLEAR_SOURCE, CONTROL,
    REPORT_STATE, PING,
    QUEUE_ADD, QUEUE_REMOVE, QUEUE_CLEAR_MINE, QUEUE_MOVE, QUEUE_PROGRESS, NEXT,
    DOWNLOAD_REPORT, BUFFER_NEEDED, BUFFER_OVERRIDE, CONTROL_RIGHT, SET_ROOM_PRIVATE,
})

# Что можно слать только из комнаты: сервер отвечает ERR_NOT_IN_ROOM, а
# приложение такого не отправляет, пока вход не подтверждён. Доклад о
# положении сюда не входит: вне комнаты сервер его просто не учитывает.
# Список один:
# у приложения была своя копия без четырёх сообщений, и они уходили до
# подтверждения — человек видел «Вы не в комнате» на ровном месте.
ROOM_MESSAGES = frozenset({
    HANDOFF_PREPARE, HANDOFF_CANCEL, HANDOFF_COMPLETE,
    SET_SOURCE, CLEAR_SOURCE, CONTROL,
    QUEUE_ADD, QUEUE_REMOVE, QUEUE_CLEAR_MINE, QUEUE_MOVE, QUEUE_PROGRESS, NEXT,
    DOWNLOAD_REPORT, BUFFER_NEEDED, BUFFER_OVERRIDE, CONTROL_RIGHT, SET_ROOM_PRIVATE,
})

# Всё, что сервер шлёт. Приложение обязано разбирать каждое — тоже тест.
SERVER_MESSAGES = frozenset({
    WELCOME, ROOM, PEER_JOINED, PEER_LEFT, SOURCE, PLAYBACK, PEERS_STATE, QUEUE,
    PONG, ERROR, ROOM_PRIVACY, HANDOFF_READY,
})

# ---------------------------------------------------------------- действия плеера

PLAY = "play"
PAUSE = "pause"
SEEK = "seek"

CONTROL_ACTIONS = frozenset({PLAY, PAUSE, SEEK})

# ---------------------------------------------------------------- виды источника

# Источник всегда передаётся URL: внешняя страница либо временный адрес
# загруженного хозяином личного видео.
SOURCE_URL = "url"

SOURCE_KINDS = frozenset({SOURCE_URL})

# ---------------------------------------------------------------- очередь

# Чем элемент очереди станет: готовой ссылкой на страницу или личным файлом,
# который его владелец сначала пережимает у себя, а потом загружает.
ITEM_LINK = "link"
ITEM_PERSONAL = "personal"

ITEM_KINDS = frozenset({ITEM_LINK, ITEM_PERSONAL})

# Состояние элемента. Меняет его владелец (готовит, грузит) или сервер
# (принял файл, отдал в показ). Все участники видят одно и то же.
ITEM_WAITING = "waiting"        # стоит в очереди, ничего не происходит
ITEM_PREPARING = "preparing"    # владелец пережимает файл у себя
ITEM_NO_SPACE = "no_space"      # готов, но на сервере пока нет места
ITEM_NO_SLOT = "no_slot"        # готов, но в комнате уже текущий и следующий
ITEM_WAITS_TURN = "waits_turn"  # готов, но первым грузится ролик впереди
ITEM_UPLOADING = "uploading"    # владелец загружает файл
ITEM_READY = "ready"            # можно включать
ITEM_FAILED = "failed"          # не вышло, владелец может повторить

# Почему готовый ролик пока не уходит на сервер. Решает сервер — в ответе
# о месте (поле `waits`) и в отказе на приёме (поле `code`), — а владелец
# докладывает это комнате состоянием ролика. Два ролика в комнате и черёд —
# не нехватка места: рядом с ними на сервере бывает десять свободных
# гигабайт.
ITEM_WAITS = frozenset({ITEM_NO_SPACE, ITEM_NO_SLOT, ITEM_WAITS_TURN})

ITEM_STATES = frozenset({
    ITEM_WAITING, ITEM_PREPARING, ITEM_UPLOADING, ITEM_READY, ITEM_FAILED,
}) | ITEM_WAITS

# Состояния, о которых докладывает владелец. Остальные ставит сервер сам —
# иначе участник объявил бы свой элемент готовым, не загрузив файла.
OWNER_REPORTED_STATES = frozenset({
    ITEM_WAITING, ITEM_PREPARING, ITEM_UPLOADING, ITEM_FAILED,
}) | ITEM_WAITS

# ------------------------------------------------- скачивание ролика зрителем

# Ролик смотрят с диска: поток источник придерживает, а кусками отдаёт
# быстро. Пока участник качает, комната ждёт — поэтому его состояние видно
# всем, а не только ему.
DOWNLOAD_IDLE = "idle"          # ещё не начинал
DOWNLOAD_RUNNING = "running"    # качает
DOWNLOAD_PLAYABLE = "playable"  # нужное окно уже на диске, остальное идёт фоном
DOWNLOAD_READY = "ready"        # весь файл уже на диске
DOWNLOAD_FAILED = "failed"      # не смог; комната его не ждёт

DOWNLOAD_STATES = frozenset({
    DOWNLOAD_IDLE, DOWNLOAD_RUNNING, DOWNLOAD_PLAYABLE, DOWNLOAD_READY,
    DOWNLOAD_FAILED,
})

# Кого комната ждёт перед стартом. Не смогший скачать выпадает из ожидания
# намеренно: иначе один отказ вешает просмотр навсегда.
DOWNLOAD_AWAITED = frozenset({DOWNLOAD_IDLE, DOWNLOAD_RUNNING})

# ---------------------------------------------------------------- коды ошибок

ERR_BAD_MESSAGE = "bad_message"
ERR_VERSION = "version_mismatch"
ERR_NO_ROOM = "room_not_found"
ERR_ROOM_FULL = "room_full"
ERR_NOT_HOST = "not_host"
ERR_NOT_IN_ROOM = "not_in_room"
ERR_RATE_LIMIT = "rate_limited"
ERR_QUEUE_FULL = "queue_full"
ERR_NO_ITEM = "queue_item_not_found"
ERR_NOT_OWNER = "not_owner"

# Тексты для пользователя. Держим рядом с кодами, чтобы новая ошибка без
# объяснения не проскочила незамеченной.
# Что сказать, если код отказа нам незнаком. Строка одна: её берёт и
# сервер, собирая сообщение, и приложение, разбирая его ответ.
UNKNOWN_ERROR = "Не удалось выполнить операцию."

ERROR_MESSAGES = {
    ERR_BAD_MESSAGE: "Сервер не понял запрос. Обновите приложение.",
    ERR_VERSION: "Версия приложения не совпадает с версией сервера. Обновитесь.",
    ERR_NO_ROOM: "Комната не найдена. Проверьте код — возможно, хозяин её закрыл.",
    ERR_ROOM_FULL: f"В комнате уже {MAX_ROOM_MEMBERS} человек — больше не помещается.",
    ERR_NOT_HOST: "Управлять просмотром может только хозяин комнаты.",
    ERR_NOT_IN_ROOM: "Вы не в комнате.",
    ERR_RATE_LIMIT: "Слишком много попыток. Подождите немного.",
    ERR_QUEUE_FULL: "Очередь заполнена — дождитесь, пока что-нибудь досмотрят.",
    ERR_NO_ITEM: "Этого ролика в очереди уже нет.",
    ERR_NOT_OWNER: "Убрать из очереди чужой ролик может только хозяин комнаты.",
}

# ---------------------------------------------------------------- коды комнат

# Алфавит без похожих символов: ноль и «O», единица и «I» на слух и на вид
# неразличимы, а код часто диктуют голосом.
CODE_ALPHABET = "ACDEFGHJKLMNPQRTUVWXY34679"
CODE_GROUP = 3
CODE_GROUPS = 2
CODE_LENGTH = CODE_GROUP * CODE_GROUPS


class ProtocolError(ValueError):
    """Сообщение не соответствует протоколу."""


def new_room_code() -> str:
    """Случайный код вида ``ACD-34F``.

    Используется ``secrets``, а не ``random``: код — это единственный ключ
    к комнате, предсказуемый генератор пустил бы туда посторонних.
    """
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return format_room_code(raw)


def format_room_code(raw: str) -> str:
    """``ACD34F`` → ``ACD-34F``. Дефис только для чтения, в сравнении не участвует."""
    groups = [raw[i:i + CODE_GROUP] for i in range(0, len(raw), CODE_GROUP)]
    return "-".join(groups)


def normalize_room_code(value: str) -> str:
    """Привести введённый пользователем код к каноническому виду.

    Прощаем регистр, пробелы, дефисы и подчёркивания: код диктуют голосом
    и набирают как придётся. Возвращает пустую строку, если код негоден.
    """
    if not value:
        return ""

    cleaned = "".join(
        character
        for character in value.upper()
        if character not in {"-", "_", " ", "\t"}
    )
    if len(cleaned) != CODE_LENGTH:
        return ""
    if any(character not in CODE_ALPHABET for character in cleaned):
        return ""
    return format_room_code(cleaned)


# ---------------------------------------------------------------- упаковка

def encode(message: dict[str, Any]) -> str:
    """Собрать кадр WebSocket. Компактно: сообщения о состоянии идут часто."""
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"))


# Сколько вложенных объектов и списков допускает сообщение. Настоящие
# сообщения протокола неглубоки — самые глубокие (участники со списком
# ожидания, ролики с дорожками) укладываются в пять-шесть уровней.
# Полагаться на предел рекурсии самого Python нельзя: он разный на
# Windows и Linux, и вложенность в три тысячи уровней Windows отвергала,
# а Linux — где работает сервер комнат — принимал.
MAX_NESTING = 32

def nesting_depth(text: str) -> int:
    """Наибольшая вложенность объектов и списков в тексте JSON.

    Один проход, включая незакрытые строки: поиск regexp заново с каждой
    экранированной кавычки давал квадратичную работу до json.loads.
    Корректность JSON затем проверяет сам decoder.
    """
    depth = deepest = 0
    inside_string = escaped = False
    for character in text:
        if inside_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                inside_string = False
        elif character == '"':
            inside_string = True
        elif character in "[{":
            depth += 1
            deepest = max(deepest, depth)
        elif character in "]}":
            depth -= 1
    return deepest


def parse_object(raw: str | bytes, limit: int) -> dict[str, Any]:
    """Строка от соседа — в объект JSON с непустым полем `t`.

    Разбор один на два разговора: с комнатой и с процессом проигрывателя.
    Оба читают недоверенный ввод из сокета, и вторая копия этих проверок
    стоила бы дороже всего — она была, и узнать её можно было по пяти
    одинаковым отказам слово в слово.

    Бросает ``ProtocolError``; тот, кто зовёт, переводит её в свою.
    """
    if not isinstance(raw, (str, bytes)):
        raise ProtocolError("сообщение должно быть строкой или байтами")
    if isinstance(raw, bytes):
        if len(raw) > limit:
            raise ProtocolError("сообщение слишком длинное")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("сообщение не в UTF-8") from exc
    elif len(raw) > limit:
        raise ProtocolError("сообщение слишком длинное")

    if nesting_depth(raw) > MAX_NESTING:
        raise ProtocolError("сообщение не является JSON")

    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError, RecursionError) as exc:
        raise ProtocolError("сообщение не является JSON") from exc

    if not isinstance(parsed, dict):
        raise ProtocolError("ожидался объект JSON")

    kind = parsed.get("t")
    if not isinstance(kind, str) or not kind:
        raise ProtocolError("не указан тип сообщения")

    return parsed


def decode(raw: str | bytes) -> dict[str, Any]:
    """Разобрать кадр. Бросает ``ProtocolError`` на всём подозрительном."""
    return parse_object(raw, MAX_MESSAGE_BYTES)


def message(kind: str, /, **fields: Any) -> dict[str, Any]:
    """Собрать сообщение заданного типа.

    ``kind`` объявлен только позиционным намеренно: поле ``kind`` встречается
    и внутри сообщений (вид источника), и без этого распаковка вида
    ``message(SOURCE, **source)`` падала бы на конфликте имён.
    """
    return {"t": kind, **fields}


def error_message(
    code: str,
    details: str = "",
    *,
    request_id: str = "",
) -> dict[str, Any]:
    """Ошибка с текстом, пригодным для показа пользователю."""
    payload = message(
        ERROR,
        code=code,
        message=ERROR_MESSAGES.get(code, UNKNOWN_ERROR),
        details=details,
    )
    if request_id:
        payload["request_id"] = request_id
    return payload


# ---------------------------------------------------------------- проверки полей

def clean_text(value: Any, limit: int) -> str:
    """Обрезать пользовательскую строку и убрать управляющие символы.

    Имя участника попадает в интерфейс других людей, поэтому переводы строк
    и невидимые символы вырезаются здесь, а не «где-нибудь потом».
    """
    if not isinstance(value, str):
        return ""
    stripped = "".join(character for character in value if character.isprintable())
    return stripped.strip()[:limit]


def clean_http_url(value: Any) -> str:
    """Bounded HTTP URL without credentials; destination policy is separate.

    A configured room server may live on a LAN. Public sources additionally
    pass clean_url/PublicEgress; pinned room downloads retain their transport.
    """
    if not isinstance(value, str):
        return ""
    # Reject controls before trimming, including CR/LF/NEL at the edges.
    # Unicode space separators may be trimmed from user input; source frames
    # additionally require the canonical result instead of authorizing raw bytes.
    if any(not character.isprintable() and unicodedata.category(character) != "Zs"
           for character in value):
        return ""
    candidate = value.strip()
    # Только печатные знаки, и предел — в байтах UTF-8: ссылка едет в снимке
    # комнаты рядом с полной очередью, а управляющий знак в кадре занимает
    # шесть байт. В символах 2048 таких знаков раздували снимок за 64 КиБ,
    # и клиент рвал связь при каждом переподключении.
    if any(not character.isprintable() or character == " " for character in candidate):
        return ""
    if len(candidate.encode("utf-8")) > MAX_URL_LENGTH:
        return ""

    try:
        parts = urlsplit(candidate)
        hostname = parts.hostname or ""
        # Обращение к `port` отдельно проверяет повреждённые значения вроде
        # `:99999`, которые urlsplit разбирает лениво.
        _port = parts.port
    except ValueError:
        return ""

    if parts.scheme.lower() not in {"http", "https"} or not hostname:
        return ""
    if parts.username is not None or parts.password is not None:
        return ""
    return candidate


def clean_url(value: Any) -> str:
    """HTTP/HTTPS source which cannot directly address a viewer's LAN."""
    candidate = clean_http_url(value)
    if not candidate:
        return ""
    parts = urlsplit(candidate)
    hostname = parts.hostname or ""

    lowered_host = hostname.rstrip(".").lower()
    if lowered_host == "localhost" or lowered_host.endswith((".localhost", ".local")):
        return ""

    # Хозяин комнаты управляет ссылкой, которую откроют чужие компьютеры.
    # HTTP к loopback/LAN превратил бы плеер в средство обращения к локальным
    # панелям и сервисам участников.
    try:
        address = ip_address(lowered_host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        return ""
    return candidate


def clean_number(value: Any, default: float = 0.0) -> float:
    """Число из сообщения: без NaN, бесконечностей и строк-обманок.

    Отсюда же берут число и разговор с проигрывателем, и всё остальное:
    ограничения у каждого поля свои, а «это вообще число?» — одно.
    """
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def clean_position(value: Any) -> float:
    """Позиция воспроизведения в секундах — конечное неотрицательное число."""
    return min(MAX_POSITION_SECONDS, max(0.0, clean_number(value)))


def clean_count(value: Any) -> int:
    """Неотрицательное целое из чужого JSON: размеры, счётчики, пределы.

    ``OverflowError`` ловится наравне с остальными: JSON с ``1e400``
    разбирается в бесконечность, и ``int`` от неё ронял обработчик ответа —
    ролик зависал в «Подготовке» без единой ошибки. Одно правило на четыре
    места, где раньше было три своих ``try``.
    """
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if 0 <= number <= MAX_COUNT else 0


def valid_count(value: Any, maximum: int = MAX_COUNT) -> bool:
    """Проверка сетевого целого до сохранения; bool не является счётчиком."""
    return type(value) is int and 0 <= value <= maximum


def validate_snapshot(data: dict[str, Any]) -> None:
    """Проверить вложенные ROOM/SOURCE/PLAYBACK до изменения состояния.

    Необязательные поля могут отсутствовать; присутствующее поле обязано
    иметь свой тип и диапазон. Нельзя частично применить повреждённый кадр,
    а затем обнаружить список вместо playback или бесконечную позицию.
    """
    kind = data.get("t")
    if kind not in {ROOM, SOURCE, PLAYBACK}:
        return

    def integers(payload: dict[str, Any], names: tuple[str, ...], maximum: int) -> None:
        if any(name in payload and not valid_count(payload[name], maximum) for name in names):
            raise ProtocolError("недопустимый счётчик состояния")

    def source(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ProtocolError("источник должен быть объектом")
        if any(name in payload and not isinstance(payload[name], str)
               for name in ("kind", "url", "title", "owner", "media_id")):
            raise ProtocolError("недопустимое поле источника")
        if payload.get("url") and clean_http_url(payload["url"]) != payload["url"]:
            raise ProtocolError("недопустимый адрес источника")
        integers(payload, ("revision",), 1_000_000_000)

    def playback(payload: Any) -> None:
        if not isinstance(payload, dict):
            raise ProtocolError("состояние воспроизведения должно быть объектом")
        if "position" in payload:
            value = payload["position"]
            if (type(value) not in (int, float)
                    or not 0 <= clean_number(value, -1.0) <= MAX_POSITION_SECONDS):
                raise ProtocolError("недопустимая позиция воспроизведения")
        if any(name in payload and type(payload[name]) is not bool
               for name in ("paused", "pending", "auto_resume")):
            raise ProtocolError("недопустимый флаг воспроизведения")
        integers(payload, ("revision", "intent", "source_revision"), 1_000_000_000)
        integers(payload, ("at_ms", "at_mono_ms", "start_at_mono_ms"), MAX_TIMESTAMP_MS)

    if kind == ROOM:
        if "source" in data:
            source(data["source"])
        for name in ("members", "queue"):
            if name in data and (not isinstance(data[name], list)
                                 or any(not isinstance(item, dict) for item in data[name])):
                raise ProtocolError("список комнаты повреждён")
        integers(data, ("queue_revision",), 1_000_000_000)
    elif kind == SOURCE:
        source(data)
    if kind == PLAYBACK:
        playback(data)
    elif "playback" in data:
        playback(data["playback"])


def clean_timestamp(value: Any) -> int:
    """Метка времени сервера в миллисекундах."""
    try:
        stamp = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(MAX_TIMESTAMP_MS, max(0, stamp))


def clean_id(value: Any) -> str:
    """Идентификатор, выданный сервером, — вернувшийся обратно от клиента.

    Он попадает в имена файлов на диске, поэтому пропускаем только
    шестнадцатеричные строки: ни точек, ни разделителей пути.
    """
    if not isinstance(value, str):
        return ""
    candidate = value.strip().lower()
    if not candidate or len(candidate) > MAX_ID_LENGTH:
        return ""
    return candidate if all(character in ID_ALPHABET for character in candidate) else ""


def clean_revision(value: Any) -> int:
    """Ограниченный номер версии состояния комнаты.

    Источник, очередь и воспроизведение имеют разные счётчики. Участники
    возвращают номер открытого ролика, чтобы сервер мог удалить прежний.
    """
    try:
        revision = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(revision, 1_000_000_000))


def clean_share(value: Any) -> float:
    """Доля выполненного от нуля до единицы. Минус один — размер неизвестен."""
    share = clean_number(value, -1.0)
    return -1.0 if share < 0 else min(1.0, share)


def clean_download_state(value: Any) -> str:
    """Состояние скачивания у участника. Чужое значение — «ещё не начинал»."""
    state = str(value or "")
    return state if state in DOWNLOAD_STATES else DOWNLOAD_IDLE


def buffer_target_bytes(
    total_bytes: int,
    duration_seconds: float,
    slowest_speed_bps: int,
    *,
    position_seconds: float,
    fragment_bytes: int = MEDIA_FRAGMENT_BYTES,
) -> int:
    """Сколько непрерывных байт нужно перед стартом или после перемотки.

    Если сеть медленнее среднего битрейта файла, короткого буфера физически
    недостаточно: он закончится раньше фоновой загрузки. Формула считает
    запас до момента, когда весь остаток успеет приехать, и использует лишь
    75 % измеренной скорости — краткий всплеск не должен выдать готовность.
    Результат округляется до целого фрагмента и ограничивается размером файла.

    Остаток считается от позиции ``position_seconds``: после перемотки на
    середину досмотреть нужно половину, и окно под весь файл заставляло
    комнату ждать вдвое дольше нужного.
    """
    total = clean_count(total_bytes)
    duration = clean_position(duration_seconds)
    speed = clean_count(slowest_speed_bps)
    fragment = max(1, clean_count(fragment_bytes))
    if total <= 0:
        return 0
    minimum = min(total, fragment * MIN_BUFFER_FRAGMENTS)
    if duration <= 0 or speed <= 0:
        return minimum

    media_rate = total / duration
    effective_speed = speed * BUFFER_SPEED_RESERVE
    if media_rate <= 0 or effective_speed <= 0:
        return minimum

    # Просмотр съедает R·t, сеть добавляет V·t. Если V < R, начальные
    # B байт покрывают разницу до самого конца: за оставшиеся (D − p)
    # B + V·(D − p) ≥ R·(D − p) = S − P, откуда B ≥ (S − P)·(1 − V/R).
    ahead = total - total * min(clean_position(position_seconds), duration) / duration
    theoretical = ahead * max(0.0, 1.0 - effective_speed / media_rate)
    seconds_floor = media_rate * MIN_BUFFER_SECONDS
    wanted = max(float(minimum), theoretical, seconds_floor)
    wanted = min(float(total), wanted)
    return min(total, math.ceil(wanted / fragment) * fragment)


def buffer_window(
    position_seconds: float,
    duration_seconds: float,
    total_bytes: int,
    target_bytes: int,
    *,
    fragment_bytes: int = MEDIA_FRAGMENT_BYTES,
) -> tuple[int, int]:
    """Выровненный полуинтервал байт, нужный около позиции просмотра."""
    total = clean_count(total_bytes)
    fragment = max(1, clean_count(fragment_bytes))
    if total <= 0:
        return 0, 0
    duration = clean_position(duration_seconds)
    position = clean_position(position_seconds)
    start = 0 if duration <= 0 else int(total * min(position, duration) / duration)
    start = min(total - 1, max(0, start))
    start = (start // fragment) * fragment
    wanted = max(fragment, clean_count(target_bytes))
    return start, min(total, start + wanted)


# Имя участника, если он не назвался. Одно слово на сервер и приложение:
# его подставляли шесть мест в двух программах, и «Участник» вместо
# «Гость» пришлось бы вписывать в каждое.
DEFAULT_NAME = "Гость"


def clean_peer_name(value: object) -> str:
    """Имя участника: очищенное, обрезанное, а пустое — по умолчанию."""
    return clean_text(value, MAX_NAME_LENGTH) or DEFAULT_NAME
