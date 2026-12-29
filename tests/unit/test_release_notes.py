"""Релизная заметка показывается один раз и остаётся доступна по версии."""

from __future__ import annotations

from pathlib import Path

from mediadl import __version__
from mediadl.release_notes import RELEASES, STYLES, render_release_note, style_for_version


def test_style_catalog_has_the_promised_size_and_unique_names():
    assert 50 <= len(STYLES) <= 100
    assert len({style.name for style in STYLES}) == len(STYLES)


def test_style_is_stable_for_a_version_but_varies_between_releases():
    assert style_for_version("1.19.1") == style_for_version("1.19.1")
    drawn = {style_for_version(f"2.{minor}.0").name for minor in range(30)}
    assert len(drawn) >= 20


def test_current_version_has_a_complete_note():
    source = RELEASES[__version__]
    rendered = render_release_note(__version__)

    assert rendered is not None
    assert rendered.version == __version__
    assert rendered.style in {style.name for style in STYLES}
    assert len(source.sections) >= 3
    for section in source.sections:
        assert section.title in rendered.body
        for fact in section.facts:
            assert fact in rendered.body


def test_unknown_version_has_no_made_up_note():
    assert render_release_note("999.0.0") is None


def test_controller_requests_once_and_manual_open_always_works(
    settings, database, tmp_path: Path, monkeypatch
):
    from mediadl.app.bootstrap import BootstrapResult
    from mediadl.ui.controllers.app_controller import AppController
    from mediadl.utils import paths

    saved = tmp_path / "settings.json"
    monkeypatch.setattr(paths, "settings_path", lambda: saved)
    controller = AppController(BootstrapResult(
        settings=settings,
        database=database,
        log_path=tmp_path / "app.log",
        ffmpeg_path=None,
        ffprobe_path=None,
    ))
    requests: list[str] = []
    controller.releaseNotesRequested.connect(lambda: requests.append("show"))

    assert controller.request_release_notes_if_needed() is True
    assert settings.general.release_notes_seen_version == __version__
    assert requests == ["show"]
    assert __version__ in saved.read_text(encoding="utf-8")

    assert controller.request_release_notes_if_needed() is False
    assert requests == ["show"]

    controller.openReleaseNotes()
    assert requests == ["show", "show"]


def test_settings_reset_does_not_forget_seen_release():
    from mediadl.config.settings import AppSettings

    settings = AppSettings()
    settings.general.release_notes_seen_version = "1.19.1"

    assert settings.reset().general.release_notes_seen_version == "1.19.1"


def test_first_rendered_frame_requests_the_note_once(monkeypatch):
    from mediadl.app import application as module

    calls: list[str] = []

    class Controller:
        def request_release_notes_if_needed(self):
            calls.append("notes")

    class ImmediateTimer:
        @staticmethod
        def singleShot(_delay, action):
            action()

    application = module.Application()
    application._controllers["app"] = Controller()  # type: ignore[assignment]
    monkeypatch.setattr(module.graphics, "confirm_working", lambda: None)
    monkeypatch.setattr(application, "close_startup_window", lambda _immediate=False: None)
    monkeypatch.setattr(module, "QTimer", ImmediateTimer)

    application._on_frame()
    application._on_frame()

    assert calls == ["notes"]


def test_both_visible_versions_open_the_same_dialog():
    root = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"
    main = (root / "Main.qml").read_text(encoding="utf-8")
    settings = (root / "pages" / "SettingsPage.qml").read_text(encoding="utf-8")
    dialog = (root / "dialogs" / "ReleaseNotesDialog.qml").read_text(encoding="utf-8")

    assert "ReleaseNotesDialog { id: releaseNotesDialog }" in main
    assert main.count("appController.openReleaseNotes()") == 1
    assert settings.count("appController.openReleaseNotes()") == 1
    assert 'objectName: "releaseNotesBody"' in dialog
