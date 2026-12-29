"""Что воркер загрузки оставляет после себя в нештатных случаях.

Проверяется не сам процесс скачивания, а решения вокруг него: что попадает
в папку пользователя, когда сохранение сорвалось, и что происходит с
задачей, отменённой на этапе преобразования. Всё это — про чужой диск,
поэтому проверяется придирчиво.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.downloader import download_worker
from mediadl.downloader.exceptions import DownloadError, ErrorCode, transcode_error


class TestPlacingTheResult:
    """Сохранение в папку пользователя — единственный видимый ему результат."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    def test_broken_copy_leaves_no_half_file_in_the_users_folder(
        self, tmp_path, settings, monkeypatch
    ):
        """Ключевое требование: обрезанный файл выглядит как целый ролик.

        Так заканчивалась вынутая посреди сохранения флешка: в папке
        оставался ролик на 700 МБ вместо 1,2 ГБ, и отличить его от целого
        пользователь не мог.
        """
        worker = self.make_worker(tmp_path, settings)
        from mediadl.utils.filename import ConflictPolicy

        worker.task.options.conflict_policy = ConflictPolicy.OVERWRITE
        source = tmp_path / "media.mp4"
        source.write_bytes(b"video")
        target = tmp_path / "Загрузки" / "Ролик.mp4"
        target.parent.mkdir()
        target.write_bytes(b"OLD COMPLETE VIDEO")
        original_replace = Path.replace

        def move_fails(first: Path, second: Path):
            if first == source:
                raise OSError("другой том")
            return original_replace(first, second)

        def copy_dies_midway(_source, target, *, cancellable):
            Path(target).write_bytes(b"vid")   # успела записаться половина
            raise OSError("устройство отключено")

        monkeypatch.setattr(Path, "replace", move_fails)
        monkeypatch.setattr(worker, "_copy_for_publish", copy_dies_midway)

        with pytest.raises(DownloadError) as failure:
            worker._place_file(source, "Ролик", "mp4")

        assert failure.value.code == ErrorCode.NO_WRITE_ACCESS
        assert target.read_bytes() == b"OLD COMPLETE VIDEO"
        assert not list(target.parent.glob("*.mda-part"))

    def test_full_disk_during_copy_is_named_as_such(self, tmp_path, settings, monkeypatch):
        """Иначе кончившееся место выглядело как «нет прав на запись»."""
        worker = self.make_worker(tmp_path, settings)
        source = tmp_path / "media.mp4"
        source.write_bytes(b"video")
        original_replace = Path.replace

        def move_fails(first: Path, second: Path):
            if first == source:
                raise OSError("нужен другой том")
            return original_replace(first, second)

        def copy_runs_out_of_space(*_args, **_kwargs):
            error = OSError("No space left on device")
            error.errno = 28
            raise error

        monkeypatch.setattr(Path, "replace", move_fails)
        monkeypatch.setattr(worker, "_copy_for_publish", copy_runs_out_of_space)

        with pytest.raises(DownloadError) as failure:
            worker._place_file(source, "Ролик", "mp4")

        assert failure.value.code == ErrorCode.NO_SPACE

    def test_failed_save_gives_the_name_back(self, tmp_path, settings):
        """Сохранение сорвалось — имя свободно: «Повторить» кладёт ролик под ним, а не «(1)»."""
        worker = self.make_worker(tmp_path, settings)
        source = tmp_path / "media.mp4"
        source.write_bytes(b"video")

        def publish_fails(_source: Path, _target: Path) -> None:
            raise OSError("устройство отключено")

        worker._publish_file = publish_fails
        with pytest.raises(DownloadError):
            worker._place_file(source, "Ролик", "mp4")
        del worker._publish_file

        saved = worker._place_file(source, "Ролик", "mp4")

        assert saved.name == "Ролик.mp4"


class TestTheOutputFolder:
    def test_missing_folder_is_named_before_downloading(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: вынутая флешка выясняется до закачки.

        Прежде это всплывало на стадии «Сохранение» — ролик уже скачан
        целиком, а пользователь видел «Не удалось выполнить операцию».
        """
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Флешка" / "Видео")),
        )
        worker = download_worker.DownloadWorker(task, settings, None, None, None)

        def no_such_drive(*_args, **_kwargs):
            raise OSError(3, "The system cannot find the path specified")

        monkeypatch.setattr(Path, "mkdir", no_such_drive)

        with pytest.raises(DownloadError) as failure:
            worker._ensure_output_dir()

        assert failure.value.code == ErrorCode.OUTPUT_DIR_MISSING
        assert "диск" in failure.value.hint.lower() or "флешка" in failure.value.hint.lower()


class TestNamingTheFfmpegFailure:
    """У FFmpeg причина написана словами — её нельзя терять по дороге."""

    def test_full_disk_keeps_its_own_category(self):
        error = transcode_error("av_interleaved_write_frame(): No space left on device")

        assert error.code == ErrorCode.NO_SPACE
        # Пользователю достаётся объяснение из каталога, а не строка FFmpeg.
        assert "пространства" in error.user_message
        assert "av_interleaved_write_frame" not in error.user_message

    def test_unknown_failure_stays_atranscode_error(self):
        error = transcode_error("Invalid data found when processing input")

        assert error.code == ErrorCode.TRANSCODE_FAILED


class TestOneTaskIsOneClip:
    def test_playlist_address_cannot_expand_into_many_downloads(self):
        """Ключевое требование: адрес плейлиста не выкачивает весь плейлист.

        `noplaylist` спасает только от ссылки «ролик внутри плейлиста».
        Адрес самого плейлиста разворачивался бы в десятки роликов, и все
        они писались бы поверх одного `media.*`: часы трафика и полный
        системный диск ради одного файла.
        """
        source = Path(download_worker.__file__).read_text(encoding="utf-8")

        assert '"--playlist-items", "1"' in source


class TestProgressReport:
    """Что карточка задачи узнаёт от воркера о ходе загрузки."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    def test_finished_keeps_the_downloaded_bytes(self, tmp_path, settings):
        """Ключевое требование: на 100 % карточка не показывает «0 Б из 24 МБ».

        Воркер на доклад «finished» слал downloadedBytes: 0, менеджер
        записывал ноль в задачу, и готовая задача показывала нули в
        размере. Ошибки не было ни одной — обычная тихая неверность.
        """
        from mediadl.downloader import ytdlp_cli

        worker = self.make_worker(tmp_path, settings)
        seen: list[dict] = []
        worker.signals.progress.connect(lambda _id, payload: seen.append(payload))

        worker._on_progress(ytdlp_cli.Progress(status="finished", downloaded=24_000_000,
                                               total=24_000_000))

        assert seen, "доклад не дошёл до карточки"
        assert seen[-1]["downloadedBytes"] == 24_000_000
        assert seen[-1]["totalBytes"] == 24_000_000
        assert seen[-1]["percent"] == 100.0


class TestSideFiles:
    """Обложка и описание рядом с файлом — по просьбе человека."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    @staticmethod
    def info(settings, *, description: str = "NEW DESCRIPTION"):
        from mediadl.downloader.metadata_service import build_media_info_from_raw

        return build_media_info_from_raw(
            {"id": "x", "title": "Ролик", "description": description},
            "https://youtu.be/x",
            settings,
        )

    def test_a_lost_description_is_reported(self, tmp_path, settings):
        """Ключевое требование: человек просил описание — и узнаёт, что его нет.

        Два `except OSError: pass` теряли обложку и описание без строки в
        журнале и без предупреждения — разобрать жалобу было нечем.
        """
        from mediadl.downloader.metadata_service import build_media_info_from_raw

        worker = self.make_worker(tmp_path, settings)
        worker.task.options.write_description = True
        info = build_media_info_from_raw(
            {"id": "x", "title": "Ролик", "description": "текст"}, "https://youtu.be/x", settings
        )
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _id, text: warnings.append(text))
        main_file = tmp_path / "нет такой папки" / "Ролик.mp4"

        saved = worker._save_side_files(info, main_file)

        assert saved == []
        assert warnings and "описание" in warnings[-1]

    @pytest.mark.parametrize(
        ("policy", "saved_name", "old_text"),
        [
            ("skip", None, "USER"),
            ("rename", "Ролик (1).txt", "USER"),
            ("overwrite", "Ролик.txt", "NEW DESCRIPTION"),
        ],
    )
    def test_description_obeys_the_same_conflict_policy_as_the_video(
        self, tmp_path, settings, policy, saved_name, old_text
    ):
        worker = self.make_worker(tmp_path, settings)
        worker.task.options.write_description = True
        worker.task.options.conflict_policy = policy
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        existing = main.with_suffix(".txt")
        existing.write_text("USER", encoding="utf-8")

        saved = worker._save_side_files(self.info(settings), main)

        assert existing.read_text(encoding="utf-8") == old_text
        assert [path.name for path in saved] == ([] if saved_name is None else [saved_name])
        if saved_name and saved_name != existing.name:
            assert saved[0].read_text(encoding="utf-8") == "NEW DESCRIPTION"

    def test_cover_is_renamed_instead_of_overwriting_a_users_file(
        self, tmp_path, settings, monkeypatch
    ):
        worker = self.make_worker(tmp_path, settings)
        worker.task.options.write_thumbnail = True
        worker.task.options.conflict_policy = "rename"
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        existing = main.with_suffix(".jpg")
        existing.write_bytes(b"USER COVER")
        cover = tmp_path / "incoming.jpg"
        cover.write_bytes(b"NEW COVER")
        monkeypatch.setattr(worker, "_download_thumbnail", lambda _info: cover)

        saved = worker._save_side_files(self.info(settings, description=""), main)

        assert existing.read_bytes() == b"USER COVER"
        assert [path.name for path in saved] == ["Ролик (1).jpg"]
        assert saved[0].read_bytes() == b"NEW COVER"

    def test_failed_description_publish_keeps_the_users_file(
        self, tmp_path, settings, monkeypatch
    ):
        worker = self.make_worker(tmp_path, settings)
        worker.task.options.write_description = True
        worker.task.options.conflict_policy = "overwrite"
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        existing = main.with_suffix(".txt")
        existing.write_text("USER", encoding="utf-8")
        from mediadl.utils import publication

        original_publish = publication._rename_without_replace

        def fail_publish(source: Path, target: Path):
            if source.name.endswith(".mda-part") and target == existing:
                raise OSError("носитель отключён")
            return original_publish(source, target)

        monkeypatch.setattr(publication, "_rename_without_replace", fail_publish)
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _id, text: warnings.append(text))

        saved = worker._save_side_files(self.info(settings), main)

        assert saved == []
        assert existing.read_text(encoding="utf-8") == "USER"
        assert not list(main.parent.glob("*.mda-part"))
        assert warnings and "описание" in warnings[-1]


class TestSubtitleSafety:
    """Выбранные субтитры не теряются при обработке результата."""

    @staticmethod
    def worker(tmp_path: Path, settings, *, embed=False, burn=False):
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(
                output_directory=str(tmp_path / "Загрузки"),
                subtitle_languages=["ru", "en"],
                subtitle_embed=embed,
                subtitle_burn_in=burn,
            ),
        )
        made = download_worker.DownloadWorker(task, settings, None, None, None)
        made._temp_dir = tmp_path / "задача"
        made._temp_dir.mkdir()
        return made

    @staticmethod
    def selection():
        from mediadl.core.models import MediaFormat
        from mediadl.downloader.format_selector import Selection

        return Selection(
            video=MediaFormat(format_id="137", extension="mp4", has_video=True),
            container="mp4",
        )

    @staticmethod
    def info():
        from mediadl.core.models import MediaInfo

        return MediaInfo(title="Ролик", platform="youtube")

    def prepare_download(self, worker, monkeypatch):
        media = worker._temp_dir / "media.mp4"
        media.write_bytes(b"video")
        monkeypatch.setattr(worker, "_download", lambda *_args, **_kwargs: media)

    def test_failed_embedding_saves_subtitles_next_to_video(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.media.converter import ConvertResult

        worker = self.worker(tmp_path, settings, embed=True)
        self.prepare_download(worker, monkeypatch)
        subtitle = worker._temp_dir / "media.ru.srt"
        subtitle.write_text("1\n", encoding="utf-8")

        class Converter:
            def embed_subtitles(self, *_args, **_kwargs):
                return ConvertResult(False, error="контейнер отказал")

        worker._converter = Converter()  # type: ignore[assignment]
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _id, text: warnings.append(text))

        main, extras = worker._run_video(self.info(), self.selection())

        assert main.exists()
        assert [path.name for path in extras] == ["Ролик.ru.srt"]
        assert extras[0].read_text(encoding="utf-8") == "1\n"
        assert warnings and "сохраню рядом" in warnings[-1]

    def test_burning_one_track_keeps_the_other_as_a_sidecar(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.media.converter import ConvertResult

        worker = self.worker(tmp_path, settings, burn=True)
        self.prepare_download(worker, monkeypatch)
        # Алфавит поставил бы en первым, но выбор пользователя — ru, en.
        for language in ("en", "ru"):
            (worker._temp_dir / f"media.{language}.srt").write_text(
                language, encoding="utf-8"
            )

        class Converter:
            burned: Path | None = None

            def burn_subtitles(self, _source, subtitle, output, **_kwargs):
                self.burned = subtitle
                output.write_bytes(b"burned")
                return ConvertResult(True, output)

        converter = Converter()
        worker._converter = converter  # type: ignore[assignment]

        main, extras = worker._run_video(self.info(), self.selection())

        assert converter.burned is not None and converter.burned.name == "media.ru.srt"
        assert main.read_bytes() == b"burned"
        assert [path.name for path in extras] == ["Ролик.en.srt"]

    def test_burning_respects_the_full_regional_language_order(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.media.converter import ConvertResult

        worker = self.worker(tmp_path, settings, burn=True)
        worker.task.options.subtitle_languages = ["en-US", "en-GB"]
        self.prepare_download(worker, monkeypatch)
        for language in ("en-GB", "en-US"):
            (worker._temp_dir / f"media.{language}.srt").write_text(
                language, encoding="utf-8"
            )

        class Converter:
            burned: Path | None = None

            def burn_subtitles(self, _source, subtitle, output, **_kwargs):
                self.burned = subtitle
                output.write_bytes(b"burned")
                return ConvertResult(True, output)

        converter = Converter()
        worker._converter = converter  # type: ignore[assignment]

        worker._run_video(self.info(), self.selection())

        assert converter.burned is not None
        assert converter.burned.name == "media.en-US.srt"

    def test_automatic_only_does_not_secretly_download_manual_subtitles(
        self, tmp_path, settings
    ):
        worker = self.worker(tmp_path, settings)
        worker.task.options.subtitles_enabled = True
        worker.task.options.subtitle_write_manual = False
        worker.task.options.subtitle_write_automatic = True

        arguments = worker._subtitle_options(["ru"], automatic=True)

        assert "--write-auto-subs" in arguments
        assert "--write-subs" not in arguments

    def test_manual_only_does_not_follow_a_later_settings_change(
        self, tmp_path, settings
    ):
        worker = self.worker(tmp_path, settings)
        worker.task.options.subtitles_enabled = True
        worker.task.options.subtitle_write_manual = True
        worker.task.options.subtitle_write_automatic = False
        settings.subtitles.include_automatic = True

        arguments = worker._subtitle_options(["ru"], automatic=False)

        assert "--write-subs" in arguments
        assert "--write-auto-subs" not in arguments

    def test_regional_sidecars_do_not_overwrite_each_other(self, tmp_path, settings):
        worker = self.worker(tmp_path, settings)
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        plain = worker._temp_dir / "media.en.srt"
        regional = worker._temp_dir / "media.en-US.srt"
        plain.write_text("English", encoding="utf-8")
        regional.write_text("US English", encoding="utf-8")

        moved = worker._move_extras([plain, regional], main)

        assert [path.name for path in moved] == ["Ролик.en.srt", "Ролик.en-US.srt"]
        assert all(path.exists() for path in moved)

    def test_existing_user_subtitle_is_renamed_not_overwritten(self, tmp_path, settings):
        worker = self.worker(tmp_path, settings)
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        existing = main.parent / "Ролик.en.srt"
        existing.write_text("USER", encoding="utf-8")
        incoming = worker._temp_dir / "media.en.srt"
        incoming.write_text("NEW", encoding="utf-8")

        moved = worker._move_extras([incoming], main)

        assert existing.read_text(encoding="utf-8") == "USER"
        # Номер — к основе: метка языка остаётся последней, как её ищут плееры.
        assert [path.name for path in moved] == ["Ролик (1).en.srt"]
        assert moved[0].read_text(encoding="utf-8") == "NEW"

    def test_manual_and_automatic_of_one_language_both_sit_by_the_video(self, tmp_path, settings):
        """Ручные и автоматические «en» — оба рядом с роликом, а не второй у чужого имени.

        Второй файл ложился как «Ролик (1).en.vtt»: такое имя плеер
        привязывает к «Ролик (1).mp4», которого нет.
        """
        worker = self.worker(tmp_path, settings)
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        manual = worker._temp_dir / "subtitle-manual.en.vtt"
        automatic = worker._temp_dir / "subtitle-automatic.en.vtt"
        manual.write_text("manual", encoding="utf-8")
        automatic.write_text("auto", encoding="utf-8")

        moved = worker._move_extras([manual, automatic], main)

        assert [path.name for path in moved] == ["Ролик.en.vtt", "Ролик.en-auto.vtt"]

    def test_automatic_alone_keeps_the_plain_language(self, tmp_path, settings):
        """Автоматические без ручных того же языка пометки не получают."""
        worker = self.worker(tmp_path, settings)
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        automatic = worker._temp_dir / "subtitle-automatic.en.vtt"
        automatic.write_text("auto", encoding="utf-8")

        moved = worker._move_extras([automatic], main)

        assert [path.name for path in moved] == ["Ролик.en.vtt"]

    def test_cancel_during_subtitles_stops_without_a_subtitle_warning(self, tmp_path, settings):
        """Отмена на субтитрах останавливает задачу, а не говорит «субтитры не скачались»."""
        from mediadl.downloader.exceptions import CancelledError

        worker = self.worker(tmp_path, settings)
        worker.task.options.subtitles_enabled = True
        worker._subtitle_requests = lambda: (["ru"], [])
        worker._subtitle_options = lambda languages, **_kw: ["--write-subs"] if languages else []

        def cancelled(_options):
            raise CancelledError()

        worker._run_ytdlp = cancelled
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _task, text: warnings.append(text))

        with pytest.raises(CancelledError):
            worker._download_requested_subtitles()

        assert warnings == []

    def test_long_title_keeps_every_language_under_overwrite(self, tmp_path, settings):
        """Ключевое требование: у длинного названия каждый язык субтитров — свой файл.

        Метку языка приклеивали к основе, а основу режут по длине: у длинного
        названия «.ru» и «.en» отрезались, и при «Перезаписать» английские
        субтитры ложились поверх русских.

        Главный файл называется так, как его назвало бы само приложение:
        самой длинной основой, какую оно выдаёт (`_build_stem` в папке с
        коротким путём — это `sanitize_filename` без поправки на папку).
        Основа на самом пределе — ровно тот случай, когда приклеенная метка
        не влезает. Имени длиннее приложение не строит, а на Linux такого
        файла не создать вовсе (предел 255 байт). Основа, укороченная под
        глубокую папку временного каталога, здесь не годится: к ней метка
        влезает, и проверка прошла бы и с приклеенной меткой.
        """
        from mediadl.utils.filename import ConflictPolicy, sanitize_filename

        worker = self.worker(tmp_path, settings)
        worker.task.options.conflict_policy = ConflictPolicy.OVERWRITE
        stem = sanitize_filename("Очень длинное название ролика " * 10)
        main = tmp_path / "Загрузки" / f"{stem}.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        russian = worker._temp_dir / "media.ru.vtt"
        english = worker._temp_dir / "media.en.vtt"
        russian.write_text("Русские", encoding="utf-8")
        english.write_text("English", encoding="utf-8")

        moved = worker._move_extras([russian, english], main)

        assert [path.name for path in moved] == [f"{main.stem}.ru.vtt", f"{main.stem}.en.vtt"]
        assert [path.read_text(encoding="utf-8") for path in moved] == ["Русские", "English"]

    def test_failed_sidecar_copy_keeps_old_file_and_warns(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.utils.filename import ConflictPolicy

        worker = self.worker(tmp_path, settings)
        worker.task.options.conflict_policy = ConflictPolicy.OVERWRITE
        main = tmp_path / "Загрузки" / "Ролик.mp4"
        main.parent.mkdir()
        main.write_bytes(b"video")
        existing = main.parent / "Ролик.en.srt"
        existing.write_text("USER", encoding="utf-8")
        incoming = worker._temp_dir / "media.en.srt"
        incoming.write_text("NEW", encoding="utf-8")
        original_replace = Path.replace

        def cross_volume(source: Path, target: Path):
            if source == incoming:
                raise OSError("другой том")
            return original_replace(source, target)

        def interrupted_copy(_source, target, *, cancellable):
            Path(target).write_text("PART", encoding="utf-8")
            raise OSError("носитель отключён")

        monkeypatch.setattr(Path, "replace", cross_volume)
        monkeypatch.setattr(worker, "_copy_for_publish", interrupted_copy)
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _id, text: warnings.append(text))

        moved = worker._move_extras([incoming], main)

        assert moved == []
        assert existing.read_text(encoding="utf-8") == "USER"
        assert not list(main.parent.glob("*.mda-part"))
        assert warnings and "субтитры" in warnings[-1]

    def test_manual_and_automatic_subtitles_use_separate_ytdlp_calls(
        self, tmp_path, settings, monkeypatch
    ):
        worker = self.worker(tmp_path, settings)
        options = worker.task.options
        options.subtitles_enabled = True
        options.subtitle_manual_languages = ["ru"]
        options.subtitle_automatic_languages = ["en"]
        calls: list[list[str]] = []
        monkeypatch.setattr(worker, "_run_ytdlp", lambda args: calls.append(list(args)))

        worker._download_requested_subtitles()

        assert len(calls) == 2
        assert "--write-subs" in calls[0] and calls[0][calls[0].index("--sub-langs") + 1] == "ru"
        assert "--write-auto-subs" in calls[1]
        assert calls[1][calls[1].index("--sub-langs") + 1] == "en"
        assert calls[0][calls[0].index("-o") + 1] != calls[1][calls[1].index("-o") + 1]


class TestTheFinalExtension:
    """Проверка занятого имени и сохранение смотрят на одно и то же имя."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    def test_m4a_over_an_mp4_source_is_one_name_before_and_after(self, tmp_path, settings):
        """Ключевое требование: «Спросить» смотрит на тот файл, что появится.

        Для m4a при исходнике .mp4 проверка смотрела на «Название.m4a», а
        файл ложился как «Название.mp4»: вопрос не задавался, пропуск не
        срабатывал, а повторная загрузка тихо переименовывала.
        """
        from mediadl.core.models import DownloadMode, MediaFormat
        from mediadl.downloader.format_selector import Selection

        worker = self.make_worker(tmp_path, settings)
        worker.task.options.mode = DownloadMode.AUDIO_ONLY
        worker.task.options.audio_format = "m4a"
        selection = Selection(audio=MediaFormat(format_id="140", extension="mp4", has_audio=True))

        before = worker._final_extension(selection)
        after = worker._final_extension(selection, Path("media.mp4"))

        assert before == after == "m4a"

    def test_as_in_source_follows_what_was_downloaded(self, tmp_path, settings):
        from mediadl.core.models import DownloadMode, MediaFormat
        from mediadl.downloader.format_selector import Selection

        worker = self.make_worker(tmp_path, settings)
        worker.task.options.mode = DownloadMode.AUDIO_ONLY
        worker.task.options.audio_format = "original"
        selection = Selection(audio=MediaFormat(format_id="251", extension="webm", has_audio=True))

        assert worker._final_extension(selection) == "webm"
        assert worker._final_extension(selection, Path("media.webm")) == "webm"


class TestWhichFileIsTheResult:
    """Какой файл сделала yt-dlp — говорит она сама, а не размер файла."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        return download_worker.DownloadWorker(task, settings, None, None, None)

    def test_the_reported_file_wins_over_a_bigger_stranger(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: результат — то, что назвала yt-dlp.

        Догадка «самый большой свежий файл» отдавала остаток чужого файла
        или обложку крупнее аудио — и записывала их в историю без единой
        ошибки. yt-dlp умеет сказать точно (after_move:filepath), и
        соседний модуль уже спрашивал её; воркер очереди — нет.
        """
        from mediadl.downloader import ytdlp_cli

        worker = self.make_worker(tmp_path, settings)
        worker._temp_dir = tmp_path / "задача"
        worker._temp_dir.mkdir()
        (worker._temp_dir / "чужой.bin").write_bytes(b"x" * 1000)

        def pretend_download(arguments, **_rest):
            media = worker._temp_dir / "media.mkv"
            media.write_bytes(b"v")
            report = Path(arguments[arguments.index("--print-to-file") + 2])
            # Как настоящая yt-dlp: дописывает в конец, а не переписывает.
            with report.open("a", encoding="utf-8") as said:
                said.write(f"{media}\nРолик\n")
            return ytdlp_cli.Finished(0, "", "")

        monkeypatch.setattr(download_worker.ytdlp_cli, "run_download", pretend_download)

        produced = worker._execute_ytdlp(["-f", "best"])

        assert produced.name == "media.mkv"


class TestTwoTracksInOneFolder:
    """«Дорожки отдельно»: два запуска yt-dlp в один и тот же каталог задачи."""

    def make_worker(self, tmp_path: Path, settings) -> download_worker.DownloadWorker:
        from mediadl.core.models import DownloadOptions, DownloadTask

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        )
        worker = download_worker.DownloadWorker(task, settings, None, None, None)
        worker._temp_dir = tmp_path / "задача"
        worker._temp_dir.mkdir()
        return worker

    def test_the_audio_track_reaches_the_users_folder(self, tmp_path, settings, monkeypatch):
        """Ключевое требование: сохранены обе дорожки, а не одна.

        Доклад «куда сохранено» yt-dlp **дописывает**, а не переписывает.
        Второй запуск читал первую пару строк и получал путь видео: видео
        уезжало в папку загрузок, скачанный звук пропадал вместе с
        временным каталогом, а задача падала с отказом про недоступную
        папку — про диск, которого дело не касалось.
        """
        from mediadl.core.models import MediaFormat, MediaInfo
        from mediadl.downloader import ytdlp_cli
        from mediadl.downloader.format_selector import Selection

        worker = self.make_worker(tmp_path, settings)

        def pretend_download(arguments, **_rest):
            """Как настоящая yt-dlp: кладёт файл по `-o` и дописывает доклад."""
            pattern = Path(arguments[arguments.index("-o") + 1])
            made = pattern.with_name(pattern.name.replace("%(ext)s", "bin"))
            made.write_bytes(b"x")
            report = Path(arguments[arguments.index("--print-to-file") + 2])
            with report.open("a", encoding="utf-8") as said:
                said.write(f"{made}\nРолик\n")
            return ytdlp_cli.Finished(0, "", "")

        monkeypatch.setattr(download_worker.ytdlp_cli, "run_download", pretend_download)

        info = MediaInfo(title="Ролик", platform="youtube")
        selection = Selection(
            video=MediaFormat(format_id="137", extension="mp4", has_video=True),
            audio=MediaFormat(format_id="140", extension="m4a", has_audio=True),
        )

        main, extras = worker._run_separate_tracks(info, selection)

        saved = sorted(item.name for item in (tmp_path / "Загрузки").iterdir())
        assert len(saved) == 2, f"в папке пользователя: {saved}"
        assert main.exists() and "[video]" in main.name
        assert extras and "[audio]" in extras[0].name and extras[0].exists()


class TestCoubTracks:
    """Coub — короткая видеопетля и отдельная музыка разной длины."""

    def test_tracks_are_downloaded_separately_and_merged_to_audio_duration(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.core.models import (
            DownloadMode,
            DownloadOptions,
            DownloadTask,
            MediaFormat,
            MediaInfo,
        )
        from mediadl.downloader.format_selector import Selection
        from mediadl.media.converter import ConvertResult

        task = DownloadTask(
            url="https://coub.com/view/3kdbe1nif9",
            options=DownloadOptions(
                mode=DownloadMode.VIDEO_AUDIO,
                output_directory=str(tmp_path / "Загрузки"),
            ),
        )
        worker = download_worker.DownloadWorker(task, settings, None, None, None)
        worker._temp_dir = tmp_path / "задача"
        worker._temp_dir.mkdir()
        selection = Selection(
            video=MediaFormat(format_id="html5-video-high", extension="mp4", has_video=True),
            audio=MediaFormat(format_id="html5-audio-high", extension="mp3", has_audio=True),
            needs_merge=True,
            container="mp4",
        )
        info = MediaInfo(title="unstoppable groove", platform="Coub", extractor="Coub")
        fetched: list[str] = []

        def download_one(fmt: MediaFormat, label: str) -> Path:
            fetched.append(fmt.format_id)
            path = worker._temp_dir / f"{label}.{fmt.extension}"
            path.write_bytes(label.encode())
            return path

        class Merger:
            def merge_to_longest_track(self, video, audio, output, **_kwargs):
                assert video.name == "video.mp4"
                assert audio.name == "audio.mp3"
                output.write_bytes(b"merged")
                return ConvertResult(True, output)

        monkeypatch.setattr(worker, "_download_single", download_one)
        monkeypatch.setattr(
            worker,
            "_download",
            lambda *_args, **_kwargs: pytest.fail("Coub снова отдан обычной склейке yt-dlp"),
        )
        worker._converter = Merger()  # type: ignore[assignment]

        main, extras = worker._run_video(info, selection)

        assert fetched == ["html5-video-high", "html5-audio-high"]
        assert main.read_bytes() == b"merged"
        assert extras == []

    def test_webm_uses_mkv_intermediate_then_compatible_transcode(
        self, tmp_path, settings, monkeypatch
    ):
        from mediadl.core.models import (
            DownloadMode,
            DownloadOptions,
            DownloadTask,
            MediaFormat,
            MediaInfo,
        )
        from mediadl.downloader.format_selector import Selection
        from mediadl.media.converter import ConvertResult

        task = DownloadTask(
            url="https://coub.com/view/3kdbe1nif9",
            options=DownloadOptions(
                mode=DownloadMode.VIDEO_AUDIO,
                output_directory=str(tmp_path / "Загрузки"),
                container="webm",
                allow_transcode=True,
            ),
        )
        worker = download_worker.DownloadWorker(task, settings, None, None, None)
        worker._temp_dir = tmp_path / "задача"
        worker._temp_dir.mkdir()
        selection = Selection(
            video=MediaFormat(format_id="v", extension="mp4", has_video=True),
            audio=MediaFormat(format_id="a", extension="mp3", has_audio=True),
            needs_merge=True,
            needs_transcode=True,
            container="webm",
        )
        info = MediaInfo(title="Coub", platform="Coub", extractor="Coub")

        def one(fmt: MediaFormat, label: str) -> Path:
            path = worker._temp_dir / f"{label}.{fmt.extension}"
            path.write_bytes(label.encode())
            return path

        class Converter:
            def merge_to_longest_track(self, _video, _audio, output, **_kwargs):
                assert output.suffix == ".mkv"
                output.write_bytes(b"mkv")
                return ConvertResult(True, output)

            def fit_container(self, source, output, **_kwargs):
                assert source.suffix == ".mkv"
                assert output.suffix == ".webm"
                output.write_bytes(b"webm")
                return ConvertResult(True, output)

        monkeypatch.setattr(worker, "_download_single", one)
        worker._converter = Converter()  # type: ignore[assignment]

        main, _extras = worker._run_video(info, selection)

        assert main.suffix == ".webm"
        assert main.read_bytes() == b"webm"


class TestTheChosenContainer:
    def test_refused_repack_keeps_the_clip_and_says_why(self, tmp_path, settings):
        """Дорожки не помещаются в выбранный контейнер — ролик не теряется, а причина названа."""
        from mediadl.core.models import DownloadOptions, DownloadTask
        from mediadl.media.converter import ConvertResult

        task = DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки"), container="mov"),
        )
        worker = download_worker.DownloadWorker(task, settings, None, None, None)
        worker._temp_dir = tmp_path
        source = tmp_path / "media.webm"
        source.write_bytes(b"clip")
        worker._converter.repack = lambda *_args, **_kwargs: ConvertResult(
            False, error="codec not currently supported in container"
        )
        warnings: list[str] = []
        worker.signals.warning.connect(lambda _task, text: warnings.append(text))

        kept = worker._repack(source, "mov")

        assert kept == source
        assert warnings and "MOV" in warnings[0] and "WEBM" in warnings[0]

