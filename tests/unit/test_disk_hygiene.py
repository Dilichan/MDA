"""Мусор на диске пользователя: его быть не должно.

Приложение пишет во временный каталог из семи мест: задачи загрузки,
копии роликов для просмотра, заготовки личного видео, cookies процесса
проигрывателя, части конвертера, кеш превью и обновления компонентов.
Каждое умеет убирать за собой — но проверялось это по одному, и общей
картины не было ни у кого.

Здесь она есть. Тесты идут от списка производителей: заводится новый
каталог во временном — сюда добавляется строка, иначе `test_every_producer_is_covered`
падает. Так список не разъедется с кодом молча.

Отдельно проверяется главное свойство: **после сценария временный каталог
возвращается к тому виду, что был до него.** Не «стало меньше», а ровно
столько же — иначе за месяц у пользователя набирается десяток гигабайт, и
заметит он это, когда кончится место.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

from mediadl.utils import paths
from tests.integration.test_windows_atomic_job import selected_sources as selected_sources
from tests.integration.test_windows_media_sandbox import media as media
from tests.integration.test_windows_media_sandbox import pilot as pilot
from tests.integration.test_windows_profile_lifecycle import profile_case as profile_case


def tree(root: Path) -> set[str]:
    """Файлы внутри, относительными путями.

    Считаются именно файлы: место занимают они. Пустой каталог с
    постоянным именем — не мусор, а домашняя папка производителя
    (`просмотр`, `thumbnails`), которая заводится один раз и живёт всегда.
    А вот каталог на каждый запуск с именем вида `<pid>-<uuid>` обязан
    исчезнуть — за него отвечает `test_no_per_run_directories_survive`.
    """
    if not root.exists():
        return set()
    return {str(item.relative_to(root)) for item in root.rglob("*") if item.is_file()}


def per_run_directories(root: Path) -> set[str]:
    """Каталоги, которые заводятся на запуск или на задачу.

    Постоянные домашние папки отсеиваются по списку: всё остальное внутри
    временного каталога живёт ровно столько, сколько работа, которая его
    создала.
    """
    if not root.exists():
        return set()
    permanent = {"просмотр"}
    return {
        item.name for item in root.iterdir()
        if item.is_dir() and item.name not in permanent
    }


def size_of(root: Path) -> int:
    return sum(item.stat().st_size for item in root.rglob("*") if item.is_file())


@pytest.fixture
def temp_root(tmp_path: Path) -> Path:
    root = paths.temp_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


class TestEveryProducerCleansUpAfterItself:
    """Штатный сценарий: поработали — не осталось ничего."""

    def test_download_task_directory_disappears(self, temp_root):
        """Каталог задачи живёт ровно столько, сколько сама задача."""
        from mediadl.services.cleanup import cleanup_task, prepare_task_dir

        before = tree(temp_root)
        directory = prepare_task_dir("задача-1")
        (directory / "media.mp4.part").write_bytes(b"x" * 4096)
        assert tree(temp_root) != before

        cleanup_task("задача-1")

        assert tree(temp_root) == before

    def test_watch_copy_disappears(self, temp_root):
        """Скачанный для просмотра ролик — самый крупный мусор из всех.

        Гигабайт за вечер в комнате: их пять, и каждый качает свою копию.
        Смену ролика копия переживает намеренно — тот же ролик включают
        заново, — а вот закрытие приложения не переживает никогда.
        """
        from mediadl.watch import local_copy

        before = tree(temp_root)
        folder = local_copy.new_copy_dir()
        folder.mkdir(parents=True)
        (folder / "ролик.mp4").write_bytes(b"x" * 8192)

        # Так их убирает сам LocalCopy, когда приложение закрывается.
        local_copy.trim_cache(keep=0)

        assert tree(temp_root) == before, "на диске остались файлы"
        assert size_of(temp_root) == 0, "временный каталог занимает место"
        assert not per_run_directories(temp_root), "остались каталоги отработавших задач"

    def test_personal_video_leftovers_are_swept_at_startup(self, temp_root):
        """Пережатый ролик весит до гигабайта и не возобновляется."""
        from mediadl.watch.personal_video import UPLOAD_DIR_PREFIX, sweep_upload_leftovers

        before = tree(temp_root)
        stale = temp_root / f"{UPLOAD_DIR_PREFIX}{os.getpid() + 1}-abc"
        stale.mkdir(parents=True)
        (stale / "готовое.mp4").write_bytes(b"x" * 8192)

        assert sweep_upload_leftovers() == 1
        assert tree(temp_root) == before

    @pytest.mark.skipif(sys.platform != "win32", reason="native Windows exact-output/profile owner")
    def test_native_output_retirement_then_prepare_cancel_preserves_foreign_files(
        self, profile_case, media, temp_root, qtbot,
    ):
        """The sandbox owns the grant; preparation owns removal of staged bytes.

        Neither owner may sweep an unrelated file. Real native profile/handle
        cleanup is required here, rather than accepting a producer name alone.
        """
        from mediadl.watch.personal_video import _PrepareWorker

        case = profile_case
        foreign = temp_root / "unrelated-user-file.mp4"
        foreign.write_bytes(b"foreign media canary")
        before = tree(temp_root), case.pilot.native.dacl(foreign), media.read_bytes()
        worker = _PrepareWorker(media, 8 * 1024 * 1024, None, None)
        worker.temp_dir.mkdir()
        terminated, errors = [], []
        worker.signals.terminated.connect(lambda: terminated.append(True))
        worker.signals.failed.connect(errors.append)

        # The reusable fixture registered native cleanup before this allocation.
        with case.candidate._ProfileLease(case.candidate._Windows()) as lease:
            lease.prepare_output(worker.output)
            worker.output.write_bytes(b"unfinished native staging output")
            assert case.records() and worker.output.is_file()
        assert not case.records()
        assert all(not item.exists() for item in case.profile_directories.values())
        # Exercise the actual preparation owner's cancelled terminal cleanup.
        worker.cancelled.set()
        worker.run()
        assert terminated == [True] and errors == []
        assert not worker.temp_dir.exists()
        assert (tree(temp_root), case.pilot.native.dacl(foreign), media.read_bytes()) == before
        assert foreign.read_bytes() == b"foreign media canary"

    def test_component_update_leftovers_are_swept_at_startup(self, temp_root):
        """Недокачанный архив компонента не переживает следующий запуск."""
        from mediadl.services import component_update

        before = tree(temp_root)
        stale = (
            component_update.work_root()
            / f"{component_update.UPDATE_DIR_PREFIX}{os.getpid() + 1}-deadbeef"
        )
        stale.mkdir(parents=True)
        (stale / "компонент.zip").write_bytes(b"x" * 8192)

        assert component_update.sweep_update_leftovers() >= 1
        assert tree(temp_root) == before
        assert not stale.exists()

    def test_abandoned_conversion_part_is_removed(self, tmp_path):
        """Часть от снятой конвертации лежит в папке пользователя, не в temp.

        Заглянуть туда приложение само не догадается — убираем при
        следующей конвертации в тот же каталог.
        """
        from mediadl.media.conversion_worker import sweep_abandoned_parts

        stale = tmp_path / ".0123456789ab.part.mp3"
        stale.write_bytes(b"x" * 1024)
        os.utime(stale, (time.time() - 7200, time.time() - 7200))

        assert sweep_abandoned_parts(tmp_path) == 1
        assert not stale.exists()

    def test_a_file_of_the_person_that_only_looks_alike_survives(self, tmp_path):
        """Ключевое требование: уборка в папке человека трогает только свои части.

        Под маску «.*.part.*» попадал любой старый файл вроде
        «.проект.part.1.docx» — уборка удаляла его, раз он старше часа.
        """
        from mediadl.media.conversion_worker import sweep_abandoned_parts

        theirs = tmp_path / ".проект.part.1.docx"
        theirs.write_bytes(b"x" * 1024)
        os.utime(theirs, (time.time() - 7200, time.time() - 7200))

        assert sweep_abandoned_parts(tmp_path) == 0
        assert theirs.exists()

    def test_a_part_being_written_right_now_survives(self, tmp_path):
        """Второй экземпляр пишет свою часть — отличить его от упавшего
        можно только по времени, поэтому свежие не трогаем."""
        from mediadl.media.conversion_worker import sweep_abandoned_parts

        fresh = tmp_path / ".0123456789ab.part.flac"
        fresh.write_bytes(b"x" * 1024)

        assert sweep_abandoned_parts(tmp_path) == 0
        assert fresh.exists()


class TestLeftoversFromAPreviousRun:
    """Приложение падает и его снимают — за это платит следующий запуск."""

    def test_startup_sweep_takes_someone_elses_copies(self, temp_root):
        from mediadl.watch import local_copy

        root = local_copy.copies_root()
        root.mkdir(parents=True, exist_ok=True)
        theirs = root / f"{os.getpid() + 1}-deadbeef"
        theirs.mkdir()
        (theirs / "фильм.mkv").write_bytes(b"x" * 16384)

        assert local_copy.sweep_orphans() >= 1
        assert not theirs.exists()

    def test_startup_sweep_never_touches_our_own(self, temp_root):
        """Ключевое требование: второй экземпляр не стирает наш фильм.

        Уборка идёт до первой строчки интерфейса, и цена ошибки — стёртый
        фильм у того, кто его прямо сейчас смотрит.
        """
        from mediadl.watch import local_copy

        mine = local_copy.new_copy_dir()
        mine.mkdir(parents=True)
        (mine / "смотрю.mp4").write_bytes(b"x" * 4096)

        local_copy.sweep_orphans()

        assert mine.exists(), "уборка забрала каталог собственного процесса"



class TestOneSweepForBothLeftovers:
    """Уборок было две, и написаны они были каждая своя.

    Копии роликов и заготовки личного видео убираются по одному правилу:
    чужое — то, в имени чего не наш номер процесса. Правило теперь одно —
    `cleanup.sweep_foreign`.
    """

    def test_it_keeps_what_belongs_to_this_process(self, tmp_path):
        from mediadl.services import cleanup

        root = tmp_path / "копии"
        root.mkdir()
        mine = root / cleanup.own_name()
        mine.mkdir()
        theirs = root / f"{os.getpid() + 1}-abc"
        theirs.mkdir()

        assert cleanup.sweep_foreign(root) == 1
        assert mine.exists()
        assert not theirs.exists()

    def test_a_prefix_protects_the_neighbours(self, tmp_path):
        """В общем temp рядом лежат части незавершённых загрузок."""
        from mediadl.services import cleanup

        root = tmp_path / "временное"
        root.mkdir()
        stranger = root / f"{os.getpid() + 1}-abc"
        stranger.mkdir()
        theirs = root / f"метка-{os.getpid() + 1}-abc"
        theirs.mkdir()

        assert cleanup.sweep_foreign(root, prefix="метка-") == 1
        assert stranger.exists(), "уборка забрала чужой каталог не своей приставки"
        assert not theirs.exists()

    def test_a_busy_directory_is_not_counted_as_removed(self, tmp_path):
        """Занятый каталог остаётся, и записывать его в убранные нельзя.

        Одна из двух уборок считала его убранным: `rmtree(ignore_errors)`
        молчит, а в журнал уходило «убрано 1». Настоящая причина —
        антивирус или ещё пишущий FFmpeg — из журнала пропадала.
        """
        from mediadl.services import cleanup

        root = tmp_path / "заготовки"
        root.mkdir()
        theirs = root / f"{os.getpid() + 1}-abc"
        theirs.mkdir()
        held = theirs / "занят.mkv"
        held.write_bytes(b"x" * 1024)

        with held.open("rb"):
            removed = cleanup.sweep_foreign(root)

        if theirs.exists():   # Windows не даёт удалить открытый файл
            assert removed == 0
        else:                 # на других системах каталог уходит честно
            assert removed == 1

    def test_neither_module_sweeps_by_hand(self):
        from mediadl.watch import local_copy, personal_video

        sweeps = {
            local_copy: "sweep_orphans",
            personal_video: "sweep_upload_leftovers",
        }
        for module, name in sweeps.items():
            source = Path(module.__file__).read_text(encoding="utf-8")
            start = source.index(f"def {name}(")
            body = source[start:source.index("\ndef ", start + 1)]

            assert "cleanup.sweep_foreign(" in body, name
            assert "iterdir()" not in body, name
            assert "getpid()" not in body, name


class TestClearingTheCache:
    """«Очистить кеш» освобождает место, но не роняет работу."""

    def test_busy_directories_survive(self, temp_root):
        """Пользователь просит освободить место, а не уронить загрузку."""
        from mediadl.services.cleanup import clear_all_caches

        busy = temp_root / "качается-прямо-сейчас"
        busy.mkdir()
        (busy / "media.part").write_bytes(b"x" * 4096)
        junk = temp_root / "давно-брошено"
        junk.mkdir()
        (junk / "мусор.tmp").write_bytes(b"x" * 4096)

        freed = clear_all_caches(keep=[busy.name])

        assert busy.exists(), "очистка забрала каталог идущей загрузки"
        assert not junk.exists()
        assert freed > 0

    def test_watch_copies_survive_the_cache_purge(self, temp_root):
        """Ролик, который прямо сейчас играет, — тоже во временном каталоге."""
        from mediadl.services.cleanup import clear_all_caches
        from mediadl.watch import local_copy

        playing = local_copy.new_copy_dir()
        playing.mkdir(parents=True)
        (playing / "идёт.mp4").write_bytes(b"x" * 4096)

        clear_all_caches(keep=[local_copy.copies_root().name])

        assert playing.exists()


class TestCopiesForTheRoom:
    """Вечер в комнате: ролик за роликом, и каждый весит до гигабайта.

    Копия теперь переживает смену ролика — тот же ролик включают заново
    чаще, чем кажется. Значит и следить надо за другим: не «исчезла ли она
    сразу», а «сколько их накопилось к концу вечера» и «осталось ли что-то
    после закрытия».
    """

    @pytest.fixture(autouse=True)
    def forget_used_folders(self):
        """Список занятых каталогов общий на процесс — между тестами он чужой."""
        from mediadl.watch import local_copy

        local_copy._IN_USE.clear()
        yield
        local_copy._IN_USE.clear()

    def watched(self, url: str, size: int = 65536) -> Path:
        """Ролик скачали и досмотрели: копия осталась готовой."""
        from mediadl.watch import local_copy

        folder = local_copy.new_copy_dir()
        folder.mkdir(parents=True)
        file = folder / "ролик.mp4"
        file.write_bytes(b"x" * size)
        local_copy.remember_copy(folder, file, url, "Ролик")
        return folder

    def copies(self) -> list[Path]:
        from mediadl.watch import local_copy

        root = local_copy.copies_root()
        return [item for item in root.iterdir() if item.is_dir()] if root.is_dir() else []

    def test_an_evening_of_clips_leaves_only_the_last_two(self, temp_root):
        """Ключевое требование: копии не копятся за вечер.

        Десять роликов — это до десяти гигабайт на чужом диске. Держим
        два: предыдущий и позапрошлый; дальше в жизни не возвращаются.
        """
        from mediadl.watch import local_copy

        for number in range(10):
            self.watched(f"https://example.com/{number}")
            local_copy.trim_cache()

        assert len(self.copies()) == local_copy._CACHE_COPIES
        assert size_of(temp_root) <= local_copy._CACHE_COPIES * 65536 + 4096

    def test_the_one_being_watched_is_never_swept(self, temp_root):
        """Уборка не должна забрать то, что показывают прямо сейчас."""
        from mediadl.watch import local_copy

        playing = self.watched("https://example.com/идёт")
        lease = local_copy._FolderLease(playing)
        try:
            for number in range(5):
                self.watched(f"https://example.com/{number}")
                local_copy.trim_cache()
            assert playing.exists()
        finally:
            lease.close()

    def test_a_failed_download_leaves_no_part(self, temp_root):
        """Недокачанный кусок весит сотни мегабайт и не пригодится никому."""
        from mediadl.watch import local_copy

        before = tree(temp_root)
        broken = local_copy.new_copy_dir()
        broken.mkdir(parents=True)
        (broken / "ролик.f299.mp4.part").write_bytes(b"x" * 65536)

        local_copy.trim_cache()

        assert tree(temp_root) == before
        assert not broken.exists()

    def test_closing_the_app_takes_them_all(self, temp_root):
        """Ключевое требование: копии живут до конца сеанса, а не до диска.

        «Про запас до следующего запуска» — это гигабайт в чужом временном
        каталоге на неделю вперёд. Запас нужен на вечер, а не на месяц.
        """
        from mediadl.watch import local_copy

        before = tree(temp_root)
        for number in range(10):
            self.watched(f"https://example.com/{number}")
            local_copy.trim_cache()
        assert size_of(temp_root) > 0

        local_copy.trim_cache(keep=0)

        assert tree(temp_root) == before, "копии пережили закрытие приложения"
        assert size_of(temp_root) == 0
        assert self.copies() == []


class TestNothingIsForgotten:
    """Список производителей обязан совпадать с кодом."""

    # Каждый, кто пишет во временный каталог. Заводите новый — добавьте сюда.
    PRODUCERS: ClassVar[dict[str, str]] = {
        "задачи загрузки": "mediadl.services.cleanup",
        "копии для просмотра": "mediadl.watch.local_copy",
        "заготовки личного видео": "mediadl.watch.personal_video",
        "обновления компонентов": "mediadl.services.component_update",
        "части конвертера": "mediadl.media.conversion_worker",
        # Копия cookies на один запуск yt-dlp: убирается после запуска, остаток
        # упавшего — при старте (test_private_cookies).
        "копии cookies для yt-dlp": "mediadl.downloader.ytdlp_cli",
        # Native grant/profile retirement plus the actual preparation cancel
        # owner are exercised above; adversarial crash/identity/READONLY paths
        # are covered by integration/test_windows_remux_sandbox.py.
        "защищённый выход перепаковки": "mediadl.utils.windows_media_sandbox",
    }

    def test_every_producer_is_covered(self):
        """Тест падает, если кто-то завёл новое место, не сказав об этом."""
        import importlib
        import pkgutil

        import mediadl

        writers: set[str] = set()
        for module in pkgutil.walk_packages(mediadl.__path__, "mediadl."):
            if ".ui." in module.name or module.name.endswith(".paths"):
                continue
            try:
                source = importlib.import_module(module.name).__file__
            except Exception:      # импорт части модулей требует Qt
                continue
            if not source:
                continue
            text = Path(source).read_text(encoding="utf-8", errors="replace")
            if "temp_root()" in text:
                writers.add(module.name)

        known = set(self.PRODUCERS.values()) | {"mediadl.downloader.download_worker"}
        unexpected = writers - known

        assert not unexpected, (
            f"во временный каталог пишут не перечисленные здесь: {sorted(unexpected)}. "
            "Добавьте их в PRODUCERS и напишите тест на уборку."
        )

    def test_temp_root_lives_inside_app_data(self):
        """Иначе уборка не найдёт своё, а «Очистить кеш» заберёт чужое."""
        assert paths.temp_root().is_relative_to(paths.app_data_dir())


class TestAFullCycleLeavesNothing:
    def test_download_watch_and_upload_leave_the_temp_as_it_was(self, temp_root):
        """Сводный сценарий: поработали всем сразу — стало как было.

        Именно этого недоставало: по отдельности каждый убирал за собой, а
        вместе за вечер набиралось непонятно сколько.
        """
        import shutil

        from mediadl.services.cleanup import cleanup_task, own_name, prepare_task_dir
        from mediadl.watch import local_copy
        from mediadl.watch.personal_video import UPLOAD_DIR_PREFIX

        before = tree(temp_root)
        assert size_of(temp_root) == 0

        task = prepare_task_dir("вечерняя-задача")
        (task / "видео.mp4").write_bytes(b"x" * 65536)

        copy = local_copy.new_copy_dir()
        copy.mkdir(parents=True)
        (copy / "ролик.mp4").write_bytes(b"x" * 65536)

        upload = temp_root / own_name(UPLOAD_DIR_PREFIX)
        upload.mkdir()
        (upload / "пережато.mp4").write_bytes(b"x" * 65536)

        assert size_of(temp_root) > 190_000

        # Как это происходит в жизни: задача завершилась, видео загружено,
        # проигрыватель закрыт, приложение закрылось и убрало свои копии.
        cleanup_task("вечерняя-задача")
        local_copy.trim_cache(keep=0)
        shutil.rmtree(upload)

        assert tree(temp_root) == before, "на диске остались файлы"
        assert size_of(temp_root) == 0, "временный каталог занимает место"
        assert not per_run_directories(temp_root), "остались каталоги отработавших задач"
