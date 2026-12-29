"""Выбор дорожек: список роликов, у каждого свой звук и свои субтитры.

Раньше вопрос был один на сеанс и из двух ответов: «показывать субтитры
или нет». Какую из пяти дорожек показать и какую из четырёх озвучек
играть, решал mpv, второй ролик папки не спрашивали вовсе, а файл успевал
начать играть до вопроса.
"""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QObject

from mediadl.watch.track_choice import (
    Answer,
    Choices,
    ClipTracks,
    Looker,
    anything_to_ask,
    default_answers,
    look_at,
    without_subtitles,
)


class Stream:
    def __init__(
        self, codec: str, language: str = "", title: str = "", channels: int = 0
    ) -> None:
        self.codec = codec
        self.language = language
        self.title = title
        self.channels = channels


class Probe:
    """То же, что отдаёт ``ProbeResult``: два списка, каждый по порядку."""

    def __init__(self, *subtitles: Stream, audio: tuple[Stream, ...] = ()) -> None:
        self.subtitles = list(subtitles)
        self.audio_streams = list(audio)


DUB = (Stream("aac", "jpn", "Оригинал", 2), Stream("ac3", "rus", "Дубляж", 6))

SEASON = {
    Path("Серия 1.mkv"): Probe(
        Stream("ass", "rus", "Надписи"), Stream("ass", "rus", "Полные"), audio=DUB
    ),
    Path("Серия 2.mkv"): Probe(
        Stream("ass", "rus", "Надписи"), Stream("ass", "rus", "Полные"), audio=DUB
    ),
    Path("Без субтитров.mp4"): Probe(audio=(Stream("aac", "rus", "", 2),)),
}


def probe_of(path: Path) -> object | None:
    return SEASON.get(path)


class TestLookingAtTheClips:
    def test_every_clip_gets_its_row(self):
        """Ключевое требование: строка на каждый добавленный ролик.

        Ролик без дорожек из списка не выпадает: список короче того, что
        человек добавил, выглядит как потерянный файл.
        """
        clips = look_at(SEASON, probe_of)

        assert [clip.title for clip in clips] == ["Серия 1", "Серия 2", "Без субтитров"]
        assert [clip.has_choice for clip in clips] == [True, True, False]
        assert [len(clip.audio) for clip in clips] == [2, 2, 1]

    def test_a_file_that_did_not_open_is_still_a_row(self):
        clips = look_at([Path("чужой.mkv")], probe_of)

        assert [clip.title for clip in clips] == ["чужой"]
        assert clips[0].audio == () and clips[0].subtitles == ()

    def test_a_broken_probe_does_not_take_the_list_down(self):
        """FFprobe — чужой процесс: он может и упасть."""

        def broken(_path: Path) -> object:
            raise OSError("ffprobe не запустился")

        clips = look_at([Path("один.mkv"), Path("два.mkv")], broken)

        assert len(clips) == 2
        assert all(not clip.has_choice for clip in clips)


class TestWhatIsAskedAndHow:
    def test_nothing_to_ask_when_no_clip_has_tracks(self):
        """Окна быть не должно: выбирать не из чего.

        Одна звуковая дорожка и никаких субтитров — это не выбор, а
        задержка ни за чем.
        """
        clips = look_at([Path("Без субтитров.mp4")], probe_of)

        assert anything_to_ask(clips) is False

    def test_a_second_audio_track_is_enough_for_a_question(self):
        """Ключевое требование: про звук спрашивают и без субтитров.

        У серии с оригиналом и дубляжом, но без подписей, выбор был за
        mpv — и человек с русской озвучкой внутри файла слушал японскую.
        """
        clips = look_at([Path("дубляж.mkv")], lambda _path: Probe(audio=DUB))

        assert anything_to_ask(clips) is True

    def test_one_clip_with_tracks_is_enough_for_a_question(self):
        clips = look_at(SEASON, probe_of)

        assert anything_to_ask(clips) is True

    def test_the_first_track_is_chosen_by_default(self):
        """Дословно: «с первым по умолчанию, а не с пустыми».

        Пустой список заставляет ткнуть в каждую строку даже того, кого
        первая дорожка устраивает.
        """
        clips = look_at(SEASON, probe_of)

        answers = default_answers(clips)

        assert answers[str(Path("Серия 1.mkv"))] == Answer(audio=0, subtitles=0)
        assert answers[str(Path("Серия 2.mkv"))] == Answer(audio=0, subtitles=0)
        assert answers[str(Path("Без субтитров.mp4"))] == Answer(audio=0, subtitles=None)

    def test_a_file_answered_before_keeps_its_answer(self):
        """Ключевое требование: прежний ответ сильнее первой дорожки.

        Про этот файл человека спрашивали, он ответил. Подставить вместо
        ответа первую дорожку значит молча его отменить: у серии, которую
        переспросили и не тронули, играла первая — «нужная дорожка через
        раз».
        """
        clips = look_at(SEASON, probe_of)
        known = Choices()
        known.remember({str(Path("Серия 1.mkv")): Answer(audio=1, subtitles=1)})

        answers = default_answers(clips, known)

        assert answers[str(Path("Серия 1.mkv"))] == Answer(audio=1, subtitles=1)
        # Про вторую не спрашивали — ей по-прежнему первая дорожка.
        assert answers[str(Path("Серия 2.mkv"))] == Answer(audio=0, subtitles=0)

    def test_no_subtitles_stays_no_subtitles(self):
        """«Без субтитров» — тоже ответ, и его не заменяют первой."""
        clips = look_at(SEASON, probe_of)
        known = Choices()
        known.remember({str(Path("Серия 1.mkv")): Answer(audio=0, subtitles=None)})

        answers = default_answers(clips, known)

        assert answers[str(Path("Серия 1.mkv"))].subtitles is None

    def test_an_answer_that_no_longer_fits_the_file_steps_aside(self):
        """Тот же путь, другой файл: номера могли смениться.

        Дорожки, которой больше нет, в списке не будет — а ответ обязан
        оставаться выбираемым.
        """
        clips = look_at([Path("Без субтитров.mp4")], probe_of)
        known = Choices()
        known.remember({str(Path("Без субтитров.mp4")): Answer(audio=7, subtitles=9)})

        answers = default_answers(clips, known)

        assert answers[str(Path("Без субтитров.mp4"))] == Answer(audio=0, subtitles=None)

    def test_without_subtitles_keeps_the_sound(self):
        """Ключевое требование: «Без субтитров» не выключает звук.

        Ответ «никакой» на обе дорожки означал бы молчащий ролик, а
        первая вместо выбранной вернула бы японскую озвучку тому, кто её
        только что сменил.
        """
        clips = look_at(SEASON, probe_of)

        answers = without_subtitles(clips, [])

        assert answers[str(Path("Серия 1.mkv"))] == Answer(audio=0, subtitles=None)
        assert all(answer.subtitles is None for answer in answers.values())

    def test_without_subtitles_keeps_the_chosen_sound(self):
        """Выбранная в окне озвучка остаётся; первая — только где выбора нет.

        Прежняя проверка выбора не передавала вовсе и поэтому не видела,
        что правило молча сбрасывает звук на первую дорожку.
        """
        clips = look_at(SEASON, probe_of)
        chosen = [1] + [None] * (len(clips) - 1)

        answers = without_subtitles(clips, chosen)

        assert answers[str(clips[0].path)] == Answer(audio=1, subtitles=None)
        assert answers[str(clips[1].path)] == Answer(audio=0, subtitles=None)


class TestRememberingTheAnswer:
    def test_the_answer_lives_by_the_file(self):
        choices = Choices()

        choices.remember({str(Path("Серия 1.mkv")): Answer(audio=1, subtitles=1)})

        assert choices.audio_of(Path("Серия 1.mkv")) == 1
        assert choices.subtitles_of(Path("Серия 1.mkv")) == 1
        assert choices.asked(Path("Серия 1.mkv")) is True

    def test_no_subtitles_is_an_answer_too(self):
        """«Никаких» — это ответ, а не отсутствие ответа."""
        choices = Choices()

        choices.remember({str(Path("Серия 1.mkv")): Answer(audio=0, subtitles=None)})

        assert choices.subtitles_of(Path("Серия 1.mkv")) is None
        assert choices.subtitles_decided(Path("Серия 1.mkv"))
        assert choices.audio_of(Path("Серия 1.mkv")) == 0
        assert choices.asked(Path("Серия 1.mkv")) is True

    def test_no_embedded_subtitles_leave_external_ones_to_the_player(self):
        choices = Choices()
        path = Path("Фильм.mkv")

        choices.remember(
            {str(path): Answer(audio=0, subtitles=None)},
            subtitle_paths=[],
        )

        assert choices.asked(path)
        assert not choices.subtitles_decided(path)

    def test_an_unasked_file_is_not_answered(self):
        choices = Choices()

        assert choices.asked(Path("Серия 9.mkv")) is False
        assert choices.audio_of(Path("Серия 9.mkv")) is None

    def test_a_new_answer_replaces_the_old_one(self):
        choices = Choices()
        choices.remember({str(Path("Серия 1.mkv")): Answer(audio=0, subtitles=0)})

        choices.remember({str(Path("Серия 1.mkv")): Answer(audio=2, subtitles=2)})

        assert choices.audio_of(Path("Серия 1.mkv")) == 2
        assert choices.subtitles_of(Path("Серия 1.mkv")) == 2


class TestTheOrdinalIsTheOneBothProgramsUnderstand:
    def test_a_picture_track_shifts_the_numbers(self):
        """Картиночную не покажем, но в счёте она участвует.

        Пропусти её — и человек, выбравший русские, получил бы английские.
        """
        probe = Probe(
            Stream("hdmv_pgs_subtitle", "eng"),
            Stream("ass", "rus", "Полные"),
        )
        clips = look_at([Path("фильм.mkv")], lambda _path: probe)

        assert [track.ordinal for track in clips[0].subtitles] == [1]
        assert default_answers(clips)[str(Path("фильм.mkv"))].subtitles == 1

    def test_audio_is_counted_among_audio_only(self):
        """Ключевое требование: у звука свой счёт, а не общий с файлом.

        FFmpeg берёт `-map 0:a:<номер>`, mpv — `aid = номер + 1`. Возьми
        мы номер потока в контейнере, дубляж оказался бы номером три, и
        человек получил бы дорожку, которой не выбирал.
        """
        probe = Probe(Stream("ass", "rus", "Полные"), audio=DUB)
        clips = look_at([Path("фильм.mkv")], lambda _path: probe)

        assert [track.ordinal for track in clips[0].audio] == [0, 1]


def test_clip_tracks_are_comparable():
    """Строки списка сравниваются: на этом стоят проверки выше."""
    same = ClipTracks(path=Path("а.mkv"))

    assert same == ClipTracks(path=Path("а.mkv"))


class TestOnlyTheLatestQuestionIsAnswered:
    def test_a_late_answer_to_the_previous_folder_is_dropped(self):
        """Ключевое требование: окно дорожек — про ту папку, что перетащили последней.

        Пул в один поток доводит до конца каждый разбор, и ответ на первую
        папку приходил после того, как человек перетащил вторую: окно
        показывалось для не тех файлов, ответ запоминался под чужими
        путями, а вторую папку не спрашивали вовсе.
        """
        app = QCoreApplication.instance() or QCoreApplication([])
        looker = Looker(probe_of)
        answers: list[list[Path]] = []
        looker.ready.connect(lambda clips: answers.append([clip.path for clip in clips]))

        looker.look([Path("Серия 1.mkv")])
        looker.look([Path("Серия 2.mkv")])

        assert looker.wait()
        deadline = time.monotonic() + 2.0
        while not answers and time.monotonic() < deadline:
            app.processEvents()
        app.processEvents()

        assert answers == [[Path("Серия 2.mkv")]]


def _deliver(app, looker: Looker) -> None:
    """Дождаться, пока ответы всех разборов дойдут до `Looker`.

    Ждём физического выхода worker и доставки его ответа. Не дошло —
    проверка пустая, а не «ответа нет».
    """
    assert looker.wait()
    deadline = time.monotonic() + 2.0
    while not looker.drained and time.monotonic() < deadline:
        app.processEvents()
    assert looker.drained, "разбор или его ответ так и не завершился"


def test_finished_look_signals_do_not_accumulate():
    """Повторные разборы не накапливают дочерние QObject до выхода."""
    app = QCoreApplication.instance() or QCoreApplication([])
    looker = Looker(probe_of)
    initial_children = len(looker.findChildren(QObject))

    for _attempt in range(6):
        looker.look([Path("Серия 1.mkv")])
        _deliver(app, looker)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert len(looker.findChildren(QObject)) == initial_children

    assert len(looker.findChildren(QObject)) == initial_children


class TestAWithdrawnQuestion:
    """«Отмена», пока файлы ещё разбираются.

    FFprobe на полпути не остановить, и ответ всё равно приходит. Отдай его
    окну — оно открылось бы с выбором дорожек для отменённого дела.
    """

    def test_a_dropped_question_gets_no_answer(self):
        """Ключевое требование: ответ снятого вопроса окну не отдаётся."""
        app = QCoreApplication.instance() or QCoreApplication([])
        looker = Looker(probe_of)
        answers: list[list] = []
        looker.ready.connect(answers.append)

        looker.look([Path("Серия 1.mkv")])
        looker.drop()
        _deliver(app, looker)

        assert answers == []

    def test_the_next_question_is_answered(self):
        """Снятый вопрос не мешает следующему."""
        app = QCoreApplication.instance() or QCoreApplication([])
        looker = Looker(probe_of)
        answers: list[list[Path]] = []
        looker.ready.connect(lambda clips: answers.append([clip.path for clip in clips]))

        looker.look([Path("Серия 1.mkv")])
        looker.drop()
        looker.look([Path("Серия 2.mkv")])
        _deliver(app, looker)

        assert answers == [[Path("Серия 2.mkv")]]


class TestTheWindowSeesTheProgress:
    """Окно разбора показывает, сколько файлов уже разобрано."""

    def test_every_file_is_counted(self):
        steps: list[tuple[int, int]] = []

        look_at(list(SEASON), probe_of, lambda done, total: steps.append((done, total)))

        assert steps == [(1, 3), (2, 3), (3, 3)]

    def test_a_file_that_failed_is_counted_too(self):
        """Непонятый файл — тоже шаг: иначе счёт застрял бы на полпути."""
        def broken(_path: Path) -> object | None:
            raise OSError("FFprobe не запустился")

        steps: list[tuple[int, int]] = []

        look_at([Path("а.mkv"), Path("б.mkv")], broken,
                lambda done, total: steps.append((done, total)))

        assert steps == [(1, 2), (2, 2)]

    def test_progress_of_a_dropped_question_is_not_shown(self):
        """Ход снятого вопроса не должен двигать полосу нового."""
        app = QCoreApplication.instance() or QCoreApplication([])
        looker = Looker(probe_of)
        steps: list[tuple[int, int]] = []
        looker.progress.connect(lambda done, total: steps.append((done, total)))

        looker.look(list(SEASON))
        looker.drop()
        looker.look([Path("Серия 2.mkv")])
        _deliver(app, looker)
        app.processEvents()

        assert steps == [(1, 1)]


class TestAWithdrawnQuestionFreesTheQueue:
    """Снятый разбор не держит очередь.

    Поток разбора один. Снятый вопрос раньше разбирался до последнего
    файла: человек отменил большую папку и выбрал нужную — окно минутами
    показывало «0 из N», пока FFprobe дочитывал ненужное.
    """

    def gated(self):
        """Разбор, который встаёт на первом файле, пока проверка не пустит."""
        import threading

        started = threading.Event()
        gate = threading.Event()
        probed: list[Path] = []

        def probe(path: Path) -> object | None:
            probed.append(path)
            started.set()
            gate.wait(10)
            return SEASON.get(path)

        return started, gate, probed, probe

    def season(self, count: int) -> list[Path]:
        return [Path(f"Серия {number}.mkv") for number in range(1, count + 1)]

    def test_a_dropped_question_stops_after_the_file_in_hand(self):
        """Ключевое требование: после «Отмены» разбор не идёт дальше."""
        app = QCoreApplication.instance() or QCoreApplication([])
        started, gate, probed, probe = self.gated()
        looker = Looker(probe)

        looker.look(self.season(12))
        assert started.wait(10), "разбор не начался"
        looker.drop()
        gate.set()
        _deliver(app, looker)

        assert len(probed) == 1, f"разобрано файлов после отмены: {len(probed)}"

    def test_a_new_question_takes_the_queue_over(self):
        """Новая папка вместо прежней: прежнюю дальше не разбирают."""
        app = QCoreApplication.instance() or QCoreApplication([])
        started, gate, probed, probe = self.gated()
        looker = Looker(probe)
        answers: list[list[Path]] = []
        looker.ready.connect(lambda clips: answers.append([clip.path for clip in clips]))

        looker.look(self.season(12))
        assert started.wait(10), "разбор не начался"
        looker.look([Path("Фильм.mkv")])
        gate.set()
        _deliver(app, looker)

        assert probed == [Path("Серия 1.mkv"), Path("Фильм.mkv")]
        assert answers == [[Path("Фильм.mkv")]]

    def test_interruptible_probe_releases_the_file_on_drop(self):
        """Штатный FFprobe завершается сразу, а не держит старую папку до timeout."""
        import threading

        app = QCoreApplication.instance() or QCoreApplication([])
        started = threading.Event()
        released = threading.Event()

        def interruptible(_path: Path, stop: threading.Event) -> object | None:
            started.set()
            assert stop.wait(2), "задача не получила отмену"
            released.set()
            return None

        looker = Looker(
            probe_of,
            interruptible_probe=interruptible,
        )
        looker.look([Path("Старая папка.mkv")])
        assert started.wait(2), "разбор не начался"

        looker.drop()

        assert looker.wait(2_000)
        assert released.is_set()
        _deliver(app, looker)
