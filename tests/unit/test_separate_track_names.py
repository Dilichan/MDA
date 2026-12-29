"""«Дорожки отдельно»: у видео и звука одна основа и разные метки — при любом названии.

Режим кладёт ролик двумя файлами: «Название [video].webm» и «Название
[audio].webm» (`download_worker._track_stem`). Метка — единственное, что
различает дорожки: YouTube отдаёт VP9 и Opus оба в контейнере webm.

Основу режет `_build_stem` под пределы `utils/filename`: буквы, единицы
UTF-16 (`MAX_STEM_UTF16` и `stem_room` папки) и байты UTF-8
(`MAX_STEM_BYTES`). Метка в эти пределы не входит — её место заложено в
`NAME_GROWTH_UTF16`. Поэтому проверяется основа — по пределам основы, а
имя целиком — по пределам имени и пути.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

# Предел имени NTFS — 255 единиц UTF-16. Свойство файловой системы, а не
# приложения, поэтому записано здесь.
NTFS_NAME_UNITS = 255

TITLES = {
    # Русское название с YouTube — самый частый случай у людей.
    "кириллица": "Очень длинное название ролика про путешествие по России " * 6,
    # Подпись в «красивом» шрифте: буква — четыре байта и две единицы UTF-16.
    "красивые-буквы": "\U0001d400\U0001d401\U0001d402 \U0001d403\U0001d404\U0001d405 " * 40,
    # Японское название: три байта на знак, но одна единица для NTFS.
    "иероглифы": "東京の夜景と美味しいラーメンを巡る旅" * 12,
    "смесь": "Клип \U0001d401\U0001d404\U0001d412\U0001d413 \U0001f525 東京の夜 " * 20,
}

# Расширения дорожек. webm + webm — VP9 и Opus с YouTube: имена различает
# только метка. mp4 + m4a — обычная пара H.264 и AAC.
PAIRS = {"webm+webm": ("webm", "webm"), "mp4+m4a": ("mp4", "m4a")}

VIDEO_BYTES = b"VIDEO-TRACK"
AUDIO_BYTES = b"AUDIO-TRACK"


def utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


@pytest.fixture
def downloads():
    """Папка загрузок не глубже, чем у человека («C:\\Users\\Имя\\Downloads»).

    Папка `tmp_path` у pytest вдвое глубже, и в ней основу раньше байтов
    режет `stem_room` — длинное имя там просто не получается. У человека
    папка короткая, и основу режут байты UTF-8.
    """
    root = Path(tempfile.mkdtemp(prefix="mda-"))
    yield root / "Загрузки"
    shutil.rmtree(root, ignore_errors=True)


def run_separate_tracks(folder, tmp_path, settings, monkeypatch, title, extensions, policy):
    """Путь человека: «Дорожки отдельно» от скачивания до «Сохранения».

    Подменено только скачивание: как настоящая yt-dlp, оно кладёт файл по
    `-o` и дописывает доклад, куда положило.
    """
    from mediadl.core.models import (
        DownloadMode,
        DownloadOptions,
        DownloadTask,
        MediaFormat,
        MediaInfo,
    )
    from mediadl.downloader import download_worker, ytdlp_cli
    from mediadl.downloader.format_selector import Selection

    worker = download_worker.DownloadWorker(
        DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(
                mode=DownloadMode.SEPARATE_TRACKS,
                output_directory=str(folder),
                conflict_policy=policy,
            ),
        ),
        settings, None, None, None,
    )
    worker._temp_dir = tmp_path / "задача"
    worker._temp_dir.mkdir()
    video_ext, audio_ext = extensions
    made_by_label = {"video": (video_ext, VIDEO_BYTES), "audio": (audio_ext, AUDIO_BYTES)}

    def pretend_download(arguments, **_rest):
        pattern = Path(arguments[arguments.index("-o") + 1])
        label = pattern.name.split(".", 1)[0]
        extension, content = made_by_label[label]
        made = pattern.with_name(pattern.name.replace("%(ext)s", extension))
        made.write_bytes(content)
        report = Path(arguments[arguments.index("--print-to-file") + 2])
        with report.open("a", encoding="utf-8") as said:
            said.write(f"{made}\nРолик\n")
        return ytdlp_cli.Finished(0, "", "")

    monkeypatch.setattr(download_worker.ytdlp_cli, "run_download", pretend_download)
    selection = Selection(
        video=MediaFormat(format_id="248", extension=video_ext, has_video=True),
        audio=MediaFormat(format_id="251", extension=audio_ext, has_audio=True),
    )

    return worker._run_separate_tracks(MediaInfo(title=title, platform="youtube"), selection)


@pytest.mark.parametrize("policy", ["overwrite", "rename"])
@pytest.mark.parametrize("pair", list(PAIRS))
@pytest.mark.parametrize("kind", list(TITLES))
def test_separate_tracks_keep_their_labels(kind, pair, policy, downloads, tmp_path, settings, monkeypatch):
    """Ключевое требование: у видео и звука одна основа, а метки « [video]» и « [audio]» — целиком.

    Путь человека: ставит ролик с длинным названием в режиме «Дорожки
    отдельно». В папке загрузок должны лечь два файла: «основа [video]» с
    видео и «основа [audio]» со звуком — разные имена, каждое в пределах
    имени и пути.

    Что видит человек сейчас: метки обрезаны («основа [v.webm», или вовсе
    два файла «основа.webm»), и при «Перезаписать» звук ложится поверх
    видео — в папке один файл, видео пропало. Причина:
    `download_worker._place_file` → `filename.resolve_output_path`
    (filename.py:292) режет основу второй раз — уже вместе с приклеенной
    меткой (`_run_separate_tracks`, download_worker.py:762).
    """
    from mediadl.utils.filename import (
        MAX_NAME_BYTES,
        MAX_PATH_UTF16,
        MAX_STEM_BYTES,
        MAX_STEM_LENGTH,
        MAX_STEM_UTF16,
        sanitize_component,
        stem_room,
    )

    title = TITLES[kind]
    whole = sanitize_component(title)
    assert utf8_size(whole) > MAX_NAME_BYTES, "название должно быть длиннее всех пределов"
    video_ext, audio_ext = PAIRS[pair]

    video, extras = run_separate_tracks(
        downloads, tmp_path, settings, monkeypatch, title, PAIRS[pair], policy
    )

    in_folder = sorted(path.name for path in downloads.iterdir())
    assert len(extras) == 1, f"звуковая дорожка не сохранена: {extras}; в папке {in_folder}"
    audio = extras[0]
    video_tail, audio_tail = f" [video].{video_ext}", f" [audio].{audio_ext}"
    assert video.name.endswith(video_tail), (
        f"метка « [video]» обрезана: {video.name!r}; в папке {in_folder}"
    )
    assert audio.name.endswith(audio_tail), (
        f"метка « [audio]» обрезана: {audio.name!r}; в папке {in_folder}"
    )
    base = video.name[: -len(video_tail)]
    assert audio.name[: -len(audio_tail)] == base, (
        f"у дорожек разная основа: {video.name!r} и {audio.name!r}"
    )
    assert video.name != audio.name

    # Оба файла на месте и каждый со своей дорожкой.
    assert in_folder == sorted([video.name, audio.name]), f"в папке: {in_folder}"
    assert video.parent == downloads
    assert audio.parent == downloads
    assert video.read_bytes() == VIDEO_BYTES, "в файле видео не видео"
    assert audio.read_bytes() == AUDIO_BYTES, "в файле звука не звук"

    # Основа — начало названия и укладывается в пределы основы.
    assert base, "основа пустая"
    assert whole.startswith(base), f"основа не начало названия: {base!r}"
    assert len(base) <= MAX_STEM_LENGTH
    assert utf16_units(base) <= min(MAX_STEM_UTF16, stem_room(downloads)), (
        f"основа {utf16_units(base)} единиц UTF-16 при пределе "
        f"{min(MAX_STEM_UTF16, stem_room(downloads))}"
    )
    assert utf8_size(base) <= MAX_STEM_BYTES, (
        f"основа {utf8_size(base)} байт при пределе {MAX_STEM_BYTES}"
    )

    # Имена целиком — в пределах имени и пути.
    for path in (video, audio):
        assert utf8_size(path.name) <= MAX_NAME_BYTES, f"{path.name!r}: {utf8_size(path.name)} байт"
        assert utf16_units(path.name) <= NTFS_NAME_UNITS
        assert utf16_units(str(path.absolute())) <= MAX_PATH_UTF16, f"путь длиннее MAX_PATH: {path}"
