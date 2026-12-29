"""Ролик комнаты скачивается фрагментами, но всегда остаётся на диске целиком.

Потоковое чтение по ссылке оказалось непригодным. Измерение на настоящем
ролике YouTube: одно длинное последовательное соединение — то самое, каким
читает mpv, — отдаёт около 259 КБ/с, а те же байты кусками по 4 МБ
приходят со скоростью 7 МБ/с. Разница в двадцать семь раз: источник душит
именно долгое соединение. В «Плеере» это выглядело как вечная
буферизация — пятнадцать секунд копить три секунды видео, — а в комнате
ещё хуже: отставший тянет за собой синхронизацию.

Внешнюю ссылку по-прежнему сначала целиком забирает yt-dlp. Серверный файл
комнаты делится на подтверждённые диапазоны: после общего стартового окна
локальный loopback-адрес уже можно открыть в mpv, а остальные диапазоны
продолжают сохраняться в фоне. При перемотке нужное окно получает приоритет.
Плеер никогда не видит sparse-файл напрямую и не читает сервер как поток.

Файлы живут во временном каталоге и удаляются, как только перестали быть
нужны: досмотрели, заменили следующим, вышли из комнаты, закрыли
приложение. Уборка при запуске подбирает то, что осталось после падения.

Ролик с сервера комнаты при обрыве не начинается заново: атомарная карта
помнит только fsync-нутые фрагменты, переживает отказ от ролика и перезапуск,
а следующая попытка просит у сервера лишь отсутствующие диапазоны.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import shiboken6
from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, QTimer, Signal, Slot

from mediadl.config.settings import AppSettings
from mediadl.downloader import ytdlp_cli
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify
from mediadl.media.input_policy import flat_file_input_options
from mediadl.services import cleanup
from mediadl.services.background_jobs import LatestJob
from mediadl.services.cookies import CookieService
from mediadl.utils import paths, state_file
from mediadl.utils.threads import take_queued
from mediadl.utils.url_parser import normalize_url
from mediadl.watch import fragmented, handoff, pinned_http, protocol
from mediadl.watch.analytics import feature_event
from mediadl.watch.public_egress import PublicEgress

log = logging.getLogger(__name__)

# Высота кадра, в которой смотрят. Одна на всех и не настраивается.
#
# В комнате все смотрят один ролик, и разное качество у участников
# архитектура не предполагает: место в комнате и мощности сервера
# ограничены. Выбор был у каждого свой, а «Авто» вдобавок понижало высоту
# по скорости сети — у одного 1080p, у соседа 480p за тем же столом.
#
# Ступени ниже остаются, но не как выбор человека: по ним спускается
# повтор, когда видеохостинг отказывает на конкретной дорожке.
WATCH_HEIGHT = 1080

# Каталог со скачанными копиями. Отдельный, чтобы уборка не задела чужое.
_FOLDER = "просмотр"

# Реже раза в секунду доклад не нужен: доля меняется плавно, а каждый
# доклад в комнате — это кадр всем участникам.
_REPORT_INTERVAL_SEC = 1.0

# Пауза между попытками. Разбор страницы занимает секунды, и мгновенный
# повтор упирается в тот же придержанный адрес.
_RETRY_PAUSE_SEC = 2.0

# Высоты, по которым спускается повтор. Здесь есть 360p, которого нет в
# режимах качества: как ступень отказа он лучше, чем ничего.
_RETRY_HEIGHTS = (1440, 1080, 720, 480, 360)

# Сколько ступеней по высоте пробовать, не считая готового файла. Больше
# трёх — это минуты ожидания ради качества, которое уже не радует.
_RETRY_STEPS = 3

# Сколько готовых копий держим про запас и сколько места им отдаём. Тот же
# ролик включают заново чаще, чем кажется: он стоит в очереди дважды,
# человек вернулся в комнату, комната включила то, что он уже смотрел в
# «Плеере».
#
# Две копии — это предыдущий ролик и позапрошлый; дальше в жизни не
# возвращаются, а каждая копия это до гигабайта чужого диска. Тот ролик,
# который смотрят сейчас, в бюджет не входит и не вытесняется никогда.
_CACHE_COPIES = 2
_CACHE_BYTES = 2 * 1024**3

# Недокачанные ролики с сервера комнаты. Отдельно от копий: уборка копий
# при запуске стирает всё, что осталось от прошлого процесса, а
# недокачанное должно пережить падение приложения. Выход из комнаты — и
# обычное закрытие, которое из неё выходит, — недокачанное убирает сам.
_PARTIAL_FOLDER = "просмотр-докачка"

# Сколько недокачанных роликов держим: нынешний и тот, от которого
# отказались, но могут вернуться. Остальные вытесняются по порядку
# обращения, а не по возрасту.
_PARTIALS = 2

# Что сказать, когда сдались: скачанное не пропало.
KEPT_PARTIAL = "Скачанное сохранено — повтор продолжит с того же места."

# Опись внутри каталога копии. По ней копия и находится: имя каталога
# случайное — иначе две загрузки одного ролика сошлись бы в одном месте.
_MARK = "копия.json"
_COPY_IDENTITY_VERSION = 2

# Каталоги, которые сейчас кому-то нужны. Владельцев копий двое, «Плеер» и
# комната, а копия у них общая: без этого списка один убирал бы то, что
# показывает другой.
_IN_USE: dict[Path, set[object]] = {}
_EVICTING: set[Path] = set()
_USE_LOCK = threading.Lock()


def _release_folder_owner(folder: Path, owner: object) -> None:
    with _USE_LOCK:
        owners = _IN_USE.get(folder)
        if owners is not None:
            owners.discard(owner)
            if not owners:
                _IN_USE.pop(folder, None)


def _folder_in_use(folder: Path) -> bool:
    with _USE_LOCK:
        return bool(_IN_USE.get(folder))


class _FolderLease:
    """Одно идемпотентное владение: UI, worker или передача между режимами."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        owner = object()
        with _USE_LOCK:
            if folder in _EVICTING:
                raise FileNotFoundError("Копия уже передана на удаление")
            _IN_USE.setdefault(folder, set()).add(owner)
        self._release = weakref.finalize(self, _release_folder_owner, folder, owner)

    def close(self) -> None:
        self._release()

    @classmethod
    def acquire(cls, folder: Path) -> _FolderLease | None:
        try:
            return cls(folder)
        except FileNotFoundError:
            return None


def _evict_copy(folder: Path) -> bool:
    # Claim and lease acquisition are atomic. Filesystem work never holds
    # _USE_LOCK, so a slow rmtree cannot stall the GUI acquiring another copy.
    with _USE_LOCK:
        if _IN_USE.get(folder) or folder in _EVICTING:
            return False
        _EVICTING.add(folder)
    try:
        return cleanup.remove_path(folder)
    finally:
        with _USE_LOCK:
            _EVICTING.discard(folder)


def format_selector(height: int = WATCH_HEIGHT) -> str:
    """Строка выбора формата для yt-dlp под потолок высоты.

    Сначала пара «видео + звук» — она даёт нужную высоту без пережатия;
    если раздельных дорожек нет, берётся готовый файл под тем же потолком.

    Внутри каждой ступени сначала спрашивается H.264 со звуком AAC. Причины
    две, и обе проверены на живых ссылках.

    Смотреть придётся с диска на той машине, которая есть у пользователя.
    H.264 разбирает видеокартой любой ноутбук, AV1 на большинстве машин
    декодируется процессором — на слабом ПК это заметный рывок при каждом
    движении в кадре. Ровно по этой причине к тому же профилю приводится и
    личное видео (:mod:`mediadl.watch.personal_video`).

    Вторая причина важнее: без указания кодека yt-dlp берёт самую лёгкую
    дорожку, а это как раз AV1, и у части роликов YouTube отдаёт по её
    адресу 403. Ролик отказывался играть целиком, хотя рядом лежал рабочий
    H.264 той же высоты. Отказ приходит на скачивании, а не на выборе, и
    сам собой к следующей ступени не переходит — поэтому нежелательные
    кодеки отсекаются заранее, ступенями выбора.
    """
    return _selector_for(height)


def _selector_for(height: int) -> str:
    """То же самое под точную высоту: ступени повтора берут и 360p."""
    if height > WATCH_HEIGHT:
        # H.264 часто заканчивается на 1080p: сначала пробуем настоящую
        # 1440p-дорожку другого кодека, иначе переключатель ничего не менял бы.
        return (
            f"bestvideo[height>{WATCH_HEIGHT}][height<={height}]+bestaudio/"
            f"best[height>{WATCH_HEIGHT}][height<={height}]/"
            + _selector_for(WATCH_HEIGHT).removesuffix("/best")
            + f"/best[height<=?{height}]"
        )
    return (
        f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio[acodec^=mp4a]/"
        f"bestvideo[height<={height}][vcodec^=avc1]+bestaudio/"
        f"bestvideo[height<={height}][vcodec!^=av01]+bestaudio/"
        f"bestvideo[height<={height}]+bestaudio/"
        f"best[height<={height}]/"
        f"bestvideo[height<={height}]/best"
    )


def ready_file_selector(height: int = WATCH_HEIGHT) -> str:
    """Готовый файл одним куском — без склейки раздельных дорожек.

    Последняя ступень повтора. Такой файл видеохостинг отдаёт другим путём
    и придерживает его реже; качество ниже, но смотреть можно, а отказ не
    даёт вообще ничего.

    Обычная ссылка, а не поток: без указания протокола выбор садился на
    HLS-вариант той же высоты — фрагменты вместо файла, и ровно тот же
    отказ. Проверено на живой ссылке (`python -m checks.formats`).
    """
    return (
        f"best[height<={height}][vcodec^=avc1][protocol^=https]/"
        f"best[height<={height}][protocol^=https]/"
        f"best[height<={height}]/best"
    )


def ladder_steps(height: int = WATCH_HEIGHT) -> tuple[tuple[int, str], ...]:
    """Ступени с высотой кадра: (высота, строка выбора формата)."""
    steps = [known for known in _RETRY_HEIGHTS if known <= height][:_RETRY_STEPS + (height > WATCH_HEIGHT)]
    return tuple(
        [(step, _selector_for(step)) for step in steps]
        + [(height, ready_file_selector(height))]
    )


def format_ladder() -> tuple[str, ...]:
    """Чем пробовать скачать: сверху вниз, от заказанного к терпимому.

    Повторять отказ тем же самым бессмысленно. В журнале это выглядело так:
    три попытки подряд, все три «Downloading 1 format(s): 299+140», все три
    отбиты 403 — тридцать секунд ожидания и тот же результат. Отказ
    приходит на конкретную дорожку, значит и просить надо другую.

    Ступени идут по высоте кадра: 1080p → 720p → 480p, а последняя —
    готовый файл одним куском. Замер на живой ссылке: у ролика, снятого в
    60 кадрах, дорожек 1080p30 и 720p30 не существует вовсе, и попытка
    «то же разрешение, но 30 кадров» падала сразу до 480p — то есть
    отдавала вдвое больше качества, чем требовалось. Высота такого не
    делает: соседняя ступень всегда рядом.
    """
    return tuple(selector for _height, selector in ladder_steps())


def copies_root() -> Path:
    return paths.temp_root() / _FOLDER


def partials_root() -> Path:
    return paths.temp_root() / _PARTIAL_FOLDER


def partial_dir(url: str) -> Path:
    """Каталог недокачанного ролика — один на ссылку и между запусками."""
    return partials_root() / copy_key(url)


class _PartialUse:
    """Serialize physical attempts and defer discard to their last writer."""

    def __init__(self) -> None:
        self.gate = threading.Lock()
        self.users = 1
        self.discard = False


_PARTIAL_USES: dict[Path, _PartialUse] = {}
_PARTIAL_LOCK = threading.Lock()


def _purge_partial_requests(folder: Path, use: _PartialUse) -> bool:
    """The caller owns gate; registry lock never covers filesystem work."""
    removed = False
    while True:
        with _PARTIAL_LOCK:
            if not use.discard:
                return removed
            use.discard = False
        existed = folder.exists()
        if cleanup.remove_path(folder):
            removed |= existed
            if existed:
                log.info("Недокачанный ролик убран: комната его больше не показывает")
        else:
            log.warning("Недокачанный ролик ещё занят: %s", folder.name)


def _release_partial_use(folder: Path, use: _PartialUse) -> bool:
    removed = False
    retired = False
    try:
        while True:
            removed |= _purge_partial_requests(folder, use)
            with _PARTIAL_LOCK:
                if use.discard:
                    continue
                use.users -= 1
                if not use.users:
                    _PARTIAL_USES.pop(folder)
                retired = True
                return removed
    finally:
        if not retired:
            # A filesystem exception must not strand this owner in the
            # registry or make a later attempt wait on a dead user's lease.
            with _PARTIAL_LOCK:
                use.users -= 1
                if not use.users:
                    _PARTIAL_USES.pop(folder)
        use.gate.release()


@contextmanager
def _partial_use(folder: Path, stopped: Callable[[], bool]) -> Iterator[bool]:
    """Hold the partial through writer exit and cleanup, outside the GUI.

    Separate LocalCopy instances also use the same disk files. Their own
    single-worker pools do not serialize access to the shared manifest.
    """
    with _PARTIAL_LOCK:
        use = _PARTIAL_USES.get(folder)
        if use is None:
            use = _PARTIAL_USES[folder] = _PartialUse()
        else:
            use.users += 1
    acquired = False
    try:
        while not use.gate.acquire(timeout=0.1):
            if stopped():
                yield False
                return
        acquired = True
        _purge_partial_requests(folder, use)
        yield True
    finally:
        if acquired:
            _release_partial_use(folder, use)
        else:
            with _PARTIAL_LOCK:
                use.users -= 1
                retire = not use.users and use.discard
                if not use.users:
                    _PARTIAL_USES.pop(folder)
            if retire:
                _remove_partial(folder, discard_busy=True)


def _claim_partial_removal(folder: Path, *, discard_busy: bool) -> _PartialUse | None:
    """Reserve retirement without I/O; a later writer waits behind this claim."""
    with _PARTIAL_LOCK:
        use = _PARTIAL_USES.get(folder)
        if use is not None:
            # A queued retry may be cancelled while its predecessor is still
            # in fsync. Mark the shared owner; never unlink under that writer.
            if discard_busy:
                if not use.discard:
                    log.debug("Удаление докачки отложено до выхода её writer: %s", folder.name)
                use.discard = True
            return None
        use = _PARTIAL_USES[folder] = _PartialUse()
        use.discard = True
        # This gate was just created under the registry lock: it cannot wait.
        use.gate.acquire()
    return use


def _remove_partial(folder: Path, *, discard_busy: bool) -> bool:
    use = _claim_partial_removal(folder, discard_busy=discard_busy)
    if use is None:
        return False
    return _release_partial_use(folder, use)


def forget_partial(url: str) -> None:
    """Недокачанное этого ролика больше не понадобится: комната его убрала."""
    _remove_partial(partial_dir(url), discard_busy=True)


def _touched_at(folder: Path) -> float:
    try:
        return max((item.stat().st_mtime for item in folder.iterdir()), default=0.0)
    except OSError:
        return 0.0


def trim_partials(current_url: str, keep: int = _PARTIALS) -> int:
    """Оставить недокачанное нынешнего ролика и ещё самые свежие. Возвращает счёт.

    Решает порядок обращения, а не возраст: отказались от ролика вчера и
    вернулись сегодня — продолжить можно, пока новых роликов не было.
    """
    root = partials_root()
    if not root.is_dir():
        return 0
    current = partial_dir(current_url)
    others = sorted(
        (folder for folder in root.iterdir() if folder.is_dir() and folder != current),
        key=_touched_at,
        reverse=True,
    )
    removed = sum(
        1 for folder in others[max(0, keep - 1):]
        if _remove_partial(folder, discard_busy=False)
    )
    if removed:
        log.info("Убрано недокачанных роликов: %s", removed)
    return removed


def new_copy_dir() -> Path:
    """Каталог под одну копию. В имени — номер нашего процесса."""
    return copies_root() / cleanup.own_name()


def sweep_orphans() -> int:
    """Убрать копии, оставшиеся от прошлого запуска. Возвращает счёт.

    Приложение могло упасть или его могли снять — тогда файлы остаются на
    диске навсегда. Чистим при старте: во время работы каталоги живут
    только у тех роликов, которые кто-то смотрит.

    Что считать своим и как не стереть чужое — в `cleanup.sweep_foreign`:
    то же самое делает уборка заготовок личного видео.
    """
    root = copies_root()
    ticket = handoff.read()
    name = ticket.get("copy_dir", "") if ticket else ""
    if name:
        source = root / name
        if source.is_dir() and not source.is_symlink() and not cleanup.is_own(source):
            found = read_copy(source)
            if found is not None:
                try:
                    source.rename(new_copy_dir())
                    log.info("Готовая копия комнаты принята от прежнего режима")
                except OSError as exc:
                    log.warning("Копию комнаты не удалось принять: %s", exc)
    removed = cleanup.sweep_foreign(root)
    if removed:
        log.info("Убрано копий от прошлого запуска: %s", removed)
    return removed


@dataclass(frozen=True)
class Copy:
    """Готовая копия ролика на диске."""

    folder: Path
    file: Path
    title: str
    at: float
    url: str = ""
    # Свой ролик, оставленный копией после отправки, до первого показа.
    shown: bool = True
    size: int = 0
    # Process-local room generation; a delayed old-room sweep excludes newer copies.
    scope: int = 0


def copy_key(url: str, height: int = WATCH_HEIGHT) -> str:
    """Ключ копии — сама ссылка.

    Ссылка приводится к каноническому виду тем же способом, что и в очереди
    загрузок: ``youtu.be/ID`` и ``youtube.com/watch?v=ID`` — один ролик, и
    качать его дважды незачем.

    Для разрешённого 1440p отдельная копия: прежняя 1080p не должна
    подменять новую загрузку. Серверные файлы используют обычный ключ.
    """
    normalized = f"identity={_COPY_IDENTITY_VERSION}\n{normalize_url(url)}"
    if height != WATCH_HEIGHT:
        normalized += f"\nheight={height}"
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def _write_mark(folder: Path, note: dict[str, object]) -> None:
    """Publish a whole mark; concurrent owners never share a temporary file."""
    descriptor, name = tempfile.mkstemp(prefix=".copy-", dir=folder)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(note, stream, ensure_ascii=False)
        state_file.replace(temporary, folder / _MARK)
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def remember_copy(
    folder: Path,
    file: Path,
    url: str,
    title: str,
    height: int = WATCH_HEIGHT,
    *,
    shown: bool = True,
    scope: int = 0,
) -> None:
    """Записать опись рядом со скачанным файлом.

    ``shown=False`` — копия, которую ещё ни разу не показывали: свой ролик,
    оставленный после отправки на сервер. Скачанное для показа показано уже
    по ходу загрузки.
    """
    note = {
        "identity_version": _COPY_IDENTITY_VERSION,
        "key": copy_key(url, height),
        "url": normalize_url(url),
        # Своё лежит рядом с описью — по имени; файл пользователя
        # остаётся у него, и путь до него записывается целиком.
        "file": file.name if file.parent == folder else str(file),
        "title": title,
        "at": time.time(),
        "shown": shown,
        "scope": scope,
    }
    _write_mark(folder, note)


def read_copy(folder: Path) -> tuple[str, Copy] | None:
    """Ключ и копия по каталогу. ``None`` — описи нет или файла нет.

    Проверяется именно файл, а не опись: каталог мог пережить падение на
    середине загрузки, и показать половину ролика хуже, чем скачать его
    заново.
    """
    try:
        note = json.loads(state_file.read_text(folder / _MARK))
        # Старые марки потеряли схему/порт: достоверно восстановить origin
        # нельзя. Не принимаем такую копию за другой источник; исходный
        # пользовательский файл эта временная марка не меняет и не удаляет.
        if not isinstance(note, dict) or note.get("identity_version") != _COPY_IDENTITY_VERSION:
            return None
        key = str(note["key"])
        file = folder / str(note["file"])
        at = float(note.get("at") or 0.0)
        shown = bool(note["shown"])
        scope = note.get("scope", 0)
        if not isinstance(scope, int) or isinstance(scope, bool) or scope < 0:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        size = file.stat().st_size
        if not file.is_file() or size == 0:
            return None
    except OSError:
        return None
    return key, Copy(
        folder,
        file,
        str(note.get("title") or file.stem),
        at,
        str(note.get("url") or ""),
        shown,
        size,
        scope,
    )


def keep_as_copy(
    url: str, source: Path, title: str, *, ours: bool = True, scope: int = 0,
) -> Path | None:
    """Сохранить копию без передачи lease вызывающему."""
    lease = retain_as_copy(url, source, title, ours=ours, scope=scope)
    if lease is None:
        return None
    folder = lease.folder
    lease.close()
    trim_cache()
    return folder


def retain_as_copy(
    url: str, source: Path, title: str, *, ours: bool = True, scope: int = 0,
) -> _FolderLease | None:
    """Записать уже готовый файл как копию этого адреса.

    Так поступают с личным видео сразу после загрузки на сервер: файл
    пережат и лежит на диске, а комната вот-вот включит его по ссылке
    сервера. Без этого владелец качал бы с сервера ровно то, что минуту
    назад туда отправил, — и ждал бы наравне со всеми.

    ``ours=False`` — файл самого человека, который подошёл серверу как
    есть. Его не двигают и не удаляют: он лежит там, куда его положил
    владелец, а в копии остаётся только запись, где он лежит.
    """
    if not source.is_file():
        return None
    folder = new_copy_dir()
    lease = _FolderLease(folder)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if ours:
            target = folder / source.name
            shutil.move(str(source), str(target))
        else:
            target = source
        remember_copy(folder, target, url, title, shown=False, scope=scope)
    except OSError as exc:
        log.warning("Не удалось оставить готовый файл копией: %s", exc)
        shutil.rmtree(folder, ignore_errors=True)
        lease.close()
        return None
    except BaseException:
        lease.close()
        _evict_copy(folder)
        raise
    log.info("Свой ролик оставлен копией: качать его с сервера не придётся")
    return lease


def release_retained_copy(lease: _FolderLease, *, discard: bool = False) -> None:
    """Отдать точную публикацию уборке, не удаляя её из-под читателя."""
    lease.close()
    if discard:
        _evict_copy(lease.folder)
    else:
        trim_cache()


def discard_copy(folder: Path) -> bool:
    """Убрать точный результат публикации с обычной защитой читателей."""
    return _evict_copy(folder)


def find_copy(url: str, height: int = WATCH_HEIGHT) -> Copy | None:
    """Готовая копия этого ролика, если она ещё на диске."""
    root = copies_root()
    if not root.is_dir():
        return None

    wanted = copy_key(url, height)
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or not cleanup.is_own(folder):
            continue
        found = read_copy(folder)
        if found is None:
            continue
        key, copy = found
        if key == wanted:
            return copy
    return None


def touch_copy(copy: Copy) -> None:
    """Копию снова смотрят: вытеснять надо не её. Показанная — обычная копия."""
    mark = copy.folder / _MARK
    try:
        note = json.loads(state_file.read_text(mark))
        if not isinstance(note, dict):
            return
        note["at"] = time.time()
        note["shown"] = True
        _write_mark(copy.folder, note)
    except (OSError, ValueError):
        log.debug("Опись копии не обновилась: %s", copy.folder.name)


def trim_cache(keep: int = _CACHE_COPIES, budget: int = _CACHE_BYTES) -> int:
    """Оставить самые свежие копии в пределах бюджета. Возвращает убранное.

    Что смотрят прямо сейчас, не трогаем совсем: ``_IN_USE`` держит
    каталоги обоих владельцев. Свой ролик, ещё не показанный комнатой,
    бюджет не вытесняет, но место он занимает — и таких не больше, чем
    роликов ждёт в комнате (`protocol.MAX_FILES_PER_ROOM`). Каталог без
    описи — это остаток неудачной загрузки, он убирается всегда.

    ``keep=0`` убирает всё, что не занято, — так закрывается приложение.
    """
    root = copies_root()
    if not root.is_dir():
        return 0

    idle: list[tuple[bool, float, Path, int]] = []
    for folder in sorted(root.iterdir()):
        if (
            not folder.is_dir() or not cleanup.is_own(folder)
            or _folder_in_use(folder)
        ):
            continue
        found = read_copy(folder)
        idle.append((
            found[1].shown if found else True,
            found[1].at if found else 0.0,
            folder,
            cleanup.directory_size(folder),
        ))

    # Непоказанные первыми, дальше — от свежих к старым.
    idle.sort(key=lambda item: (item[0], -item[1]))
    removed = kept = total = waiting = 0
    for shown, at, folder, size in idle:
        # Свой ролик, оставленный копией после отправки, ждёт, когда его
        # включит комната. Бюджет его не вытесняет: фильм в 1080p весит больше
        # бюджета целиком, а серии сезона уезжают на сервер по две. Место он
        # при этом занимает — досмотренные копии уходят раньше него. Ждать
        # показа в комнате могут только два ролика: копия, убранная из очереди
        # или отправленная заново под другим адресом, уже не понадобится.
        if at > 0 and keep > 0 and not shown and waiting < protocol.MAX_FILES_PER_ROOM:
            waiting += 1
            kept += 1
            total += size
            continue
        if at > 0 and kept < keep and total + size <= budget:
            kept += 1
            total += size
            continue
        if not _evict_copy(folder):
            # Windows не отдаёт файл, пока его держит проигрыватель.
            # Каталог остаётся до следующего вытеснения.
            log.debug("Копия занята, уберу позже: %s", folder.name)
            continue
        removed += 1
    if removed:
        log.info("Убрано копий: %s", removed)
    return removed


def drop_unshown(*, through_scope: int | None = None) -> int:
    """Убрать свои непоказанные копии: комнаты, где их ждали, больше нет.

    Хозяин вышел из комнаты — сервер убрал его ролики из очереди, и эти
    ссылки не включит уже никто: в другой комнате у тех же файлов другие
    адреса. Без уборки гигабайты пережатых серий лежали бы во временной
    папке до закрытия приложения, а оно живёт в трее неделями.
    """
    root = copies_root()
    if not root.is_dir():
        return 0
    removed = 0
    for folder in sorted(root.iterdir()):
        if (
            not folder.is_dir() or not cleanup.is_own(folder)
            or _folder_in_use(folder)
        ):
            continue
        found = read_copy(folder)
        if found is None or found[1].shown:
            continue
        if through_scope is not None and found[1].scope > through_scope:
            continue
        if _evict_copy(folder):
            removed += 1
    if removed:
        log.info("Убрано непоказанных своих копий: %s", removed)
    return removed


class _CancelledError(Exception):
    """Загрузку прекратил пользователь. Не ошибка и не повод для сообщения."""


class _FetchSignals(QObject):
    progress = Signal(float, float, float)   # доля, байт/с, осталось секунд
    ready = Signal(str, str)                 # путь, название
    cached = Signal(object, object)          # validated Copy and its transferred lease
    recorded = Signal(object)               # successful local publication, validated in worker
    attached = Signal(object, str)           # ролик фрагментами, название
    owned = Signal(object)                  # lifetime ownership survives cancel/disconnect
    playable = Signal(object, bool, str)     # ролик, нынешнее окно готово, название
    download_map = Signal(object)             # DownloadMap
    complete = Signal(str, str)              # весь фрагментированный файл готов
    failed = Signal(str)
    stalled = Signal(float)                  # связь прервалась: пауза до повтора
    finished = Signal()                      # worker больше не держит QObject


class _FetchTask(QRunnable):
    """Одна загрузка. Живёт в своём пуле, чтобы не занимать общий."""

    def __init__(
        self,
        url: str,
        target: Path,
        settings: AppSettings,
        cookies: CookieService | None,
        signals: _FetchSignals,
        cancelled: threading.Event,
        pin: str | None = None,
        height: int = WATCH_HEIGHT,
        discard_partial: threading.Event | None = None,
        folder_lease: _FolderLease | None = None,
    ) -> None:
        super().__init__()
        # Qt удаляет задачу после run(): с False PySide держал её ребёнком
        # пула вместе с FragmentedMedia и сокетом. Снятие до старта —
        # только через ``threads.take_queued`` (utils/threads.py).
        self.setAutoDelete(True)
        self._url = url
        self._folder_lease = folder_lease
        self._target = target
        self._settings = settings
        self._cookies = cookies
        self._signals = signals
        self._cancelled = cancelled
        # Обычная отмена сохраняет .part для докачки. Выход из комнаты или
        # удаление ролика ставит отдельный флаг: worker уберёт часть только
        # после подтверждённого выхода всех потоков записи фрагментов.
        self._discard_partial = discard_partial or threading.Event()
        # Ролик лежит на сервере комнаты — тогда он забирается напрямую, без
        # yt-dlp: так его можно докачать после обрыва. Строка — отпечаток
        # сертификата (пустая — сертификат обычный), ``None`` — ролик не
        # с сервера комнаты. yt-dlp свой корень не подсунуть, и личное
        # видео с самоподписанного сервера у него кончается отказом.
        self._pin = pin
        self._height = height
        self._last_report = 0.0
        self._fragmented: fragmented.FragmentedMedia | None = None
        # Высота удавшейся ступени: её записывает опись копии.

    def _hook(self, status: ytdlp_cli.Progress) -> None:
        if self._cancelled.is_set():
            return
        if status.status != "downloading":
            return

        now = time.monotonic()
        if now - self._last_report < _REPORT_INTERVAL_SEC:
            return
        self._last_report = now

        # Размер неизвестен — доля отрицательная: так её и понимает окно,
        # показывая бегущую полосу вместо процентов.
        share = status.share if status.total > 0 else -1.0
        self._signals.progress.emit(share, status.speed, status.eta)

    def run(self) -> None:
        """Скачать копию, повторив попытку при отказе видеохостинга.

        YouTube отказывает на самих дорожках чаще, чем хотелось бы: в одном
        вечернем сеансе из восьми попыток отказом закончились пять, и почти
        каждая следующая проходила. Ролик при этом на месте — придержан
        конкретный адрес, а новый разбор страницы выдаёт другой.

        Без повтора это выглядело так: ролик доиграл, приложение перешло к
        следующему, тот не скачался, и просмотр просто останавливался с
        сообщением об ошибке. Повторяем сами — пользователю нажимать нечего.

        Каждая попытка идёт своей ступенью формата: тем же самым отказ
        отобьётся тем же самым.

        Личное видео с сервера комнаты идёт мимо всего этого: там один
        готовый файл, выбирать не из чего, а сервер свой — ему верят по
        отпечатку.
        """
        try:
            if self._cancelled.is_set():
                return
            try:
                found = find_copy(self._url, self._height)
            except OSError as exc:
                log.debug("Поиск готовой копии недоступен: %s", type(exc).__name__)
                found = None
            lease = _FolderLease.acquire(found.folder) if found is not None else None
            if lease is not None:
                try:
                    # The earlier directory scan was not ownership. An eviction
                    # could have finished before our claim; validate under lease.
                    valid = read_copy(lease.folder)
                    if valid is not None and valid[0] == copy_key(self._url, self._height):
                        touch_copy(valid[1])
                        if not self._cancelled.is_set():
                            self._signals.cached.emit(valid[1], lease)
                            lease = None  # The queued receiver must adopt or close it.
                        return
                finally:
                    if lease is not None:
                        lease.close()
            if self._cancelled.is_set():
                return
            # release() schedules best-effort background trimming. Admission
            # of this download cannot race that other queue: reclaim watched,
            # unleased copies in this worker before checking available space.
            try:
                trim_cache()
            except OSError as exc:
                log.warning("Уборка кеша перед загрузкой отложена: %s", type(exc).__name__)
            except Exception:
                # Cache maintenance is best-effort; the download still has
                # its own explicit disk-space admission and terminal signal.
                log.exception("Не удалось освободить кеш перед загрузкой")
            if self._pin is not None:
                trim_partials(self._url)
                self._take_from_room(self._pin)
                return

            steps = ladder_steps(self._height)
            for attempt, (_height, selector) in enumerate(steps, start=1):
                if self._cancelled.is_set():
                    shutil.rmtree(self._target, ignore_errors=True)
                    return
                if self._attempt(selector, attempt, len(steps)):
                    return
        finally:
            # Медиа переживает задачу: шлюз отдаёт плееру тот же файл. Её
            # уведомления шли бы в объект сигналов, который UI сейчас удалит.
            if self._fragmented is not None:
                self._fragmented.forget_listeners()
            self.release_folder_lease()
            # QObject принадлежит UI-потоку. Сам worker его не удаляет,
            # только сообщает UI, что сигналы больше не придут.
            self._signals.finished.emit()

    def release_folder_lease(self) -> None:
        """Освободить только папку этой загрузки, в том числе до старта."""
        if self._folder_lease is not None:
            self._folder_lease.close()
            self._folder_lease = None

    def _complete_map(self, path: Path) -> None:
        total = path.stat().st_size
        self._signals.download_map.emit(fragmented.DownloadMap(
            total, total, ((0, total),) if total else (), (0, total), 0, True,
        ))

    def _record_copy(self, file: Path, title: str, height: int = WATCH_HEIGHT) -> None:
        remember_copy(self._target, file, self._url, title, height)
        found = read_copy(self._target)
        if found is not None:
            self._signals.recorded.emit(found[1])

    def _take_from_room(self, pin: str) -> None:
        """Забрать ролик комнаты фрагментами и отдавать плееру только готовые.

        Недокачанное живёт в своём каталоге (`partial_dir`): обрыв, отказ и
        перезапуск его не стирают, и следующая попытка просит у сервера
        только отсутствующие фрагменты. Готовый файл переезжает в каталог
        копии, а пустой каталог докачки убирается.
        """
        partial = partial_dir(self._url)
        with _partial_use(partial, self._cancelled.is_set) as acquired:
            try:
                if acquired and not self._cancelled.is_set():
                    self._fetch_room_media(pin, partial)
            finally:
                if self._fragmented is not None:
                    self._fragmented.wait_stopped()
                if self._discard_partial.is_set():
                    forget_partial(self._url)

    def _fetch_room_media(self, pin: str, partial: Path) -> None:
        try:
            title = Path(pinned_http.file_name_from(self._url)).stem
            media = fragmented.FragmentedMedia(
                self._url,
                partial,
                pin,
                stopped=self._cancelled.is_set,
                on_map=self._signals.download_map.emit,
                on_playable=lambda ready: self._signals.playable.emit(
                    media, ready, title
                ),
                on_stall=self._signals.stalled.emit,
            )
            self._fragmented = media
            self._signals.owned.emit(media)
            self._signals.attached.emit(media, title)
            media.start()
            media.wait_complete()
            if self._cancelled.is_set():
                raise pinned_http.Stopped
            self._target.mkdir(parents=True, exist_ok=True)
            try:
                placed = media.publish(self._target / pinned_http.file_name_from(self._url))
            except DownloadError as exc:
                if self._cancelled.is_set():
                    raise pinned_http.Stopped from exc
                # Ролик целиком на диске, но чужая программа (антивирус,
                # резервное копирование) держит новый файл. Просмотр идёт
                # дальше из каталога докачки — шлюз уже отдаёт его
                # проигрывателю; копией ролик станет при следующем открытии,
                # карта фрагментов полна. Обрывать просмотр незачем.
                log.warning("Докачанный ролик не перенесён в копию: %s", exc.details)
                self._complete_map(media.store.data)
                self._signals.complete.emit(str(media.store.data), title)
                return
            # Подложка переехала в копию, карта удалена — каталог докачки
            # пуст, и держать его до уборки при запуске незачем.
            cleanup.remove_path(partial)
            self._record_copy(placed, title)
            self._complete_map(placed)
            self._signals.complete.emit(str(placed), title)
        except pinned_http.Stopped:
            if self._fragmented is not None:
                self._fragmented.close()
                self._fragmented.wait_stopped()
            shutil.rmtree(self._target, ignore_errors=True)
            return
        except Exception as exc:
            if self._fragmented is not None:
                self._fragmented.close()
                self._fragmented.wait_stopped()
            if self._cancelled.is_set():
                shutil.rmtree(self._target, ignore_errors=True)
                return
            known = exc if isinstance(exc, DownloadError) else classify(exc, url=self._url)
            log.warning("Фрагменты ролика комнаты не скачались: %s", known.details)
            if known.code is ErrorCode.ROOM_CLIP_GONE:
                # Фрагменты от файла, которого на сервере больше нет, повтор
                # не продолжит — обещать «продолжит с того же места» нельзя.
                cleanup.remove_path(partial)
            # Каталог докачки заводится вместе с пустой картой ещё до первого
            # байта: «скачанное сохранено» — только если на диске есть фрагменты.
            saved = (
                self._fragmented.saved_bytes > 0
                if self._fragmented is not None
                else fragmented.saved_fragments(partial)
            )
            self._give_up(known, kept=partial.exists() and saved)

    def _give_up(self, known: DownloadError, *, kept: bool) -> None:
        """Сказать человеку, что не вышло, — и сохранилось ли скачанное."""
        shutil.rmtree(self._target, ignore_errors=True)
        words = [known.user_message, known.hint, KEPT_PARTIAL if kept else ""]
        self._signals.failed.emit(" ".join(part for part in words if part))

    def _attempt(self, selector: str, attempt: int, total: int) -> bool:
        """Одна попытка. ``False`` — есть смысл попробовать ещё раз."""
        try:
            # Новая попытка — новый отсчёт: доля начинается с нуля, и
            # выдержка от прошлой ступени прятала бы первую секунду.
            self._last_report = 0.0
            self._target.mkdir(parents=True, exist_ok=True)
            options = [
                *ytdlp_cli.base_arguments(self._settings, self._cookies),
                # Filter the whole group before choosing/merging tracks. Some
                # "native" protocols launch another program (e.g. rtmpdump),
                # so only the proxy-aware HTTP/HLS/DASH paths are admitted.
                "-f", (
                    f"({selector})[protocol~='^(?:https?|m3u8(?:_native)?|"
                    "http_dash_segments(?:_generator)?)$']"
                ),
                "-o", str(self._target / "%(title).120B.%(ext)s"),
                # Главы, которые знает сайт (у YouTube — из описания),
                # кладём в сам файл: лента перемотки берёт главы только
                # из файла.
                "--embed-chapters",
                # Копия одноразовая: остатки прошлой попытки только путают,
                # а докачивать нечего — файл всё равно уйдёт.
                "--no-continue",
                "--force-overwrites",
                # Куда именно лёг файл, говорит сама yt-dlp.
                *ytdlp_cli.fresh_report(self._target),
            ]

            def fetch(prepared: Sequence[str]) -> None:
                done = ytdlp_cli.run_download(
                    [*prepared, "--", self._url],
                    on_progress=self._hook,
                    cancelled=self._cancelled.is_set,
                    env=egress.environment(),
                )
                if done.returncode != 0 and not self._cancelled.is_set():
                    raise classify(ytdlp_cli.explain(done), url=self._url)

            # A room source is supplied by another participant. Redirects and
            # extractor-produced media URLs must pass the same DNS/IP boundary
            # at the actual connection, not just during initial validation.
            with PublicEgress(
                self._cancelled.is_set, ipv4_only=self._settings.network.force_ipv4,
            ) as egress:
                local_inputs = " ".join(flat_file_input_options())
                options += [
                    "--ignore-config", "--no-config-locations", "--no-plugin-dirs",
                    "--no-remote-components",
                    "--proxy", egress.proxy_url,
                    "--geo-verification-proxy", egress.proxy_url,
                    "--downloader", "native",
                    # A native HLS path may still fall back to FFmpeg. Network
                    # inputs fail closed; merging downloaded files remains.
                    "--downloader-args", f"ffmpeg_i:{local_inputs}",
                    "--postprocessor-args", f"ffmpeg_i:{local_inputs}",
                    "--postprocessor-args", f"ffprobe:{local_inputs}",
                ]
                ytdlp_cli.retry_without_cookies(options, fetch)

            if self._cancelled.is_set():
                raise _CancelledError

            file, spoken = self._finished_file()
            if file is None:
                raise DownloadError(
                    ErrorCode.UNKNOWN, "yt-dlp не сообщил, куда сохранил ролик"
                )
            title = spoken or file.stem
            self._record_copy(file, title, self._height)
            self._complete_map(file)
            self._signals.ready.emit(str(file), title)
            return True
        except _CancelledError:
            shutil.rmtree(self._target, ignore_errors=True)
            return True
        except Exception as exc:
            shutil.rmtree(self._target, ignore_errors=True)
            # yt-dlp заворачивает исключение из хука в свою ошибку, поэтому
            # отменённая загрузка может прийти сюда, а не веткой выше. Отмена
            # не ошибка: без этой проверки каждая смена ролика на полпути
            # показывала бы пользователю сообщение об ошибке.
            if self._cancelled.is_set():
                return True

            known = exc if isinstance(exc, DownloadError) else classify(exc, url=self._url)
            if known.code is ErrorCode.SOURCE_REFUSED and attempt < total:
                log.info(
                    "Видеохостинг отказал в выдаче, попытка %s из %s — просим формат попроще",
                    attempt + 1, total,
                )
                self._cancelled.wait(_RETRY_PAUSE_SEC)
                return False

            # Подсказку договариваем здесь: у комнаты и «Плеера» нет
            # отдельного места под неё, как у строки очереди, а без неё
            # человеку остаётся только развести руками.
            hint = known.hint
            if self._cookies is None and (
                known.needs_cookies or known.code in {ErrorCode.VIDEO_PRIVATE, ErrorCode.SOURCE_REFUSED}
            ):
                hint = "Скачайте видео в «Загрузках» и добавьте в комнату как файл."
            self._signals.failed.emit(f"{known.user_message} {hint}".strip())
            return True

    def _finished_file(self) -> tuple[Path | None, str]:
        """Что именно получилось после склейки дорожек и как называется.

        Первое слово за yt-dlp (``ytdlp_cli.reported_file``). Догадка по
        каталогу — запасной путь на случай, если сказать не успела.
        """
        found, title = ytdlp_cli.reported_file(self._target)
        if found is not None:
            return found, title

        # Не сказала — ищем сами. Каталог наш и одноразовый: самый
        # большой файл в нём и есть ролик.
        files = [
            item for item in self._target.iterdir()
            if item.is_file() and item.name != ytdlp_cli.REPORT_FILE
        ]
        if not files:
            return None, ""
        return max(files, key=lambda item: item.stat().st_size), ""


# Во сколько раз должна вырасти скорость самого медленного, чтобы окно
# того же барьера пересчитали. Ушёл медленный — финиш резко ближе; а
# на каждый процент роста среднего окно не перестраивают.
_SPEED_GAIN_TO_RESIZE = 1.25


class LocalCopy(QObject):
    """Скачанная копия одного ролика: качает, докладывает, убирает за собой."""

    # Доля (или -1, если размер неизвестен), байт в секунду, осталось секунд.
    progress = Signal(float, float, float)
    ready = Signal(str, str)
    playableChanged = Signal(bool)
    rangesChanged = Signal()
    complete = Signal(str, str)
    failed = Signal(str)
    # Связь с сервером комнаты прервалась; повтор — через столько секунд.
    stalled = Signal(float)
    drainedChanged = Signal()

    def __init__(
        self,
        settings: AppSettings,
        cookies: CookieService | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._cookies = cookies
        self._pool = QThreadPool(self)
        self.height_of: Callable[[], int] = lambda: WATCH_HEIGHT
        self._pool.setMaxThreadCount(1)
        self._task: _FetchTask | None = None
        self._signals: _FetchSignals | None = None
        self._folder: Path | None = None
        self._folder_lease: _FolderLease | None = None
        self._path = ""
        self._cancelled: threading.Event | None = None
        self._discard_partial: threading.Event | None = None
        self._url = ""
        self._stream: fragmented.FragmentedMedia | None = None
        self._streams: set[fragmented.FragmentedMedia] = set()
        self._live_signals: set[_FetchSignals] = set()
        self._closing = False
        self._shutdown_started = False
        self._cleanup_requested = False
        self._cleanup_started = False
        self._cleanup_done = False
        self._drain_notified = False
        self._cleanup_jobs = LatestJob(self)
        self._cleanup_lock = threading.Lock()
        self._forget_partials: dict[Path, _PartialUse] = {}
        self._unshown_through = -1
        self._recorded: Copy | None = None
        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setInterval(25)
        self._shutdown_timer.timeout.connect(self._check_shutdown)
        self._map = fragmented.DownloadMap(0, 0, (), (0, 0), 0, False)
        self._map_sequence = -1
        self._duration = 0.0
        self._slowest_speed = 0
        self._target_position = 0.0
        self._policy_intent = -1
        self._playable = False

        # Готовая копия отдаётся не прямо из fetch, а следующим кругом
        # цикла событий: вызывающий ещё внутри своего «начинаю загрузку».
        self._found: Copy | None = None
        self._late = QTimer(self)
        self._late.setSingleShot(True)
        self._late.setInterval(0)
        self._late.timeout.connect(self._deliver_found)

    # ------------------------------------------------------------ состояние

    @property
    def path(self) -> str:
        """Готовый файл. Пусто — ещё не скачан."""
        return self._path

    @property
    def source_url(self) -> str:
        """Original source owned by the current fetch, never its playback gateway."""
        return self._url

    @property
    def busy(self) -> bool:
        return self._task is not None

    @property
    def active_workers(self) -> int:
        """Число ещё работающих загрузок, включая отменённую перед сном."""
        return self._pool.activeThreadCount()

    @property
    def download_map(self) -> fragmented.DownloadMap:
        return self._map

    @property
    def playable(self) -> bool:
        return self._playable

    @property
    def buffer_policy_ready(self) -> bool:
        """У нынешнего номера барьера известны и длительность, и скорость комнаты."""
        return self._duration > 0 and self._slowest_speed > 0

    # ------------------------------------------------------------ действия

    def fetch(self, url: str, pin: str | None = None) -> None:
        """Начать загрузку. Готовая копия отдаётся сразу, без сети.

        ``pin`` — ролик лежит на сервере комнаты: отпечаток его
        сертификата или пустая строка, если сертификат обычный. Такой
        файл забирается напрямую и докачивается после обрыва. ``None`` —
        ссылка на сайт, её качает yt-dlp.
        """
        if self._closing:
            return
        self.cancel()
        self.release()

        height = self.height_of() if pin is None else WATCH_HEIGHT
        self._cancelled = threading.Event()
        self._discard_partial = threading.Event()
        self._url = url
        self._hold_folder(new_copy_dir())
        assert self._folder is not None
        signals = _FetchSignals(self)
        signals.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        signals.ready.connect(self._on_ready, Qt.ConnectionType.QueuedConnection)
        signals.cached.connect(self._on_cached, Qt.ConnectionType.QueuedConnection)
        signals.recorded.connect(self._on_recorded, Qt.ConnectionType.QueuedConnection)
        signals.attached.connect(self._on_attached, Qt.ConnectionType.QueuedConnection)
        signals.owned.connect(self._on_stream_owned, Qt.ConnectionType.QueuedConnection)
        signals.playable.connect(self._on_playable, Qt.ConnectionType.QueuedConnection)
        signals.download_map.connect(self._on_download_map, Qt.ConnectionType.QueuedConnection)
        signals.complete.connect(self._on_complete, Qt.ConnectionType.QueuedConnection)
        signals.failed.connect(self._on_failed, Qt.ConnectionType.QueuedConnection)
        signals.stalled.connect(self._on_stalled, Qt.ConnectionType.QueuedConnection)
        signals.finished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)
        self._signals = signals
        self._live_signals.add(signals)

        log.info("Скачиваю ролик для просмотра, качество до %sp", height)
        self._task = _FetchTask(
            url, self._folder, self._settings, self._cookies,
            signals, self._cancelled, pin, height, self._discard_partial,
            _FolderLease(self._folder),
        )
        self._pool.start(self._task)

    def set_buffer_policy(self, slowest_speed: int, duration: float, intent: int) -> None:
        """Запомнить скорость самого медленного и длительность ролика.

        Скорость берётся одна на номер барьера: поздний и более медленный
        доклад не должен двигать финиш бесконечно. Заметно более быструю
        принимаем: самый медленный ушёл или отказался, и окно под его
        скорость держало бы всю комнату минуты там, где хватит секунд.
        Длительность становится
        известна, только когда первые фрагменты дали mpv прочитать заголовок,
        и однажды узнанная уже не забывается: вызов без неё не обнуляет окно.
        """
        clean_intent = protocol.clean_revision(intent)
        incoming = max(0, int(slowest_speed))
        clean_duration = max(0.0, float(duration))
        same_intent = clean_intent == self._policy_intent
        faster = 0 < self._slowest_speed * _SPEED_GAIN_TO_RESIZE <= incoming
        speed_changed = not same_intent or self._slowest_speed <= 0 < incoming or faster
        duration_changed = self._duration <= 0 < clean_duration
        if not speed_changed and not duration_changed:
            return
        self._policy_intent = clean_intent
        if speed_changed:
            self._slowest_speed = incoming
        if clean_duration > 0:
            self._duration = clean_duration
        self._apply_target()

    def prioritize(self, position: float, duration: float = 0.0, intent: int = 0) -> None:
        """Поднять окно у позиции перемотки комнаты выше фоновых фрагментов."""
        self._target_position = max(0.0, float(position))
        clean_intent = protocol.clean_revision(intent)
        if clean_intent != self._policy_intent:
            self._policy_intent = clean_intent
            self._slowest_speed = 0
        if duration > 0:
            self._duration = float(duration)
        self._apply_target()

    def _apply_target(self) -> None:
        stream = self._stream
        if stream is None:
            return
        target = protocol.buffer_target_bytes(
            stream.store.remote.size,
            self._duration,
            self._slowest_speed,
            position_seconds=self._target_position,
        )
        stream.set_target(self._target_position, self._duration, target)
        # Готовность нового окна планировщик знает сразу после установки.
        # Сбрасывать её заранее нельзя: сжавшееся окно уже на диске, а
        # «не готово» на миг ушло бы серверу и сняло бы нас с барьера.
        ready = stream.playable
        if ready != self._playable:
            self._playable = ready
            self.playableChanged.emit(ready)

    @Slot()
    def cancel(self, *, discard_partial: bool = False) -> None:
        """Бросить загрузку; при окончательном отказе убрать и ``.part``.

        Обычная отмена сохраняет часть: переподключение или кнопка
        «Вернуться к ролику» продолжит её. ``discard_partial`` используют,
        когда комната закрылась или убрала ролик окончательно.
        """
        self._late.stop()
        self._found = None
        task_was_running = self._task is not None
        partial_url = self._url
        if discard_partial and self._discard_partial is not None:
            self._discard_partial.set()
        if self._cancelled is not None:
            self._cancelled.set()
        if self._stream is not None:
            self._retire_stream(self._stream)
            self._stream = None
        taken = self._task is not None and take_queued(self._pool, self._task)
        if taken:
            # Забрали до старта — сигналов не будет, убираем сами.
            assert self._task is not None
            self._task.release_folder_lease()
            if not self._closing:
                self._drop_folder()
            if self._signals is not None:
                self._live_signals.discard(self._signals)
        if discard_partial and partial_url and (taken or not task_was_running):
            # Живой владелец partial отложит удаление до выхода writers,
            # даже если сейчас снимается уже следующий queued retry.
            folder = partial_dir(partial_url)
            removal = _claim_partial_removal(folder, discard_busy=True)
            if removal is not None:
                with self._cleanup_lock:
                    self._forget_partials[folder] = removal
                self._trim_cache()
        self._task = None
        self._forget_signals(delete_now=taken)

    def release(self) -> None:
        """Копию больше не смотрим — но с диска не убираем.

        Тот же ролик включают заново чаще, чем кажется: он стоит в очереди
        дважды, человек вернулся в комнату, комната включила то, что он уже
        смотрел в «Плеере». Скачивать его второй раз — это минуты ожидания
        и трафик на ровном месте. Лишнее уберёт вытеснение.
        """
        self._late.stop()
        self._found = None
        self._recorded = None
        self._path = ""
        self._url = ""
        self._discard_partial = None
        if self._stream is not None:
            self._retire_stream(self._stream)
            self._stream = None
        self._playable = False
        self._map = fragmented.DownloadMap(0, 0, (), (0, 0), 0, False)
        self._map_sequence = -1
        self._duration = 0.0
        self._slowest_speed = 0
        self._target_position = 0.0
        self._policy_intent = -1
        if not self._closing:
            self._release_folder()
            self._trim_cache()

    def _trim_cache(self) -> None:
        if not self._closing:
            def trim(_stop: threading.Event) -> None:
                try:
                    self._clean_pending()
                    trim_cache()
                except OSError as exc:
                    log.warning("Уборка кеша копий отложена: %s", type(exc).__name__)
                except Exception:
                    log.exception("Не удалось выполнить уборку кеша копий")

            self._cleanup_jobs.submit(trim)

    def discard_unshown(self, through_scope: int) -> None:
        """Retire only copies from rooms up to this process-local generation."""
        with self._cleanup_lock:
            self._unshown_through = max(self._unshown_through, through_scope)
        self._trim_cache()

    def _clean_pending(self) -> None:
        # Intent lives outside LatestJob closures: coalescing or skipping a
        # superseded runnable cannot drop accepted destructive requests.
        with self._cleanup_lock:
            partials = tuple(self._forget_partials.items())
            self._forget_partials.clear()
            scope, self._unshown_through = self._unshown_through, -1
        for folder, use in partials:
            try:
                _release_partial_use(folder, use)
            except Exception:
                log.exception("Не удалось убрать отменённую докачку")
        if scope >= 0:
            drop_unshown(through_scope=scope)

    def handoff_copy_name(self) -> str:
        """Имя только готовой текущей копии для защищённого билета комнаты."""
        folder = self._folder
        if folder is None or not self._path or self._task is not None:
            return ""
        copy = self._recorded
        if (copy is None or copy.folder != folder or not self._url
                or copy.url != normalize_url(self._url)):
            return ""
        return folder.name

    def retain_source(self, source: str) -> _FolderLease | None:
        """Pin this exact LOAD, even when a later fetch replaces the UI copy."""
        if source and source == self._path and self._folder is not None:
            return _FolderLease(self._folder)
        return None

    @contextmanager
    def preserve_for_handoff(self, copy_dir: str) -> Iterator[None]:
        """Удержать готовую копию сквозь все шаги закрытия сеанса."""
        folder = self._folder if self.handoff_copy_name() == copy_dir and copy_dir else None
        lease = _FolderLease(folder) if folder is not None else None
        try:
            yield
        finally:
            if lease is not None:
                lease.close()

    def seal_shutdown(self) -> None:
        self._closing = True

    def begin_shutdown(self, *, defer_cleanup: bool = False) -> None:
        """Cancel accepted work; optionally retain the folder until player reap."""
        self.seal_shutdown()
        if self._shutdown_started:
            if not defer_cleanup:
                self.finish_shutdown()
            return
        self._shutdown_started = True
        self.cancel()
        self.release()
        for stream in self._streams:
            stream.begin_shutdown()
        if not defer_cleanup:
            self._cleanup_requested = True
        self._shutdown_timer.start()
        self._check_shutdown()

    def finish_shutdown(self) -> None:
        """Allow final folder release after the physical player barrier."""
        self._cleanup_requested = True
        self._check_shutdown()

    def _retire_stream(self, media: fragmented.FragmentedMedia) -> None:
        self._streams.add(media)
        media.begin_shutdown()
        self._prune_streams()
        if media in self._streams and not self._shutdown_timer.isActive():
            # Gateway/writer exit can arrive after the last fetch signal.
            # Keep ownership until then, and release it without another UI action.
            self._shutdown_timer.start()

    def _prune_streams(self) -> None:
        self._streams = {stream for stream in self._streams if not stream.drained}

    @Slot(object)
    def _on_stream_owned(self, media: object) -> None:
        if not isinstance(media, fragmented.FragmentedMedia):
            return
        if self._stale_delivery():
            self._retire_stream(media)
        else:
            self._streams.add(media)
            self._prune_streams()

    @property
    def drained(self) -> bool:
        self._prune_streams()
        return (
            self._shutdown_started and self._cleanup_done and self._cleanup_jobs.idle
            and not self._streams and not self._live_signals and self._pool.waitForDone(0)
        )

    def _check_shutdown(self) -> None:
        self._prune_streams()
        if not self._shutdown_started:
            if not any(stream is not self._stream for stream in self._streams):
                self._shutdown_timer.stop()
            return
        if (self._cleanup_requested and not self._cleanup_started and not self._streams
                and not self._live_signals and self._pool.waitForDone(0)):
            self._cleanup_started = True
            lease, self._folder_lease = self._folder_lease, None
            self._folder = None

            def cleanup_copy(_stop: threading.Event) -> None:
                try:
                    if lease is not None:
                        lease.close()
                    self._clean_pending()
                    trim_cache(keep=0)
                except Exception:
                    log.exception("Не удалось закончить очистку локальной копии")
                    return
                self._cleanup_done = True
            self._cleanup_jobs.submit(cleanup_copy)
        if self.drained and not self._drain_notified:
            self._drain_notified = True
            self._shutdown_timer.stop()
            self.drainedChanged.emit()

    def shutdown(self) -> None:
        self.begin_shutdown()

    # ------------------------------------------------------------ готовая копия

    @Slot(object, object)
    def _on_cached(self, copy: Copy, lease: _FolderLease) -> None:
        if self._stale_delivery():
            lease.close()
            return
        self._task = None
        self._adopt(copy, lease)

    def _adopt(self, copy: Copy, lease: _FolderLease | None = None) -> None:
        """Копия уже на диске: показываем её, ничего не качая."""
        lease = lease or _FolderLease.acquire(copy.folder)
        if lease is None:
            return
        if self._closing:
            lease.close()
            return
        self._hold_folder(copy.folder, lease)
        self._path = str(copy.file)
        self._url = copy.url
        self._recorded = copy
        self._found = copy
        self._late.start()
        log.info("Ролик уже скачан, качать не нужно: %s", copy.file.name)

    def _deliver_found(self) -> None:
        copy = self._found
        self._found = None
        if copy is not None:
            total = copy.size
            feature_event("cache_hit", total)
            self._map = fragmented.DownloadMap(
                total,
                total,
                ((0, total),) if total else (),
                (0, total),
                0,
                True,
                0,
            )
            self._map_sequence = 0
            self._playable = True
            self.rangesChanged.emit()
            self.playableChanged.emit(True)
            self.ready.emit(str(copy.file), copy.title)

    # ------------------------------------------------------------ приём

    @Slot(object)
    def _on_recorded(self, copy: Copy) -> None:
        if not self._stale_delivery() and copy.folder == self._folder:
            self._recorded = copy

    def _stale_delivery(self) -> bool:
        """Сигнал от брошенной загрузки, пришедший уже после новой ``fetch``.

        Очередь сигналов не очищается ни отменой, ни отключением: рабочий
        поток мог отправить «готово» за мгновение до отмены. Без проверки
        такой сигнал открыл бы уже удалённый файл или стёр каталог новой
        загрузки.
        """
        sender = self.sender()
        return self._closing or (sender is not None and sender is not self._signals)

    def _on_progress(self, share: float, speed: float, left: float) -> None:
        if self._stale_delivery():
            return
        self.progress.emit(share, speed, left)

    def _on_stalled(self, pause: float) -> None:
        if self._stale_delivery():
            return
        self.stalled.emit(pause)

    def _on_attached(self, media: object, _title: str) -> None:
        if self._stale_delivery() or not isinstance(media, fragmented.FragmentedMedia):
            if isinstance(media, fragmented.FragmentedMedia):
                self._retire_stream(media)
            return
        self._stream = media
        self._apply_target()

    def _on_playable(
        self, media: object, ready: bool, title: str
    ) -> None:
        if self._stale_delivery():
            return
        if not isinstance(media, fragmented.FragmentedMedia):
            return
        # attached и playable приходят из разных потоков, и очередь Qt их не
        # упорядочивает. Объект едет вместе с готовностью, чтобы ранний
        # сигнал не потерялся.
        if self._stream is None:
            self._stream = media
            self._apply_target()
        elif self._stream is not media:
            self._retire_stream(media)
            return
        # Сигнал от прежней перемотки мог прийти после того, как поставлено
        # новое окно. Спрашиваем планировщик, а не верим устаревшему значению
        # из события.
        ready = media.playable
        changed = ready != self._playable
        self._playable = ready
        if ready and self._stream is not None and not self._path:
            self._path = self._stream.playback_url
            self.ready.emit(self._path, title)
        if changed:
            self.playableChanged.emit(ready)

    def _on_download_map(self, snapshot: object) -> None:
        if self._stale_delivery() or not isinstance(snapshot, fragmented.DownloadMap):
            return
        if snapshot.sequence <= self._map_sequence:
            return
        self._map_sequence = snapshot.sequence
        self._map = snapshot
        share = snapshot.downloaded / snapshot.total if snapshot.total > 0 else -1.0
        left = (
            (snapshot.total - snapshot.downloaded) / snapshot.speed
            if snapshot.speed > 0 else 0.0
        )
        self.progress.emit(share, float(snapshot.speed), left)
        self.rangesChanged.emit()

    def _on_complete(self, path: str, title: str) -> None:
        if self._stale_delivery():
            return
        self._task = None
        total = self._map.total
        self._map_sequence += 1
        self._map = fragmented.DownloadMap(
            total,
            total,
            ((0, total),) if total else (),
            (0, total),
            0,
            True,
            self._map_sequence,
        )
        self._playable = True
        self.rangesChanged.emit()
        # Если первую готовность обогнали в очереди событий, открыть обычный
        # готовый файл всё равно безопасно.
        if not self._path:
            self._path = path
            self._playable = True
            self.ready.emit(path, title)
            self.playableChanged.emit(True)
        self.complete.emit(path, title)
        self._trim_cache()

    def _on_ready(self, path: str, title: str) -> None:
        if self._stale_delivery():
            return
        self._task = None
        self._path = path
        total = self._map.total
        self._map = fragmented.DownloadMap(
            total, total, ((0, total),) if total else (), (0, total), 0, True
        )
        self._map_sequence = 0
        self._playable = True
        log.info("Ролик скачан: %s", Path(path).name)
        self._trim_cache()
        self.rangesChanged.emit()
        self.playableChanged.emit(True)
        self.ready.emit(path, title)

    def _on_failed(self, message: str) -> None:
        if self._stale_delivery():
            return
        self._task = None
        self._recorded = None
        if self._stream is not None:
            self._retire_stream(self._stream)
            self._stream = None
        if self._playable:
            self._playable = False
            self.playableChanged.emit(False)
        self._path = ""
        # Карта сорвавшейся загрузки больше ничего не значит. По ней неудача
        # через две секунды — со следующим докладом плеера — уходила комнате
        # обратно как «качает», и сервер снова ждал человека.
        self._map = fragmented.DownloadMap(0, 0, (), (0, 0), 0, False)
        self.rangesChanged.emit()
        self._drop_folder()
        log.warning("Не удалось скачать ролик: %s", message)
        self.failed.emit(message)

    @Slot()
    def _on_task_finished(self) -> None:
        """Удалить QObject сигналов в его UI-потоке после worker.

        Старый worker может закончиться уже после новой ``fetch``. Тогда
        удаляем именно приславший сигнал, не трогая текущую загрузку.
        """
        signals = self.sender()
        if not isinstance(signals, _FetchSignals) or not shiboken6.isValid(signals):
            return
        if signals is self._signals:
            self._signals = None
        self._live_signals.discard(signals)
        signals.deleteLater()
        self._check_shutdown()

    def _drop_folder(self) -> None:
        """Убрать каталог совсем: копии из него не вышло.

        Занятый файл Windows не отдаёт, пока его держит проигрыватель.
        Такой каталог остаётся без описи, и его подберёт ближайшее
        вытеснение — иначе за вечер в комнате на диске скопились бы все
        просмотренные ролики.
        """
        if self._folder is None:
            return
        self._release_folder()
        self._trim_cache()

    def _hold_folder(self, folder: Path, lease: _FolderLease | None = None) -> None:
        if self._folder == folder and self._folder_lease is not None:
            if lease is not None:
                lease.close()
            return
        self._release_folder()
        self._folder = folder
        self._folder_lease = lease or _FolderLease(folder)

    def _release_folder(self) -> None:
        if self._folder_lease is not None:
            self._folder_lease.close()
            self._folder_lease = None
        self._folder = None

    def _forget_signals(self, *, delete_now: bool = False) -> None:
        """Отвязаться от сигналов брошенной загрузки.

        Удалять работающий объект нельзя: worker ещё может слать через него
        сигналы. Его удалит ``_on_task_finished`` в UI-потоке; опоздавшие
        сигналы до этого отсекает ``_stale_delivery``. Если QRunnable снят
        до старта, слать уже некому и QObject можно убрать сразу.
        """
        signals = self._signals
        if signals is not None and shiboken6.isValid(signals):
            signals.progress.disconnect(self._on_progress)
            signals.ready.disconnect(self._on_ready)
            signals.attached.disconnect(self._on_attached)
            signals.playable.disconnect(self._on_playable)
            signals.download_map.disconnect(self._on_download_map)
            signals.complete.disconnect(self._on_complete)
            signals.failed.disconnect(self._on_failed)
            signals.stalled.disconnect(self._on_stalled)
        self._signals = None
        if delete_now and signals is not None and shiboken6.isValid(signals):
            signals.deleteLater()
