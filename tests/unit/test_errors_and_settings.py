"""Тесты классификации ошибок, настроек и маскирования секретов."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication

from mediadl.config.settings import (
    AUTO_HIDE_PAUSE_MAX_SECONDS,
    AUTO_HIDE_PAUSE_MIN_SECONDS,
    SETTINGS_VERSION,
    AppSettings,
)
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify, error_info
from mediadl.ui.controllers.converter_controller import ConverterController
from mediadl.ui.controllers.link_controller import LinkController
from mediadl.utils.logging import sanitize
from mediadl.utils.paths import qml_root


class TestErrorClassification:
    @pytest.mark.parametrize(
        ("message", "code"),
        [
            ("ERROR: Unsupported URL: https://example.com", ErrorCode.UNSUPPORTED_SITE),
            ("Video unavailable. This video has been removed", ErrorCode.VIDEO_REMOVED),
            ("Private video. Sign in if you've been granted access", ErrorCode.VIDEO_PRIVATE),
            ("Sign in to confirm your age", ErrorCode.AGE_RESTRICTED),
            ("This video is not available in your country", ErrorCode.GEO_RESTRICTED),
            ("Requested format is not available", ErrorCode.FORMAT_UNAVAILABLE),
            ("HTTP Error 429: Too Many Requests", ErrorCode.RATE_LIMITED),
            ("HTTP Error 403: Forbidden", ErrorCode.POST_UNAVAILABLE),
            ("The read operation timed out", ErrorCode.TIMEOUT),
            ("[Errno 28] No space left on device", ErrorCode.NO_SPACE),
            ("Unable to download webpage: connection reset", ErrorCode.NETWORK_ERROR),
            ("Unable to extract player response", ErrorCode.SITE_CHANGED),
            ("This live event will begin in 2 hours", ErrorCode.LIVE_NOT_FINISHED),
            ("ffprobe not found", ErrorCode.FFPROBE_MISSING),
            ("ffmpeg not installed", ErrorCode.FFMPEG_MISSING),
            ("нечто совершенно неизвестное", ErrorCode.UNKNOWN),
        ],
    )
    def test_messages_classified(self, message: str, code: ErrorCode):
        assert classify(Exception(message)).code == code

    def test_permission_error(self):
        assert classify(PermissionError("Access is denied")).code == ErrorCode.NO_WRITE_ACCESS

    def test_timeout_error(self):
        assert classify(TimeoutError("timed out")).code == ErrorCode.TIMEOUT

    def test_download_error_passthrough(self):
        original = DownloadError(ErrorCode.NO_SPACE, "детали")
        assert classify(original) is original

    def test_error_has_user_facing_text(self):
        error = classify(Exception("Private video"))
        assert error.title
        assert error.user_message
        assert error.hint
        assert "traceback" not in error.user_message.lower()

    def test_retryable_flags(self):
        assert classify(Exception("connection reset")).retryable
        assert not classify(Exception("Private video")).retryable

    def test_to_dict_shape(self):
        payload = classify(Exception("Private video")).to_dict()
        assert set(payload) == {"code", "title", "message", "hint", "details", "retryable", "needsCookies"}

    def test_every_error_code_has_its_own_catalog_entry(self):
        assert all(error_info(code).code == code for code in ErrorCode)

    def test_ffprobe_has_its_own_actionable_advice(self):
        probe = error_info(ErrorCode.FFPROBE_MISSING)
        encoder = error_info(ErrorCode.FFMPEG_MISSING)

        assert "FFprobe" in probe.title
        assert "переустанов" in probe.hint.lower()
        assert "путь к FFmpeg" not in probe.hint
        assert probe.hint != encoder.hint


class TestErrorDialogCatalog:
    def test_dialog_accepts_the_catalog_hint_instead_of_copying_it(self):
        dialog = (qml_root() / "dialogs" / "ErrorDialog.qml").read_text(encoding="utf-8")

        assert "property string hint" in dialog
        assert "text: root.hint" in dialog
        assert "function hintFor" not in dialog
        assert 'case "ffmpeg_missing"' not in dialog

    def test_link_analysis_passes_hint_as_a_separate_field(self, settings):
        QCoreApplication.instance() or QCoreApplication([])
        controller = LinkController(object(), settings, object())
        received: list[tuple[str, ...]] = []
        controller.analysisFailed.connect(lambda *values: received.append(values))
        info = DownloadError(ErrorCode.NETWORK_ERROR).to_dict()

        controller._on_analysis_failed(0, info)

        assert received == [
            (
                info["title"],
                info["message"],
                info["details"],
                info["code"],
                info["hint"],
                info["needsCookies"],
            )
        ]
        assert info["hint"] not in received[0][1]

    def test_converter_reports_ffprobe_with_the_catalog_hint(self, settings, tmp_path):
        QCoreApplication.instance() or QCoreApplication([])
        boot = SimpleNamespace(ffprobe_path=None, ffmpeg_path=None)
        controller = ConverterController(settings, boot)
        received: list[tuple[str, ...]] = []
        controller.errorOccurred.connect(lambda *values: received.append(values))
        source = tmp_path / "локальный ролик.mp4"
        source.write_bytes(b"video")

        assert controller.selectFile(source.as_uri()) is False

        expected = DownloadError(ErrorCode.FFPROBE_MISSING).to_dict()
        assert received == [
            (
                expected["title"],
                expected["message"],
                expected["details"],
                expected["code"],
                expected["hint"],
                expected["needsCookies"],
            )
        ]
        controller.shutdown()


class TestSecretMasking:
    def test_cookie_header_masked(self):
        assert "secret123" not in sanitize("Cookie: sessionid=secret123; other=1")

    def test_authorization_masked(self):
        assert "abcdef" not in sanitize("Authorization: Bearer abcdef123456")

    def test_password_masked(self):
        assert "hunter2" not in sanitize("password=hunter2")

    def test_url_signature_masked(self):
        cleaned = sanitize("https://cdn.example.com/v.mp4?signature=abc123def&range=0-100")
        assert "abc123def" not in cleaned
        assert "range=0-100" not in cleaned

    def test_url_userinfo_path_query_and_fragment_are_not_logged(self):
        cleaned = sanitize(
            "Источник: https://user:password@example.com/private-capability"
            "?token=secret-value#invite"
        )

        assert cleaned == "Источник: https://example.com/…"

    def test_token_masked(self):
        assert "eyJhbGciOi" not in sanitize("access_token=eyJhbGciOiJIUzI1NiJ9")

    def test_normal_text_untouched(self):
        text = "Скачивание видео 1080 × 1920 завершено"
        assert sanitize(text) == text

    def test_error_details_are_sanitized(self):
        error = DownloadError(ErrorCode.UNKNOWN, "Cookie: sessionid=verysecret")
        assert "verysecret" not in error.details


class TestSettings:
    def test_defaults(self):
        settings = AppSettings()
        assert settings.version == SETTINGS_VERSION
        assert settings.general.theme == "system"
        assert settings.download.speed_limit_kib == 0
        assert settings.video.container == "mp4"
        assert settings.subtitles.enabled is False
        assert settings.watch.auto_hide_on_pause is True
        assert settings.watch.auto_hide_pause_seconds == 30

    @pytest.mark.parametrize(
        ("given", "expected"),
        [
            (0, AUTO_HIDE_PAUSE_MIN_SECONDS),
            (AUTO_HIDE_PAUSE_MAX_SECONDS + 1, AUTO_HIDE_PAUSE_MAX_SECONDS),
        ],
    )
    def test_auto_hide_delay_is_kept_in_a_safe_range(self, given, expected):
        settings = AppSettings.model_validate({
            "watch": {"auto_hide_pause_seconds": given},
        })

        assert settings.watch.auto_hide_pause_seconds == expected

    def test_invalid_theme_falls_back(self):
        assert AppSettings.model_validate({"general": {"theme": "радуга"}}).general.theme == "system"

    def test_get_and_set_by_path(self):
        settings = AppSettings()
        assert settings.get_path("download.speed_limit_kib") == 0

        assert settings.set_path("download.speed_limit_kib", 512)
        assert settings.download.speed_limit_kib == 512

        assert not settings.set_path("download.speed_limit_kib", 512)

    def test_set_path_coerces_strings(self):
        settings = AppSettings()
        settings.set_path("download.speed_limit_kib", "700")
        assert settings.download.speed_limit_kib == 700

        settings.set_path("video.allow_transcode", "true")
        assert settings.video.allow_transcode is True

        settings.set_path("subtitles.languages", "ru, en, de")
        assert settings.subtitles.languages == ["ru", "en", "de"]

    def test_subtitle_embed_and_burn_are_mutually_exclusive(self):
        settings = AppSettings()

        settings.set_path("subtitles.embed", True)
        settings.set_path("subtitles.burn_in", True)
        assert settings.subtitles.burn_in is True
        assert settings.subtitles.embed is False

        settings.set_path("subtitles.embed", True)
        assert settings.subtitles.embed is True
        assert settings.subtitles.burn_in is False

    def test_unknown_path_raises(self):
        with pytest.raises(AttributeError):
            AppSettings().set_path("download.нет_такого", 1)

    def test_save_and_load_roundtrip(self, tmp_path):
        path = tmp_path / "settings.json"
        settings = AppSettings()
        settings.general.accent_color = "#12A05C"
        settings.general.release_notes_seen_version = "1.19.1"
        settings.save(path)

        loaded = AppSettings.load(path)
        assert loaded.general.accent_color == "#12A05C"
        assert loaded.general.release_notes_seen_version == "1.19.1"
        assert loaded.download.conflict_policy == "rename"

    def test_the_folded_sidebar_survives_a_restart(self, tmp_path):
        """Свернул меню — оно и осталось свёрнутым.

        Иначе разворачивать пришлось бы при каждом запуске: узкое окно
        сворачивает меню само, а выбор человека на широком должен где-то
        жить.
        """
        path = tmp_path / "settings.json"
        settings = AppSettings()
        settings.set_path("window.sidebar_collapsed", True)
        settings.save(path)

        assert AppSettings.load(path).window.sidebar_collapsed is True

    def test_a_file_from_before_knows_nothing_about_it(self, tmp_path):
        """Настройка новая: у прежних файлов её нет, и это не поломка."""
        path = tmp_path / "settings.json"
        path.write_text('{"version": 12, "window": {"width": 900}}', encoding="utf-8")

        assert AppSettings.load(path).window.sidebar_collapsed is False

    def test_v1_watch_settings_are_migrated_without_auto_open(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(
            '{"version": 1, "watch": {'
            '"last_room_code": "ABC-123", '
            '"auto_join_last": true}}',
            encoding="utf-8",
        )

        loaded = AppSettings.load(path)

        assert loaded.version == SETTINGS_VERSION
        assert loaded.watch.last_room_code == "ABC-123"
        assert loaded.watch.auto_join_last is False
        assert f'"version": {SETTINGS_VERSION}' in path.read_text(encoding="utf-8")

    def test_v13_gets_pause_auto_hide_without_losing_watch_choices(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text(
            '{"version": 13, "watch": {'
            '"display_name": "Аня", "click_through": false}}',
            encoding="utf-8",
        )

        loaded = AppSettings.load(path)
        saved = json.loads(path.read_text(encoding="utf-8"))

        assert loaded.watch.display_name == "Аня"
        assert loaded.watch.click_through is False
        assert loaded.watch.auto_hide_on_pause is True
        assert loaded.watch.auto_hide_pause_seconds == 30
        assert saved["version"] == SETTINGS_VERSION

    def test_broken_file_falls_back_to_defaults(self, tmp_path):
        path = tmp_path / "settings.json"
        path.write_text("{ это не json", encoding="utf-8")

        loaded = AppSettings.load(path)
        assert loaded.download.speed_limit_kib == 0
        assert path.with_suffix(".broken.json").exists()

    def test_settings_file_holds_no_passwords(self):
        """Пароль от прокси был единственным секретом в settings.json.

        Прокси убран целиком: настраивать его никто не станет, а лечил он
        то же, что и системный VPN. Заодно из файла настроек исчезла
        единственная строка, которую приходилось прятать при диагностике.
        """
        fields = set(AppSettings().network.model_dump())

        assert not {name for name in fields if "password" in name or "proxy" in name}

    def test_reset_keeps_download_dir_and_cookies(self, tmp_path):
        settings = AppSettings()
        settings.general.download_directory = str(tmp_path)
        settings.cookies.browser = "firefox"
        settings.download.speed_limit_kib = 500

        fresh = settings.reset()
        assert fresh.general.download_directory == str(tmp_path)
        assert fresh.cookies.browser == "firefox"
        assert fresh.download.speed_limit_kib == 0

    def test_saved_settings_reach_the_disk_before_the_swap(self, tmp_path, monkeypatch):
        """Ключевое требование: новый settings.json сброшен на диск до подмены старого.

        Без этого подмена успевает на диск раньше содержимого: выключили
        питание — и вместо настроек пустой файл, запуск с умолчаниями.
        """
        import os
        from pathlib import Path

        from mediadl.utils import state_file

        order: list[str] = []
        swapping = [0]
        real_fsync = os.fsync

        def fsync(descriptor: int) -> None:
            order.append("на диск")
            real_fsync(descriptor)

        def swap(original):
            # Подмена идёт через utils/state_file (на Windows — POSIX-
            # переименованием, мимо Path.replace) или прямо через
            # Path.replace. Вложенный вызов — та же самая подмена.
            def replace(source, target):
                if not swapping[0]:
                    order.append("подмена")
                swapping[0] += 1
                try:
                    return original(source, target)
                finally:
                    swapping[0] -= 1
            return replace

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(Path, "replace", swap(Path.replace))
        monkeypatch.setattr(state_file, "replace", swap(state_file.replace))

        AppSettings().save(tmp_path / "settings.json")

        assert order == ["на диск", "подмена"]
        assert (tmp_path / "settings.json").read_text(encoding="utf-8").startswith("{")

    def test_reset_keeps_room_servers(self):
        """Ключевое требование: сброс не стирает свой сервер комнат и его отпечаток.

        Окно сброса обещает сохранить данные человека, а серверы пропадали:
        заново добавить свой сервер можно, только помня его адрес.
        """
        from mediadl.config.settings import ServerEntry

        settings = AppSettings()
        own = ServerEntry(id="s1", name="Мой", url="wss://1.2.3.4:8443", fingerprint="ab" * 32, mine=True)
        settings.watch.servers = [own]
        settings.watch.current_server = "s1"
        settings.watch.volume = 10

        fresh = settings.reset()

        assert fresh.watch.servers == [own]
        assert fresh.watch.current_server == "s1"
        assert fresh.watch.volume == AppSettings().watch.volume
