"""Что играть у каждого ролика: какая звуковая дорожка и какие субтитры.

Вопрос задаётся один раз на всё добавленное: список роликов, у каждого
свои дорожки и свой выбор. Так это и просил хозяин проекта — «дать список
роликов, напротив них выбор, с первым по умолчанию».

Почему спрашивают, а не берут первое попавшееся. У одной серии бывает
четыре звуковых дорожки — оригинал, два дубляжа и авторский перевод — и
пять текстовых: «Надписи (AniSlovo)», «Полные (AniSlovo)», «Signs
(Salchow)», «Full Sub (Salchow)», «SDH Japanese». Выбор без человека
делал mpv, и человек с русской озвучкой внутри файла слушал японскую, а
с русским переводом — читал японские подписи.

Почему до начала, а не после. Раньше файл открывался, начинал играть, и
только потом приходил вопрос. Здесь вопрос гасит само действие: пока на
него не ответили, ролики не добавлены и ничего не играет.

Разбор идёт FFprobe в отдельном потоке: у сезона из двенадцати серий это
секунда с лишним, а интерфейс ждать не должен.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QTimer, Signal, Slot

from mediadl.services.background_jobs import LatestJob
from mediadl.watch.playlist import (
    AudioTrack,
    SubtitleTrack,
    audio_tracks,
    subtitle_tracks,
)

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Answer:
    """Ответ про один ролик. ``None`` — дорожки не будет."""

    audio: int | None = None
    subtitles: int | None = None


@dataclass(frozen=True, slots=True)
class ClipTracks:
    """Ролик и его дорожки — будущая строка списка."""

    path: Path
    audio: tuple[AudioTrack, ...] = ()
    subtitles: tuple[SubtitleTrack, ...] = ()

    @property
    def title(self) -> str:
        """Как ролик подписан в списке. Имя файла без расширения."""
        return self.path.stem

    @property
    def has_choice(self) -> bool:
        """Есть ли о чём спрашивать именно у этого ролика.

        Одна звуковая дорожка выбором не является: спросить о том, у чего
        один ответ, — значит задержать человека ни за чем.
        """
        return len(self.audio) > 1 or bool(self.subtitles)


def look_at(
    paths: Iterable[Path],
    probe: Callable[[Path], object | None],
    on_each: Callable[[int, int], None] | None = None,
    stop: threading.Event | None = None,
    interruptible_probe: Callable[[Path, threading.Event], object | None] | None = None,
) -> list[ClipTracks]:
    """Разобрать файлы и собрать их дорожки, сохранив порядок.

    Файл, который не разобрался, из списка не выпадает: он останется
    строкой без выбора. Пропустить его значило бы показать человеку
    список короче того, что он добавил.

    ``on_each(сделано, всего)`` зовётся после каждого файла: у сезона
    разбор идёт секунду с лишним, и окно показывает, что дело движется.

    ``stop`` — вопрос сняли: дальше не разбирать, ответ всё равно выбросят.
    Поток разбора один, и снятая большая папка держала бы следующую.
    """
    paths = list(paths)
    found: list[ClipTracks] = []
    for path in paths:
        if stop is not None and stop.is_set():
            break
        try:
            probed = (
                interruptible_probe(path, stop)
                if interruptible_probe is not None and stop is not None
                else probe(path)
            )
        except Exception as exc:
            # FFprobe — чужой процесс: он может не запуститься, не найтись
            # и отдать что угодно. Один непонятый файл не должен уносить
            # с собой весь список.
            log.warning("Не удалось разобрать %s: %s", path.name, exc)
            probed = None
        if probed is None:
            found.append(ClipTracks(path=path))
        else:
            found.append(ClipTracks(
                path=path,
                audio=tuple(audio_tracks(probed)),
                subtitles=tuple(subtitle_tracks(probed)),
            ))
        if on_each is not None:
            on_each(len(found), len(paths))
    return found


def anything_to_ask(clips: Sequence[ClipTracks]) -> bool:
    """Есть ли о чём спрашивать. Ни одной дорожки — окна быть не должно."""
    return any(clip.has_choice for clip in clips)


def default_answers(
    clips: Sequence[ClipTracks], known: Choices | None = None
) -> dict[str, Answer]:
    """Что предложить по умолчанию: прежний ответ, а иначе первая дорожка.

    Пустой список заставляет человека ткнуть в каждую строку, даже когда
    его устраивает первая же. Но первая дорожка вместо уже данного
    ответа — хуже: про этот файл человека спрашивали, он ответил, и
    подставлять вместо ответа первую попавшуюся значит молча его
    отменить. Так «нужная дорожка» и получалась через раз: у серии,
    которую переспросили и не тронули, играла первая.
    """
    return {str(clip.path): _remembered(clip, known) for clip in clips}


def _remembered(clip: ClipTracks, known: Choices | None) -> Answer:
    """Прежний ответ про этот файл, если он ещё подходит файлу.

    Дорожки могли смениться: тот же путь, другой файл. Номер, которого у
    файла больше нет, — не ответ, и на его месте снова первая дорожка.
    """
    if known is None or not known.asked(clip.path):
        return _first_of(clip)
    first = _first_of(clip)
    return Answer(
        audio=_still_there(known.audio_of(clip.path), clip.audio, first.audio),
        subtitles=_still_there(known.subtitles_of(clip.path), clip.subtitles, None),
    )


def _still_there(
    ordinal: int | None, tracks: Sequence[object], fallback: int | None
) -> int | None:
    """Есть ли такая дорожка у файла. Нет — берём запасной ответ.

    У субтитров запасной ответ — «никаких»: человек мог именно их и
    выбрать, и подставлять вместо этого первую дорожку нельзя.
    """
    if ordinal is None:
        return None
    if any(getattr(track, "ordinal", None) == ordinal for track in tracks):
        return ordinal
    return fallback


def without_subtitles(
    clips: Sequence[ClipTracks], audio: Sequence[int | None]
) -> dict[str, Answer]:
    """Кнопка «Без субтитров»: звук остаётся выбранным, подписи убираются.

    `audio` — что выбрано в окне, по строке на ролик, уже проверенное: номер
    дорожки, которая у ролика есть, или ``None``, если выбора нет.

    Звук не выключают: молчащий ролик — это не то, о чём просили. И не
    сбрасывают на первую дорожку: так и было — выбора сюда не передавали,
    и человек, сменивший японскую озвучку на русскую и нажавший «Без
    субтитров», снова слушал японскую. Первая дорожка берётся только там,
    где выбора нет.
    """
    answers: dict[str, Answer] = {}
    for index, clip in enumerate(clips):
        chosen = audio[index] if index < len(audio) else None
        if chosen is None:
            chosen = _first_of(clip).audio
        answers[str(clip.path)] = Answer(audio=chosen)
    return answers


def _first_of(clip: ClipTracks) -> Answer:
    """Первая дорожка каждого рода — ответ по умолчанию."""
    return Answer(
        audio=clip.audio[0].ordinal if clip.audio else None,
        subtitles=clip.subtitles[0].ordinal if clip.subtitles else None,
    )


class Choices:
    """Что человек выбрал у какого файла.

    Ответ живёт по пути к файлу и переживает добавление следующих: серию,
    выбранную вечером, второй раз не спрашивают.
    """

    def __init__(self) -> None:
        self._answers: dict[str, Answer] = {}
        # Пути, для которых ответ про субтитры действительно имел смысл:
        # в контейнере были дорожки либо вызывающий явно передал ответ.
        # Файл без встроенных дорожек нельзя приравнивать к отказу — mpv
        # должен получить шанс автоматически подхватить соседний .srt.
        self._subtitle_answers: set[str] = set()

    def remember(
        self,
        answers: dict[str, Answer],
        *,
        subtitle_paths: Iterable[Path | str] | None = None,
    ) -> None:
        self._answers.update(answers)
        keys = set(answers)
        self._subtitle_answers.difference_update(keys)
        if subtitle_paths is None:
            # Прямой вызывающий уже решил, что это ответ. Контроллер окна
            # передаёт точный набор ниже и не попадает в эту ветку.
            self._subtitle_answers.update(keys)
        else:
            self._subtitle_answers.update(
                str(path) for path in subtitle_paths if str(path) in keys
            )

    def audio_of(self, path: Path | str) -> int | None:
        """Выбранная звуковая дорожка. ``None`` — звука в файле нет."""
        return self._answers.get(str(path), Answer()).audio

    def alias(self, requested: Path | str, canonical: Path | str) -> None:
        """Associate a worker-resolved spelling without doing filesystem I/O."""
        source, target = str(requested), str(canonical)
        if source not in self._answers:
            return
        self._answers[target] = self._answers[source]
        if source in self._subtitle_answers:
            self._subtitle_answers.add(target)
        else:
            self._subtitle_answers.discard(target)

    def subtitles_of(self, path: Path | str) -> int | None:
        """Выбранная дорожка субтитров. ``None`` — субтитров не будет."""
        return self._answers.get(str(path), Answer()).subtitles

    def asked(self, path: Path | str) -> bool:
        """Спрашивали ли про этот файл."""
        return str(path) in self._answers

    def subtitles_decided(self, path: Path | str) -> bool:
        """Нужно ли вмешиваться в выбор mpv для этого файла."""
        return str(path) in self._subtitle_answers

    def forget(self) -> None:
        self._answers.clear()
        self._subtitle_answers.clear()


class Looker(QObject):
    """One active probe and one latest immutable selection; GUI owns replies."""

    ready = Signal(list)
    progress = Signal(int, int)
    _ready = Signal(int, list)
    _progress = Signal(int, int, int)

    def __init__(
        self,
        probe: Callable[[Path], object | None],
        parent: QObject | None = None,
        *,
        interruptible_probe: Callable[[Path, threading.Event], object | None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._probe = probe
        self._interruptible_probe = interruptible_probe
        self._jobs = LatestJob(self)
        self._token = 0
        self._closing = False
        self._ready.connect(self._on_ready)
        self._progress.connect(self._on_progress)

    @property
    def drained(self) -> bool:
        return self._jobs.idle

    def look(self, paths: Sequence[Path]) -> None:
        if self._closing:
            return
        selected = tuple(paths)
        self._token += 1
        token = self._token
        probe, interruptible = self._probe, self._interruptible_probe

        def work(stop: threading.Event) -> None:
            def progress(done: int, total: int) -> None:
                if not stop.is_set():
                    self._progress.emit(token, done, total)

            clips = look_at(selected, probe, progress, stop, interruptible)
            if not stop.is_set():
                self._ready.emit(token, clips)

        self._jobs.submit(work)

    @Slot(int, list)
    def _on_ready(self, token: int, clips: list) -> None:
        if not self._closing and token == self._token:
            self.ready.emit(clips)

    @Slot(int, int, int)
    def _on_progress(self, token: int, done: int, total: int) -> None:
        if not self._closing and token == self._token:
            self.progress.emit(done, total)

    def drop(self) -> None:
        """Invalidate before cancellation; a queued reply cannot reopen a dialog."""
        self._token += 1
        self._jobs.cancel()

    def shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        self.drop()
        self._jobs.shutdown()

    def wait(self, milliseconds: int = 30_000) -> bool:
        """Bounded compatibility wait; application shutdown uses drained instead.

        The Qt loop must keep delivering cancellation and completion, including
        a latest request that can start only after its predecessor's reply.
        """
        if milliseconds < 0:
            raise ValueError("Probe wait must be bounded")
        if self.drained:
            return True
        if QCoreApplication.instance() is None or milliseconds == 0:
            return False
        loop = QEventLoop()
        pulse, deadline = QTimer(), QTimer()
        pulse.setInterval(10)
        deadline.setSingleShot(True)
        pulse.timeout.connect(lambda: loop.quit() if self.drained else None)
        deadline.timeout.connect(loop.quit)
        pulse.start()
        deadline.start(min(milliseconds, 2_147_483_647))
        loop.exec()
        pulse.stop()
        deadline.stop()
        return self.drained
