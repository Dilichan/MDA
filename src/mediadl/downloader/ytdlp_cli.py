"""Единственное место, знающее, как разговаривать с yt-dlp.

yt-dlp живёт отдельной программой — как FFmpeg и Deno, — и обновляется
сам, не дожидаясь новой сборки приложения. Разговор идёт по её публичному
договору: ключи командной строки, JSON от ``--dump-single-json``, строки
хода загрузки от ``--progress-template``, код возврата. Этот договор
yt-dlp держит годами, потому что на нём стоят чужие скрипты по всему
свету.

Так было не всегда. Раньше приложение звало yt-dlp как библиотеку Python
и держалось за её внутренности: ``yt_dlp.cookies.extract_cookies_from_browser``,
``ydl.cookiejar``, три десятка ключей опций. Ни одно из этих имён не
обещано никому — они менялись и будут меняться, причём молча: приложение
не падало, а переставало понимать видеосервисы.

Что здесь есть и чего здесь нет:

* здесь — сборка аргументов, запуск, чтение JSON и хода работы, перевод
  отказов в наши коды ошибок;
* здесь нет — знания о задачах, очереди, интерфейсе и о том, зачем
  ссылку разбирают.

Строка пользователя в командную строку целиком не попадает: из «Своих
аргументов yt-dlp» пропускается только известный список ключей. Иначе
человек (или тот, кто подсунет ему настройки) получил бы ``--exec`` —
запуск чужой команды на его машине.
"""

from __future__ import annotations

import contextlib
import json
import logging
import shlex
import shutil
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from mediadl.config.defaults import (
    DOWNLOAD_RETRIES,
    FRAGMENT_RETRIES,
    SOCKET_TIMEOUT_SECONDS,
)
from mediadl.config.settings import AppSettings
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify, refine_with_cookies
from mediadl.services import cleanup, components
from mediadl.utils import numbers, paths, processes
from mediadl.utils.logging import sanitize

if TYPE_CHECKING:
    from mediadl.services.cookies import CookieService

log = logging.getLogger(__name__)


# Метка строки хода работы. Без неё разбор угадывал бы: yt-dlp пишет в тот
# же поток и своё — «[download] Destination: ...», — а угадывание по виду
# строки ломается от любой правки её вида.
#
# Метка латиницей, хотя всё остальное в проекте по-русски: её никто не
# читает, зато она проходит через трубу в любой кодировке. Кириллическая
# метка ломалась молча — строки шли, разбор их не узнавал, и полоса
# загрузки стояла на нуле.
PROGRESS_MARK = "@@progress@@"

# Что просим сообщать о ходе загрузки. Поля документированы, порядок наш.
#
# Размер спрашиваем дважды: точный есть не всегда — у потокового видео его
# приходится оценивать, у прямой ссылки он приходит из заголовка. Пустым
# бывает то одно, то другое, и полоса стояла бы на нуле в половине случаев.
PROGRESS_FIELDS = (
    "status",
    "downloaded_bytes",
    "total_bytes",
    "total_bytes_estimate",
    "speed",
    "eta",
    # Куски нужны там, где размера нет вовсе: у HLS его не знает никто, и
    # человеку показывают «кусок 12 из 300» вместо застывшего нуля.
    "fragment_index",
    "fragment_count",
)

# Ключи, которые человек может дописать сам. Список закрытый: `--exec`
# и подобные запускают чужие программы на его машине.
ALLOWED_EXTRA_KEYS: frozenset[str] = frozenset({
    "--concurrent-fragments",
    "--throttled-rate",
    "--sleep-requests",
    "--sleep-interval",
    "--max-sleep-interval",
    "--buffer-size",
    "--http-chunk-size",
    "--extractor-args",
    "--user-agent",
    "--referer",
    "--geo-bypass-country",
})


@dataclass(frozen=True, slots=True)
class Progress:
    """Ход загрузки так, как о нём доложил yt-dlp."""

    status: str = ""
    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    eta: float = 0.0
    fragment: int = 0
    fragments: int = 0

    @property
    def share(self) -> float:
        """Доля от нуля до единицы. Размер неизвестен — ноль."""
        if self.total <= 0:
            return 0.0
        return max(0.0, min(1.0, self.downloaded / self.total))


# Метка строки о постобработке: склейка дорожек, извлечение звука. Она
# идёт своим шаблоном — у yt-dlp это отдельный вид сообщений.
STAGE_MARK = "@@stage@@"


def stage_template() -> str:
    """Чем yt-dlp занята после загрузки: склейкой, звуком, субтитрами."""
    return f"{STAGE_MARK} %(progress.postprocessor)s %(progress.status)s"


def parse_stage(line: str) -> str | None:
    """Имя начавшейся постобработки. Не про неё строка — `None`."""
    if not line.startswith(STAGE_MARK):
        return None
    parts = line[len(STAGE_MARK):].split()
    if len(parts) < 2 or parts[1] != "started":
        return None
    return parts[0]


def progress_template() -> str:
    """Строка, которой yt-dlp опишет ход работы. Разбирает её `parse_progress`."""
    fields = " ".join(f"%(progress.{name})s" for name in PROGRESS_FIELDS)
    return f"{PROGRESS_MARK} {fields}"


def parse_progress(line: str) -> Progress | None:
    """Разобрать строку хода работы. Чужая строка — не ошибка, а `None`.

    Незаполненное поле yt-dlp пишет как ``NA``: размер до первого байта
    неизвестен, скорость в начале тоже. Это обычная жизнь загрузки, а не
    повод падать.
    """
    if not line.startswith(PROGRESS_MARK):
        return None
    parts = line[len(PROGRESS_MARK):].split()
    if len(parts) < len(PROGRESS_FIELDS):
        return None

    def number(raw: str) -> float:
        value = numbers.as_float(raw)
        return value if value is not None and value <= (1 << 63) - 1 else 0.0

    return Progress(
        status=parts[0],
        downloaded=int(number(parts[1])),
        # Какой размер известен, тот и берём.
        total=int(number(parts[2])) or int(number(parts[3])),
        speed=number(parts[4]),
        eta=number(parts[5]),
        fragment=int(number(parts[6])),
        fragments=int(number(parts[7])),
    )


def binary() -> Path:
    """Каким yt-dlp работать. Нет ни одного — это отказ, а не пустой путь."""
    found = components.ytdlp_path()
    if found is None:
        raise DownloadError(ErrorCode.UNKNOWN, NO_YTDLP)
    return found


# Слова про саму программу. Их говорят трое: разбор ссылки, скачивание и
# проверка cookies — все они зовут yt-dlp и все натыкаются на одно и то же.
NO_YTDLP = "yt-dlp не найден"
EMPTY_ANSWER = "yt-dlp вернул пустой ответ"
STOPPED_BY_CANCEL = "yt-dlp снят по отмене"
COOKIES_RETRY = "Cookies браузера не прочитались — повторяю без них"


def version_of(binary: Path, *, cancelled: Callable[[], bool] | None = None) -> str:
    """Спросить у файла, кто он. Пустая строка — не ответил, значит негоден.

    Одно место на весь вопрос: его задают дважды — при запуске, чтобы
    показать версию, и после загрузки обновления, чтобы решить, ставить ли
    скачанное. Два места разошлись бы в том, что считать ответом.
    """
    try:
        done = processes.run_owned(
            [str(binary), "--version"],
            text=True,
            timeout=30,
            cancelled=cancelled,
            **_quietly(),
        )
    except Exception as error:
        if cancelled is not None and cancelled():
            log.debug("Вопрос о версии yt-dlp отменён")
        else:
            log.warning("yt-dlp не ответил о своей версии: %s", error)
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


# Где запомнен ответ про версию. В кеше, а не в настройках: это не выбор
# человека, а справка о файле, и потерять её не жалко.
VERSION_MEMO = "версия-yt-dlp.json"


def _signature(binary: Path) -> str:
    """Чем один файл yt-dlp отличается от другого: путь, размер, время."""
    try:
        about = binary.stat()
    except OSError:
        return ""
    return f"{binary}|{about.st_size}|{int(about.st_mtime)}"


def _memo_path() -> Path:
    return paths.cache_dir() / VERSION_MEMO


def _remembered(signature: str) -> str:
    """Запомненная версия для этого самого файла. Другой файл — пусто."""
    if not signature:
        return ""
    try:
        said = json.loads(_memo_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ""
    except (OSError, ValueError) as error:
        log.info("Запомненная версия yt-dlp не прочиталась: %s", error)
        return ""
    if not isinstance(said, dict) or said.get("signature") != signature:
        return ""
    return str(said.get("version") or "")


def _remember(signature: str, answer: str) -> None:
    try:
        _memo_path().write_text(
            json.dumps({"signature": signature, "version": answer}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as error:
        log.info("Версию yt-dlp не удалось запомнить: %s", error)


def version(*, cancelled: Callable[[], bool] | None = None) -> str:
    """Версия работающего yt-dlp. Пусто — программы нет или она не отвечает.

    Ответ запоминается. yt-dlp — упакованная программа на тридцать
    мегабайт, и один вопрос «--version» распаковывает её целиком: секунда
    с четвертью на каждом запуске приложения — больше, чем вся остальная
    подготовка вместе взятая, и всё это до появления окна.

    Запомненное привязано к самому файлу — путь, размер, время правки.
    Приехало обновление компонента — приметы разойдутся, и мы спросим
    заново; ответ при этом нужен тому же обновлению, чтобы решить, годен
    ли скачанный файл, и оно спрашивает `version_of` напрямую.
    """
    if cancelled is not None and cancelled():
        return ""
    found = components.ytdlp_path()
    if found is None:
        return ""

    signature = _signature(found)
    remembered = _remembered(signature)
    if remembered:
        return remembered

    answer = version_of(found, cancelled=cancelled)
    if answer and not (cancelled is not None and cancelled()):
        _remember(signature, answer)
    return answer


def base_arguments(
    settings: AppSettings,
    cookies: CookieService | None = None,
    *,
    ffmpeg_path: Path | None = None,
) -> list[str]:
    """Общие ключи: их получают и разбор ссылки, и скачивание."""
    network = settings.network
    download = settings.download
    advanced = settings.advanced

    arguments: list[str] = [
        "--ignore-config",          # чужой конфиг с диска нас не касается
        # Цвет гасится документированным ключом: `--no-colors` делает то
        # же самое, но спрятан из справки — такие исчезают без объявления.
        "--color", "no_color",
        "--no-playlist",            # плейлист обрабатывается явно
        "--windows-filenames",
        "--trim-filenames", "150",
        # Без `--force-overwrites`: он включает `--no-continue`, и
        # «Продолжить» качало недокачанное в каталоге задачи с нуля.
        "--continue",
        "--socket-timeout", str(SOCKET_TIMEOUT_SECONDS),
        "--retries", str(DOWNLOAD_RETRIES),
        "--fragment-retries", str(FRAGMENT_RETRIES),
        "--extractor-retries", str(DOWNLOAD_RETRIES),
        "--file-access-retries", "3",
        "--abort-on-error",
    ]

    # JS-движок yt-dlp не носит с собой: без него YouTube отдаёт не все
    # форматы и предупреждает об этом. Ключ документированный.
    deno = components.deno_path()
    if deno is not None:
        arguments += ["--js-runtimes", f"deno:{deno}"]

    if advanced.diagnostic_logging:
        arguments.append("--verbose")

    if network.force_ipv4:
        arguments += ["--source-address", "0.0.0.0"]

    if download.speed_limit_kib > 0:
        arguments += ["--limit-rate", f"{download.speed_limit_kib}K"]

    # FFmpeg ищется сам, если вызывающий его не назвал: без него yt-dlp
    # отказывается склеивать видео со звуком, и ролик не скачивается вовсе.
    if ffmpeg_path is None:
        ffmpeg_path = paths.find_binary("ffmpeg", advanced.ffmpeg_path or None)
    if ffmpeg_path is not None:
        arguments += ["--ffmpeg-location", str(ffmpeg_path.parent)]

    if cookies is not None:
        arguments += cookies.ytdlp_arguments()

    arguments += extra_arguments(advanced.ytdlp_extra_args)
    return arguments


def extra_arguments(raw: str) -> list[str]:
    """Своё из настроек — только по списку известных ключей.

    Всё прочее отбрасывается со строкой в журнале: молча съесть чужой ключ
    хуже, чем сказать о нём, — человек будет думать, что он работает.
    """
    if not raw.strip():
        return []
    try:
        tokens = shlex.split(raw)
    except ValueError as error:
        log.warning("Свои аргументы yt-dlp не разобраны: %s", error)
        return []

    picked: list[str] = []
    index = 0
    while index < len(tokens):
        key = tokens[index]
        if key in ALLOWED_EXTRA_KEYS and index + 1 < len(tokens):
            picked += [key, tokens[index + 1]]
            index += 2
            continue
        log.warning("Аргумент yt-dlp пропущен: %s", sanitize(key))
        index += 1
    return picked


def describe_link(
    url: str,
    settings: AppSettings,
    cookies: CookieService | None = None,
    *,
    extra: Sequence[str] = (),
    task_id: str = "-",
    ffmpeg_path: Path | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Сведения о ссылке одним JSON. Ответ — то же, что отдавал extract_info.

    Ключи внутри JSON — часть публичного договора yt-dlp: по ним написаны
    чужие скрипты, и меняют их не молча.
    """
    arguments = [
        *base_arguments(settings, cookies, ffmpeg_path=ffmpeg_path),
        "--dump-single-json",
        "--no-download",
        *extra,
        "--",
        url,
    ]
    done = run(arguments, task_id=task_id, cancelled=cancelled)
    if done.returncode != 0:
        raise classify(explain(done), url=url)
    text = done.stdout.strip()
    if not text:
        raise DownloadError(ErrorCode.UNKNOWN, EMPTY_ANSWER, url=url)
    try:
        answer = json.loads(text.splitlines()[-1])
    except json.JSONDecodeError as error:
        raise DownloadError(ErrorCode.UNKNOWN, f"{EMPTY_ANSWER}: {error}", url=url) from error
    if not isinstance(answer, dict):
        raise DownloadError(ErrorCode.UNKNOWN, EMPTY_ANSWER, url=url)
    return answer


# Куда yt-dlp пишет, где лежит готовый файл и как называется ролик.
# Спрашивать её саму — единственный верный способ: догадка «самый большой
# свежий файл в каталоге» ошибалась на остатке чужого файла, на обложке
# крупнее аудио и на любом новом побочном файле yt-dlp.
REPORT_FILE = "куда-сохранено.txt"


def fresh_report(folder: Path) -> list[str]:
    """Сбросить прошлый доклад и вернуть ключи, которыми yt-dlp просят доложить.

    Доклад пишется после переноса (``after_move``) — то есть уже после
    склейки дорожек, когда расширение окончательное.

    Сбросить обязательно: `--print-to-file` **дописывает**, а не
    переписывает («Append given template to the file»). В режиме «Дорожки
    отдельно» запусков в одном каталоге два, и второй читал доклад
    первого: звук получал путь видео. Видео уезжало в папку загрузок,
    скачанный звук пропадал вместе с временным каталогом, а человек читал
    отказ про недоступную папку — про диск, которого дело не касалось.
    """
    said = folder / REPORT_FILE
    said.unlink(missing_ok=True)
    return ["--print-to-file", "after_move:filepath,title", str(said)]


def reported_file(folder: Path) -> tuple[Path | None, str]:
    """Что yt-dlp доложила: путь к готовому файлу и название. Не доложила — None."""
    said = folder / REPORT_FILE
    if not said.is_file():
        return None, ""
    lines = said.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) < 2:
        return None, ""
    candidate = Path(lines[0].strip())
    if not candidate.is_file():
        return None, ""
    return candidate, lines[1].strip()


@dataclass(frozen=True, slots=True)
class Finished:
    """Чем кончился запуск yt-dlp."""

    returncode: int
    stdout: str
    stderr: str


# Личные копии файла cookies — по одной на запуск yt-dlp.
COOKIES_COPY_PREFIX = "cookies-"


@contextlib.contextmanager
def private_cookies(arguments: Sequence[str]) -> Iterator[list[str]]:
    """Отдать запуску свою копию файла cookies и убрать её после.

    Ключ ``--cookies`` у yt-dlp не только читает файл, но и при выходе
    переписывает его на месте своими cookies — с усечением. Свежий файл,
    принятый, пока шла загрузка, её yt-dlp затирал прежними, и следующая
    загрузка снова получала «Cookies устарели»; параллельные запуски
    теряли записи друг друга. Сохранённый файл yt-dlp теперь не видит
    никогда. Копия не удалась — запуск идёт без cookies, но файл человека
    цел.
    """
    own = list(arguments)
    if "--cookies" not in own or own.index("--cookies") + 1 >= len(own):
        yield own
        return
    index = own.index("--cookies") + 1
    if not Path(own[index]).is_file():
        # Файла ещё нет — yt-dlp его только создаст: так проверка выгружает
        # cookies браузера. Оберегать нечего, ключ уходит как есть; выброшенный,
        # он оставлял проверку без ответа — «не удалось прочитать cookies».
        yield own
        return
    copy = paths.temp_root() / f"{cleanup.own_name(COOKIES_COPY_PREFIX)}.txt"
    try:
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(own[index], copy)
    except OSError as error:
        # Причина — не после «cookies:»: фильтр секретов принял бы её за
        # значение cookie и спрятал бы её первое слово.
        log.warning("Копия файла cookies не создалась (%s) — запуск без них", error)
        del own[index - 1 : index + 1]
        yield own
        return
    own[index] = str(copy)
    try:
        yield own
    finally:
        copy.unlink(missing_ok=True)


def sweep_cookie_copies() -> int:
    """Убрать копии cookies, оставшиеся от упавшего запуска: это чужие секреты на диске."""
    return cleanup.sweep_foreign(paths.temp_root(), prefix=COOKIES_COPY_PREFIX)


def run(
    arguments: Sequence[str],
    *,
    task_id: str = "-",
    timeout: float = 600.0,
    cancelled: Callable[[], bool] | None = None,
) -> Finished:
    """Запустить yt-dlp и дождаться ответа. Без хода работы — он не нужен.

    ``cancelled`` снимает запуск по отмене: разбор ссылки идёт до десяти
    минут, и «Отменить» на «Получении сведений» ждало его до конца.
    """
    with private_cookies(arguments) as own:
        return _run(own, task_id=task_id, timeout=timeout, cancelled=cancelled)


def _run(
    arguments: Sequence[str],
    *,
    task_id: str,
    timeout: float,
    cancelled: Callable[[], bool] | None = None,
) -> Finished:
    if cancelled is not None and cancelled():
        raise DownloadError(ErrorCode.CANCELLED, STOPPED_BY_CANCEL)
    command = [str(binary()), *arguments]
    log.debug("yt-dlp: %s", sanitize(" ".join(command)), extra={"task": task_id, "stage": "ytdlp"})
    try:
        process = processes.popen_owned(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_quietly(),
        )
    except OSError as error:
        raise classify(error) from error

    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                stdout, stderr = process.communicate(timeout=CANCEL_POLL_SECONDS)
                break
            except subprocess.TimeoutExpired:
                if cancelled is not None and cancelled():
                    _stop(process)
                    raise DownloadError(ErrorCode.CANCELLED, STOPPED_BY_CANCEL) from None
                if time.monotonic() >= deadline:
                    _stop(process)
                    raise DownloadError(
                        ErrorCode.TIMEOUT, f"yt-dlp не ответил за {timeout:.0f} с"
                    ) from None
        _report(stderr, task_id)
        return Finished(process.returncode, stdout, stderr)
    finally:
        processes.release_owned(process)


def _stop(process: subprocess.Popen[str]) -> None:
    """Снять запуск вместе с рабочим процессом yt-dlp и дочитать трубы."""
    processes.stop_tree(process)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.communicate(timeout=DRAIN_WAIT_SECONDS)


def run_download(
    arguments: Sequence[str],
    *,
    on_progress: Callable[[Progress], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    task_id: str = "-",
    first_progress_timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> Finished:
    """Скачать, докладывая о ходе работы построчно.

    Ход работы читается из потока вывода: yt-dlp пишет его сам, если
    попросить шаблоном. Ждать конца процесса, чтобы узнать проценты,
    нельзя — человек смотрит на полосу всё это время.
    """
    with private_cookies(arguments) as own:
        return _run_download(
            own,
            on_progress=on_progress,
            on_stage=on_stage,
            cancelled=cancelled,
            task_id=task_id,
            env=env,
            first_progress_timeout=(
                _FIRST_PROGRESS_TIMEOUT_SEC
                if first_progress_timeout is None
                else max(0.0, float(first_progress_timeout))
            ),
        )


def _run_download(
    arguments: Sequence[str],
    *,
    on_progress: Callable[[Progress], None] | None,
    on_stage: Callable[[str], None] | None,
    cancelled: Callable[[], bool] | None,
    task_id: str,
    first_progress_timeout: float,
    env: Mapping[str, str] | None = None,
) -> Finished:
    command = [
        str(binary()),
        "--newline",
        "--progress-template", progress_template(),
        "--progress-template", f"postprocess:{stage_template()}",
        *arguments,
    ]
    log.debug("yt-dlp: %s", sanitize(" ".join(command)), extra={"task": task_id, "stage": "ytdlp"})

    process_options = _quietly()
    if env is not None:
        process_options["env"] = dict(env)
    try:
        process = processes.popen_owned(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **process_options,
        )
    except OSError as error:
        raise classify(error) from error

    try:
        return _read_download(
            process, on_progress=on_progress, on_stage=on_stage, cancelled=cancelled,
            task_id=task_id, first_progress_timeout=first_progress_timeout,
        )
    finally:
        processes.release_owned(process)


def _read_download(
    process: subprocess.Popen[str],
    *,
    on_progress: Callable[[Progress], None] | None,
    on_stage: Callable[[str], None] | None,
    cancelled: Callable[[], bool] | None,
    task_id: str,
    first_progress_timeout: float,
) -> Finished:
    stop = threading.Event()
    first_progress = threading.Event()
    drain: threading.Thread | None = None
    watchers: list[threading.Thread] = []
    try:
        # stderr вычитывается отдельным потоком. Иначе, пока мы ждём строку
        # stdout, yt-dlp упирается в полную трубу stderr — при подробном журнале
        # туда уходят десятки килобайт — и замирает вместе с задачей, а «Отмена»
        # не действует. То же лечение, что у FFmpegService._drain_stderr.
        assert process.stderr is not None
        stderr_tail = _Tail()
        drain = threading.Thread(
            target=_drain, args=(process.stderr, stderr_tail, task_id), daemon=True
        )
        drain.start()

        # Отмену сторожит свой поток: пока stdout молчит (сеть замерла), в
        # признак заглянуть некому. Сторож снимает процесс, и чтение stdout
        # заканчивается само.
        if cancelled is not None:
            watcher = threading.Thread(
                target=_watch_cancel, args=(process, cancelled, stop), daemon=True
            )
            watcher.start()
            watchers.append(watcher)

        # `--socket-timeout` ограничивает один сетевой запрос, но yt-dlp может
        # сделать несколько вложенных повторов. При заблокированном сервисе это
        # оставляло комнату на «Подготовке» на минуты и потенциально навсегда.
        # Сторож действует только до первого настоящего прогресса: после него
        # большой ролик может скачиваться столько, сколько действительно нужно.
        first_progress_timed_out = threading.Event()
        # Момент последней строки yt-dlp: каждый его шаг печатается, и строка —
        # факт, что он работает. Сторож считает молчание, а не время с запуска.
        last_line = [time.monotonic()]
        if first_progress_timeout > 0:
            watcher = threading.Thread(
                target=_watch_first_progress,
                args=(
                    process,
                    first_progress,
                    stop,
                    first_progress_timed_out,
                    first_progress_timeout,
                    last_line,
                ),
                daemon=True,
            )
            watcher.start()
            watchers.append(watcher)

        lines: deque[str] = deque(maxlen=OUTPUT_TAIL_LINES)
        assert process.stdout is not None
        for line, truncated in processes.iter_bounded_lines(
                process.stdout, max_chars=OUTPUT_LINE_CHARS):
            last_line[0] = time.monotonic()
            line = line.rstrip("\r\n")
            if cancelled is not None and cancelled():
                # Рабочий процесс yt-dlp — ребёнок запущенного: снимаем обоих.
                processes.stop_tree(process)
                break
            if truncated:
                if line:
                    lines.append(line)
                continue  # A diagnostic tail is never a progress/stage command.
            step = parse_progress(line)
            if step is not None:
                # Начальная строка ``downloading 0`` означает лишь, что yt-dlp
                # выбрала формат и собирается обратиться к сети. Заблокированный
                # сервис способен вывести её и затем замолчать навсегда, поэтому
                # сторож выключаем только после действительно принятого байта.
                if step.downloaded > 0:
                    first_progress.set()
                if on_progress is not None:
                    on_progress(step)
                continue
            stage = parse_stage(line)
            if stage is not None:
                first_progress.set()
                if on_stage is not None:
                    on_stage(stage)
                continue
            if line:
                lines.append(line[:OUTPUT_LINE_CHARS])

        stop.set()
        first_progress.set()
        process.wait()
        drain.join(timeout=DRAIN_WAIT_SECONDS)
        stderr = stderr_tail.text()
        if first_progress_timed_out.is_set() and not (
            cancelled is not None and cancelled()
        ):
            raise DownloadError(
                ErrorCode.TIMEOUT,
                f"yt-dlp молчал {first_progress_timeout:.0f} с, не получив ни байта ролика",
                message="Видеосервис слишком долго не отвечает.",
            )
        return Finished(process.returncode or 0, "\n".join(lines), stderr)
    finally:
        stop.set()
        first_progress.set()
        processes.release_owned(process)
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            process.wait(timeout=DRAIN_WAIT_SECONDS)
        if drain is not None and drain.ident is not None:
            drain.join(timeout=DRAIN_WAIT_SECONDS)
        for watcher in watchers:
            watcher.join(timeout=CANCEL_POLL_SECONDS + 0.1)


# Как часто сторож отмены смотрит на признак. Реже — «Отмена» отзывается
# с задержкой, чаще — лишняя работа ни за чем.
CANCEL_POLL_SECONDS = 0.5

# Сторож молчания до первого байта ролика: заблокированный сервис принимает
# соединение и не отдаёт ни байта, ни ошибки. yt-dlp печатает каждый свой
# шаг («Downloading webpage», «Downloading player»…), и строка — факт, что он
# работает; молчит он только внутри одного шага. Самый долгий честный шаг —
# загрузка плеера YouTube (~2,5 МБ) на линии около 300 кбит/с, около 70 с;
# две минуты — с запасом. После первого байта сторож выключается: большой
# ролик качается столько, сколько нужно.
_FIRST_PROGRESS_TIMEOUT_SEC = 120.0

# Сколько ждать хвоста stderr после конца процесса. Он приходит сразу.
DRAIN_WAIT_SECONDS = 5.0


# Сколько вывода загрузки держать в памяти. Объяснению отказа нужна
# последняя строка ERROR или хвост трассировки, а журнал получает каждую
# строку сразу при чтении. Без предела долгая загрузка с многословным
# extractor копила весь вывод до конца процесса.
OUTPUT_TAIL_LINES = 400
# Предел одной строки: огромный repr в трассировке не раздувает хвост.
OUTPUT_LINE_CHARS = 4096


class _Tail:
    """Ограниченный хвост stderr и последняя строка отказа.

    Пишет поток чтения, читает основной поток после `join` — в том числе
    когда `join` вышел по сроку и чтение ещё идёт; поэтому под замком.
    """

    def __init__(self) -> None:
        self._lines: deque[str] = deque(maxlen=OUTPUT_TAIL_LINES)
        self._refusal = ""
        self._lock = threading.Lock()

    def add(self, line: str) -> None:
        with self._lock:
            self._lines.append(line)
            if line.startswith(REFUSAL):
                self._refusal = line

    def text(self) -> str:
        with self._lock:
            lines = list(self._lines)
            refusal = self._refusal
        # Причина отказа важнее хвоста: вытесненная строка ERROR остаётся.
        if refusal and refusal not in lines:
            lines.insert(0, refusal)
        return "".join(lines)


def _drain(stream: IO[str], tail: _Tail, task_id: str) -> None:
    """Читать поток до конца, чтобы дочерний процесс в него не упёрся.

    Строка сразу уходит в журнал, в памяти остаётся ограниченный хвост.
    """
    for line, _truncated in processes.iter_bounded_lines(stream, max_chars=OUTPUT_LINE_CHARS):
        _report_line(line, task_id)
        tail.add(line)


def _watch_cancel(
    process: subprocess.Popen[str], cancelled: Callable[[], bool], stop: threading.Event
) -> None:
    """Снять процесс, как только попросили отмену. Кончается вместе с ним."""
    while not stop.wait(CANCEL_POLL_SECONDS):
        if cancelled():
            processes.stop_tree(process)
            return


def _watch_first_progress(
    process: subprocess.Popen[str],
    first_progress: threading.Event,
    stop: threading.Event,
    timed_out: threading.Event,
    timeout: float,
    last_line: list[float],
) -> None:
    """Снять yt-dlp, если до первого байта ролика он замолчал на ``timeout``."""
    while not stop.is_set():
        remaining = last_line[0] + timeout - time.monotonic()
        if remaining <= 0:
            if first_progress.is_set() or stop.is_set():
                return
            timed_out.set()
            processes.stop_tree(process)
            return
        if first_progress.wait(min(CANCEL_POLL_SECONDS, remaining)):
            return


def answer_or_explain[T](
    options: Sequence[str],
    call: Callable[[Sequence[str]], T],
    *,
    cookies: CookieService | None,
    url: str,
) -> T:
    """Спросить yt-dlp и вернуть ответ — либо ``DownloadError`` с понятной причиной.

    Повтор без cookies, разбор отказа и уточнение «дело в cookies» — одна
    последовательность на загрузку и на разбор ссылки. Пока она была
    переписана в обоих местах, третьему вызывающему пришлось бы помнить
    её по памяти.
    """
    try:
        return retry_without_cookies(options, call)
    except Exception as exc:
        raise refine_with_cookies(
            classify(exc, url=url), cookies is not None and cookies.has_cookies
        ) from exc


# Отказ yt-dlp называет строкой ERROR, предупреждение — WARNING. По этим
# же меткам его слова отделяются от чужого шума в журнале.
REFUSAL = "ERROR"
SPEAKS = (REFUSAL, "WARNING")

# Строка упаковщика yt-dlp. Приходит последней, когда программа упала, и
# не объясняет ровно ничего.
PACKER = "[PYI-"


def explain(done: Finished) -> str:
    """Из чего делать понятную ошибку: yt-dlp объясняет себя в stderr.

    Отказ он называет строкой ERROR — она и есть причина. Упав сам, он её
    не пишет вовсе: остаётся трассировка Python, последняя строка которой
    и есть причина («TimeoutError», «OSError: [Errno 28] No space left on
    device»), а следом — строка упаковщика. Её выбрасываем: она доставалась
    человеку вместо объяснения, и категория оставалась `unknown`.

    Предупреждения причину не перебивают. WARNING у yt-dlp сыплются по
    любому поводу («falling back on generic information extractor»), и
    выбор их вперёд трассировки менял «нет места на диске» на «непонятно
    что», а «нет прав на запись» — на «нет FFmpeg».
    """
    lines = []
    for raw in done.stderr.splitlines():
        line = raw.strip()
        if line and not line.startswith(PACKER):
            lines.append(line)

    refusals = [line for line in lines if line.startswith(REFUSAL)]
    if refusals:
        return refusals[-1]
    if lines:
        return lines[-1]
    return done.stdout.strip()[-300:] or NO_ANSWER


NO_ANSWER = "yt-dlp завершился с ошибкой и ничего не объяснил"


def _report(stderr: str, task_id: str) -> None:
    """Жалобы yt-dlp — в журнал приложения, с вырезанными секретами."""
    for line in stderr.splitlines():
        _report_line(line, task_id)


def _report_line(line: str, task_id: str) -> None:
    line = line.rstrip("\r\n")
    if not line.strip():
        return
    level = log.warning if line.startswith(SPEAKS) else log.debug
    level(sanitize(line), extra={"task": task_id, "stage": "ytdlp"})


def _quietly() -> dict[str, Any]:
    """Как запускать yt-dlp: без окна консоли и в UTF-8.

    Кодировку задаём явно: у yt-dlp она берётся от консоли, а консоль в
    Windows живёт в кодовой странице времён MS-DOS. Названия роликов на
    русском доезжали бы до нас мусором.
    """
    return processes.quiet_kwargs(utf8=True)


def retry_without_cookies(
    arguments: Sequence[str], work: Callable[[Sequence[str]], Any]
) -> Any:
    """Выполнить работу. Нечитаемые cookies браузера ей не мешают.

    Открытый Chrome не отдаёт свою базу, а его новое шифрование yt-dlp не
    умеет читать вовсе. И то и другое роняло всю задачу целиком: у двоих
    из трёх участников вечера ссылка не разбиралась, хотя cookies нужны
    меньшинству ссылок.
    """
    try:
        return work(arguments)
    except Exception as error:
        if "--cookies-from-browser" not in arguments:
            raise
        known = error if isinstance(error, DownloadError) else classify(error)
        if known.code is not ErrorCode.COOKIES_UNREADABLE:
            raise
        log.warning(COOKIES_RETRY)
        return work(arguments_without_cookies(arguments))


def arguments_without_cookies(arguments: Iterable[str]) -> list[str]:
    """Те же аргументы, но без cookies браузера."""
    trimmed: list[str] = []
    skip = False
    for item in arguments:
        if skip:
            skip = False
            continue
        if item in ("--cookies-from-browser", "--cookies"):
            skip = True
            continue
        trimmed.append(item)
    return trimmed
