"""Временное хранилище личных видео для комнат.

Сервер не является медиатекой. В комнате помещается не больше двух файлов —
тот, что смотрят, и тот, что подготовлен следующим; этого хватает для
бесшовного перехода и не больше.

Место кончается тихо и не вовремя, поэтому за ним следят с нескольких
сторон: жёсткий потолок на файл, доля **свободного** места под квоту,
резерв, который не наш ни при каких обстоятельствах, и несколько поводов
для уборки.

Что и когда удаляется:

* прежний ролик комнаты — как только все перешли на новый (``release_media``);
* все файлы комнаты — когда комната закрылась (``remove_rooms``);
* недокачанные ``.part`` — через ``PART_MAX_AGE_SECONDS`` после последней записи;
* всё остальное — через ``max_age_seconds``, если хозяйской комнаты уже нет;
* весь каталог целиком — при запуске сервера: комнаты живут в памяти, и
  после перезапуска ни один файл на диске никому не принадлежит.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from stat import S_ISREG
from typing import BinaryIO
from urllib.parse import quote

from app import protocol

log = logging.getLogger(__name__)

# Адрес личного видео: и то, что сервер обещает комнате в SOURCE, и то, по
# чему он его отдаёт. Одна строка на оба места — иначе сервер принял бы
# файл, разослал ссылку, а плееры получили бы 404 без строки в журнале.
MEDIA_ROUTE = "/media/{room}/{media_id}/{filename}"

MIB = 1024 * 1024
GIB = 1024 * MIB
# По умолчанию хранилище считает себя от **свободного** места, а не от
# размера тома. Так честнее: на VPS том делят с системой, журналами и
# файлом подкачки — у тех, кто расширяет им оперативную память, это
# десятки гигабайт. Свободное место их уже учитывает, размер тома — нет.
#
# Системный запас равен 15% тома, но не больше 5 ГиБ. На маленьком VPS
# процент защищает систему, а на большом прежний процент не отрезает
# десятки гигабайт, которыми комната могла бы пользоваться.
DEFAULT_FREE_RESERVE_FRACTION = 0.15
DEFAULT_MAX_FREE_RESERVE_BYTES = 5 * GIB
DEFAULT_MIN_FREE_RESERVE_BYTES = 0
UPLOAD_CHUNK_BYTES = MIB

# Жёсткий потолок на один файл, если хозяин задал его сам. Восемьсот
# мегабайт были размером серии позавчера; сегодня это середина фильма.
# Переопределяется окружением.
DEFAULT_MAX_FILE_BYTES = 1024 * MIB


# Гигабайт — нижняя граница в двух смыслах сразу. Доля комнаты ниже него
# не делится: комнате, которой досталось бы двести мегабайт, честнее
# сказать «сейчас занято», чем принять огрызок ролика и держать им место.
# И меньше него не даёт задать `configure.sh` — под потолок в триста
# мегабайт серия пережимается до каши.
#
# Само хранилище при этом обязано уметь любой потолок: на маленьком
# держатся проверки поведения при нехватке места — `checks/room_space.py`
# поднимает сервер с восемью мегабайтами вместо того, чтобы ждать, пока
# заполнится настоящий диск.
MIN_ROOM_BYTES = protocol.MIN_ROOM_MB * MIB

# Файл, чья комната ещё жива, не трогаем сколько угодно долго — иначе кино
# оборвалось бы на середине. Этот срок только для остатков без хозяина.
DEFAULT_MAX_AGE_SECONDS = 30 * 60

# Недокачанный кусок держит место, ничего не давая взамен. Загрузка, которая
# молчит дольше этого, уже не возобновится.
PART_MAX_AGE_SECONDS = 15 * 60
PART_SUFFIX = ".part"

ALLOWED_SUFFIXES = protocol.PERSONAL_VIDEO_SUFFIXES
MEDIA_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class StorageError(Exception):
    """Ожидаемый отказ загрузки с HTTP-кодом и сообщением пользователю."""

    def __init__(self, status: int, message: str, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        # Машинная причина нужна клиенту докачки: HTTP 409 означает и
        # занятый сервер, и устаревшее смещение. Слово необязательно, чтобы
        # старые отказы хранилища не пришлось переписывать разом.
        self.code = code


@dataclass(frozen=True, slots=True)
class UploadReservation:
    room_code: str
    media_id: str
    title: str
    suffix: str
    size: int
    part_path: Path
    # Заявленный SHA-256 готового файла. Проверяется перед атомарным
    # переименованием: куски могут доехать по разным соединениям.
    digest: str = ""
    created_at: float = field(default_factory=time.time)


@dataclass(frozen=True, slots=True)
class StoredUsage:
    """Один файл или одна бронь — для полосы места у участников комнаты.

    ``size`` у активной загрузки равен всему обещанному размеру: записанная
    часть уже лежит на диске, оставшаяся занята бронью. Поэтому сумма этих
    записей совпадает с тем, что сервер считает занятым.
    """

    room_code: str
    media_id: str
    size: int
    partial: bool = False
    title: str = ""


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """Всё, что нужно для квоты, снятое за один обход дерева.

    Обход стоит одного ``stat`` на файл и выполняется в рабочем потоке.
    Снимок передаётся между расчётами, потому что повторять его на каждый
    вопрос — дорого: ``/healthz`` открыт наружу без авторизации, и лишний
    обход на запрос подтормаживает синхронизацию во всех комнатах сразу.
    """

    # Сколько байт лежит на диске, включая недокачанные ``.part``.
    total: int
    # Сколько байт брони ещё не легло на диск: заявленный размер минус
    # уже записанное. Записанное считать второй раз нельзя — оно уже в
    # ``total`` и в ``disk.free``.
    outstanding: int
    # Готовых роликов по комнатам: их число решает, влезет ли ещё один.
    media_by_room: dict[str, int] = field(default_factory=dict)
    # Занятые байты по комнатам: по ним считается, сколько комнате ещё
    # причитается из её доли.
    bytes_by_room: dict[str, int] = field(default_factory=dict)
    # Ещё не записанная часть активных загрузок по комнатам. Для общей
    # квоты она уже занята, и на полосе комнаты должна входить в размер
    # загружаемого ролика целиком.
    outstanding_by_room: dict[str, int] = field(default_factory=dict)
    # Отдельные файлы и активные брони. Наружу сервер выбирает из этого
    # снимка только файлы комнаты, предъявившей действующий токен.
    items: tuple[StoredUsage, ...] = ()
    # Версия состояния на момент начала обхода. Если за время обхода или
    # после него появилась/исчезла бронь, решать квоту по снимку нельзя.
    generation: int = 0


@dataclass(frozen=True, slots=True)
class Space:
    """Место глазами сервера — то, что он и показывает, и обещает.

    ``capacity`` — сколько на машине вообще наше: свободное место минус
    запас системе. Диск тома сюда не входит намеренно — его делят с чужими
    службами, журналами и файлом подкачки.

    ``free`` — сколько из этого ещё не занято и не обещано.

    ``room_share`` — сколько достаётся одной комнате при нынешнем их
    числе.
    """

    capacity: int
    free: int
    room_share: int
    # Том целиком — по нему хозяин сервера выбирает размер комнаты. Снимается
    # тем же обращением к диску, что и всё остальное: третьего пути нет.
    disk_free: int = 0
    disk_total: int = 0


class MediaStorage:
    """Дисковая квота, приём файлов комнаты и своевременная уборка."""

    def __init__(
        self,
        root: Path,
        *,
        public_base: str,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        total_quota_bytes: int = 0,
        free_reserve_bytes: int = 0,
        free_reserve_fraction: float = DEFAULT_FREE_RESERVE_FRACTION,
        min_free_reserve_bytes: int = DEFAULT_MIN_FREE_RESERVE_BYTES,
        max_age_seconds: int = DEFAULT_MAX_AGE_SECONDS,
    ) -> None:
        self.root = root.resolve()
        self.public_base = public_base.rstrip("/")
        self.max_file_bytes = max(0, int(max_file_bytes))
        self.total_quota_bytes = max(0, int(total_quota_bytes))
        self.free_reserve_bytes = max(0, int(free_reserve_bytes))
        self.free_reserve_fraction = max(0.05, min(0.8, float(free_reserve_fraction)))
        self.min_free_reserve_bytes = max(0, int(min_free_reserve_bytes))
        self.max_age_seconds = max(60, int(max_age_seconds))
        self._reservations: dict[str, UploadReservation] = {}
        self._active_rooms: set[str] = set()
        self._generation_lock = threading.Lock()
        self._usage_generation = 0
        self.measure: Callable[[str, float, str], None] = lambda _name, _value, _label: None

    def prepare(self) -> None:
        """Начать с чистого диска.

        Комнаты живут в памяти процесса, поэтому после перезапуска ни один
        оставшийся файл никому не принадлежит: ссылку на него никто уже не
        получит, а место он занимает. Ждать TTL незачем.
        """
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)

    @staticmethod
    def clean_filename(value: str) -> tuple[str, str]:
        """Вернуть безопасный заголовок и поддерживаемое расширение."""
        leaf = value.replace("\\", "/").rsplit("/", 1)[-1]
        leaf = "".join(ch for ch in leaf if ch >= " " and ch not in '<>:"/\\|?*')
        leaf = leaf.strip(" .")[:180]
        suffix = Path(leaf).suffix.lower()
        if not leaf or suffix not in ALLOWED_SUFFIXES:
            raise StorageError(
                415,
                "Поддерживаются видео MP4, WebM, MKV, MOV и M4V.",
            )
        return leaf, suffix

    def reserve(
        self,
        room_code: str,
        filename: str,
        size: int,
        *,
        digest: str = "",
        snapshot: UsageSnapshot | None = None,
        rooms: int = 1,
    ) -> UploadReservation:
        """Зарезервировать место до чтения тела запроса.

        Тяжёлый обход дерева вызывающий делает заранее и в потоке, а сюда
        передаёт готовым снимком. Само решение принимается в цикле событий
        без единого ``await``: проверка «в эту комнату уже загружают» и
        отметка о брони обязаны быть неразрывны, иначе две одновременные
        загрузки прошли бы её обе.
        """
        if size <= 0:
            raise StorageError(400, "Файл пустой.")
        measured = snapshot if snapshot is not None else self.usage_snapshot()
        if room_code in self._active_rooms:
            # Занято ненадолго: так бывает, когда хозяин переставил вперёд
            # ещё не загруженный ролик, пока грузится другой. Без слова
            # приложение считало отказ провалом и выбрасывало готовый файл.
            raise StorageError(
                409, "В эту комнату уже загружается видео.", protocol.UPLOAD_BUSY
            )
        if measured.generation != self._current_usage_generation():
            # Обход диска идёт в потоке. Пока он возвращался, другая
            # комната могла забронировать или уже завершить файл. Повторный
            # запрос получит свежий снимок; принимать по старому небезопасно.
            raise StorageError(
                409,
                "Место на сервере изменилось. Загрузка повторится автоматически.",
                protocol.ITEM_NO_SPACE,
            )
        if self.no_slot(room_code, snapshot=measured):
            raise StorageError(
                409,
                "В комнате уже есть текущий и следующий ролик. "
                "Загрузка начнётся, когда текущий досмотрят.",
                protocol.ITEM_NO_SLOT,
            )

        title, suffix = self.clean_filename(filename)
        limit = self.upload_limit(room_code, snapshot=measured, rooms=rooms)
        if size > limit:
            if limit < MIB:
                raise StorageError(507, "На сервере сейчас недостаточно свободного места.")
            # Ответ о месте мог сказать «влезет», а до приёма байты успела
            # забронировать соседняя комната. Ролик ждёт места, как и при
            # нулевом пределе, а не выпадает из очереди.
            raise StorageError(
                413,
                f"Сейчас сервер может принять файл не больше {limit // MIB} МБ.",
                protocol.ITEM_NO_SPACE,
            )

        media_id = uuid.uuid4().hex
        room_dir = self._room_dir(room_code)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        room_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        room_dir.chmod(0o700)
        reservation = UploadReservation(
            room_code=room_code,
            media_id=media_id,
            title=title,
            suffix=suffix,
            size=size,
            part_path=room_dir / f".{media_id}.part",
            digest=digest,
        )
        self._reservations[media_id] = reservation
        self._active_rooms.add(room_code)
        self._bump_usage_generation()
        return reservation

    def _current_usage_generation(self) -> int:
        with self._generation_lock:
            return self._usage_generation

    @property
    def usage_generation(self) -> int:
        """Версия дискового учёта для проверки актуальности health-снимка."""
        return self._current_usage_generation()

    def _bump_usage_generation(self) -> None:
        with self._generation_lock:
            self._usage_generation += 1

    def commit(
        self, reservation: UploadReservation, *, public_base: str = ""
    ) -> tuple[Path, str]:
        """Ввести загруженное видео в строй и вернуть путь с публичным URL.

        Прежний ролик комнаты остаётся на месте: его в это время смотрят.
        Удалит его :meth:`release_media`, когда все перейдут на новый.
        """
        final_path = self._room_dir(reservation.room_code) / (
            reservation.media_id + reservation.suffix
        )
        began = time.monotonic()
        try:
            reservation.part_path.replace(final_path)
        finally:
            self.release(reservation)
            self.measure("disk_commit_ms", (time.monotonic() - began) * 1000, "rename")

        encoded_name = quote(reservation.title, safe="")
        base = (public_base or self.public_base).rstrip("/")
        url = base + MEDIA_ROUTE.format(
            room=reservation.room_code, media_id=reservation.media_id, filename=encoded_name
        )
        return final_path, url

    @staticmethod
    def open_part(reservation: UploadReservation) -> BinaryIO:
        """Private from its first byte, including a partial made by older builds."""
        descriptor = os.open(
            reservation.part_path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
        try:
            if os.name == "posix":
                os.fchmod(descriptor, 0o600)
            else:
                reservation.part_path.chmod(0o600)
            return os.fdopen(descriptor, "ab")
        except BaseException:
            os.close(descriptor)
            raise

    def abort(self, reservation: UploadReservation) -> None:
        # Ошибка диска не должна навечно оставлять комнату в
        # ``_active_rooms``. Сам кусок потом подберёт cleanup_stale, а
        # логическая бронь обязана сниматься при любом исходе.
        try:
            reservation.part_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning(
                "Не удалось удалить оборванную загрузку %s: %s",
                reservation.media_id,
                exc,
            )
        finally:
            self.release(reservation)

    def release(self, reservation: UploadReservation) -> None:
        changed = self._reservations.pop(reservation.media_id, None) is not None
        changed = reservation.room_code in self._active_rooms or changed
        self._active_rooms.discard(reservation.room_code)
        if changed:
            self._bump_usage_generation()

    def media_path(self, room_code: str, media_id: str, filename: str) -> Path | None:
        if not MEDIA_ID_RE.fullmatch(media_id):
            return None
        try:
            _title, suffix = self.clean_filename(filename)
        except StorageError:
            return None
        path = self._room_dir(room_code) / (media_id + suffix)
        return path if path.is_file() else None

    def release_media(self, room_code: str, media_id: str) -> bool:
        """Удалить конкретный ролик комнаты. Возвращает ``True``, если удалил.

        Вызывается, когда ролик досмотрен и все перешли на следующий, либо
        когда элемент убрали из очереди. Место освобождается сразу, а не по
        сроку давности: следующий в очереди ждёт именно его.
        """
        if not MEDIA_ID_RE.fullmatch(media_id):
            return False
        removed = False
        for path in self._room_media(room_code):
            if path.stem == media_id:
                size = path.stat().st_size
                began = time.monotonic()
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    self.measure("cleanup_failure", 1, "release_media")
                    raise
                self.measure("cleanup_deleted_bytes", size, "release_media")
                self.measure("cleanup_latency_ms", (time.monotonic() - began) * 1000, "release_media")
                removed = True
        if removed:
            self._bump_usage_generation()
        return removed

    def remove_rooms(self, room_codes: list[str]) -> None:
        # Копия намеренно: удаление идёт в рабочем потоке, а брони заводит
        # и снимает цикл событий.
        busy = set(self._active_rooms)
        for room_code in room_codes:
            if room_code not in busy:
                try:
                    shutil.rmtree(self._room_dir(room_code))
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    # Каталог мог быть удалён лишь частично. Следующий
                    # снимок обязан показать реальное занятое место, а
                    # сервер продолжит обслуживать остальные комнаты.
                    log.warning("Не удалось полностью удалить комнату %s: %s", room_code, exc)
                finally:
                    # Даже частичное удаление меняет фактическое место.
                    # Старый health-снимок больше нельзя отдавать по TTL.
                    self._bump_usage_generation()

    def cleanup_stale(
        self,
        *,
        now: float | None = None,
        protected_rooms: set[str] | None = None,
    ) -> None:
        moment = time.time() if now is None else now
        cutoff = moment - self.max_age_seconds
        part_cutoff = moment - PART_MAX_AGE_SECONDS
        protected = protected_rooms or set()
        busy = set(self._active_rooms)
        if not self.root.exists():
            return
        for room_dir in self.root.iterdir():
            if not room_dir.is_dir():
                continue

            # Брошенный кусок недокачанного файла держит место и никогда не
            # пригодится. Его убираем даже у живой комнаты — но только если
            # в неё прямо сейчас ничего не загружают.
            if room_dir.name not in busy:
                for path in room_dir.iterdir():
                    forgotten = path.name.endswith(PART_SUFFIX) and path.is_file()
                    if forgotten and _modified_at(path) < part_cutoff:
                        size = path.stat().st_size
                        path.unlink(missing_ok=True)
                        self.measure("cleanup_deleted_bytes", size, "expired_partial")

            if room_dir.name in busy or room_dir.name in protected:
                continue
            newest = max(
                (_modified_at(path) for path in room_dir.iterdir()),
                default=0.0,
            )
            if newest < cutoff:
                shutil.rmtree(room_dir, ignore_errors=True)

    def usage_snapshot(self) -> UsageSnapshot:
        """Обойти дерево один раз и снять с него всё, что нужно для квоты.

        Вызывается из рабочего потока: на общем VPS каталог лежит на том же
        диске, что и чужие службы, и обход со ``stat`` на каждый файл может
        занять заметное время. В цикле событий он останавливал бы рассылку
        всем комнатам сразу.
        """
        generation = self._current_usage_generation()
        total = 0
        media_by_room: dict[str, int] = {}
        bytes_by_room: dict[str, int] = {}
        written: dict[Path, int] = {}
        items: dict[tuple[str, str], StoredUsage] = {}
        if self.root.exists():
            for room_dir in self.root.iterdir():
                if not room_dir.is_dir():
                    continue
                ready = 0
                occupied = 0
                for path in room_dir.iterdir():
                    try:
                        info = path.stat()
                    except OSError:
                        # Файл мог уйти между чтением каталога и stat: уборка
                        # и завершение загрузок идут своим чередом.
                        continue
                    if not S_ISREG(info.st_mode):
                        continue
                    total += info.st_size
                    # Недокачанное считается за комнатой наравне с готовым:
                    # место оно занимает уже сейчас.
                    occupied += info.st_size
                    if path.name.endswith(PART_SUFFIX):
                        written[path] = info.st_size
                    else:
                        ready += 1
                    media_id = _media_id_of(path)
                    if media_id:
                        key = (room_dir.name, media_id)
                        previous = items.get(key)
                        items[key] = StoredUsage(
                            room_code=room_dir.name,
                            media_id=media_id,
                            size=info.st_size + (previous.size if previous else 0),
                            partial=path.name.endswith(PART_SUFFIX)
                            or bool(previous and previous.partial),
                        )
                media_by_room[room_dir.name] = ready
                bytes_by_room[room_dir.name] = occupied

        # Копия намеренно: обход идёт в потоке, а брони заводит цикл событий.
        reservations = list(self._reservations.values())
        # Записанное в ``.part`` уже посчитано в ``total`` и уже вычтено из
        # ``disk.free``. Прибавлять сверху весь заявленный размер брони
        # значило бы вычесть идущую загрузку дважды — и отказать второй
        # комнате «из-за нехватки места», когда место есть.
        outstanding_by_room: dict[str, int] = {}
        for reservation in reservations:
            left = max(0, reservation.size - written.get(reservation.part_path, 0))
            outstanding_by_room[reservation.room_code] = (
                outstanding_by_room.get(reservation.room_code, 0) + left
            )
        outstanding = sum(outstanding_by_room.values())
        for reservation in reservations:
            key = (reservation.room_code, reservation.media_id)
            measured = items.get(key)
            items[key] = StoredUsage(
                room_code=reservation.room_code,
                media_id=reservation.media_id,
                size=max(reservation.size, measured.size if measured else 0),
                partial=True,
                title=reservation.title,
            )
        return UsageSnapshot(
            total=total,
            outstanding=outstanding,
            media_by_room=media_by_room,
            bytes_by_room=bytes_by_room,
            outstanding_by_room=outstanding_by_room,
            items=tuple(items[key] for key in sorted(items)),
            generation=generation,
        )

    def upload_limit(
        self,
        room_code: str = "",
        *,
        snapshot: UsageSnapshot | None = None,
        place_promised: bool = False,
        rooms: int = 1,
    ) -> int:
        """Актуальный предел одного файла с учётом квоты и свободного места.

        Ноль означает «сейчас принять нечего»: либо место кончилось, либо в
        комнате уже лежат оба файла. Клиенту этого достаточно, чтобы честно
        показать «загрузится, когда доиграет текущий», и повторить позже.

        ``place_promised`` — комната отдаст этому ролику место соседа, когда
        он придёт загружаться (см. ``Room.yields_place_to``). Байты соседа
        ещё на диске, поэтому предел выйдет меньше настоящего: занизить не
        страшно, а вот сказать «принять нечего» тому, для кого место уже
        назначено, значит оставить его ждать навсегда.
        """
        measured = snapshot if snapshot is not None else self.usage_snapshot()
        if room_code and self.no_slot(
            room_code, snapshot=measured, place_promised=place_promised
        ):
            return 0

        place = self.space(snapshot=measured, rooms=rooms)
        # Своя доля минус то, что комната уже занимает. Без этого одна
        # комната выбирала бы всё место сервера, а соседняя получала отказ
        # и не понимала, за что.
        mine = measured.bytes_by_room.get(room_code, 0) if room_code else 0
        room_left = max(0, place.room_share - mine)

        limit = min(place.free, room_left)
        if self.max_file_bytes:
            limit = min(limit, self.max_file_bytes)
        return max(0, limit)

    def no_slot(
        self,
        room_code: str,
        *,
        snapshot: UsageSnapshot | None = None,
        place_promised: bool = False,
    ) -> bool:
        """В комнате уже текущий и следующий ролик, и уступить этому некому.

        Правило одно на все вопросы: сколько примем, почему ноль, надо ли
        освобождать место и примем ли на приёме. Лимит в два файла — не про
        байты: рядом с ним на диске бывает десять свободных гигабайт, поэтому
        ответ о месте называет его своей причиной, а не «нет места».
        """
        measured = snapshot if snapshot is not None else self.usage_snapshot()
        return (
            not place_promised
            and measured.media_by_room.get(room_code, 0) >= protocol.MAX_FILES_PER_ROOM
        )

    def space(self, *, snapshot: UsageSnapshot | None = None, rooms: int = 1) -> Space:
        """Место глазами сервера. Единственное место, где оно считается.

        Три числа, и все три нужны наружу: «всего наше» и «свободно нам»
        показывает карточка сервера, «доля комнаты» решает, какой ролик
        сервер примет. Считать их где-то ещё — второй раз и по-другому —
        нельзя: разойдутся, и человек увидит место, которого нет.

        Доля делится поровну между живыми комнатами: одна получает всё,
        две — пополам, три — по трети. Ниже гигабайта деление не идёт:
        комнате, которой досталось бы двести мегабайт, честнее сказать
        «занято», чем принять огрызок ролика. Комнат больше, чем помещается
        по гигабайту, — лишние упрутся в `free` и получат ноль.

        Число комнат приходит снаружи: хранилище про реестр комнат не знает
        и знать не должно — оно про диск.
        """
        measured = snapshot if snapshot is not None else self.usage_snapshot()
        disk = shutil.disk_usage(self.root)
        # Уже занятое нами возвращается в расчёт: иначе потолок падал бы по
        # мере загрузки роликов, и первый же файл делал бы второй невозможным.
        capacity = min(
            self._quota(disk.free, measured.total),
            max(0, disk.free + measured.total - self._free_reserve(disk.total)),
        )
        # Обещанное чужими загрузками место ещё не занято физически, но уже
        # не наше: без этого два клиента одновременно получили бы «влезет».
        free = max(0, capacity - measured.total - measured.outstanding)
        share = capacity if rooms <= 1 else max(MIN_ROOM_BYTES, capacity // rooms)
        return Space(
            capacity=capacity, free=free, room_share=min(share, capacity),
            disk_free=int(disk.free), disk_total=int(disk.total),
        )

    def file_ceiling(
        self, *, snapshot: UsageSnapshot | None = None, rooms: int = 1
    ) -> int:
        """Каким файл может быть в принципе, независимо от текущей занятости.

        Под этот размер клиент пережимает ролик заранее — задолго до того,
        как на сервере освободится место. Брать для этого :meth:`upload_limit`
        нельзя: он падает до нуля, пока комната занята, и пережимать было бы
        не подо что.

        Считается от доли комнаты: пережимать под всё место сервера, когда
        комнат три, значит готовить ролик, который потом не примут.

        Доля достаётся ролику целиком. Половину ему давали затем, чтобы
        рядом всегда помещался следующий, — но платили за это все и
        всегда: на сервере с одной комнатой фильм резался вдвое ради
        соседа, которого может и не быть. Теперь следующий грузится в
        остаток: влез — уедет заранее, не влез — подождёт, пока досмотрят
        первый.
        """
        ceiling = self.space(snapshot=snapshot, rooms=rooms).room_share
        if self.max_file_bytes:
            ceiling = min(ceiling, self.max_file_bytes)
        return max(0, ceiling)

    def _quota(self, free_bytes: int, own_bytes: int = 0) -> int:
        """Сколько всего можно занять. Считается от свободного места.

        Раньше бралась четверть тома. На VPS это неверно: том делят с
        системой, журналами и файлом подкачки — у тех, кто расширяет им
        оперативную память, там десятки гигабайт. Четверть тома, которого
        на самом деле нет, оборачивается «место есть» ровно до записи.

        Уже занятое нами возвращается в расчёт: иначе потолок падал бы по
        мере загрузки роликов, и первый же файл делал бы второй невозможным.
        """
        available = max(0, free_bytes) + max(0, own_bytes)
        return (
            min(available, self.total_quota_bytes)
            if self.total_quota_bytes
            else available
        )

    def _free_reserve(self, disk_total: int) -> int:
        """Место на томе, которое не наше ни при каких обстоятельствах."""
        if self.free_reserve_bytes:
            # Явное значение администратора важнее автоматического потолка:
            # это осознанное ограничение конкретной машины, а не умолчание.
            return self.free_reserve_bytes
        return min(
            DEFAULT_MAX_FREE_RESERVE_BYTES,
            max(
                self.min_free_reserve_bytes,
                int(max(0, disk_total) * self.free_reserve_fraction),
            ),
        )

    def _room_dir(self, room_code: str) -> Path:
        # Код уже нормализован протоколом, но этот слой не доверяет вызывающему.
        safe = re.sub(r"[^A-Z0-9-]", "", room_code.upper())
        if safe != room_code or not safe:
            raise StorageError(400, "Неверный код комнаты.")
        return self.root / safe

    def _room_files(self, room_code: str) -> list[Path]:
        directory = self._room_dir(room_code)
        if not directory.is_dir():
            return []
        return [path for path in directory.iterdir() if path.is_file()]

    def _room_media(self, room_code: str) -> list[Path]:
        """Готовые ролики комнаты — без недокачанных кусков."""
        return [
            path
            for path in self._room_files(room_code)
            if not path.name.endswith(PART_SUFFIX)
        ]


def _media_id_of(path: Path) -> str:
    """Достать внутренний номер и из готового файла, и из ``.part``."""
    name = path.name
    candidate = (
        name[1 : -len(PART_SUFFIX)]
        if name.startswith(".") and name.endswith(PART_SUFFIX)
        else path.stem
    )
    return candidate if MEDIA_ID_RE.fullmatch(candidate) else ""


def _modified_at(path: Path) -> float:
    """Когда файл правили в последний раз; исчезнувший считается древним.

    Уборка идёт параллельно с загрузками, и файл может пропасть между
    чтением каталога и ``stat``. Это не повод бросить весь обход: тогда
    диск общего VPS заполнялся бы чужими роликами до отказа.
    """
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
