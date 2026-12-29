"""Coherent UI lifecycle, maintenance, private storage and resource ownership."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtGui import QFontDatabase, QGuiApplication
from shiboken6 import isValid

# Native font checks execute this same file in a runner-owned child.
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from mediadl.config.settings import AppSettings  # noqa: E402
from mediadl.core.models import MediaInfo  # noqa: E402
from mediadl.downloader import ytdlp_cli  # noqa: E402
from mediadl.downloader.metadata_service import MetadataService  # noqa: E402
from mediadl.utils import processes  # noqa: E402

_BASE_MODULES = {}
_MODULES = (
    "utils.paths", "services.cleanup", "services.cookies", "services.graphics",
    "media.hardware_encoder", "media.conversion_worker", "watch.playlist",
    "ui.controllers.background", "ui.controllers.playback_controller",
    "ui.controllers.link_controller", "ui.controllers.converter_controller",
    "ui.controllers.settings_controller", "ui.controllers.player_controller",
    "ui.controllers.watch_controller", "ui.controllers.theme_controller", "app.application",
)


@pytest.fixture
def modules(request, tmp_path, monkeypatch):
    revision = request.config.getoption("--ui-baseline-revision")
    loaded = {}
    root = Path(__file__).resolve().parents[2]
    for relative in _MODULES:
        name = "mediadl." + relative
        parent, leaf = name.rsplit(".", 1)
        package = importlib.import_module(parent)
        if not revision:
            module = importlib.import_module(name)
        else:
            key = revision, relative
            module = _BASE_MODULES.get(key)
            if module is None:
                exported = root / "tests/.pytest_cache" / f"ui-baseline-{revision}"
                filename = relative.replace(".", "/") + ".py"
                if exported.is_dir():
                    manifest = json.loads((exported / "manifest.json").read_text(encoding="utf-8"))
                    source = (exported / filename).read_bytes()
                    assert manifest["revision"] == revision
                    assert hashlib.sha256(source).hexdigest() == manifest["files"][filename]
                else:
                    source = subprocess.run(
                        ["git", "-c", f"safe.directory={root}", "show", f"{revision}:src/mediadl/{filename}"],
                        cwd=root, capture_output=True, check=True,
                    ).stdout
                saved = tmp_path / "immutable" / filename
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(source)
                spec = importlib.util.spec_from_file_location(name, saved)
                assert spec and spec.loader
                module = importlib.util.module_from_spec(spec)
                monkeypatch.setitem(sys.modules, name, module)
                monkeypatch.setattr(package, leaf, module, raising=False)
                spec.loader.exec_module(module)
                _BASE_MODULES[key] = module
            monkeypatch.setitem(sys.modules, name, module)
            monkeypatch.setattr(package, leaf, module, raising=False)
        loaded[leaf] = module
    paths = loaded["paths"]
    loaded["real_app_data_dir"] = paths.app_data_dir
    data = tmp_path / "appdata"
    data.mkdir(exist_ok=True)
    monkeypatch.setattr(paths, "app_data_dir", lambda: data)
    return SimpleNamespace(**loaded)


def boot(**extra):
    return SimpleNamespace(
        ffmpeg_path=extra.pop("ffmpeg_path", None), ffprobe_path=extra.pop("ffprobe_path", None),
        ffmpeg_available=extra.pop("ffmpeg_available", False), ytdlp_version_text="offline",
        warnings=(), **extra,
    )


def wait(qtbot, condition, *, timeout=3000):
    qtbot.waitUntil(lambda: bool(condition()), timeout=timeout)


def close_controller(controller, qtbot):
    close = getattr(controller, "shutdown", None)
    if close is not None:
        close()
    for value in vars(controller).values():
        pool = getattr(value, "_pool", None)
        if pool is not None:
            assert pool.waitForDone(10000), "controller-owned background operation did not finish"
    pool = getattr(controller, "_pool", None)
    if pool is not None:
        assert pool.waitForDone(10000), "legacy controller pool did not finish"
    qtbot.wait(20)
    controller.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.fixture
def native_tools(tmp_path, monkeypatch):
    """Real owned subprocesses; only the installed binary location is substituted."""
    from tests.unit.native_tool_interception import redirect_native_tool

    folder = tmp_path / "native"
    folder.mkdir()
    script = folder / "tool.py"
    script.write_text(
        "import json,os,pathlib,sys,time\n"
        "root=pathlib.Path(sys.argv[1]); kind=sys.argv[2]; args=sys.argv[3:]\n"
        "label=args[-1] if args else 'none'\n"
        "if '--cookies-from-browser' in args: label=args[args.index('--cookies-from-browser')+1]\n"
        "tag=str(os.getpid()); marker=root/(tag+'.json'); temp=root/(tag+'.tmp')\n"
        "temp.write_text(json.dumps([kind,label]),encoding='utf-8');temp.replace(marker)\n"
        "while not (root/'release').exists(): time.sleep(.01)\n"
        "if kind=='probe': print(json.dumps({'format':{'duration':'1','size':'3'},'streams':[]}))\n"
        "elif kind=='encoder': print(' V..... h264_nvenc offline\\n V..... libx264 offline')\n"
        "elif '--cookies' in args:\n"
        " jar=pathlib.Path(args[args.index('--cookies')+1]);jar.write_text('# Netscape HTTP Cookie File\\n.example.invalid\\tTRUE\\t/\\tFALSE\\t0\\tname\\tvalue\\n')\n"
        "else: print(json.dumps({'id':label,'title':label,'webpage_url':label,'duration':1,'formats':[]}))\n",
        encoding="utf-8",
    )
    originals = []
    sentinels = {"mda-ui-ytdlp": "metadata", "mda-ui-ffprobe": "probe", "mda-ui-ffmpeg": "encoder"}

    def translate(command):
        kind = sentinels.get(str(command[0]))
        return [sys.executable, str(script), str(folder), kind, *map(str, command[1:])] if kind else None

    # Hardware's old subprocess.run must cross the same native seam as new owned Popen.
    redirect_native_tool(monkeypatch, processes, translate,
        lambda _command, child: originals.append(child))
    monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path("mda-ui-ytdlp"))
    monkeypatch.setattr(ytdlp_cli, "CANCEL_POLL_SECONDS", 0.05)

    def records(kind=None):
        found = []
        for marker in folder.glob("*.json"):
            data = json.loads(marker.read_text(encoding="utf-8"))
            if kind is None or data[0] == kind:
                found.append((int(marker.stem), *data))
        return found

    result = SimpleNamespace(folder=folder, release=lambda: (folder / "release").touch(),
                             records=records, processes=originals)
    try:
        yield result
    finally:
        result.release()
        for process in originals:
            if process.poll() is None:
                processes.stop_tree(process)
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                process.wait(timeout=3)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            processes.release_owned(process)
        assert all(process.poll() is not None for process in originals)


@pytest.mark.parametrize("edit", ["clear", "different"])
def test_editing_source_invalidates_completed_and_late_media_card(modules, settings, qtbot, edit):
    started, release = threading.Event(), threading.Event()

    class HeldMetadata:
        def fetch(self, url, **_kwargs):
            started.set()
            release.wait(3)
            return MediaInfo(id="A", title="A", webpage_url=url)

    controller = modules.link_controller.LinkController(HeldMetadata(), settings, boot())
    try:
        controller.analyzeUrl("https://example.invalid/A")
        wait(qtbot, started.is_set)
        if edit == "clear":
            controller.clearLink()
        else:
            controller.linkText = "https://example.invalid/B"
        release.set()
        qtbot.wait(80)
        assert controller.media == {}, "stale A reappeared after editing its source"
        assert not controller.analyzing
        # Repeat after a fully displayed card, with no Analyze for B.
        controller.analyzeUrl("https://example.invalid/A")
        wait(qtbot, lambda: bool(controller.media))
        controller.linkText = "https://example.invalid/C"
        assert controller.media == {}, "completed A card stayed downloadable for C"
    finally:
        release.set()
        close_controller(controller, qtbot)


@pytest.mark.parametrize("kind", ["metadata", "probe", "cookie"])
def test_rapid_replacements_cancel_native_children_and_only_latest_runs(
    modules, settings, qtbot, monkeypatch, native_tools, tmp_path, kind,
):
    if kind == "metadata":
        controller = modules.link_controller.LinkController(MetadataService(settings), settings, boot())
        def choose(label):
            return controller.analyzeUrl("https://example.invalid/" + label)
        def complete():
            return not controller.analyzing and controller.media.get("title", "").endswith("last")
    elif kind == "probe":
        controller = modules.converter_controller.ConverterController(settings, boot(ffprobe_path=Path("mda-ui-ffprobe")))
        def choose(label):
            source = tmp_path / (label + ".mkv")
            source.write_bytes(b"local")
            controller.selectFile(source.as_uri())
        def complete():
            return not controller.analyzing
    else:
        cookies = modules.cookies.CookieService(settings)
        monkeypatch.setattr(modules.cookies, "browser_home", lambda _browser: tmp_path)
        controller = modules.settings_controller.SettingsController(settings, cookies, boot())
        # Valid known browser names, selecting the final Chromium browser last.
        browser = {"first": "firefox", "last": "chromium"}
        def choose(label):
            return controller.setCookieBrowser(browser.get(label, "chrome" if label.endswith("0") else "edge"))
        def complete():
            return not controller.cookieChecking
    try:
        choose("first")
        wait(qtbot, lambda: native_tools.records("probe" if kind == "probe" else "metadata"))
        first = native_tools.records()[0][0]
        for index in range(18):
            choose("mid" + str(index))
        choose("last")
        # Windows venv launchers may have a different PID than the actual
        # interpreter writing this marker. Inspect the native child itself.
        wait(qtbot, lambda: not psutil.pid_exists(first), timeout=1800)
        wait(qtbot, lambda: len(native_tools.records()) >= 2)
        qtbot.wait(100)
        seen = native_tools.records()
        assert len(seen) == 2, ("superseded requests started native children", seen)
        native_tools.release()
        wait(qtbot, complete)
    finally:
        native_tools.release()
        close_controller(controller, qtbot)


def test_shutdown_cancels_three_native_ui_sources_in_one_environment(
    modules, settings, qtbot, monkeypatch, native_tools, tmp_path,
):
    cookies = modules.cookies.CookieService(settings)
    monkeypatch.setattr(modules.cookies, "browser_home", lambda _browser: tmp_path)
    link = modules.link_controller.LinkController(MetadataService(settings), settings, boot())
    converter = modules.converter_controller.ConverterController(settings, boot(ffprobe_path=Path("mda-ui-ffprobe")))
    options = modules.settings_controller.SettingsController(settings, cookies, boot())
    source = tmp_path / "quit.mkv"
    source.write_bytes(b"local")
    notices = []
    options.notice.connect(lambda *args: notices.append(args))
    try:
        link.analyzeUrl("https://example.invalid/held")
        converter.selectFile(source.as_uri())
        options.setCookieBrowser("firefox")
        wait(qtbot, lambda: len(native_tools.records()) == 3)
        app = modules.application.Application()
        app._controllers.update({"link": link, "settings": options})
        app._services["converter"] = converter
        began = time.monotonic()
        app._on_quit()
        assert time.monotonic() - began < 0.25
        assert app._shutdown_complete
        wait(qtbot, lambda: all(process.poll() is not None for process in native_tools.processes), timeout=1800)
        native_tools.release()
        qtbot.wait(50)
        assert not link.media and not notices
    finally:
        native_tools.release()
        for controller in (link, converter, options):
            close_controller(controller, qtbot)


@pytest.mark.parametrize("operation", ["sizes", "clear", "detect", "verify"])
def test_held_maintenance_does_not_stop_qt_and_shutdown_rejects_result(
    modules, settings, qtbot, monkeypatch, operation,
):
    entered, release = threading.Event(), threading.Event()
    finished = threading.Event()
    calls = []

    def held(*_args, **_kwargs):
        entered.set()
        release.wait(0.7)
        finished.set()
        if operation == "sizes":
            return {"temp": 1024}
        if operation == "clear":
            return 1024
        if operation == "detect":
            return []
        return "libx264", ""

    options = modules.settings_controller.SettingsController(settings, modules.cookies.CookieService(settings),
                                                              boot(ffmpeg_available=True))
    options.notice.connect(lambda *args: calls.append(args))
    if operation == "sizes":
        monkeypatch.setattr(modules.settings_controller, "cache_report", held)
        action = options.cacheSizes
    elif operation == "clear":
        monkeypatch.setattr(modules.settings_controller, "clear_all_caches", held)
        action = options.clearCaches
    elif operation == "detect":
        monkeypatch.setattr(options._detector, "detect", held)
        def action():
            return options.detectedEncoders
    else:
        monkeypatch.setattr(options._detector, "detect", lambda **_kwargs: [])
        monkeypatch.setattr(options._detector, "resolve", held)
        action = options.testHardwareEncoder
    beats = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: beats.append(time.monotonic()))
    timer.start()
    try:
        started = time.monotonic()
        action()
        elapsed = time.monotonic() - started
        wait(qtbot, entered.is_set)
        qtbot.wait(70)
        assert elapsed < 0.2 and len(beats) >= 3, ("maintenance blocked Qt", elapsed, beats)
        shutdown = getattr(options, "shutdown", None)
        if shutdown is not None:
            shutdown()
        release.set()
        wait(qtbot, finished.is_set)
        qtbot.wait(50)
        assert not calls, "late maintenance result was announced after shutdown"
    finally:
        timer.stop()
        release.set()
        close_controller(options, qtbot)


def test_cache_clear_preserves_new_queue_and_room_preparation_after_keep_snapshot(
    modules, settings, qtbot, monkeypatch,
):
    cleanup = modules.cleanup
    root = modules.paths.temp_root()
    stale = root / "stale-cache"
    stale.mkdir()
    (stale / "junk").write_bytes(b"junk")
    entered, release = threading.Event(), threading.Event()
    original_clear = modules.settings_controller.clear_all_caches

    def held_clear(keep, **kwargs):
        entered.set()
        release.wait(0.7)
        return original_clear(keep, **kwargs)

    monkeypatch.setattr(modules.settings_controller, "clear_all_caches", held_clear)
    options = modules.settings_controller.SettingsController(
        settings, modules.cookies.CookieService(settings), boot(), queue=SimpleNamespace(busy_task_ids=[]),
    )
    queue_dir = root / "abcdef012345"
    from mediadl.watch import personal_video
    upload = root / cleanup.own_name(personal_video.UPLOAD_DIR_PREFIX)
    created = []

    def user_action():
        if not entered.wait(1):
            return
        for folder in (queue_dir, upload):
            folder.mkdir(exist_ok=True)
            (folder / "active").write_bytes(b"live")
            created.append(folder)
        release.set()

    actor = threading.Thread(target=user_action, daemon=True)
    actor.start()
    notices = []
    options.notice.connect(lambda *args: notices.append(args))
    try:
        options.clearCaches()
        wait(qtbot, lambda: bool(notices))
        assert entered.is_set() and len(created) == 2
        assert all((folder / "active").read_bytes() == b"live" for folder in created), \
            "new queue or room preparation was erased by an old keep snapshot"
        assert not stale.exists()
    finally:
        release.set()
        actor.join(2)
        assert not actor.is_alive()
        close_controller(options, qtbot)


@pytest.mark.parametrize("operation", ["detect", "verify"])
def test_hardware_native_child_is_cancelled_on_shutdown(
    modules, settings, qtbot, monkeypatch, native_tools, operation,
):
    detector = modules.hardware_encoder.HardwareEncoderDetector(Path("mda-ui-ffmpeg"))
    options = modules.settings_controller.SettingsController(
        settings, modules.cookies.CookieService(settings), boot(ffmpeg_available=True),
    )
    options._detector = detector
    if operation == "verify":
        monkeypatch.setattr(detector, "detect", lambda **_kwargs: [modules.hardware_encoder.EncoderCapability("nvidia", "h264_nvenc", "hevc_nvenc", True)])
        settings.video.hardware_acceleration = "nvidia"
        action = options.testHardwareEncoder
    else:
        def action():
            return options.detectedEncoders
    # An external release keeps the old synchronous baseline finite.
    release_timer = threading.Timer(1.0, native_tools.release)
    release_timer.start()
    try:
        began = time.monotonic()
        action()
        elapsed = time.monotonic() - began
        wait(qtbot, lambda: native_tools.records("encoder"))
        shutdown = getattr(options, "shutdown", None)
        if shutdown is not None:
            shutdown()
        wait(qtbot, lambda: all(process.poll() is not None for process in native_tools.processes), timeout=800)
        assert elapsed < 0.2, "native FFmpeg encoder check blocked Qt"
        assert not (native_tools.folder / "release").exists(), "child only exited after external release"
    finally:
        release_timer.cancel()
        release_timer.join(2)
        native_tools.release()
        close_controller(options, qtbot)


@pytest.fixture
def player(modules, settings, qtbot, monkeypatch):
    controller = modules.player_controller.PlayerController(settings, modules.cookies.CookieService(settings), boot())
    monkeypatch.setattr(controller, "_start_if_idle", lambda: None)
    # A resolved bookmark can load after folder admission. This fixture owns
    # folder/sort behavior, so refuse the native boundary in either path.
    monkeypatch.setattr(controller, "_ensure_player", lambda: False)
    # Track selection is another module; keep the actual folder/sort lifecycle here.
    monkeypatch.setattr(controller, "_ask_about_tracks", lambda files, proceed: proceed(files))
    try:
        yield controller
    finally:
        close_controller(controller, qtbot)


def test_folder_scan_is_async_and_new_folder_or_clear_invalidates_old_result(
    modules, player, tmp_path, qtbot, monkeypatch,
):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    old, new = first / "old.mkv", second / "new.mkv"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    entered, release = threading.Event(), threading.Event()
    original_iterdir = Path.iterdir

    def held_iterdir(path):
        if path == first:
            entered.set()
            release.wait(0.7)
        yield from original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", held_iterdir)
    try:
        began = time.monotonic()
        player.addFolder(first.as_uri())
        elapsed = time.monotonic() - began
        wait(qtbot, entered.is_set)
        player.clearPlaylist()
        player.addFolder(second.as_uri())
        release.set()
        wait(qtbot, lambda: player.playlistCount > 0)
        assert elapsed < 0.2, "folder iteration blocked Qt"
        assert [entry.source for entry in player._playlist.items] == [str(new.resolve())]
    finally:
        release.set()


@pytest.mark.parametrize("mutation", ["move", "remove-add", "clear"])
def test_slow_sort_respects_manual_edits_without_resurrecting_removed_items(
    modules, player, tmp_path, qtbot, monkeypatch, mutation,
):
    files = []
    for index in range(3):
        path = tmp_path / f"{index}.mkv"
        path.write_bytes(bytes(index + 1))
        files.append(path)
        player._playlist.add_file(path)
    ids = [entry.id for entry in player._playlist.items]
    entered, release = threading.Event(), threading.Event()
    original_stat = Path.stat

    def held_stat(path, *args, **kwargs):
        if path == files[0]:
            entered.set()
            release.wait(0.7)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", held_stat)
    try:
        began = time.monotonic()
        player.setOrder(modules.playlist.ORDER_SIZE)
        elapsed = time.monotonic() - began
        wait(qtbot, entered.is_set)
        if mutation == "move":
            player.moveItem(ids[2], 0)
            expected = [ids[2], ids[0], ids[1]]
        elif mutation == "remove-add":
            player.removeItem(ids[0])
            new_file = tmp_path / "new.mkv"
            new_file.write_bytes(b"new")
            new_item = player._playlist.add_file(new_file)
            expected = [ids[1], ids[2], new_item.id]
        else:
            player.clearPlaylist()
            expected = []
        release.set()
        qtbot.wait(100)
        assert elapsed < 0.2, "stat/sort blocked Qt"
        assert [entry.id for entry in player._playlist.items] == expected
    finally:
        release.set()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ownership modes; Windows keeps native ACLs")
@pytest.mark.parametrize("existing", [False, True])
def test_cookie_import_and_existing_migration_are_private_with_umask022(
    modules, settings, monkeypatch, tmp_path, existing,
):
    # The global runner fixture replaces app_data_dir, so import the actual
    # selected source once more for this test of that function's own modes.
    spec = importlib.util.spec_from_file_location("ui_security_paths", modules.paths.__file__)
    assert spec and spec.loader
    paths = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(paths)
    monkeypatch.setattr(modules.cookies, "paths", paths)
    base = tmp_path / "xdg" / paths.APP_NAME
    cookie = base / "cookies/cookies.txt"
    monkeypatch.setenv("XDG_DATA_HOME", str(base.parent))
    monkeypatch.setattr(paths, "is_portable", lambda: False)
    real_root = paths.app_data_dir
    real_root.cache_clear()
    monkeypatch.setattr(paths, "app_data_dir", real_root)
    original_umask = os.umask(0o022)
    try:
        if existing:
            cookie.parent.mkdir(parents=True)
            cookie.write_text("# Netscape HTTP Cookie File\nold", encoding="utf-8")
            base.chmod(0o755)
            cookie.parent.chmod(0o755)
            cookie.chmod(0o644)
        service = modules.cookies.CookieService(settings)
        if not existing:
            source = tmp_path / "source.txt"
            source.write_text("# Netscape HTTP Cookie File\nnew", encoding="utf-8")
            source.chmod(0o600)
            assert service.set_file(source)[0]
        assert stat.S_IMODE(base.stat().st_mode) == 0o700
        assert stat.S_IMODE(cookie.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(cookie.stat().st_mode) == 0o600
        assert not list(cookie.parent.glob(".cookies-*"))
    finally:
        os.umask(original_umask)
        real_root.cache_clear()


def test_cookie_write_failure_preserves_old_complete_copy(modules, settings, monkeypatch, tmp_path):
    service = modules.cookies.CookieService(settings)
    store = modules.paths.cookies_store_path()
    original = b"# Netscape HTTP Cookie File\nold complete session\n"
    store.write_bytes(original)
    source = tmp_path / "new-cookies.txt"
    source.write_text("# Netscape HTTP Cookie File\nnew session\n", encoding="utf-8")
    old_copy = shutil.copyfile
    old_fsync = os.fsync

    def copy_failure(src, dest, *args, **kwargs):
        if Path(dest) == store:
            Path(dest).write_bytes(b"partial")
            raise OSError("held write failure")
        return old_copy(src, dest, *args, **kwargs)

    def flush_failure(descriptor):
        raise OSError("held write failure")

    monkeypatch.setattr(shutil, "copyfile", copy_failure)
    monkeypatch.setattr(os, "fsync", flush_failure)
    try:
        assert not service.set_file(source)[0]
        assert store.read_bytes() == original, "failed import truncated the prior cookie copy"
        assert not list(store.parent.glob(".cookies-*"))
    finally:
        monkeypatch.setattr(os, "fsync", old_fsync)


def test_windows_cookie_permissions_do_not_chmod_acl_managed_files(modules, settings, monkeypatch, tmp_path):
    monkeypatch.setattr(modules.paths, "sys", SimpleNamespace(platform="win32"))
    calls = []
    original = Path.chmod

    def chmod(path, mode, *args, **kwargs):
        calls.append((path, mode))
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "chmod", chmod)
    service = modules.cookies.CookieService(settings)
    source = tmp_path / "session.txt"
    source.write_text("# Netscape HTTP Cookie File\nnew", encoding="utf-8")
    assert service.set_file(source)[0]
    assert not calls, "POSIX chmod must not replace native Windows ACL policy"


@pytest.mark.parametrize("gui_action", ["attempt", "confirm"])
def test_graphics_crash_and_gui_updates_are_one_atomic_transaction(
    modules, monkeypatch, tmp_path, gui_action,
):
    graphics = modules.graphics
    state_file = tmp_path / "graphics.json"
    state_file.write_text(json.dumps({"api": graphics.DIRECT3D, "failures": 1,
                                      "counting": graphics.COUNTING_RULE}), encoding="utf-8")
    monkeypatch.setattr(graphics, "_state_path", lambda: state_file)
    entered, release, gui_done = threading.Event(), threading.Event(), threading.Event()
    original_read = graphics._read_state
    original_write = graphics._write_state
    reads = []
    errors = []

    def observed_read():
        reads.append(threading.current_thread().name)
        return original_read()

    def held_write(*args, **kwargs):
        if threading.current_thread().name == "ui-crash":
            entered.set()
            release.wait(1)
        return original_write(*args, **kwargs)

    monkeypatch.setattr(graphics, "_read_state", observed_read)
    monkeypatch.setattr(graphics, "_write_state", held_write)

    def crash():
        try:
            graphics.note_driver_crash("nvwgf2umx.dll", "2026-10-18 10:00")
        except Exception as error:
            errors.append(error)

    def gui():
        try:
            (graphics.remember_attempt(graphics.DIRECT3D) if gui_action == "attempt" else graphics.confirm_working())
        except Exception as error:
            errors.append(error)
        finally:
            gui_done.set()

    crash_thread = threading.Thread(target=crash, name="ui-crash")
    gui_thread = threading.Thread(target=gui, name="ui-first-frame")
    crash_thread.start()
    try:
        assert entered.wait(1)
        gui_thread.start()
        # Correctly locked GUI operation cannot read/complete inside a held crash transaction.
        overlapped = gui_done.wait(0.08)
        release.set()
        crash_thread.join(2)
        gui_thread.join(2)
        assert not errors and not crash_thread.is_alive() and not gui_thread.is_alive()
        state = json.loads(state_file.read_text(encoding="utf-8"))
        assert state["driver_failures"] == 1 and state["last_driver_crash"] == "2026-10-18 10:00"
        assert state["failures"] == (2 if gui_action == "attempt" else 0)
        assert not overlapped, ("GUI read escaped the crash read-modify-write transaction", reads)
    finally:
        release.set()
        crash_thread.join(2)
        if gui_thread.ident is not None:
            gui_thread.join(2)


def test_graphics_write_failure_never_exposes_partial_json(modules, monkeypatch, tmp_path):
    graphics = modules.graphics
    state_file = tmp_path / "graphics.json"
    original = json.dumps({"api": graphics.DIRECT3D, "failures": 1}).encode()
    state_file.write_bytes(original)
    monkeypatch.setattr(graphics, "_state_path", lambda: state_file)
    original_write = Path.write_text

    def corrupt_direct_write(path, text, *args, **kwargs):
        if path == state_file:
            path.write_bytes(b"{broken")
            raise OSError("disk full")
        return original_write(path, text, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", corrupt_direct_write)
    monkeypatch.setattr(os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("disk full")))
    graphics.remember_attempt(graphics.DIRECT3D)
    assert state_file.read_bytes() == original
    assert json.loads(state_file.read_text(encoding="utf-8"))["failures"] == 1
    assert not list(tmp_path.glob(".graphics-*"))


def _graphics_state_refusals(caplog):
    """Отказы чтения и записи файла состояния: модуль сообщает их только в log.debug."""
    return [record.getMessage() for record in caplog.records
            if record.name == "mediadl.services.graphics"
            and record.getMessage().startswith("Состояние отрисовки")]


def test_graphics_reader_sees_whole_json_during_parallel_state_updates(
    modules, monkeypatch, tmp_path, caplog,
):
    """Читатель — путь чтения самого приложения, а не «сырой» ``read_text``.

    На Windows обычный ``open()`` не разрешает ``FILE_SHARE_DELETE`` и сам
    отказывает во время замены, а заодно мешает ей: такой читатель проверял
    бы Python, а не договор приложения. Ни частичного JSON, ни отказа
    чтения, ни потерянной записи: после 12 кругов в файле все 12 падений.
    """
    graphics = modules.graphics
    state_file = tmp_path / "graphics.json"
    state_file.write_text(json.dumps({"api": graphics.DIRECT3D, "failures": 0,
                                      "counting": graphics.COUNTING_RULE}), encoding="utf-8")
    monkeypatch.setattr(graphics, "_state_path", lambda: state_file)
    caplog.set_level(logging.DEBUG, logger="mediadl.services.graphics")
    original_write = Path.write_text
    stop = threading.Event()
    observed, errors = [], []

    def slow_direct_write(path, text, *args, **kwargs):
        if path != state_file:
            return original_write(path, text, *args, **kwargs)
        with path.open("w", encoding="utf-8") as destination:
            destination.write(text[:4])
            destination.flush()
            time.sleep(0.005)
            destination.write(text[4:])
        return len(text)

    def read_snapshots():
        while not stop.wait(0.001):
            try:
                # Пустой словарь — отказ чтения или порча: файл существует всегда.
                state = graphics._read_state()
                assert state.get("counting") == graphics.COUNTING_RULE, state
                observed.append(state)
            except Exception as error:
                errors.append(error)

    monkeypatch.setattr(Path, "write_text", slow_direct_write)
    reader = threading.Thread(target=read_snapshots, name="ui-json-reader")
    reader.start()
    try:
        for index in range(12):
            graphics.remember_attempt(graphics.DIRECT3D)
            graphics.note_driver_crash("nvwgf2umx.dll", f"2026-10-18 10:{index:02d}")
            graphics.confirm_working()
    finally:
        stop.set()
        reader.join(2)
        assert not reader.is_alive()
    refusals = _graphics_state_refusals(caplog)
    assert observed and not errors and not refusals, (
        "reader saw a partial or unreadable graphics state", errors[:3], refusals[:3])
    state = json.loads(state_file.read_text(encoding="utf-8"))
    assert state == {"api": graphics.DIRECT3D, "failures": 0, "counting": graphics.COUNTING_RULE,
                     "driver_failures": 12, "last_driver_crash": "2026-10-18 10:11"}, state


_SHORT_HOLD_SECONDS = 0.15
windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="совместный доступ Windows: на Linux дескриптор не мешает замене",
)


@pytest.fixture
def ladder(modules, monkeypatch, tmp_path, caplog):
    """Лестница отрисовки на своём файле; проба Direct3D отвечает «да».

    Ступень в файле всегда задана, поэтому выбор не зависит от платформы:
    пустое состояние на Linux начиналось бы с OpenGL, но его здесь нет.
    """
    graphics = modules.graphics
    path = tmp_path / "graphics.json"
    monkeypatch.setattr(graphics, "_state_path", lambda: path)
    monkeypatch.setattr(graphics, "_probe_direct3d", lambda: True)
    monkeypatch.delenv("MDA_GRAPHICS", raising=False)
    caplog.set_level(logging.DEBUG, logger="mediadl.services.graphics")
    # Не на уровне модуля: этот файл выполняется и как скрипт ребёнка шрифтов,
    # у которого в sys.path только src.
    from tests.unit import sharing_holds

    def save(api, failures):
        path.write_text(json.dumps({"api": api, "failures": failures,
                                    "counting": graphics.COUNTING_RULE}), encoding="utf-8")

    return SimpleNamespace(graphics=graphics, path=path, save=save, holds=sharing_holds)


@pytest.mark.parametrize(("writer", "failures", "expected"), [
    # Второй запуск подряд без кадра: отметка должна дожить до спуска.
    ("attempt", 2, ("opengl", "запусков подряд без единого кадра: 2, спуск с «d3d11»")),
    # Первый кадр снимает отметку: следующий одиночный обрыв — не спуск.
    ("confirm", 0, ("d3d11", "Direct3D 11 доступен")),
])
def test_graphics_write_outlasts_foreign_plain_reader_instead_of_losing_it(
    ladder, tmp_path, caplog, writer, failures, expected,
):
    """Другой экземпляр, антивирус или индексатор читает файл обычным ``open()``.

    На Windows замена отказывала (ошибка 5), и запись пропадала с одним
    ``log.debug``. Потерянная отметка попытки не доводила до спуска после
    двух запусков без кадра. Потерянное снятие отметки первым кадром
    оставляло счёт 1, и следующий же одиночный обрыв спускал лестницу.
    """
    graphics = ladder.graphics
    ladder.save(graphics.DIRECT3D, 1)
    holds = ladder.holds
    with holds.released_after(holds.plain_reader(ladder.path), _SHORT_HOLD_SECONDS) as hold:
        (graphics.remember_attempt(graphics.DIRECT3D) if writer == "attempt" else graphics.confirm_working())
        finished = time.monotonic()
    refusals = _graphics_state_refusals(caplog)
    state = json.loads(ladder.path.read_text(encoding="utf-8"))
    assert state["failures"] == failures and not refusals, ("write was lost", state, refusals)
    assert not list(tmp_path.glob(".graphics-*"))
    if writer == "confirm":
        graphics.remember_attempt(graphics.DIRECT3D)   # следующий запуск оборвался до кадра
    assert graphics.choose() == expected
    if sys.platform == "win32":
        assert hold.released_at is not None and finished >= hold.released_at, (
            "the foreign reader did not block the replace: scenario not reproduced")


@windows_only
def test_graphics_choice_waits_out_replace_in_progress_instead_of_climbing_back(ladder, caplog):
    """Чтение пришлось на замену файла другим экземпляром.

    Прежний код считал отказ чтения пустым состоянием: закреплённый спуск
    пропадал, и приложение возвращалось на Direct3D, на котором драйвер
    уже падал.
    """
    graphics = ladder.graphics
    ladder.save(graphics.OPENGL, 0)
    holds = ladder.holds
    with holds.released_after(holds.replace_in_progress(ladder.path), _SHORT_HOLD_SECONDS) as hold:
        with pytest.raises(PermissionError):
            ladder.path.read_bytes()          # удержание настоящее: обычное чтение отказывает
        choice = graphics.choose()
        finished = time.monotonic()
    assert choice == (graphics.OPENGL, "закреплён прошлым спуском"), (choice, _graphics_state_refusals(caplog))
    assert not _graphics_state_refusals(caplog)
    assert hold.released_at is not None and finished >= hold.released_at


@windows_only
def test_graphics_write_gives_up_honestly_when_state_stays_locked(ladder, tmp_path, caplog):
    """Файл держат дольше предела: отказ, а не зависание запуска; файл цел."""
    graphics = ladder.graphics
    ladder.save(graphics.DIRECT3D, 1)
    original = ladder.path.read_bytes()
    holds = ladder.holds
    with holds.released_after(holds.plain_reader(ladder.path), holds.WATCHDOG_SECONDS) as hold:
        graphics.remember_attempt(graphics.DIRECT3D)
        returned_while_held = hold.held
    assert returned_while_held, "the write waited for the holder past its safety limit"
    assert ladder.path.read_bytes() == original
    assert not list(tmp_path.glob(".graphics-*"))
    assert any("записать не удалось" in message for message in _graphics_state_refusals(caplog))


def test_graphics_state_path_outside_bmp_keeps_its_name(ladder, monkeypatch, tmp_path, caplog):
    """Портативная сборка или профиль с эмодзи: ``graphics.json`` остаётся собой."""
    graphics = ladder.graphics
    for target in ladder.holds.non_bmp_targets(tmp_path / "data"):
        monkeypatch.setattr(graphics, "_state_path", lambda target=target: target)
        for attempt in (1, 2):
            graphics.remember_attempt(graphics.DIRECT3D)
            names = sorted(path.name for path in target.parent.iterdir())
            assert names == ["graphics.json"], (str(target), [name.encode("unicode_escape") for name in names])
            assert json.loads(target.read_text(encoding="utf-8"))["failures"] == attempt, str(target)
    assert not _graphics_state_refusals(caplog)


def edited_font(contents, variant):
    """Give the bundled valid SFNT face a distinct name, without external font packages."""
    data = bytearray(contents)
    table_count = struct.unpack_from(">H", data, 4)[0]
    tables = {}
    for index in range(table_count):
        record = 12 + 16 * index
        tag, _checksum, offset, size = struct.unpack_from(">4sIII", data, record)
        tables[tag] = record, offset, size
    _record, names, _size = tables[b"name"]
    _format, count, strings = struct.unpack_from(">HHH", data, names)
    changed = 0
    for index in range(count):
        platform, _encoding, _language, name, length, offset = struct.unpack_from(">HHHHHH", data, names + 6 + 12 * index)
        if name not in {1, 3, 4, 6, 16} or length < 2:
            continue
        start = names + strings + offset
        data[start + (1 if platform in {0, 3} else 0)] = ord("A") + variant
        changed += 1
    assert changed, "bundled test font has no editable SFNT names"
    _head_record, head, _head_size = tables[b"head"]
    struct.pack_into(">I", data, head + 8, 0)

    def checksum(payload):
        padded = bytes(payload) + b"\0" * (-len(payload) % 4)
        return sum(struct.unpack(">" + "I" * (len(padded) // 4), padded)) & 0xFFFFFFFF

    for record, offset, size in tables.values():
        struct.pack_into(">I", data, record + 4, checksum(data[offset:offset + size]))
    struct.pack_into(">I", data, head + 8, (0xB1B0AFBA - checksum(data)) & 0xFFFFFFFF)
    return bytes(data)


@pytest.mark.parametrize("change", ["content", "mtime"])
def test_changed_font_reload_and_shared_controllers_release_only_their_own_qt_ids(
    request, tmp_path, change,
):
    # Older tests intentionally create QCoreApplication. pytest-qt cannot
    # promote it to QGuiApplication; native fonts require a fresh GUI owner.
    command = [sys.executable, str(Path(__file__).resolve()), "--font-case", change,
               str(tmp_path), request.config.getoption("--ui-baseline-revision")]
    process = processes.popen_owned(
        command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", **processes.quiet_kwargs(),
    )
    try:
        output, _stderr = process.communicate(timeout=30)
        assert process.returncode == 0, output
        assert f"UI_FONT_DONE {change}" in output
    finally:
        if process.poll() is None:
            processes.stop_tree(process)
        process.wait(timeout=3)
        processes.release_owned(process)
        if process.stdout is not None:
            process.stdout.close()


def _check_native_fonts(
    modules, settings, monkeypatch, tmp_path, change,
):
    assert isinstance(QCoreApplication.instance(), QGuiApplication), ("native font API requires QGuiApplication",
                                                                    type(QCoreApplication.instance()))
    theme = modules.theme_controller
    real_add, real_remove = QFontDatabase.addApplicationFont, QFontDatabase.removeApplicationFont
    real_add_data = QFontDatabase.addApplicationFontFromData
    source = Path(__file__).resolve().parents[2] / "src/mediadl/resources/themes/default/fonts/material-symbols-outlined.ttf"
    assert source.is_file()
    changing = tmp_path / "changing.ttf"
    shutil.copyfile(source, changing)
    original_bytes = source.read_bytes()
    ids, removed, registration_trace = [], [], []

    def add(path):
        font_id = real_add(path)
        ids.append(font_id)
        registration_trace.append(("file", font_id, QFontDatabase.applicationFontFamilies(font_id)))
        return font_id

    def remove(font_id):
        removed.append(font_id)
        result = real_remove(font_id)
        registration_trace.append(("remove", font_id, result,
                                   [(item, QFontDatabase.applicationFontFamilies(item)) for item in set(ids)]))
        return result

    def add_data(contents):
        font_id = real_add_data(contents)
        ids.append(font_id)
        registration_trace.append(("bytes", font_id, QFontDatabase.applicationFontFamilies(font_id)))
        return font_id

    monkeypatch.setattr(QFontDatabase, "addApplicationFont", add)
    monkeypatch.setattr(QFontDatabase, "addApplicationFontFromData", add_data)
    monkeypatch.setattr(QFontDatabase, "removeApplicationFont", remove)
    monkeypatch.setattr(theme, "publish_guide", lambda: None)
    monkeypatch.setattr(theme, "available_packs", lambda: [])
    monkeypatch.setattr(theme, "load_pack", lambda _name: SimpleNamespace(
        name="default", fontFiles=[] if _name == "builtin-only" else [changing.as_uri()], tokens=lambda: {},
    ))
    monkeypatch.setattr(AppSettings, "save", lambda _self, *_args, **_kwargs: None)
    # Keep pre-existing controllers owned by other tests separate.
    original_registry = theme.ThemeController._registered_fonts
    monkeypatch.setattr(theme.ThemeController, "_registered_fonts", {} if isinstance(original_registry, dict) else set())
    first = theme.ThemeController(settings)
    second_settings = AppSettings()
    second = theme.ThemeController(second_settings)

    def families(font_id):
        # Removing a font invalidates Qt's lazy face cache. A normal family
        # lookup repopulates it; a raw applicationFontFamilies read alone can
        # temporarily report [] even for other valid registrations.
        QFontDatabase.families()
        return QFontDatabase.applicationFontFamilies(font_id)

    try:
        assert len(ids) == 1 and ids[0] >= 0
        for index in range(1, 7):
            if change == "content":
                changing.write_bytes(edited_font(original_bytes, index))
            os.utime(changing, ns=(time.time_ns(), time.time_ns() + index * 1000000))
            first.reload()
            assert families(ids[-1]), ("replacement Qt font vanished", ids, removed, registration_trace)
            alive = [font_id for font_id in set(ids) if families(font_id)]
            assert len(alive) <= 2, ("changed fonts accumulated registrations", alive)
            assert families(ids[0]), "second live controller lost its shared original font"
            if change == "mtime":
                assert len(ids) == 1, "unchanged font bytes caused another native registration"
        first.pack = "builtin-only"
        if ids[-1] != ids[0]:
            assert not families(ids[-1]), "reverting the pack leaked its font ID"
        assert families(ids[0])
        if change == "content":
            # In the same GUI/database, return the first controller to the
            # original shared bytes and then touch it without changing data.
            changing.write_bytes(original_bytes)
            first.pack = "default"
            previous = len(ids)
            for index in range(6):
                os.utime(changing, ns=(time.time_ns(), time.time_ns() + index * 1000000))
                first.reload()
                assert len(ids) == previous, "same shared bytes were registered again after real replacements"
            first.pack = "builtin-only"
        second.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not families(ids[0]), "last owner disposal kept a font registration"
    finally:
        if isValid(first):
            first.deleteLater()
        if isValid(second):
            second.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        for font_id in set(ids):
            real_remove(font_id)


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--font-case":
    application = QGuiApplication([])
    child_patch = pytest.MonkeyPatch()
    try:
        child_request = SimpleNamespace(config=SimpleNamespace(getoption=lambda _name: sys.argv[4]))
        child_folder = Path(sys.argv[3])
        child_modules = modules.__wrapped__(child_request, child_folder, child_patch)
        _check_native_fonts(child_modules, AppSettings(), child_patch, child_folder, sys.argv[2])
        print("UI_FONT_DONE", sys.argv[2], flush=True)
    finally:
        child_patch.undo()
