"""Independent audio-language scenarios across the download module.

The extractor and process boundaries are controlled; metadata parsing, controller,
options, selector, queue persistence and CLI construction remain real. Historical
sources are exported into the platform runner's temporary root for reverse checks.
"""

from __future__ import annotations

import importlib.util
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(scope="session", autouse=True)
def immutable_audio_language_sources(request, tmp_path_factory):
    revision = request.config.getoption("--download-baseline-revision")
    if not revision:
        yield
        return
    root = Path(__file__).resolve().parents[2]
    exported = tmp_path_factory.mktemp("audio-language-baseline")
    archive = subprocess.run(
        ["git", "-c", f"safe.directory={root}", "archive", revision, "src"],
        cwd=root, check=True, capture_output=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        for member in tar:
            if not member.isfile():
                continue
            target = (exported / member.name).resolve()
            assert target.is_relative_to(exported.resolve())
            stream = tar.extractfile(member)
            assert stream is not None
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(stream.read())
    saved = {name: module for name, module in sys.modules.items()
             if name == "mediadl" or name.startswith("mediadl.")}
    for name in saved:
        del sys.modules[name]
    package = exported / "src" / "mediadl"
    spec = importlib.util.spec_from_file_location(
        "mediadl", package / "__init__.py", submodule_search_locations=[str(package)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["mediadl"] = module
    spec.loader.exec_module(module)
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name == "mediadl" or name.startswith("mediadl."):
                del sys.modules[name]
        sys.modules.update(saved)


@pytest.fixture
def api(qapp):
    from mediadl.core.models import DownloadMode, TaskStatus
    from mediadl.downloader import download_worker, ytdlp_cli
    from mediadl.downloader.exceptions import DownloadError, ErrorCode
    from mediadl.downloader.format_selector import FormatSelector
    from mediadl.downloader.metadata_service import build_media_info_from_raw
    from mediadl.queue import deduplication, manager, task
    from mediadl.ui.controllers.link_controller import LinkController

    return SimpleNamespace(
        DownloadMode=DownloadMode, TaskStatus=TaskStatus, download_worker=download_worker,
        ytdlp_cli=ytdlp_cli, DownloadError=DownloadError, ErrorCode=ErrorCode,
        FormatSelector=FormatSelector, build_media_info_from_raw=build_media_info_from_raw,
        deduplication=deduplication, manager=manager, task=task, LinkController=LinkController,
    )


def audio(identifier, language, bitrate=128):
    return {
        "format_id": identifier, "ext": "m4a", "vcodec": "none",
        "acodec": "mp4a.40.2", "abr": bitrate, "language": language,
        "filesize": bitrate * 1000,
    }


def video(identifier, height=1080, language=None, *, mixed=False):
    return {
        "format_id": identifier, "ext": "mp4", "width": height * 16 // 9,
        "height": height, "vcodec": "avc1.640028",
        "acodec": "mp4a.40.2" if mixed else "none", "language": language,
        "tbr": height * 3, "filesize": height * 10000,
    }


def media(api, settings, formats=None, *, url="https://example.invalid/clip"):
    if formats is None:
        formats = [video("270"), video("720", 720), audio("140-0", "en", 256),
                   audio("140-ru", "ru", 128), audio("139-ru", "ru", 64)]
    return api.build_media_info_from_raw(
        {"id": "clip", "title": "Language sample", "duration": 30,
         "formats": formats, "webpage_url": url}, url, settings,
    )


def controller_for(api, settings, info):
    controller = api.LinkController(object(), settings, SimpleNamespace(ffmpeg_available=True))
    controller.linkText = info.webpage_url
    controller.analysisReadyInternal.emit(controller._token, info)
    return controller


def rows(controller):
    return [controller.formatModel.get(i) for i in range(controller.formatModel.count)]


def selected_sound(selection):
    return selection.audio or (selection.video if selection.video and selection.video.has_audio else None)


def capture_cli(api, worker, selection, tmp_path, monkeypatch):
    """Exercise actual download, report and CLI layers; stop at process launch."""
    folder = tmp_path / "worker"
    folder.mkdir(exist_ok=True)
    worker._temp_dir = folder
    # The binary is never started; availability only permits real merge arguments.
    worker._ffmpeg = SimpleNamespace(available=True, path=folder / "ffmpeg")
    calls = []

    def run(arguments, **_kwargs):
        calls.append(list(arguments))
        produced = folder / "media.mp4"
        produced.write_bytes(b"controlled process result")
        report = arguments[arguments.index("--print-to-file") + 2]
        Path(report).write_text(f"{produced}\nLanguage sample\n", encoding="utf-8")
        return api.ytdlp_cli.Finished(0, "", "")

    monkeypatch.setattr(api.ytdlp_cli, "run_download", run)
    result = worker._download(selection, audio_only=worker.task.options.mode == api.DownloadMode.AUDIO_ONLY,
                              merge_output="mp4")
    assert result.read_bytes() == b"controlled process result"
    assert len(calls) == 1
    return calls[0][calls[0].index("-f") + 1], calls[0]


def test_metadata_keeps_language_and_auto_keeps_existing_best_quality(api, settings):
    """Positive control: parsing and unrestricted quality already work on baseline."""
    info = media(api, settings)
    assert {f.language for f in info.audio_formats} == {"en", "ru"}
    chosen = api.FormatSelector(info).select(api.DownloadMode.VIDEO_AUDIO)
    assert chosen.video.format_id == "270"
    assert selected_sound(chosen).format_id == "140-0"


@pytest.mark.parametrize("mode", ["video_audio", "audio_only", "separate_tracks"])
def test_russian_selection_reaches_real_worker_cli(mode, api, settings, tmp_path, monkeypatch):
    info = media(api, settings)
    controller = controller_for(api, settings, info)
    try:
        controller.setMode(mode)
        assert controller.audioLanguage == "ru", "Russian track must be selectable before Download"
        assert {choice["value"] for choice in controller.audioLanguageChoices} == {"", "en", "ru"}
        assert controller.audioLanguageChoices[controller.audioLanguageRow]["value"] == "ru"
        overrides = controller.buildOverrides()
        assert overrides["audio_language"] == "ru"
        task = api.task.create_task(info.webpage_url, settings, media_info=info, overrides=overrides)
        worker = api.download_worker.DownloadWorker(task, settings, None, None, None)
        selection = worker._build_selection(info)
        assert selected_sound(selection).format_id == "140-ru"
        selector, arguments = capture_cli(api, worker, selection, tmp_path, monkeypatch)
        assert "140-ru" in selector and "140-0" not in selector
        assert arguments[-2:] == ["--", info.webpage_url]
        assert not worker._downloaded_files[0].name.endswith(".part")
    finally:
        controller.shutdown()


def test_audio_quality_options_only_contain_chosen_language(api, settings):
    controller = controller_for(api, settings, media(api, settings))
    try:
        controller.setMode("audio_only")
        controller.setAudioLanguage("ru")
        assert {row["audioFormatId"] for row in rows(controller)} == {"140-ru", "139-ru"}
        controller.setQualityKey("src:139-ru")
        override = controller.buildOverrides()
        assert override["audio_format_id"] == "139-ru"
        controller.setAudioLanguage("en")
        assert controller.formatModel.index_of("key", controller.qualityKey) >= 0
        assert {row["audioFormatId"] for row in rows(controller)} == {"140-0"}
        assert controller.buildOverrides()["audio_language"] == "en"
    finally:
        controller.shutdown()


def test_changing_language_retains_video_resolution_and_notifies(api, settings):
    controller = controller_for(api, settings, media(api, settings))
    try:
        controller.setQualityKey("src:720")
        observed = []
        controller.optionsChanged.connect(lambda: observed.append(controller.qualityRow))
        controller.setAudioLanguage("en")
        assert observed and observed[-1] >= 0
        override = controller.buildOverrides()
        assert override["video_format_id"] == "720"
        assert override["audio_format_id"] == "140-0"
        assert override["audio_language"] == "en"
    finally:
        controller.shutdown()


@pytest.mark.parametrize("mode", ["video_audio", "audio_only"])
def test_foreign_combined_format_does_not_impersonate_russian(mode, api, settings):
    info = media(api, settings, [video("en-mixed", language="en", mixed=True),
                                 audio("ru-separate", "ru")])
    selector = api.FormatSelector(info, audio_language="ru")
    try:
        selection = selector.select(api.DownloadMode(mode))
    except api.DownloadError as failure:
        assert mode == "video_audio" and failure.code == api.ErrorCode.FORMAT_UNAVAILABLE
        return
    assert selected_sound(selection).language == "ru"
    if mode == "video_audio":
        assert selection.video is None or not selection.video.has_audio or selection.video.language == "ru"


@pytest.mark.parametrize("mode", ["video_audio", "audio_only"])
def test_russian_combined_format_is_a_real_sound_source(mode, api, settings):
    info = media(api, settings, [video("en-high", language="en", mixed=True),
                                 video("ru-low", 720, "ru", mixed=True)])
    selection = api.FormatSelector(info, audio_language="ru").select(api.DownloadMode(mode))
    assert selected_sound(selection).format_id == "ru-low"
    assert selection.format_selector == "ru-low"


@pytest.mark.parametrize("language", ["ru", "de", "unknown-tag"])
def test_explicit_missing_language_fails_before_any_cli_fallback(language, api, settings):
    info = media(api, settings, [video("270"), audio("en", "en")])
    with pytest.raises(api.DownloadError) as failure:
        api.FormatSelector(info, audio_language=language).select(api.DownloadMode.VIDEO_AUDIO)
    assert failure.value.code == api.ErrorCode.FORMAT_UNAVAILABLE


def test_missing_format_metadata_cannot_erase_explicit_language(api, settings):
    info = media(api, settings, [])
    with pytest.raises(api.DownloadError) as failure:
        api.FormatSelector(info, audio_language="ru").select(api.DownloadMode.AUDIO_ONLY)
    assert failure.value.code == api.ErrorCode.FORMAT_UNAVAILABLE


def test_stale_audio_quality_key_falls_back_inside_selected_language(api, settings):
    info = media(api, settings)
    selection = api.FormatSelector(info, audio_language="ru").select(
        api.DownloadMode.AUDIO_ONLY, quality_key="src:140-0",
    )
    assert selected_sound(selection).format_id == "140-ru"


@pytest.mark.parametrize("language", [None, "en", "ru"])
def test_single_track_or_unknown_language_still_downloads(language, api, settings):
    info = media(api, settings, [video("only", 720, language, mixed=True)])
    controller = controller_for(api, settings, info)
    try:
        overrides = controller.buildOverrides()
        task = api.task.create_task(info.webpage_url, settings, media_info=info, overrides=overrides)
        worker = api.download_worker.DownloadWorker(task, settings, None, None, None)
        assert worker._build_selection(info).format_selector == "only"
        assert controller.formatModel.count >= 1
        if language is None:
            assert all(choice["value"] == "" for choice in controller.audioLanguageChoices)
    finally:
        controller.shutdown()


def test_video_only_ignores_audio_language_filter(api, settings):
    info = media(api, settings, [video("en-mixed", language="en", mixed=True)])
    selection = api.FormatSelector(info, audio_language="absent").select(api.DownloadMode.VIDEO_ONLY)
    assert selection.video.format_id == "en-mixed"
    assert selection.audio is None


def test_language_tags_are_normalized_but_regional_tracks_remain_distinct(api, settings):
    info = media(api, settings, [video("270"), audio("ru", " RU "),
                                 audio("ru-region", "ru-RU", 256), audio("en", "en", 320)])
    selection = api.FormatSelector(info, audio_language=" RU ").select(api.DownloadMode.AUDIO_ONLY)
    assert selected_sound(selection).format_id == "ru"
    selection = api.FormatSelector(info, audio_language="RU-ru").select(api.DownloadMode.AUDIO_ONLY)
    assert selected_sound(selection).format_id == "ru-region"


def test_new_url_and_stale_analysis_cannot_restore_previous_language(api, settings):
    controller = controller_for(api, settings, media(api, settings))
    try:
        controller.setAudioLanguage("en")
        old_token = controller._token
        old = media(api, settings)
        controller.linkText = "https://example.invalid/new"
        assert controller.audioLanguage == ""
        assert {choice["value"] for choice in controller.audioLanguageChoices} <= {""}
        controller.analysisReadyInternal.emit(old_token, old)
        assert controller.hasMedia is False
        assert controller.audioLanguage == ""
        new = media(api, settings, [video("new"), audio("fr", "fr")], url=controller.linkText)
        controller.analysisReadyInternal.emit(controller._token, new)
        assert {choice["value"] for choice in controller.audioLanguageChoices} == {"", "fr"}
        assert controller.audioLanguage == ""
        assert controller.buildOverrides()["audio_language"] == ""
    finally:
        controller.shutdown()


def test_task_restart_refetches_formats_and_preserves_language(api, settings, monkeypatch):
    info = media(api, settings)
    task = api.task.create_task(info.webpage_url, settings, media_info=info,
                                overrides={"audio_language": "ru", "quality_key": "original"})
    state = api.task.task_to_state(task, 0)
    restored = api.task.task_from_state(state, settings)
    assert restored is not None and restored.options.audio_language == "ru"
    assert restored.media_info.formats == [] and restored.media_info.audio_formats == []
    fresh = media(api, settings, [video("270"), audio("new-en", "en", 320), audio("new-ru", "ru")])
    worker = api.download_worker.DownloadWorker(restored, settings, None, None, None)
    calls = []
    monkeypatch.setattr(worker._metadata, "fetch", lambda *_a, **_k: calls.append(True) or fresh)
    selected = worker._build_selection(worker._ensure_info())
    assert calls == [True]
    assert selected_sound(selected).format_id == "new-ru"


def test_dedup_distinguishes_languages_and_retry_keeps_choice(api, settings, database, monkeypatch):
    queue = api.manager.QueueManager(settings, None, SimpleNamespace())
    monkeypatch.setattr(queue, "_pump", lambda: None)
    info = media(api, settings)
    first_id, error = queue.add(info.webpage_url, media_info=info, overrides={"audio_language": "ru"})
    assert first_id and not error
    same = queue.check_duplicate(info.webpage_url, {"audio_language": "ru"})
    different = queue.check_duplicate(info.webpage_url, {"audio_language": "en"})
    assert same.same_options
    assert not different.same_options
    second_id, error = queue.add(info.webpage_url, media_info=info, overrides={"audio_language": "en"})
    assert second_id and not error
    task = queue.task(first_id)
    task.status = api.TaskStatus.FAILED
    assert queue.retry(first_id)
    assert task.options.audio_language == "ru"
    assert selected_sound(api.download_worker.DownloadWorker(task, settings, None, None, None)
                          ._build_selection(info)).language == "ru"


def test_video_only_dedup_ignores_inaudible_language(api, settings):
    first = api.task.build_options(settings, {"mode": "video_only", "audio_language": "ru"})
    second = api.task.build_options(settings, {"mode": "video_only", "audio_language": "en"})
    assert api.deduplication.build_options_key(first) == api.deduplication.build_options_key(second)


def test_real_download_page_selects_language_and_queues_that_choice(
    request, tmp_path, settings, database, monkeypatch,
):
    """A hidden real QML page drives the actual controller and queue in one child."""
    if os.environ.get("MDA_AUDIO_LANGUAGE_QML_CHILD") != "1":
        from tests.unit.isolated_child import run_isolated_child

        revision = request.config.getoption("--download-baseline-revision")
        extra = [f"--download-baseline-revision={revision}"] if revision else []
        run_isolated_child(__file__, request.node.name, tmp_path, timeout=45,
                           env={**os.environ, "MDA_AUDIO_LANGUAGE_QML_CHILD": "1"},
                           pytest_args=extra)
        return

    from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import (
        QQmlComponent,
        QQmlEngine,
        QQmlExpression,
        qmlRegisterSingletonInstance,
    )
    from PySide6.QtQuick import QQuickItem

    from mediadl.config.theme import load_pack
    from mediadl.downloader.metadata_service import build_media_info_from_raw
    from mediadl.queue.manager import QueueManager
    from mediadl.ui.controllers.link_controller import LinkController
    from mediadl.ui.controllers.queue_controller import QueueController
    from mediadl.utils.paths import qml_root

    qt = QGuiApplication([])

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()
        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class Context(QObject):
        changed = Signal()
        currentRoute = Property(str, lambda _self: "download", notify=changed)
        downloadDirectory = Property(str, lambda _self: str(tmp_path / "downloads"), notify=changed)
        containerChoices = Property("QVariantList", lambda _self: [{"value": "mp4", "label": "MP4"}],
                                    notify=changed)
        audioFormatChoices = Property("QVariantList", lambda _self: [{"value": "mp3", "label": "MP3"}],
                                      notify=changed)
        audioBitrateChoices = Property("QVariantList", lambda _self: [{"value": "original", "label": "Оригинал"}],
                                       notify=changed)

        @Slot(str)
        def navigateTo(self, _route):
            pass

    theme = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme)
    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    info = build_media_info_from_raw(
        {"id": "clip", "title": "Language sample", "duration": 30,
         "formats": [video("270"), audio("en", "en", 256), audio("ru", "ru")],
         "webpage_url": "https://example.invalid/clip"}, "https://example.invalid/clip", settings,
    )
    link = LinkController(object(), settings, SimpleNamespace(ffmpeg_available=True))
    link.linkText = info.webpage_url
    link.analysisReadyInternal.emit(link._token, info)
    queue = QueueManager(settings, None, SimpleNamespace())
    monkeypatch.setattr(queue, "_pump", lambda: None)
    queue_ui = QueueController(queue, settings)
    context = Context()
    for name, value in (("linkController", link), ("queueController", queue_ui),
                        ("settingsController", context), ("appController", context)):
        engine.rootContext().setContextProperty(name, value)
    component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml_root() / "pages/HomePage.qml")))
    page = component.createWithInitialProperties({"width": 1000, "height": 900})
    assert page is not None, "\n".join(error.toString() for error in component.errors())

    def children(item):
        for child in item.childItems():
            yield child
            yield from children(child)

    def evaluate(item, expression):
        script = QQmlExpression(engine.rootContext(), item, expression)
        value, _undefined = script.evaluate()
        assert not script.hasError(), script.error().toString()
        return value

    try:
        qt.processEvents()
        assert isinstance(page, QQuickItem)
        choices = [child for child in children(page)
                   if child.property("valueRole") == "value"
                   and child.property("currentValue") == "ru"]
        assert len(choices) == 1, "Download page must expose its audio language selector"
        combo = choices[0]
        assert combo.isVisible()
        assert evaluate(combo, "textAt(indexOf('ru'))").strip()
        evaluate(combo, "activated(indexOf('en'))")
        qt.processEvents()
        assert link.audioLanguage == "en"
        assert combo.property("currentValue") == "en"
        evaluate(page, "startDownload()")
        assert len(queue.tasks) == 1
        assert queue.tasks[0].options.audio_language == "en"
        assert queue.tasks[0].options.audio_format_id == "en"
        link.setAudioLanguage("ru")
        qt.processEvents()
        assert combo.property("currentValue") == "ru", "controller changes must refresh visible choice"
        link.setMode("video_only")
        qt.processEvents()
        assert not combo.isVisible()
        link.setMode("audio_only")
        qt.processEvents()
        assert combo.isVisible()
        link.clearLink()
        qt.processEvents()
        assert not combo.isVisible()
    finally:
        link.shutdown()
        queue_ui._timer.stop()
        page.deleteLater()
        qt.processEvents()
        engine.deleteLater()
        qt.processEvents()


@pytest.mark.parametrize("formats", [
    [video("270"), audio("en", "en")],
    [video("", 720, "ru", mixed=True)],
    [video("270"), audio("", "ru")],
])
def test_unavailable_language_or_missing_id_stops_real_worker_before_cli(
    formats, api, settings, monkeypatch,
):
    task = api.task.create_task("https://example.invalid/clip", settings,
                                media_info=media(api, settings, formats),
                                overrides={"audio_language": "ru"})
    worker = api.download_worker.DownloadWorker(task, settings, None, None, None)
    failures = []
    calls = []
    worker.signals.failed.connect(lambda _identifier, error: failures.append(error))
    monkeypatch.setattr(api.ytdlp_cli, "run_download", lambda *_a, **_k: calls.append(True))
    worker.run()
    assert len(failures) == 1 and failures[0]["code"] == "format_unavailable"
    assert calls == [], "an unavailable language must never reach an unrestricted CLI fallback"
    assert worker.result is None


def test_switching_combined_tracks_keeps_requested_resolution(api, settings):
    info = media(api, settings, [video("en-1080", 1080, "en", mixed=True),
                                 video("ru-1080", 1080, "ru", mixed=True),
                                 video("en-720", 720, "en", mixed=True),
                                 video("ru-720", 720, "ru", mixed=True)])
    controller = controller_for(api, settings, info)
    try:
        controller.setQualityKey("src:ru-720")
        controller.setAudioLanguage("en")
        override = controller.buildOverrides()
        assert override["video_format_id"] == "en-720", "language change must retain requested quality"
        assert override["audio_language"] == "en"
    finally:
        controller.shutdown()


def test_separate_tracks_worker_cannot_reintroduce_a_foreign_audio_fallback(
    api, settings, tmp_path, monkeypatch,
):
    info = media(api, settings, [video("ru-mixed", 720, "ru", mixed=True),
                                 audio("en-separate", "en", 320)])
    controller = controller_for(api, settings, info)
    try:
        controller.setMode("separate_tracks")
        task = api.task.create_task(info.webpage_url, settings, media_info=info,
                                    overrides=controller.buildOverrides())
        worker = api.download_worker.DownloadWorker(task, settings, None, None, None)
        worker._temp_dir = tmp_path / "separate-work"
        worker._temp_dir.mkdir()
        chosen = worker._build_selection(info)
        calls = []

        def run(arguments, **_kwargs):
            identifier = arguments[arguments.index("-f") + 1]
            calls.append(identifier)
            extension = "m4a" if identifier == "en-separate" else "mp4"
            target = Path(arguments[arguments.index("-o") + 1].replace("%(ext)s", extension))
            target.write_bytes(identifier.encode("ascii"))
            report = arguments[arguments.index("--print-to-file") + 2]
            Path(report).write_text(f"{target}\nLanguage sample\n", encoding="utf-8")
            return api.ytdlp_cli.Finished(0, "", "")

        monkeypatch.setattr(api.ytdlp_cli, "run_download", run)
        main, extras = worker._run_separate_tracks(info, chosen)
        assert main.exists()
        assert "en-separate" not in calls, "separate-tracks fallback ignored the selected Russian language"
        assert all(path.read_bytes() != b"en-separate" for path in extras)
    finally:
        controller.shutdown()
