"""Адреса и локальная подготовка личных видео."""

from __future__ import annotations

import pytest

from mediadl.media.converter import _scale_filter
from mediadl.watch import personal_video, protocol
from mediadl.watch.personal_video import watch_http_url


def test_watch_http_endpoints_stay_beside_websocket_path():
    assert watch_http_url(
        "wss://dishichan.xyz/watch/ws", "upload-limit"
    ) == "https://dishichan.xyz/watch/upload-limit"
    assert watch_http_url(
        "ws://127.0.0.1:8123/ws", "/upload"
    ) == "http://127.0.0.1:8123/upload"


def test_invalid_websocket_address_has_no_upload_endpoint():
    assert watch_http_url("https://example.test/watch/ws", "upload") == ""
    assert watch_http_url("", "upload") == ""


class TestWhyTheClipWaits:
    """Причину ожидания называет сервер, приложение её не угадывает.

    Пока причина была одна на всё, человек читал «ждёт места на сервере»
    рядом с десятью свободными гигабайтами: на деле в комнате лежали два
    ролика, текущий и следующий.
    """

    def test_the_limits_answer_carries_the_reason(self):
        answer = {"max_bytes": 0, "ceiling": 800, "waits": protocol.ITEM_NO_SLOT}

        assert personal_video.limits_of(answer) == (0, 800, protocol.ITEM_NO_SLOT)

    @pytest.mark.parametrize("waits", [None, "", "later"])
    def test_an_answer_without_a_known_reason_is_refused(self, waits):
        """Ключевое требование: не подставлять «нет места» за сервер."""
        answer = {"max_bytes": 0, "ceiling": 800, "waits": waits}

        with pytest.raises(ValueError):
            personal_video.limits_of(answer)

    @pytest.mark.parametrize(
        ("status", "code", "expected"),
        [
            (409, protocol.ITEM_WAITS_TURN, protocol.ITEM_WAITS_TURN),
            (409, protocol.ITEM_NO_SLOT, protocol.ITEM_NO_SLOT),
            (507, protocol.ITEM_NO_SPACE, protocol.ITEM_NO_SPACE),
            (507, "", protocol.ITEM_NO_SPACE),
        ],
    )
    def test_a_waiting_refusal_keeps_the_servers_reason(self, status, code, expected):
        from PySide6.QtCore import QCoreApplication

        from mediadl.watch.personal_video import PersonalVideoPublisher

        QCoreApplication.instance() or QCoreApplication([])
        publisher = PersonalVideoPublisher(None, None)
        waited: list[str] = []
        failed: list[str] = []
        publisher.mustWait.connect(waited.append)
        publisher.failed.connect(failed.append)

        publisher._handle_upload_error(status, {"code": code, "error": "занято"})

        assert waited == [expected]
        assert failed == [], "ожидание превратилось в провал ролика"


class TestChoosingTheTreatment:
    """Баланс между местом на сервере и качеством после подготовки.

    Совместимое видео, которое влезает, не перекодируется: максимум —
    «переложить» (копия видеодорожки, лишнее убрано, звук приведён).
    Пережатие остаётся тому, что не влезает или несовместимо самим
    кадром.
    """

    def choose(self, **overrides):
        from mediadl.watch.personal_video import choose_treatment

        good = {
            "size": 2_000_000_000,
            "ceiling": 16_000_000_000,
            "sensible_bytes": 1_500_000_000,
            "direct_container": True,
            "direct_dimensions": True,
            "direct_frame_rate": True,
            "direct_video": True,
            "direct_audio": True,
        }
        return choose_treatment(**{**good, **overrides})

    def test_a_modest_compatible_file_goes_as_is(self):
        from mediadl.watch.personal_video import KEEP_AS_IS

        assert self.choose(size=1_400_000_000) == KEEP_AS_IS

    def test_wrong_audio_costs_a_remux_not_the_whole_video(self):
        """Ключевое требование: звук не повод перекодировать картинку.

        WEB-DL с шестиканальным E-AC-3 раньше перекодировался целиком —
        минуты работы процессора и заметно худшая картинка только из-за
        звуковой дорожки.
        """
        from mediadl.watch.personal_video import REMUX

        assert self.choose(direct_audio=False) == REMUX

    def test_a_fat_but_compatible_file_is_remuxed_not_squeezed(self):
        """Упитанный, но совместимый и влезающий — лишнее убрать, кадр не трогать."""
        from mediadl.watch.personal_video import REMUX

        assert self.choose(size=3_000_000_000) == REMUX

    def test_a_wrong_container_is_remuxed(self):
        from mediadl.watch.personal_video import REMUX

        assert self.choose(direct_container=False) == REMUX

    def test_what_does_not_fit_is_encoded(self):
        from mediadl.watch.personal_video import ENCODE

        assert self.choose(size=17_000_000_000) == ENCODE

    @pytest.mark.parametrize(
        "flaw",
        ["direct_video", "direct_dimensions", "direct_frame_rate"],
    )
    def test_an_incompatible_frame_is_encoded(self, flaw):
        """HEVC/AV1, больше 1080p или больше 30 кадров копией не спасти."""
        from mediadl.watch.personal_video import ENCODE

        assert self.choose(**{flaw: False}) == ENCODE


def test_server_limits_survive_the_signal_border_whole():
    """Ключевое требование: потолок сервера доезжает до пережатия целым.

    int в сигнале Qt — 32-битный. Сервер без ограничения называет потолком
    свободный диск (десятки гигабайт); PySide заворачивал его в ~2 ГБ, и
    пережатие целилось в мусорный потолок: душило ролики, которым место
    и так было.
    """
    from PySide6.QtCore import QCoreApplication

    from mediadl.watch.personal_video import PersonalVideoPublisher

    application = QCoreApplication.instance() or QCoreApplication([])
    publisher = PersonalVideoPublisher(None, None)
    seen: list[tuple[int, int, str]] = []
    publisher.limits.connect(lambda *args: seen.append(args))

    publisher.limits.emit(16_000_000_000, 18_700_000_000, protocol.ITEM_NO_SPACE)
    application.processEvents()

    assert seen == [(16_000_000_000, 18_700_000_000, protocol.ITEM_NO_SPACE)]


def test_scale_filter_never_upscales_a_small_source():
    """Ролик 480p не растягивается до 1080p: пикселей от этого не прибавится.

    Размер кадра выбирается лестницей качества (см. test_quality_ladder),
    а фильтр только ограничивает — отсюда `min` в обеих сторонах.
    """
    filter_text = _scale_filter(1920, 1080)

    assert "min(iw,1920)" in filter_text
    assert "min(ih,1080)" in filter_text
    assert "force_original_aspect_ratio=decrease" in filter_text


def test_scale_filter_turns_over_for_vertical_video():
    """Вертикальное видео ограничивается по своей длинной стороне."""
    filter_text = _scale_filter(1280, 720)

    assert "min(iw,720)" in filter_text
    assert "min(ih,1280)" in filter_text


class TestSweepingLeftovers:
    """Заготовка весит до гигабайт; после падения она не должна ждать сутки."""

    def test_leftover_preparations_are_swept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(personal_video.paths, "temp_root", lambda: tmp_path)
        stale = tmp_path / f"{personal_video.UPLOAD_DIR_PREFIX}abc123"
        stale.mkdir()
        (stale / "Ролик.mp4").write_bytes(b"video")
        # Части загрузок ждут возобновления — их уборка не трогает.
        task_dir = tmp_path / "b817e903957a"
        task_dir.mkdir()
        (task_dir / "Фильм.part").write_bytes(b"x")

        removed = personal_video.sweep_upload_leftovers()

        assert removed == 1
        assert not stale.exists()
        assert task_dir.exists()

    def test_missing_temp_root_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(personal_video.paths, "temp_root", lambda: tmp_path / "нет")

        assert personal_video.sweep_upload_leftovers() == 0


class TestBitrateSplit:
    """Раскладка битрейта — одно правило на подготовку и на таблицу качества."""

    def test_sound_gets_more_when_there_is_enough(self):
        from mediadl.watch.personal_video import bitrate_split

        assert bitrate_split(700, has_audio=True) == (484, 192)
        assert bitrate_split(370, has_audio=True) == (250, 96)

    def test_a_silent_video_keeps_everything_for_the_picture(self):
        """Ключевое требование: ветка «немое видео» — та, на которой отстала таблица."""
        from mediadl.watch.personal_video import bitrate_split

        assert bitrate_split(700, has_audio=False) == (676, 0)
