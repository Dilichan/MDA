"""Тесты шаблонов имён и санитизации под Windows (разделы 24–25 ТЗ)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.utils.filename import (
    ConflictPolicy,
    apply_template,
    build_template_values,
    is_reserved,
    resolve_output_path,
    sanitize_component,
    sanitize_filename,
    sanitize_relative_path,
    subtitle_language,
    subtitle_tag,
    three_letter_language,
    validate_template,
)


class TestSanitize:
    @pytest.mark.parametrize("char", list('<>:"/\\|?*'))
    def test_forbidden_chars_removed(self, char: str):
        assert char not in sanitize_component(f"имя{char}файла")

    def test_control_chars_removed(self):
        assert sanitize_component("имя\x00\x1fфайла") == "имяфайла"

    def test_whitespace_collapsed(self):
        assert sanitize_component("много   пробелов") == "много пробелов"

    def test_trailing_dots_and_spaces_removed(self):
        assert sanitize_filename("имя...  ") == "имя"
        assert sanitize_filename("имя   ") == "имя"

    def test_unicode_preserved(self):
        assert sanitize_filename("Ролик про кота") == "Ролик про кота"

    def test_emoji_preserved(self):
        result = sanitize_filename("Видео 🔥 огонь")
        assert "🔥" in result

    @pytest.mark.parametrize("name", ["CON", "PRN", "AUX", "NUL", "COM1", "LPT9", "con", "Com3"])
    def test_reserved_names_escaped(self, name: str):
        assert is_reserved(name)
        assert sanitize_filename(name).startswith("_")

    def test_reserved_with_extension_escaped(self):
        assert sanitize_filename("CON.mp4").startswith("_")

    def test_long_name_truncated(self):
        result = sanitize_filename("а" * 400)
        assert len(result) <= 150

    def test_empty_gets_fallback(self):
        assert sanitize_filename("") == "media"
        assert sanitize_filename("///") == "media"

    def test_non_breaking_space_normalized(self):
        assert sanitize_component("имя\u00a0файла") == "имя файла"

    def test_relative_path_traversal_blocked(self):
        assert ".." not in sanitize_relative_path("../../etc/passwd")
        assert sanitize_relative_path("Плейлист/Видео") == "Плейлист/Видео"

    def test_absolute_path_flattened(self):
        result = sanitize_relative_path("C:\\Windows\\System32")
        assert ":" not in result


class TestTemplate:
    def test_default_template(self):
        values = build_template_values(title="Ролик")
        assert apply_template("{title}", values) == "Ролик"

    def test_full_template(self):
        values = build_template_values(
            title="Video Title", author="Channel Name", width=1080, height=1920
        )
        result = apply_template("{author} - {title} [{resolution}]", values)
        assert result == "Channel Name - Video Title [1080x1920]"

    def test_forbidden_chars_in_values_cleaned(self):
        values = build_template_values(title="Ро/лик*с:символами")
        assert apply_template("{title}", values) == "Роликссимволами"

    def test_unknown_token_becomes_empty(self):
        values = build_template_values(title="Ролик")
        assert apply_template("{title}{nonexistent}", values) == "Ролик"

    def test_empty_values_do_not_leave_separators(self):
        values = build_template_values(title="Ролик", author="")
        assert apply_template("{author} - {title}", values) == "Ролик"

    def test_empty_brackets_removed(self):
        values = build_template_values(title="Ролик")
        assert apply_template("{title} [{resolution}]", values) == "Ролик"

    def test_playlist_index_padded(self):
        values = build_template_values(title="Ролик", playlist_index=7)
        assert apply_template("{playlist_index}. {title}", values) == "007. Ролик"

    def test_date_truncated(self):
        values = build_template_values(title="Ролик", upload_date="20260804")
        assert apply_template("{date} {title}", values) == "20260804 Ролик"

    def test_fps_integer_formatting(self):
        assert build_template_values(fps=30.0)["fps"] == "30"
        assert build_template_values(fps=29.97)["fps"] == "29.97"


class TestValidation:
    def test_valid_template(self):
        assert validate_template("{title}") is None
        assert validate_template("{author} - {title} [{resolution}]") is None

    def test_empty_template_rejected(self):
        assert validate_template("") is not None

    def test_unknown_token_rejected(self):
        error = validate_template("{title} {unknown}")
        assert error is not None
        assert "unknown" in error

    def test_forbidden_char_rejected(self):
        error = validate_template("{title}/{author}")
        assert error is not None

    def test_template_without_tokens_rejected(self):
        assert validate_template("просто текст") is not None


class TestConflictPolicy:
    def test_no_conflict(self, tmp_path):
        path, skip = resolve_output_path(tmp_path, "video", "mp4")
        assert path.name == "video.mp4"
        assert not skip

    def test_rename_adds_index(self, tmp_path):
        (tmp_path / "video.mp4").write_text("x")
        path, skip = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.RENAME)
        assert path.name == "video (1).mp4"
        assert not skip

    def test_rename_increments(self, tmp_path):
        (tmp_path / "video.mp4").write_text("x")
        (tmp_path / "video (1).mp4").write_text("x")
        path, _ = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.RENAME)
        assert path.name == "video (2).mp4"

    def test_overwrite_keeps_name(self, tmp_path):
        (tmp_path / "video.mp4").write_text("x")
        path, skip = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.OVERWRITE)
        assert path.name == "video.mp4"
        assert not skip

    def test_skip_flags_skip(self, tmp_path):
        (tmp_path / "video.mp4").write_text("x")
        _, skip = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.SKIP)
        assert skip

    def test_extension_normalized(self, tmp_path):
        path, _ = resolve_output_path(tmp_path, "video", ".mkv")
        assert path.suffix == ".mkv"

    def test_name_being_written_is_taken(self, tmp_path):
        """Файла ещё нет, но соседняя задача пишет под этим именем: второй ролик получает своё."""
        taken = {tmp_path / "video.mp4", tmp_path / "video (1).mp4"}
        path, skip = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.RENAME, taken=taken)
        assert path.name == "video (2).mp4"
        assert not skip

    def test_skip_counts_a_name_being_written(self, tmp_path):
        """«Пропускать» пропускает и то, что сосед как раз сохраняет под тем же именем."""
        taken = {tmp_path / "video.mp4"}
        _, skip = resolve_output_path(tmp_path, "video", "mp4", ConflictPolicy.SKIP, taken=taken)
        assert skip


class TestSubtitleLanguage:
    """Язык субтитров — из имени файла, одним правилом на воркер и конвертер."""

    @pytest.mark.parametrize("name, expected", [
        ("media.ru.srt", "ru"),
        ("media.en-US.vtt", "en"),
        ("media.EN.ass", "en"),
        ("media.srt", ""),
        ("Название.ролика.srt", ""),
    ])
    def test_the_tag_is_taken_from_the_name(self, name, expected):
        assert subtitle_language(Path(name)) == expected

    def test_the_full_tag_is_kept_for_sidecar_names(self):
        assert subtitle_tag(Path("media.en-US.vtt")) == "en-US"
        assert subtitle_tag(Path("media.srt")) == ""

    @pytest.mark.parametrize("code, expected", [
        ("ru", "rus"),
        ("en", "eng"),
        ("zh", "zho"),
        ("", ""),
        ("qqq", "qqq"),
    ])
    def test_mp4_needs_three_letters(self, code, expected):
        """MP4 двухбуквенный код молча выбрасывает, и дорожка остаётся без подписи."""
        assert three_letter_language(code) == expected


def test_fancy_letters_are_counted_as_ntfs_counts_them():
    """Ключевое требование: имя из «красивых» букв влезает и в предел NTFS, и в предел ext4.

    Буква 𝐀 — одна для Python, две единицы UTF-16 для NTFS и четыре байта
    UTF-8 для ext4. Обрезка по буквам оставляла 150 таких — 300 единиц и
    600 байт, и файл не сохранялся ни там, ни там. Обрезка по единицам
    UTF-16 спасала Windows, но оставляла 400 байт — на Linux имя не
    создаётся.

    Лишнего при этом не отрезано: основа — ровно столько целых букв,
    сколько пускает самый строгий из пределов.
    """
    from mediadl.utils.filename import (
        MAX_STEM_BYTES,
        MAX_STEM_LENGTH,
        MAX_STEM_UTF16,
        sanitize_filename,
    )

    fancy = "\U0001d400" * 150
    stem = sanitize_filename(fancy)

    assert len(stem.encode("utf-16-le")) // 2 <= MAX_STEM_UTF16
    assert len(stem.encode("utf-8")) <= MAX_STEM_BYTES
    fitting = min(MAX_STEM_LENGTH, MAX_STEM_UTF16 // 2, MAX_STEM_BYTES // 4)
    assert stem == "\U0001d400" * fitting, "обрезано больше нужного или посреди буквы"


def test_longest_companion_fits_the_windows_path_limit():
    """Ключевое требование: в папке загрузок по умолчанию влезает и самый длинный спутник ролика.

    Предел имени NTFS не спасал: основа в 200 единиц влезала в имя, а весь
    путь временного файла в папке загрузок по умолчанию — нет, пока в
    Windows не включены длинные пути. Ролик качался целиком и не сохранялся.
    """
    from mediadl.utils.filename import MAX_PATH_UTF16, sanitize_filename, stem_room

    folder = Path("C:/Users/Пользователь/Downloads/Video")
    stem = sanitize_filename("\U0001d400" * 150, max_units=stem_room(folder))
    longest = folder / f".{stem} [video] (9999).zh-Hans-orig.vtt.{'0' * 12}.mda-part"

    assert len(str(longest).encode("utf-16-le")) // 2 <= MAX_PATH_UTF16


class TestWithoutExtension:
    def test_dots_inside_the_name_stay(self):
        """Ключевое требование: дата и номер с точками не теряют хвост."""
        from mediadl.utils.filename import without_extension

        assert without_extension("Лекция 12.05.2026", ("mp3", "flac")) == "Лекция 12.05.2026"
        assert without_extension("Выпуск 3.5", ("mp3",)) == "Выпуск 3.5"

    def test_a_known_extension_goes(self):
        from mediadl.utils.filename import without_extension

        assert without_extension("Лекция 12.05.2026.MP3", ("mp3",)) == "Лекция 12.05.2026"
        assert without_extension(".mp3", ("mp3",)) == ".mp3"

