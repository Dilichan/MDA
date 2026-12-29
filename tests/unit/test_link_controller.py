"""Главный экран: после анализа ссылки параметры обязаны дойти до интерфейса.

Всё, что пользователь видит под кнопкой «Скачать» — примерный размер, подпись
качества и предупреждения, — привязано к сигналу ``optionsChanged``. Пока он
приходил только в редкой ветке «выбранный ключ потерян», страница показывала
размер от прошлой ссылки, а предупреждение «FFmpeg не найден» не показывала
вовсе. Ошибки при этом не было ни одной: привязка просто не пересчитывалась.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from mediadl.core.models import MediaInfo
from mediadl.downloader.metadata_service import build_media_info_from_raw
from mediadl.ui.controllers.link_controller import LinkController

VIDEO_FORMATS = [
    {"format_id": "137", "ext": "mp4", "width": 1080, "height": 1920, "fps": 30,
     "vcodec": "avc1.640028", "acodec": "none", "tbr": 2500, "filesize": 15_000_000,
     "protocol": "https"},
    {"format_id": "136", "ext": "mp4", "width": 720, "height": 1280, "fps": 30,
     "vcodec": "avc1.4d401f", "acodec": "none", "tbr": 1200, "filesize": 7_000_000,
     "protocol": "https"},
    {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "mp4a.40.2",
     "abr": 128, "tbr": 128, "filesize": 800_000, "protocol": "https"},
]

OTHER_FORMATS = [
    {"format_id": "299", "ext": "mp4", "width": 1920, "height": 1080, "fps": 60,
     "vcodec": "avc1.64002a", "acodec": "none", "tbr": 8000, "filesize": 400_000_000,
     "protocol": "https"},
    {"format_id": "251", "ext": "webm", "vcodec": "none", "acodec": "opus",
     "abr": 160, "tbr": 160, "filesize": 9_000_000, "protocol": "https"},
]


def _media(settings, formats: list[dict], *, width: int, height: int) -> MediaInfo:
    raw = {
        "id": "abc",
        "title": "Ролик",
        "duration": 47.0,
        "width": width,
        "height": height,
        "fps": 30,
        "webpage_url": "https://example.com/v",
        "extractor_key": "Youtube",
        "formats": formats,
    }
    return build_media_info_from_raw(raw, "https://example.com/v", settings)


@pytest.fixture
def first(settings) -> MediaInfo:
    """Вертикальный ролик: оригинал примерно на 15 МБ."""
    return _media(settings, VIDEO_FORMATS, width=1080, height=1920)


@pytest.fixture
def second(settings) -> MediaInfo:
    """Совсем другой ролик: горизонтальный, на сотни мегабайт."""
    return _media(settings, OTHER_FORMATS, width=1920, height=1080)


def _controller(settings, *, ffmpeg: bool = True) -> LinkController:
    boot = SimpleNamespace(ffmpeg_available=ffmpeg)
    instance = LinkController(object(), settings, boot)  # type: ignore[arg-type]
    # A successful analysis belongs to the actual text in the input field.
    instance.linkText = "https://example.com/v"
    return instance


@pytest.fixture
def controller(settings) -> LinkController:
    return _controller(settings)


def _analysed(controller: LinkController, info: MediaInfo) -> None:
    """Довести до контроллера готовые метаданные.

    Именно этим сигналом фоновая задача возвращает результат в поток
    интерфейса; пул потоков здесь только мешал бы повторяемости.
    """
    controller.analysisReadyInternal.emit(controller._token, info)


class Counter:
    """Счётчик сигнала: без цикла событий соединение прямое, значит точное."""

    def __init__(self, signal) -> None:
        self.calls = 0
        signal.connect(self._hit)

    def _hit(self) -> None:
        self.calls += 1


class TestAnalysisNotifies:
    def test_successful_analysis_reports_new_options(self, controller, first):
        """Ключевое требование: сигнал приходит на каждом успешном анализе.

        Ключ качества по умолчанию — «original», и он есть в любом наборе,
        поэтому единственная ветка, испускавшая сигнал, не срабатывала
        никогда: пользователь навсегда оставался с «Примерный размер: —».
        """
        counter = Counter(controller.optionsChanged)

        _analysed(controller, first)

        assert counter.calls == 1
        assert controller.estimatedSizeText != "—"
        assert controller.qualityLabel

    def test_second_link_replaces_the_size_of_the_first(self, controller, first, second):
        """Ключевое требование: размер относится к текущей ссылке.

        Свойство считается по модели и само по себе право, но без сигнала QML
        не перечитывает его — на экране остаётся число от прошлого ролика.
        """
        _analysed(controller, first)
        was = controller.estimatedSizeText
        counter = Counter(controller.optionsChanged)

        _analysed(controller, second)

        assert counter.calls == 1
        assert controller.estimatedSizeText != was

    def test_missing_ffmpeg_warning_reaches_the_interface(self, settings, first):
        """Ключевое требование: без FFmpeg дорожки не объединить, и сказать об
        этом надо до того, как пользователь нажмёт «Скачать», а не после."""
        controller = _controller(settings, ffmpeg=False)
        counter = Counter(controller.optionsChanged)

        _analysed(controller, first)

        assert counter.calls == 1
        assert any("FFmpeg" in message for message in controller.warnings)


class TestSelectionStaysInStep:
    def test_selected_quality_always_points_at_a_row_of_the_list(self, controller, first):
        """Ключевое требование: скачивается то, что показано в списке.

        Выпадающий список берёт номер строки по ключу контроллера и делает это
        по сигналу. Разойдись они — пользователь видит одно качество, а файл
        приходит в другом, и понять причину невозможно.
        """
        _analysed(controller, first)

        row = controller.formatModel.index_of("key", controller.qualityKey)
        assert row >= 0
        assert controller.buildOverrides()["quality_label"] == controller.formatModel.get(row)["label"]

    def test_quality_lost_with_the_new_link_falls_back_and_notifies(
        self, controller, first, second
    ):
        """Ключевое требование: у нового ролика прежнего качества может не
        быть. Контроллер переходит на первое доступное и обязан сказать об
        этом, иначе список останется на строке от прошлой ссылки."""
        _analysed(controller, first)
        controller.setQualityKey("src:136")
        counter = Counter(controller.optionsChanged)

        _analysed(controller, second)

        assert counter.calls == 1
        assert controller.formatModel.index_of("key", controller.qualityKey) >= 0

    def test_clearing_the_link_wipes_the_size_and_the_warnings(self, controller, first):
        """Ключевое требование: после «Очистить» на странице не остаётся
        сведений о стёртой ссылке — ни размера, ни предупреждений."""
        _analysed(controller, first)
        counter = Counter(controller.optionsChanged)

        controller.clearLink()

        assert counter.calls == 1
        assert controller.formatModel.count == 0
        assert controller.estimatedSizeText == "—"
        assert controller.warnings == []
        assert controller.qualityKey == "original"

    def test_switching_to_audio_reports_the_new_list(self, controller, first):
        """Ключевое требование: смена режима перестраивает список качеств, и
        сигнал об этом по-прежнему один — пересборка списка испускает его
        сама, дублировать её в слоте не нужно."""
        _analysed(controller, first)
        counter = Counter(controller.optionsChanged)

        controller.setMode("audio_only")

        assert counter.calls == 1
        assert controller.formatModel.count > 0
        assert controller.formatModel.index_of("key", controller.qualityKey) >= 0


class TestSubtitleSelection:
    def test_automatic_defaults_are_selected_when_the_setting_is_enabled(
        self, settings, media_info
    ):
        settings.subtitles.include_automatic = True
        controller = _controller(settings)

        _analysed(controller, media_info)

        rows = [controller.subtitleModel.get(row)
                for row in range(controller.subtitleModel.count)]
        automatic = next(row for row in rows if row["isAutomatic"])
        assert automatic["selected"] is True

    def test_explicit_automatic_track_reaches_the_download_task(
        self, controller, media_info
    ):
        """Видимая автоматическая дорожка не должна быть пустым флажком."""
        _analysed(controller, media_info)
        model = controller.subtitleModel
        for row in range(model.count):
            item = model.get(row)
            model.setSelected(row, bool(item["isAutomatic"]))

        overrides = controller.buildOverrides()

        assert overrides["subtitle_languages"] == ["en"]
        assert overrides["subtitle_manual_languages"] == []
        assert overrides["subtitle_automatic_languages"] == ["en"]
        assert overrides["subtitle_write_manual"] is False
        assert overrides["subtitle_write_automatic"] is True

    def test_manual_and_automatic_same_language_are_not_duplicated(self, controller):
        model = controller.subtitleModel
        model.reset([
            {"language": "ru", "name": "Русский", "displayName": "Русский",
             "isAutomatic": False, "selected": True},
            {"language": "ru", "name": "Русский (авто)",
             "displayName": "Русский (авто)", "isAutomatic": True, "selected": True},
        ])

        overrides = controller.buildOverrides()

        assert overrides["subtitle_languages"] == ["ru"]
        assert overrides["subtitle_manual_languages"] == ["ru"]
        assert overrides["subtitle_automatic_languages"] == ["ru"]
        assert overrides["subtitle_write_manual"] is True
        assert overrides["subtitle_write_automatic"] is True

    def test_manual_and_automatic_languages_remain_separate(self, controller):
        model = controller.subtitleModel
        model.reset([
            {"language": "ru", "name": "Русский", "displayName": "Русский",
             "isAutomatic": False, "selected": True},
            {"language": "en", "name": "English (auto)",
             "displayName": "English (auto)", "isAutomatic": True, "selected": True},
        ])

        overrides = controller.buildOverrides()

        assert overrides["subtitle_manual_languages"] == ["ru"]
        assert overrides["subtitle_automatic_languages"] == ["en"]

    def test_unchecked_automatic_track_overrides_the_default_setting(
        self, settings, media_info
    ):
        settings.subtitles.include_automatic = True
        controller = _controller(settings)
        _analysed(controller, media_info)
        model = controller.subtitleModel
        for row in range(model.count):
            item = model.get(row)
            if item["isAutomatic"]:
                model.setSelected(row, False)

        overrides = controller.buildOverrides()

        assert overrides["subtitle_automatic_languages"] == []
        assert overrides["subtitle_write_automatic"] is False
