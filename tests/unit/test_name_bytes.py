"""Имя файла влезает в предел Linux: 255 **байт** UTF-8, а не букв.

NTFS меряет имя единицами UTF-16 (не больше 255), и под неё основа
режется до 150 букв и 200 единиц. На ext4, btrfs и xfs предел — 255 байт
UTF-8: кириллица занимает два байта на букву, иероглифы — три, «красивые»
буквы 𝐀 и эмодзи — четыре. Название из 150 кириллических букв — уже 300
байт: ролик качался целиком и не сохранялся с «File name too long».

Правило чистое и одно на все системы (docs/LINUX_PLAN.md, раздел 2.3):
оно же спасает имя на флешке и карте памяти с exFAT под Windows, поэтому
проверка падает и на Windows, а не только под Linux.

Меряется не одна основа, а самое длинное имя, в которое она попадает:
основа, « [video]» отдельных дорожек, « (9999)» при совпадении, язык
субтитров с расширением и временное имя публикации
`.{имя}.{12 знаков задачи}.mda-part` (`download_worker._publish_file`).
"""

from __future__ import annotations

import errno
import functools
import os
import pathlib
import shutil
from pathlib import Path, PurePath

import pytest

# Предел имени ext4, btrfs и xfs (NAME_MAX). Число — свойство файловой
# системы, а не приложения, поэтому записано здесь, а не взято из продукта.
LINUX_NAME_BYTES = 255

TITLES = {
    # Русское название с YouTube — самый частый случай у людей.
    "кириллица": "Очень длинное название ролика про путешествие по России " * 6,
    # Подпись рилса в «красивом» шрифте: четыре байта на букву.
    "красивые-буквы": "\U0001d400\U0001d401\U0001d402 \U0001d403\U0001d404\U0001d405 " * 40,
    # Эмодзи — тоже четыре байта, а в семье из трёх человек их восемнадцать.
    "эмодзи": "\U0001f3ac\U0001f525 \U0001f468‍\U0001f469‍\U0001f467 " * 30,
    # Японское название: три байта на знак, но один знак для NTFS.
    "иероглифы": "東京の夜景と美味しいラーメンを巡る旅" * 12,
    "смесь": "Клип \U0001d401\U0001d404\U0001d412\U0001d413 \U0001f525 東京 mix " * 20,
}


def longest_companion(stem: str) -> str:
    """Самое длинное имя, которое приложение строит из основы.

    Временный файл субтитров отдельной видеодорожки, чьё имя совпало с
    уже лежащим: « [video]», « (9999)», язык, расширение, номер задачи.
    """
    return f".{stem} [video] (9999).zh-Hans-orig.vtt.{'0' * 12}.mda-part"


def utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def assert_fits(stem: str, title: str) -> None:
    from mediadl.utils.filename import sanitize_component

    name = longest_companion(stem)
    assert utf8_size(name) <= LINUX_NAME_BYTES, (
        f"имя {utf8_size(name)} байт при пределе {LINUX_NAME_BYTES}: основа "
        f"{len(stem)} букв, {utf8_size(stem)} байт"
    )
    assert sanitize_component(title).startswith(stem), "основа не начало названия"
    # Резать можно, но не до огрызка: больше половины предела остаётся основе.
    assert utf8_size(stem) > LINUX_NAME_BYTES // 2, (
        f"основа обрезана сверх нужного: {utf8_size(stem)} байт"
    )


@pytest.mark.parametrize("kind", list(TITLES))
def test_sanitized_stem_leaves_room_for_the_longest_companion(kind):
    """Ключевое требование: основа из `sanitize_filename` с самым длинным хвостом — не больше 255 байт.

    Что видит человек на Linux: ролик с длинным русским, японским или
    «красивым» названием качается целиком, а на «Сохранении» задача
    падает, скачанное пропадает. Причина: `utils/filename.fit_stem` режет
    основу по буквам (150) и единицам UTF-16 (200), а байты UTF-8 не
    считает вовсе.
    """
    from mediadl.utils.filename import sanitize_filename

    title = TITLES[kind]

    assert_fits(sanitize_filename(title), title)


@pytest.mark.parametrize("kind", list(TITLES))
def test_worker_stem_leaves_room_for_the_longest_companion(kind, tmp_path, settings):
    """Ключевое требование: основа, которую загрузка берёт для файла, влезает в 255 байт.

    Загрузка режет основу ещё и под папку (`stem_room` — предел пути
    Windows), но и эта основа мерится единицами UTF-16: 104 единицы
    кириллицы — это 208 байт, и с хвостом имя уже больше 255.
    """
    from mediadl.core.models import DownloadOptions, DownloadTask, MediaInfo
    from mediadl.downloader.download_worker import DownloadWorker
    from mediadl.downloader.format_selector import Selection

    worker = DownloadWorker(
        DownloadTask(
            url="https://youtu.be/abc",
            options=DownloadOptions(output_directory=str(tmp_path / "Загрузки")),
        ),
        settings, None, None, None,
    )
    title = TITLES[kind]

    stem = worker._build_stem(MediaInfo(title=title, platform="youtube"), Selection(container="mp4"))

    assert_fits(stem, title)


# ------------------------------------------------------------ путь человека


def _too_long(path: object) -> bool:
    return any(
        utf8_size(part) > LINUX_NAME_BYTES for part in PurePath(os.fspath(path)).parts
    )


@pytest.fixture
def ext4_names(monkeypatch):
    """Договор ext4 и на Windows: имя длиннее 255 байт — `ENAMETOOLONG`.

    Так отвечает Linux на любое обращение к такому имени: создание,
    переименование, удаление и даже `stat` — поэтому и `exists()` в
    Python 3.12 не отвечает «нет», а бросает ошибку. Под Linux заглушка
    ничего не добавляет к настоящей файловой системе.
    """

    def check(value: object) -> None:
        if isinstance(value, (str, os.PathLike)) and _too_long(value):
            raise OSError(errno.ENAMETOOLONG, "File name too long", os.fspath(value))

    def guard(original):
        @functools.wraps(original)
        def checked(self, *args, **kwargs):
            check(self)
            for argument in args[:1]:
                check(argument)
            return original(self, *args, **kwargs)
        return checked

    for name in ("replace", "rename", "unlink", "open", "stat", "touch"):
        monkeypatch.setattr(pathlib.Path, name, guard(getattr(pathlib.Path, name)))

    real_copy2 = shutil.copy2

    def copy2(source, target, *args, **kwargs):
        check(source)
        check(target)
        return real_copy2(source, target, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", copy2)


@pytest.mark.parametrize("kind", ["иероглифы", "кириллица"])
def test_separate_tracks_with_subtitles_are_saved(kind, tmp_path, settings, monkeypatch, ext4_names):
    """Ключевое требование: «Дорожки отдельно» с субтитрами сохраняются целиком.

    Путь человека: ставит ролик с длинным названием в режиме «Дорожки
    отдельно» с ручными и автоматическими субтитрами одного языка. В папке
    загрузок должны оказаться видео, звук и обе дорожки субтитров — самые
    длинные имена, какие строит приложение. На нынешнем коде задача падает
    на «Сохранении» с `ENAMETOOLONG`.
    """
    from mediadl.core.models import DownloadOptions, DownloadTask, MediaFormat, MediaInfo
    from mediadl.downloader import download_worker, ytdlp_cli
    from mediadl.downloader.exceptions import DownloadError
    from mediadl.downloader.format_selector import Selection

    folder = tmp_path / "Загрузки"
    worker = download_worker.DownloadWorker(
        DownloadTask(url="https://youtu.be/abc", options=DownloadOptions(output_directory=str(folder))),
        settings, None, None, None,
    )
    worker._temp_dir = tmp_path / "задача"
    worker._temp_dir.mkdir()
    # Так их называет сам воркер, скачивая ручные и автоматические отдельно.
    (worker._temp_dir / "subtitle-manual.zh-Hans.vtt").write_text("ручные", encoding="utf-8")
    (worker._temp_dir / "subtitle-automatic.zh-Hans.vtt").write_text("авто", encoding="utf-8")
    extensions = {"video": "mp4", "audio": "m4a"}

    def pretend_download(arguments, **_rest):
        """Как настоящая yt-dlp: кладёт файл по `-o` и дописывает доклад."""
        pattern = Path(arguments[arguments.index("-o") + 1])
        label = pattern.name.split(".", 1)[0]
        made = pattern.with_name(pattern.name.replace("%(ext)s", extensions[label]))
        made.write_bytes(label.encode())
        report = Path(arguments[arguments.index("--print-to-file") + 2])
        with report.open("a", encoding="utf-8") as said:
            said.write(f"{made}\nРолик\n")
        return ytdlp_cli.Finished(0, "", "")

    monkeypatch.setattr(download_worker.ytdlp_cli, "run_download", pretend_download)
    selection = Selection(
        video=MediaFormat(format_id="137", extension="mp4", has_video=True),
        audio=MediaFormat(format_id="140", extension="m4a", has_audio=True),
    )

    try:
        worker._run_separate_tracks(MediaInfo(title=TITLES[kind], platform="youtube"), selection)
    except (OSError, DownloadError) as exc:
        pytest.fail(f"задача упала на сохранении: {exc!r}")

    saved = sorted(path.name for path in folder.iterdir())
    assert not [name for name in saved if name.endswith(".mda-part")], "остались временные файлы"
    assert len(saved) == 4, f"в папке загрузок: {saved}"
    assert all(utf8_size(name) <= LINUX_NAME_BYTES for name in saved)
