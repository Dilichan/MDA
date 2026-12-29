"""Скачанная копия ролика: выбор качества, отмена и уборка за собой.

Сеть подменена: проверяется не yt-dlp, а решения вокруг него — какой
формат просим, что происходит при отмене и не остаётся ли файл на диске
после того, как перестал быть нужен. Забытая копия — это гигабайты на
чужом компьютере, поэтому уборка проверяется отдельно и придирчиво.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from PySide6.QtCore import QCoreApplication, QEvent

from mediadl.downloader.exceptions import DownloadError
from mediadl.watch import fragmented, local_copy, pinned_http


@pytest.fixture(autouse=True)
def application():
    QCoreApplication.instance() or QCoreApplication([])


@pytest.fixture(autouse=True)
def forget_used_folders(monkeypatch, qtbot):
    """Keep real owners alive through their asynchronous cache cleanup."""
    local_copy._IN_USE.clear()
    owners = []
    native_init = local_copy.LocalCopy.__init__

    def construct(owner, *args, **kwargs):
        native_init(owner, *args, **kwargs)
        owners.append(owner)

    monkeypatch.setattr(local_copy.LocalCopy, "__init__", construct)
    yield
    for owner in owners:
        if owner._task is None and owner._signals not in owner._live_signals:
            # Late-signal tests fabricate a current signal object without an
            # accepted runnable. It owns no pending native delivery to drain.
            owner._signals = None
        owner.shutdown()
    qtbot.waitUntil(lambda: all(owner.drained for owner in owners), timeout=5000)
    local_copy._IN_USE.clear()


class FakeFragmentedMedia:
    """Граница `_FetchTask`; у планировщика фрагментов свои настоящие тесты."""

    instances: ClassVar[list[FakeFragmentedMedia]] = []
    init_error: Exception | None = None
    wait_hook = None
    # Сколько законченных фрагментов «на диске» — как `saved_bytes` настоящей.
    saved = 0

    def __init__(
        self,
        url,
        folder,
        fingerprint,
        *,
        stopped,
        on_map=None,
        on_playable=None,
        on_stall=None,
    ):
        type(self).instances.append(self)
        self.url = url
        self.folder = folder
        self.fingerprint = fingerprint
        self.stopped = stopped
        self.on_map = on_map
        self.on_playable = on_playable
        self.on_stall = on_stall
        self.closed = False
        self.playable = False
        self.store = SimpleNamespace(remote=SimpleNamespace(size=len(b"partial")))
        self.listeners_forgotten = False
        if type(self).init_error is not None:
            raise type(self).init_error

    @property
    def playback_url(self):
        return "http://127.0.0.1/fake/media"

    def start(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / "фрагменты.json").write_text("{}", encoding="utf-8")
        (self.folder / "ролик.части").write_bytes(b"partial")
        self.playable = True
        if self.on_map is not None:
            self.on_map(fragmented.DownloadMap(5, 5, ((0, 5),), (0, 5), 100, True, 1))
        if self.on_playable is not None:
            self.on_playable(True)

    def set_target(self, position, duration, wanted):
        self.target = (position, duration, wanted)

    @property
    def saved_bytes(self):
        return type(self).saved

    def wait_complete(self):
        hook = type(self).wait_hook
        if hook is not None:
            hook(self)

    def publish(self, target):
        # Как настоящая: подложка переезжает в копию, карта удаляется.
        target.parent.mkdir(parents=True, exist_ok=True)
        data = self.folder / "ролик.части"
        if data.exists():
            data.replace(target)
        else:
            target.write_bytes(b"video")
        (self.folder / "фрагменты.json").unlink(missing_ok=True)
        return target

    def close(self):
        self.closed = True

    def begin_shutdown(self):
        self.close()

    @property
    def drained(self):
        # This fake starts no native gateway or fragment workers.
        return self.closed

    def wait_stopped(self):
        # This boundary fake creates no child workers or writers.
        pass

    def forget_listeners(self):
        self.listeners_forgotten = True
        self.on_map = None
        self.on_playable = None
        self.on_stall = None


@pytest.fixture
def fake_fragmented(monkeypatch):
    FakeFragmentedMedia.instances.clear()
    FakeFragmentedMedia.init_error = None
    FakeFragmentedMedia.wait_hook = None
    FakeFragmentedMedia.saved = 0
    monkeypatch.setattr(local_copy.fragmented, "FragmentedMedia", FakeFragmentedMedia)
    return FakeFragmentedMedia


# Часы для описи копий. Настоящее время здесь не годится: три копии
# создаются за миллисекунды, и порядок «кто старше» решался бы случайно —
# уборка вытесняла то одну, то другую.
_MOMENT = [1_700_000_000.0]


def test_1440_copy_cannot_be_confused_with_the_1080_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
    url = "https://example.com/watch?v=quality"
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True)
    file = folder / "film.mp4"
    file.write_bytes(b"video")
    local_copy.remember_copy(folder, file, url, "film", 1440)
    assert local_copy.find_copy(url) is None
    assert local_copy.find_copy(url, 1440).file == file


def test_1440_ladder_has_a_real_high_resolution_attempt():
    steps = local_copy.ladder_steps(1440)
    assert [height for height, _selector in steps] == [1440, 1080, 720, 480, 1440]
    assert "[height>1080][height<=1440]" in steps[0][1]
    assert steps[0][1].split("/")[0].endswith("+bestaudio")
    assert local_copy.ladder_steps()[0][0] == 1080


def make_copy_on_disk(root: Path, url: str, *, title: str = "Фильм",
                      size: int = 4096) -> Path:
    """Готовая копия так, как её оставляет удачная загрузка."""
    folder = local_copy.new_copy_dir()
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{title}.mp4"
    file.write_bytes(b"x" * size)
    local_copy.remember_copy(folder, file, url, title)

    _MOMENT[0] += 60.0
    note = json.loads((folder / local_copy._MARK).read_text(encoding="utf-8"))
    note["at"] = _MOMENT[0]
    (folder / local_copy._MARK).write_text(
        json.dumps(note, ensure_ascii=False), encoding="utf-8"
    )
    return folder


class TestChoosingTheFormat:
    """Что именно просят у yt-dlp под одну общую высоту.

    Выбора качества у человека больше нет: в комнате все смотрят один
    ролик, и разное качество у участников архитектура не предполагает.
    Осталась одна высота на всех и ступени повтора под ней.
    """

    def test_there_is_one_height_for_everyone(self):
        """Ключевое требование: высота не настраивается."""
        from mediadl.config.settings import AppSettings, WatchSettings

        assert local_copy.WATCH_HEIGHT == 1080
        assert not hasattr(WatchSettings, "max_height")
        assert not hasattr(AppSettings().watch, "max_height")

    def test_selector_asks_for_that_height(self):
        assert "height<=1080" in local_copy.format_selector()

    def test_selector_prefers_separate_tracks_then_a_ready_file(self):
        """Раздельные дорожки дают нужную высоту без пережатия."""
        parts = local_copy.format_selector().split("/")
        ready_file = next(i for i, part in enumerate(parts) if part.startswith("best["))

        assert parts[0].startswith("bestvideo") and "+bestaudio" in parts[0]
        # Готовый файл — запасной путь: все пары «видео + звук» идут раньше.
        assert all("+bestaudio" in part for part in parts[:ready_file])

    def test_selector_asks_for_h264_first(self):
        """Ключевое требование: H.264 спрашивается раньше всего остального.

        Он разбирается видеокартой на любом ноутбуке, а смотреть придётся
        на той машине, которая у пользователя есть.
        """
        parts = local_copy.format_selector().split("/")

        assert "vcodec^=avc1" in parts[0]
        assert "acodec^=mp4a" in parts[0]

    def test_selector_pushes_av1_to_the_very_end(self):
        """AV1 отсекается заранее: у части роликов YouTube отдаёт по его
        адресу 403, и ролик не играл целиком, хотя рядом лежал H.264 той же
        высоты. Отказ приходит на скачивании, и сам собой к следующей
        ступени выбор не переходит."""
        parts = local_copy.format_selector().split("/")
        without_av1 = next(i for i, part in enumerate(parts) if "vcodec!^=av01" in part)
        anything = next(
            i for i, part in enumerate(parts)
            if part == "bestvideo[height<=1080]+bestaudio"
        )

        assert without_av1 < anything


class TestCleaningUp:
    """Забытая копия — это чужой диск, засоренный нами."""

    def test_orphans_from_a_previous_run_are_swept(self, tmp_path, monkeypatch):
        root = tmp_path / "просмотр"
        (root / "aaaa").mkdir(parents=True)
        (root / "aaaa" / "Фильм.mp4").write_bytes(b"video")
        (root / "bbbb").mkdir()
        monkeypatch.setattr(local_copy, "copies_root", lambda: root)

        removed = local_copy.sweep_orphans()

        assert removed == 2
        assert list(root.iterdir()) == []

    def test_sweep_survives_a_missing_directory(self, tmp_path, monkeypatch):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "нет")

        assert local_copy.sweep_orphans() == 0

    def test_release_keeps_a_ready_copy_for_the_next_time(
        self, tmp_path, settings, monkeypatch
    ):
        """Досмотренный ролик остаётся готовым: его включают заново."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        folder = make_copy_on_disk(tmp_path, "https://youtu.be/abc")
        copy._folder = folder
        copy._path = str(folder / "Фильм.mp4")

        copy.release()

        assert folder.exists()
        assert copy.path == ""
        assert local_copy.find_copy("https://youtu.be/abc") is not None

    def test_copies_do_not_outlive_the_session(self, tmp_path, settings, monkeypatch, qtbot):
        """Ключевое требование: закрыли приложение — на диске пусто.

        Копия ролика весит до гигабайта. Оставить её «про запас» до
        следующего запуска значит занять чужой диск на неделю.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        folder = make_copy_on_disk(tmp_path, "https://youtu.be/abc")

        copy.shutdown()
        qtbot.waitUntil(lambda: copy.drained, timeout=4000)

        assert not folder.exists()

    def test_new_download_keeps_the_previous_copy_ready(
        self, tmp_path, settings, monkeypatch
    ):
        """Прежний ролик остаётся: комната возвращается к нему чаще всего."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        started: list[object] = []
        copy = local_copy.LocalCopy(settings)
        monkeypatch.setattr(copy._pool, "start", started.append)
        monkeypatch.setattr(copy._pool, "tryTake", lambda _task: True)
        previous = make_copy_on_disk(tmp_path, "https://youtu.be/старый")
        copy._folder = previous
        copy._path = str(previous / "Фильм.mp4")

        copy.fetch("https://youtu.be/abc")

        assert previous.exists()
        assert copy.path == ""
        assert started, "загрузка не поставлена в свой пул"

    def test_the_oldest_copy_leaves_when_there_are_too_many(
        self, tmp_path, settings, monkeypatch
    ):
        """Иначе за вечер в комнате накопится десяток роликов."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        oldest = make_copy_on_disk(tmp_path, "https://youtu.be/1")
        kept = [
            make_copy_on_disk(tmp_path, f"https://youtu.be/{number}")
            for number in range(2, 2 + local_copy._CACHE_COPIES)
        ]

        assert local_copy.trim_cache() == 1
        assert not oldest.exists()
        assert all(folder.exists() for folder in kept)

    def test_a_watched_copy_over_the_budget_leaves_even_the_freshest(
        self, tmp_path, settings, monkeypatch
    ):
        """Обратная половина защиты своего непоказанного ролика: досмотренное бюджет вытесняет.

        Досмотренный фильм больше бюджета — самая свежая копия в момент
        «Следующий». Оставшись, он держал бы место следующему ролику.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        watched = make_copy_on_disk(tmp_path, "https://youtu.be/досмотрели", size=7000)

        local_copy.trim_cache(budget=6000)

        assert not watched.exists(), "досмотренная копия осталась сверх бюджета"

    def test_the_own_unshown_clip_takes_its_place_in_the_budget(
        self, tmp_path, settings, monkeypatch
    ):
        """Свой непоказанный ролик место занимает: досмотренное уходит раньше него."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        prepared = tmp_path / "готово" / "Серия.mp4"
        prepared.parent.mkdir()
        prepared.write_bytes(b"x" * 3000)
        own = local_copy.keep_as_copy(
            "https://example.com/media/ACDEFG/abc123/episode.mp4", prepared, "Серия"
        )
        assert own is not None
        # Свой ролик лёг раньше, чем досмотрели фильм: свежее — досмотренное.
        note = json.loads((own / local_copy._MARK).read_text(encoding="utf-8"))
        note["at"] = 1.0
        (own / local_copy._MARK).write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")
        watched = make_copy_on_disk(tmp_path, "https://youtu.be/досмотрели", size=5000)

        local_copy.trim_cache(budget=6000)

        assert own.exists()
        assert not watched.exists(), "досмотренное осталось сверх бюджета рядом со своим роликом"

    def test_no_more_unshown_own_clips_are_kept_than_a_room_can_wait_for(
        self, tmp_path, settings, monkeypatch
    ):
        """Непоказанных своих копий не больше, чем роликов ждёт в комнате.

        Серию убрали из очереди или отправили заново под новым адресом —
        прежняя копия не понадобится никогда, а бюджет её не трогал.
        """
        from mediadl.watch import protocol

        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        folders = []
        for number in range(protocol.MAX_FILES_PER_ROOM + 1):
            prepared = tmp_path / "готово" / f"Серия {number}.mp4"
            prepared.parent.mkdir(exist_ok=True)
            prepared.write_bytes(b"x" * 100)
            folder = local_copy.keep_as_copy(
                f"https://example.com/media/ACDEFG/{number:04d}/s{number}.mp4", prepared, "Серия"
            )
            assert folder is not None
            note = json.loads((folder / local_copy._MARK).read_text(encoding="utf-8"))
            note["at"] = 1000.0 + number
            (folder / local_copy._MARK).write_text(json.dumps(note, ensure_ascii=False), encoding="utf-8")
            folders.append(folder)

        local_copy.trim_cache()

        assert not folders[0].exists(), "третья непоказанная копия лежит сверх того, что ждёт комната"
        assert all(folder.exists() for folder in folders[1:]), "самые свежие свои копии пропали"

    def test_leaving_a_room_keeps_what_was_watched(self, tmp_path, settings, monkeypatch):
        """Обратная половина уборки при выходе: досмотренное остаётся копией.

        Тот же ролик включают снова чаще, чем кажется, — уходят только свои
        непоказанные, которые эта комната уже не включит.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        watched = make_copy_on_disk(tmp_path, "https://youtu.be/досмотрели")

        local_copy.drop_unshown()

        assert watched.exists(), "выход из комнаты стёр досмотренную копию"

    def test_the_own_clip_stops_being_protected_once_the_room_has_shown_it(
        self, tmp_path, settings, monkeypatch
    ):
        """Свой ролик защищён от бюджета только до показа, дальше — обычная копия."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        prepared = tmp_path / "готово" / "Серия.mp4"
        prepared.parent.mkdir()
        prepared.write_bytes(b"x" * 7000)
        url = "https://example.com/media/ACDEFG/abc123/episode.mp4"
        folder = local_copy.keep_as_copy(url, prepared, "Серия", ours=True)
        assert folder is not None

        found = local_copy.find_copy(url)
        assert found is not None and not found.shown
        local_copy.touch_copy(found)
        local_copy.trim_cache(budget=6000)

        assert not folder.exists(), "показанный свой ролик держится сверх бюджета вечно"

    def test_a_copy_in_use_is_never_evicted(self, tmp_path, settings, monkeypatch):
        """Уборка не должна забрать то, что вот-вот покажут."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        playing = make_copy_on_disk(tmp_path, "https://youtu.be/идёт")
        lease = local_copy._FolderLease(playing)
        try:
            local_copy.trim_cache(keep=0)
            assert playing.exists()
        finally:
            lease.close()

    def test_leftovers_without_a_note_are_swept(self, tmp_path, settings, monkeypatch):
        """Каталог без описи — остаток неудачной загрузки, а не копия."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        junk = local_copy.new_copy_dir()
        junk.mkdir(parents=True)
        (junk / "кусок.part").write_bytes(b"x" * 1024)

        local_copy.trim_cache()

        assert not junk.exists()

    def test_cancel_before_start_leaves_nothing_behind(self, tmp_path, settings, monkeypatch, qtbot):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        monkeypatch.setattr(copy._pool, "start", lambda _task: None)
        monkeypatch.setattr(copy._pool, "tryTake", lambda _task: True)

        copy.fetch("https://youtu.be/abc")
        folder = copy._folder
        assert folder is not None
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "часть.part").write_bytes(b"x")

        copy.cancel()

        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert not folder.exists()
        assert not copy.busy

    @pytest.mark.skipif(sys.platform != "win32", reason="удержание файла — про Windows")
    def test_busy_folder_is_swept_on_the_next_attempt(self, tmp_path, settings, monkeypatch, qtbot):
        """Windows не даёт удалить файл, пока его держит проигрыватель.

        Такой каталог нельзя терять: без повторной попытки за вечер в
        комнате на диске скопились бы все просмотренные ролики.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        folder = local_copy.new_copy_dir()
        folder.mkdir(parents=True)
        file = folder / "Фильм.mp4"
        file.write_bytes(b"video")
        copy._folder = folder

        with file.open("rb"):
            copy.release()          # файл занят «плеером» — удалить нельзя
            qtbot.waitUntil(lambda: copy._cleanup_jobs.idle, timeout=3000)
            assert file.exists()

        copy.release()              # плеер отпустил файл

        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert not folder.exists()


class TestAlreadyDownloaded:
    """Ролик, который уже лежит на диске, качать второй раз незачем.

    Это не про экономию трафика, а про ожидание: в комнате повтор ролика
    означал, что все снова сидят перед пустым экраном минуты, хотя файл
    лежит рядом.
    """

    def start_of(self, copy, monkeypatch) -> list[object]:
        started: list[object] = []

        def native_attempt(task, *_args):
            started.append(task)
            task._signals.failed.emit("controlled native downloader boundary")
            return True

        # Cache lookup shares the real pool. Observe network admission rather
        # than preventing that pool from validating the cache at all.
        monkeypatch.setattr(local_copy._FetchTask, "_attempt", native_attempt)
        return started

    def test_the_same_clip_is_not_downloaded_twice(self, tmp_path, settings, monkeypatch, qtbot):
        """Ключевое требование: готовая копия отдаётся сразу и без сети."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        make_copy_on_disk(tmp_path, "https://youtu.be/abc", title="Серия")
        copy = local_copy.LocalCopy(settings)
        started = self.start_of(copy, monkeypatch)
        heard: list[tuple[str, str]] = []
        copy.ready.connect(lambda path, title: heard.append((path, title)))

        copy.fetch("https://youtu.be/abc")
        qtbot.waitUntil(lambda: bool(heard), timeout=3000)

        assert started == [], "начата загрузка того, что уже скачано"
        assert len(heard) == 1
        assert heard[0][0].endswith("Серия.mp4")
        assert heard[0][1] == "Серия"

    def test_the_answer_comes_after_the_caller_finished(self, tmp_path, settings, monkeypatch, qtbot):
        """Ответ уходит следующим кругом, а не из самого fetch.

        Вызывающий ещё внутри своего «начинаю загрузку»: комната сразу
        после fetch докладывает «качаю», и мгновенное «готов» она бы
        перебила своим же докладом.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        make_copy_on_disk(tmp_path, "https://youtu.be/abc")
        copy = local_copy.LocalCopy(settings)
        self.start_of(copy, monkeypatch)
        heard: list[str] = []
        copy.ready.connect(lambda path, _title: heard.append(path))

        copy.fetch("https://youtu.be/abc")

        assert heard == [], "«готов» пришло прямо из fetch"
        qtbot.waitUntil(lambda: bool(heard), timeout=3000)

    def test_the_link_may_look_different(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: та же запись под другой ссылкой — та же копия.

        Комната раздаёт короткую ссылку, а в «Плеер» человек вставляет
        полную из адресной строки. Ролик один и тот же.
        """
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        make_copy_on_disk(tmp_path, "https://www.youtube.com/watch?v=abc&t=30")

        assert local_copy.find_copy("https://youtu.be/abc") is not None

    def test_an_empty_file_is_not_a_copy(self, tmp_path, settings, monkeypatch, qtbot):
        """Ноль байт — это не ролик, а след упавшей загрузки."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        make_copy_on_disk(tmp_path, "https://youtu.be/abc", size=0)
        copy = local_copy.LocalCopy(settings)
        started = self.start_of(copy, monkeypatch)

        copy.fetch("https://youtu.be/abc")

        qtbot.waitUntil(lambda: bool(started), timeout=3000)
        assert local_copy.find_copy("https://youtu.be/abc") is None
        assert started, "пустой файл сошёл за готовую копию"

    def test_a_vanished_file_is_not_a_copy(self, tmp_path, settings, monkeypatch):
        """Опись осталась, файл убрали — копии нет."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        folder = make_copy_on_disk(tmp_path, "https://youtu.be/abc")
        (folder / "Фильм.mp4").unlink()

        assert local_copy.find_copy("https://youtu.be/abc") is None

    def test_the_copy_being_shown_is_marked_as_busy(self, tmp_path, settings, monkeypatch, qtbot):
        """Взятую копию вытеснение не тронет."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        folder = make_copy_on_disk(tmp_path, "https://youtu.be/abc")
        copy = local_copy.LocalCopy(settings)
        self.start_of(copy, monkeypatch)

        copy.fetch("https://youtu.be/abc")

        qtbot.waitUntil(lambda: bool(copy.path), timeout=3000)
        assert folder in local_copy._IN_USE
        local_copy.trim_cache(keep=0)
        assert folder.exists()


class TestCancellation:
    """Отмена — не ошибка, даже когда yt-dlp завернул её в свою."""

    def make_task(self, folder: Path, settings, cancelled: threading.Event):
        signals = local_copy._FetchSignals()
        task = local_copy._FetchTask(
            "https://youtu.be/abc", folder, settings, None, signals, cancelled,
        )
        return task, signals

    def test_wrapped_cancellation_stays_silent(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: смена ролика на полпути не показывает ошибку."""
        cancelled = threading.Event()
        cancelled.set()
        task, signals = self.make_task(tmp_path / "aaaa", settings, cancelled)
        said: list[str] = []
        signals.failed.connect(said.append)

        def wrapped_by_ytdlp(*_args, **_kwargs):
            raise RuntimeError("оборвано хуком")

        monkeypatch.setattr(local_copy.ytdlp_cli, "base_arguments", wrapped_by_ytdlp)

        task.run()

        assert said == []
        assert not (tmp_path / "aaaa").exists()

    def test_real_failure_still_reports_words(self, tmp_path, settings, monkeypatch):
        task, signals = self.make_task(tmp_path / "bbbb", settings, threading.Event())
        said: list[str] = []
        signals.failed.connect(said.append)

        def broken(*_args, **_kwargs):
            raise RuntimeError("сеть пропала")

        monkeypatch.setattr(local_copy.ytdlp_cli, "base_arguments", broken)

        task.run()

        assert len(said) == 1 and said[0]


class TestLateSignals:
    """Очередь сигналов не очищается отменой.

    Рабочий поток мог отправить «готово» за мгновение до отмены — такой
    сигнал не должен открыть удалённый файл или стереть каталог новой
    загрузки.
    """

    def test_ready_from_an_abandoned_download_is_ignored(self, settings):
        copy = local_copy.LocalCopy(settings)
        abandoned = local_copy._FetchSignals(copy)
        abandoned.ready.connect(copy._on_ready)
        copy._signals = local_copy._FetchSignals(copy)  # уже идёт новая загрузка
        heard: list[tuple[str, str]] = []
        copy.ready.connect(lambda path, title: heard.append((path, title)))

        abandoned.ready.emit("C:/устаревший.mp4", "Старый")

        assert copy.path == ""
        assert heard == []

    def test_failed_from_an_abandoned_download_keeps_the_new_folder(
        self, tmp_path, settings, monkeypatch
    ):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        abandoned = local_copy._FetchSignals(copy)
        abandoned.failed.connect(copy._on_failed)
        copy._signals = local_copy._FetchSignals(copy)
        folder = tmp_path / "новая"
        folder.mkdir()
        copy._folder = folder

        abandoned.failed.emit("Сеть недоступна")

        assert folder.exists()

    def test_finished_worker_releases_its_signal_object(self, settings):
        """Смена роликов не копит дочерние QObject до закрытия окна."""
        copy = local_copy.LocalCopy(settings)
        signals = local_copy._FetchSignals(copy)
        signals.finished.connect(copy._on_task_finished)
        copy._signals = signals

        signals.finished.emit()
        application = QCoreApplication.instance()
        assert application is not None
        application.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

        assert signals not in copy.findChildren(local_copy._FetchSignals)
        assert copy._signals is None


class TestFailure:
    def test_failure_reports_words_and_cleans_the_folder(self, tmp_path, settings, monkeypatch, qtbot):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        folder = local_copy.new_copy_dir()
        folder.mkdir()
        (folder / "кусок.part").write_bytes(b"x")
        copy._folder = folder
        said: list[str] = []
        copy.failed.connect(said.append)

        copy._on_failed("Сеть недоступна")

        assert said == ["Сеть недоступна"]
        qtbot.waitUntil(lambda: not folder.exists(), timeout=3000)
        assert not folder.exists()

    def test_ready_keeps_the_file_and_tells_the_path(self, tmp_path, settings, monkeypatch):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        copy = local_copy.LocalCopy(settings)
        folder = tmp_path / "ffff"
        folder.mkdir()
        file = folder / "Фильм.mp4"
        file.write_bytes(b"video")
        copy._folder = folder
        seen: list[tuple[str, str]] = []
        copy.ready.connect(lambda path, title: seen.append((path, title)))

        copy._on_ready(str(file), "Фильм")

        assert seen == [(str(file), "Фильм")]
        assert file.exists()
        assert copy.path == str(file)


class TestPickingTheResult:
    """После склейки дорожек путь из yt-dlp может устареть."""

    def make_task(self, folder: Path, settings) -> local_copy._FetchTask:
        import threading

        return local_copy._FetchTask(
            "https://youtu.be/abc", folder, settings, None,
            local_copy._FetchSignals(), threading.Event(),
        )

    def test_ytdlp_names_the_file_itself(self, tmp_path, settings):
        """Ключевое требование: путь берём у yt-dlp, а не угадываем.

        Она пишет его уже после перемещения готового ролика — когда
        расширение окончательное. Догадка по каталогу ошибалась бы на
        файлах-обломках склейки.
        """
        folder = tmp_path / "gggg"
        folder.mkdir()
        (folder / "Фильм.f137.mp4").write_bytes(b"v" * 1000)
        (folder / "Фильм.mp4").write_bytes(b"merged")
        said = folder / "куда-сохранено.txt"
        said.write_text(f"{folder / 'Фильм.mp4'}\nФильм года\n", encoding="utf-8")
        task = self.make_task(folder, settings)

        found, title = task._finished_file()

        assert found is not None and found.name == "Фильм.mp4"
        assert title == "Фильм года"

    def test_biggest_file_wins_when_nothing_was_said(self, tmp_path, settings):
        """Не сказала — берём самый большой файл своего же каталога."""
        folder = tmp_path / "gggg2"
        folder.mkdir()
        (folder / "Фильм.f137.mp4").write_bytes(b"v" * 10)
        (folder / "Фильм.f140.m4a").write_bytes(b"a" * 5)
        (folder / "Фильм.mp4").write_bytes(b"merged" * 100)
        task = self.make_task(folder, settings)

        found, title = task._finished_file()

        assert found is not None and found.name == "Фильм.mp4"
        assert title == ""

    def test_the_note_itself_is_never_the_result(self, tmp_path, settings):
        """Ключевое требование: записка о пути не станет роликом.

        Она лежит в том же каталоге, и на пустой попытке оказалась бы
        единственным файлом — комната раздала бы участникам текстовый файл.
        """
        folder = tmp_path / "iiii"
        folder.mkdir()
        said = folder / "куда-сохранено.txt"
        said.write_text("мусор", encoding="utf-8")
        task = self.make_task(folder, settings)

        found, _title = task._finished_file()

        assert found is None

    def test_empty_folder_gives_nothing(self, tmp_path, settings):
        folder = tmp_path / "hhhh"
        folder.mkdir()
        task = self.make_task(folder, settings)

        assert task._finished_file() == (None, "")


class TestTheOwnersFile:
    """Свой ролик владелец не качает с сервера обратно.

    Он его уже пережал и отдал — качать оттуда то же самое значит ждать
    дольше всех дважды. Но забирать себе можно только то, что мы сами и
    сделали: если серверу подошёл файл человека как есть, он лежит в его
    папке, и трогать его нельзя ни при каких обстоятельствах.
    """

    @pytest.fixture(autouse=True)
    def copies_here(self, tmp_path, monkeypatch):
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "копии")

    def test_our_own_temporary_file_moves_into_the_cache(self, tmp_path):
        prepared = tmp_path / "подготовка" / "готовое.mp4"
        prepared.parent.mkdir()
        prepared.write_bytes(b"video")

        folder = local_copy.keep_as_copy("https://s/media/1.mp4", prepared, "Фильм")

        assert folder is not None
        assert not prepared.exists(), "временный файл остался лежать вторым экземпляром"
        found = local_copy.find_copy("https://s/media/1.mp4")
        assert found is not None and found.file.read_bytes() == b"video"

    def test_the_file_of_the_person_stays_where_it_was(self, tmp_path):
        """Ключевое требование: фильм человека не уезжает из его папки."""
        film = tmp_path / "Фильмы" / "Отпуск.mp4"
        film.parent.mkdir()
        film.write_bytes(b"video")

        folder = local_copy.keep_as_copy(
            "https://s/media/2.mp4", film, "Отпуск", ours=False
        )

        assert folder is not None
        assert film.is_file(), "файл человека унесли в кеш"
        found = local_copy.find_copy("https://s/media/2.mp4")
        assert found is not None and found.file == film

    def test_evicting_such_a_copy_does_not_touch_the_film(self, tmp_path):
        """Кеш вытесняет свои копии. Чужой файл он вправе только забыть."""
        film = tmp_path / "Фильмы" / "Отпуск.mp4"
        film.parent.mkdir()
        film.write_bytes(b"video")
        local_copy.keep_as_copy(
            "https://s/media/2.mp4", film, "Отпуск", ours=False
        )

        local_copy.trim_cache(keep=0)

        assert film.is_file(), "уборка кеша удалила фильм пользователя"
        assert local_copy.find_copy("https://s/media/2.mp4") is None


class TestTakingItStraightFromTheServer:
    """Личное видео с сервера комнаты идёт мимо yt-dlp.

    Подсунуть ему свой корневой сертификат нечем: он берёт связку certifi
    и другого пути не знает. С самоподписанным сервером это всегда
    кончалось `CERTIFICATE_VERIFY_FAILED`, а человек читал «нет соединения
    с сервером» — про сертификат там не было ни слова.
    """

    def task_for(self, url: str, folder: Path, settings, pin: str):
        return local_copy._FetchTask(
            url, folder, settings, None,
            local_copy._FetchSignals(), threading.Event(), pin,
        )

    def test_a_pinned_clip_is_taken_directly(
        self, tmp_path, settings, monkeypatch, fake_fragmented
    ):
        """Ключевое требование: с отпечатком качаем сами, без yt-dlp."""
        monkeypatch.setattr(
            local_copy.ytdlp_cli, "run_download",
            lambda *_args, **_rest: pytest.fail("пошли через yt-dlp"),
        )
        folder = tmp_path / "копия"
        task = self.task_for("https://сервер:8443/media/1.mp4", folder, settings, "sha256:" + "ab" * 32)
        complete: list[tuple[str, str]] = []
        task._signals.complete.connect(lambda path, title: complete.append((path, title)))
        forgotten_at_finish: list[bool] = []
        task._signals.finished.connect(
            lambda: forgotten_at_finish.append(fake_fragmented.instances[0].listeners_forgotten)
        )

        task.run()
        QCoreApplication.instance().processEvents()

        assert [(item.url, item.fingerprint) for item in fake_fragmented.instances] == [
            ("https://сервер:8443/media/1.mp4", "sha256:" + "ab" * 32)
        ]
        assert complete and complete[0][0].endswith("1.mp4")
        media = fake_fragmented.instances[0]
        assert media.listeners_forgotten
        assert media.on_map is None and media.on_playable is None
        assert media.on_stall is None
        assert forgotten_at_finish == [True]

    def test_failed_pinned_clip_detaches_before_worker_finished(
        self, tmp_path, settings, fake_fragmented,
    ):
        def offline(_media):
            raise OSError("offline")

        fake_fragmented.wait_hook = offline
        task = self.task_for(
            "https://server.test/media/1.mp4", tmp_path / "copy", settings, "",
        )
        finished = []
        task._signals.finished.connect(
            lambda: finished.append(fake_fragmented.instances[0].listeners_forgotten)
        )

        task.run()

        media = fake_fragmented.instances[0]
        assert media.closed
        assert media.listeners_forgotten
        assert finished == [True]

    def test_such_a_copy_is_found_next_time(
        self, tmp_path, settings, monkeypatch, fake_fragmented
    ):
        """Опись пишется и здесь: второй раз качать тот же файл незачем."""
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path)
        folder = local_copy.new_copy_dir()
        task = self.task_for("https://сервер:8443/media/1.mp4", folder, settings, "sha256:" + "ab" * 32)

        task.run()

        assert local_copy.find_copy(
            "https://сервер:8443/media/1.mp4") is not None

    def test_a_refusal_is_told_in_words(
        self, tmp_path, settings, fake_fragmented
    ):
        from mediadl.downloader.exceptions import ErrorCode

        fake_fragmented.init_error = DownloadError(
            ErrorCode.SERVER_CERTIFICATE, "отпечаток не тот"
        )
        folder = tmp_path / "копия"
        task = self.task_for("https://сервер:8443/media/1.mp4", folder, settings, "sha256:" + "ab" * 32)
        said: list[str] = []
        task._signals.failed.connect(said.append)

        task.run()
        QCoreApplication.instance().processEvents()

        assert said and "Сертификат сервера" in said[0]
        assert not folder.exists(), "каталог неудачной загрузки остался"


class TestTheRoomKnowsAboutFfmpeg:
    """Ролик комнаты качается с FFmpeg — иначе дорожки не склеить.

    Так и вышло у гостей: `bestvideo+bestaudio` требует склейки, а
    yt-dlp отвечал «ffmpeg is not installed» и бросал загрузку. Ролик с
    YouTube участник получить не мог вовсе.
    """

    def test_the_bundled_ffmpeg_reaches_ytdlp(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: в команде комнаты есть путь к FFmpeg.

        Без него yt-dlp отказывается склеивать видео со звуком, и ролик у
        участника не скачивается вовсе — а FFmpeg при этом лежит в
        комплекте и найден при запуске.
        """
        monkeypatch.setattr(
            "mediadl.utils.paths.find_binary",
            lambda _name, _override=None: tmp_path / "ffmpeg" / "ffmpeg.exe",
        )
        seen: list[list[str]] = []

        def fake_download(arguments, **_rest):
            seen.append(list(arguments))
            raise RuntimeError("дальше не идём: команда уже собрана")

        monkeypatch.setattr(local_copy.ytdlp_cli, "run_download", fake_download)
        task = local_copy._FetchTask(
            "https://youtu.be/abc", tmp_path / "копия", settings, None,
            local_copy._FetchSignals(), threading.Event(),
        )

        task.run()

        assert seen, "yt-dlp не звали"
        command = seen[0]
        assert "--ffmpeg-location" in command
        assert command[command.index("--ffmpeg-location") + 1] == str(tmp_path / "ffmpeg")


class TestTheSiteChapters:
    def test_a_link_copy_keeps_the_site_chapters(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: главы сайта попадают в скачанный файл.

        Лента берёт главы только из файла. Без ключа yt-dlp главы YouTube
        из описания в файл не кладёт, и у ролика с главами лента была бы
        пустой.
        """
        import threading

        asked: list[list[str]] = []

        def run_download(arguments, **_kwargs):
            asked.append(list(arguments))
            from mediadl.downloader.ytdlp_cli import Finished

            return Finished(0, "", "")

        monkeypatch.setattr(local_copy.ytdlp_cli, "run_download", run_download)
        monkeypatch.setattr(local_copy.ytdlp_cli, "base_arguments", lambda *_a, **_k: [])
        task = local_copy._FetchTask(
            "https://youtu.be/abc", tmp_path / "копия", settings, None,
            local_copy._FetchSignals(), threading.Event(),
        )

        task._attempt("best", 1, 1)

        assert asked and "--embed-chapters" in asked[0]


class TestTheRoomClipSurvivesABreak:
    """Ролик с сервера комнаты докачивается, а не начинается заново.

    За вечер у человека на трёх мегабитах фильм начинался с нуля семь раз:
    связь рвалась, скачанное стиралось, а повторять было некому — только
    кнопкой, и снова с нуля.
    """

    URL = "https://сервер:8443/media/комната/фильм.mp4"

    def task(self, folder: Path, settings, pin: str | None = "") -> local_copy._FetchTask:
        return local_copy._FetchTask(
            self.URL, folder, settings, None,
            local_copy._FetchSignals(), threading.Event(), pin,
        )

    def test_fragmented_worker_publishes_complete_copy(
        self, tmp_path, settings, fake_fragmented
    ):
        """Задача ведёт загрузку фрагментами; повторы — дело планировщика."""
        target = tmp_path / "копия"
        task = self.task(target, settings)
        complete: list[str] = []
        task._signals.complete.connect(lambda path, _title: complete.append(path))

        task.run()
        QCoreApplication.instance().processEvents()

        assert len(fake_fragmented.instances) == 1
        assert fake_fragmented.instances[0].folder == local_copy.partial_dir(self.URL)
        assert complete == [str(target / "фильм.mp4")]
        assert local_copy.read_copy(target) is not None

    def test_the_finished_clip_leaves_no_empty_partial_folder(
        self, tmp_path, settings, fake_fragmented
    ):
        """Готовый ролик не оставляет пустой каталог докачки до следующего запуска."""
        task = self.task(tmp_path / "копия", settings)

        task.run()
        QCoreApplication.instance().processEvents()

        assert (tmp_path / "копия" / "фильм.mp4").exists()
        assert not local_copy.partial_dir(self.URL).exists()

    def test_fragments_of_a_clip_gone_from_the_server_are_not_promised(
        self, tmp_path, settings, fake_fragmented
    ):
        """Ролика на сервере больше нет — фрагменты убираются, «продолжит» не обещаем.

        Повтор получит другой файл, и карта прежнего всё равно сбросится:
        обещание «продолжит с того же места» было бы неправдой.
        """
        from mediadl.downloader.exceptions import ErrorCode

        def gone(_media):
            raise DownloadError(ErrorCode.ROOM_CLIP_GONE, "другой файл")

        fake_fragmented.wait_hook = gone
        task = self.task(tmp_path / "копия", settings)
        said: list[str] = []
        task._signals.failed.connect(said.append)

        task.run()
        QCoreApplication.instance().processEvents()

        assert said and local_copy.KEPT_PARTIAL not in said[0]
        assert not local_copy.partial_dir(self.URL).exists()

    def test_saved_fragments_are_promised_to_a_retry(self, tmp_path, settings, fake_fragmented):
        """Ключевое требование: сохранённые фрагменты человеку обещаны — и только они."""
        from mediadl.downloader.exceptions import ErrorCode

        def broken(_media):
            raise DownloadError(ErrorCode.NO_SPACE, "диск полон")

        fake_fragmented.wait_hook = broken
        said: list[str] = []
        fake_fragmented.saved = 0
        task = self.task(tmp_path / "копия", settings)
        task._signals.failed.connect(said.append)
        task.run()
        fake_fragmented.saved = 4 * 1024 * 1024
        task = self.task(tmp_path / "копия-2", settings)
        task._signals.failed.connect(said.append)
        task.run()
        QCoreApplication.instance().processEvents()

        assert len(said) == 2
        assert local_copy.KEPT_PARTIAL not in said[0], "на диске ничего, а обещано продолжение"
        assert local_copy.KEPT_PARTIAL in said[1], "фрагменты сохранены, а человек о них не узнал"

    def test_a_server_with_a_usual_certificate_is_also_taken_directly(
        self, tmp_path, settings, monkeypatch, fake_fragmented
    ):
        """Пустой отпечаток — тоже сервер комнаты: докачивать умеем только сами.

        Раньше такой ролик уходил к yt-dlp с `--no-continue`, и за nginx
        обрыв по-прежнему начинал его с нуля.
        """
        monkeypatch.setattr(
            local_copy.ytdlp_cli, "run_download",
            lambda *_args, **_rest: pytest.fail("пошли через yt-dlp"),
        )

        self.task(tmp_path / "копия", settings, pin="").run()

        assert [item.fingerprint for item in fake_fragmented.instances] == [""]

    def test_a_refusal_is_not_retried(self, tmp_path, settings, fake_fragmented):
        """Сервер не тот — повторять незачем, скачанное остаётся."""
        from mediadl.downloader.exceptions import ErrorCode

        fake_fragmented.init_error = DownloadError(
            ErrorCode.SERVER_CERTIFICATE, "отпечаток не тот"
        )
        task = self.task(tmp_path / "копия", settings)
        said: list[str] = []
        task._signals.failed.connect(said.append)

        task.run()
        QCoreApplication.instance().processEvents()

        assert len(fake_fragmented.instances) == 1
        assert said and local_copy.KEPT_PARTIAL not in said[0]

    def test_giving_up_the_clip_during_a_pause_says_nothing(
        self, tmp_path, settings, fake_fragmented
    ):
        """Отказались от ролика, пока ждали связь, — это не ошибка."""
        task = self.task(tmp_path / "копия", settings)

        def stop_during_wait(_media):
            task._cancelled.set()
            raise pinned_http.Stopped

        fake_fragmented.wait_hook = stop_during_wait
        said: list[str] = []
        task._signals.failed.connect(said.append)

        task.run()
        QCoreApplication.instance().processEvents()

        assert said == []


class TestWhatIsLeftOfUnfinishedClips:
    """Недокачанное живёт между запусками, но не копится."""

    def make(self, url: str, size: int = 10) -> Path:
        folder = local_copy.partial_dir(url)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "фильм.mp4.part").write_bytes(b"x" * size)
        return folder

    def test_the_current_and_the_latest_other_stay(self):
        """Ключевое требование: решает порядок обращения, а не возраст."""
        import os
        import time

        oldest = self.make("https://s/media/1.mp4")
        older = self.make("https://s/media/2.mp4")
        latest = self.make("https://s/media/3.mp4")
        current = self.make("https://s/media/4.mp4")
        now = time.time()
        for age, folder in ((300, oldest), (200, older), (100, latest), (400, current)):
            for item in folder.iterdir():
                os.utime(item, (now - age, now - age))

        removed = local_copy.trim_partials("https://s/media/4.mp4")

        assert removed == 2
        assert current.exists() and latest.exists()
        assert not older.exists() and not oldest.exists()

    def test_the_room_that_dropped_the_clip_drops_its_bytes(self):
        folder = self.make("https://s/media/1.mp4")

        local_copy.forget_partial("https://s/media/1.mp4")

        assert not folder.exists()

    def test_final_cancel_waits_until_the_worker_closes_the_part(
        self, tmp_path, settings, monkeypatch, fake_fragmented
    ):
        """На Windows открытый ``.part`` удаляет сам worker после выхода."""
        url = "https://s/media/active.mp4"
        monkeypatch.setattr(local_copy, "partials_root", lambda: tmp_path / "parts")
        monkeypatch.setattr(local_copy, "copies_root", lambda: tmp_path / "copies")
        started = threading.Event()

        def block_until_cancelled(media):
            started.set()
            while not media.stopped():
                threading.Event().wait(0.01)
            raise pinned_http.Stopped

        fake_fragmented.wait_hook = block_until_cancelled
        copy = local_copy.LocalCopy(settings)
        copy.fetch(url, pin="")
        assert started.wait(2), "worker не начал запись"

        copy.cancel(discard_partial=True)

        assert copy._pool.waitForDone(5_000)
        QCoreApplication.instance().processEvents()
        assert not local_copy.partial_dir(url).exists()
        copy.release()

    def test_the_sweep_of_old_copies_keeps_unfinished_clips(self):
        """Уборка при запуске стирает копии прошлых процессов, но не недокачанное."""
        folder = self.make("https://s/media/1.mp4")

        local_copy.sweep_orphans()

        assert folder.exists()

    def test_a_room_fetch_keeps_room_for_the_new_clip(self, settings, monkeypatch, qtbot, fake_fragmented):
        """Новый ролик комнаты убирает лишнее недокачанное."""
        stale = [self.make(f"https://s/media/{number}.mp4") for number in range(3)]
        copy = local_copy.LocalCopy(settings)

        copy.fetch("https://s/media/новый.mp4", pin="")

        qtbot.waitUntil(lambda: bool(fake_fragmented.instances), timeout=3000)
        assert fake_fragmented.instances, "загрузка не началась"
        assert sum(folder.exists() for folder in stale) == local_copy._PARTIALS - 1
