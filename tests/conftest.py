"""Общие фикстуры тестов.

Тесты не должны трогать реальные данные пользователя, поэтому каталог
приложения подменяется на временный до импорта модулей, которые его читают.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests import real_player_guard

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# Qt в CI работает без экрана.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# Настоящий процесс проигрывателя (`--player-host`) на Windows не стартует ни
# в этом процессе, ни в дочернем pytest: тот грузит этот же conftest.
real_player_guard.install()
_REFUSAL_FAILED_TEST = pytest.StashKey[bool]()


def pytest_addoption(parser):
    parser.addoption(
        "--windows-media-sandbox-source", default="",
        help="Draft or immutable Windows sandbox launcher source for native OS checks",
    )
    parser.addoption(
        "--lifecycle-source", default="",
        help="Immutable server source for deployment lifecycle reverse checks",
    )
    parser.addoption(
        "--statistics-ui-baseline-revision", default="",
        help="Exercise actual statistics controller and QML from an immutable UI baseline",
    )
    parser.addoption(
        "--local-progress-baseline-revision", default="",
        help="Exercise actual local player actions against an immutable baseline controller",
    )
    parser.addoption(
        "--achievement-baseline-revision", default="",
        help="Run current actual-page checks against immutable achievement baseline sources",
    )
    parser.addoption(
        "--security-baseline-revision", default="",
        help="Read immutable security boundary sources from this revision into runner temp",
    )
    parser.addoption(
        "--secure-ytdlp-artifact", default="",
        help="Independently inspect and exercise a built native yt-dlp executable",
    )
    parser.addoption(
        "--membership-baseline-revision", default="",
        help="Load immutable complete membership sources into runner temp",
    )
    parser.addoption(
        "--egress-baseline-revision", default="",
        help="Load immutable room-copy sources into runner temp for SSRF reverse checks",
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if call.excinfo is not None and real_player_guard.caused_by_refusal(call.excinfo.value):
        item.stash[_REFUSAL_FAILED_TEST] = True
    return report


@pytest.fixture(autouse=True)
def no_real_player_on_windows(request: pytest.FixtureRequest) -> Iterator[None]:
    """Тест, запустивший проигрыватель на Windows, падает, даже проглотив отказ.

    Сам запуск сторож отклоняет ещё до создания процесса
    (`tests/real_player_guard.py`). Отказ, уже уронивший тест, второй раз не
    сообщается.
    """
    yield
    refused = real_player_guard.take_refused()
    if refused and not request.node.stash.get(_REFUSAL_FAILED_TEST, False):
        pytest.fail("\n".join(refused), pytrace=False)


@pytest.fixture(autouse=True)
def isolated_app_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Каталог данных приложения на время теста — временный."""
    from mediadl.utils import paths

    data_dir = tmp_path / "appdata"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Кеши lru_cache очищаются через исходные функции: после monkeypatch
    # атрибут модуля становится обычной лямбдой без cache_clear().
    original_app_data_dir = paths.app_data_dir
    original_is_portable = paths.is_portable

    original_app_data_dir.cache_clear()
    original_is_portable.cache_clear()

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(paths, "app_data_dir", lambda: data_dir)

    yield data_dir

    original_app_data_dir.cache_clear()
    original_is_portable.cache_clear()


@pytest.fixture
def database(tmp_path: Path):
    """Отдельная база SQLite на каждый тест."""
    from mediadl.database.connection import Database, set_database

    db = Database(tmp_path / "test.db")
    db.open()
    set_database(db)
    yield db
    db.close()
    set_database(None)  # type: ignore[arg-type]


@pytest.fixture
def settings(tmp_path: Path):
    """Настройки по умолчанию, сохраняемые во временный файл."""
    from mediadl.config.settings import AppSettings

    instance = AppSettings()
    instance.general.download_directory = str(tmp_path / "downloads")
    return instance


@pytest.fixture
def settings_controller_factory(settings, qtbot):
    """Construct the real cookie dependency and drain every settings owner."""
    from mediadl.services.cookies import CookieService
    from mediadl.ui.controllers.settings_controller import SettingsController

    owners = []

    def construct(boot):
        owner = SettingsController(settings, CookieService(settings), boot)
        owners.append(owner)
        return owner

    yield construct
    for owner in owners:
        owner.shutdown()
    for owner in owners:
        qtbot.waitUntil(lambda owner=owner: owner.drained, timeout=5000)


@pytest.fixture
def ffmpeg_path() -> Path | None:
    from mediadl.utils.paths import find_binary

    return find_binary("ffmpeg")


@pytest.fixture
def sample_formats() -> list[dict]:
    """Форматы вертикального ролика 1080×1920 в том виде, как их отдаёт yt-dlp."""
    return [
        {
            "format_id": "137", "ext": "mp4", "width": 1080, "height": 1920,
            "fps": 30, "vcodec": "avc1.640028", "acodec": "none",
            "tbr": 2500, "vbr": 2500, "filesize": 15_000_000, "protocol": "https",
        },
        {
            "format_id": "136", "ext": "mp4", "width": 720, "height": 1280,
            "fps": 30, "vcodec": "avc1.4d401f", "acodec": "none",
            "tbr": 1200, "vbr": 1200, "filesize": 7_000_000, "protocol": "https",
        },
        {
            "format_id": "248", "ext": "webm", "width": 1080, "height": 1920,
            "fps": 30, "vcodec": "vp9", "acodec": "none",
            "tbr": 2000, "vbr": 2000, "filesize": 12_000_000, "protocol": "https",
        },
        {
            "format_id": "140", "ext": "m4a", "width": None, "height": None,
            "vcodec": "none", "acodec": "mp4a.40.2",
            "abr": 128, "tbr": 128, "filesize": 800_000, "protocol": "https",
        },
        {
            "format_id": "251", "ext": "webm", "width": None, "height": None,
            "vcodec": "none", "acodec": "opus",
            "abr": 160, "tbr": 160, "filesize": 950_000, "protocol": "https",
        },
        {
            "format_id": "18", "ext": "mp4", "width": 360, "height": 640,
            "fps": 30, "vcodec": "avc1.42001E", "acodec": "mp4a.40.2",
            "tbr": 600, "filesize": 3_500_000, "protocol": "https",
        },
    ]


@pytest.fixture
def media_info(sample_formats, settings):
    """Готовая модель MediaInfo вертикального ролика."""
    from mediadl.downloader.metadata_service import build_media_info_from_raw

    raw = {
        "id": "abc123",
        "title": "Пример вертикального видео",
        "uploader": "Название канала",
        "duration": 47.0,
        "width": 1080,
        "height": 1920,
        "fps": 30,
        "upload_date": "20260804",
        "webpage_url": "https://www.youtube.com/shorts/abc123",
        "extractor_key": "Youtube",
        "formats": sample_formats,
        "thumbnail": "https://example.com/thumb.jpg",
        "subtitles": {"ru": [{"ext": "vtt", "name": "Русский"}]},
        "automatic_captions": {"en": [{"ext": "vtt", "name": "English"}]},
    }
    return build_media_info_from_raw(raw, "https://www.youtube.com/shorts/abc123", settings)
