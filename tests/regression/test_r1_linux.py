"""Финальный критик 1, блок 4: Linux и SteamOS (Gaming Mode, Decky).

Каждая проверка идёт путём человека и падает на коде сборки 1.24.0 ровно по
причине дефекта. Сеть комнаты подменяется только там, где иначе нужен VPS:
файловая система, loopback-серверы, Qt-каналы и процессы — настоящие.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from mediadl.services import decky_install
from mediadl.watch import local_copy, pinned_http, protocol
from mediadl.watch.browser_player import BrowserPlayer

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"


# ---------------------------------------------------------------- CF1-1


ROOM_CLIP_URL = "https://room.test:8443/watch/media/ABC-123/0123456789abcdef/serial.mp4"


def _get(url: str, range_header: str) -> tuple[int, bytes]:
    """Запрос, каким Chromium Steam забирает ролик у страницы плеера."""
    parts = urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
    try:
        connection.request(
            "GET",
            parts.path + (f"?{parts.query}" if parts.query else ""),
            headers={"Range": range_header},
        )
        answer = connection.getresponse()
        return answer.status, answer.read()
    finally:
        connection.close()


def test_gaming_mode_player_shows_the_room_clip_while_it_downloads(
    settings, qapp, qtbot, monkeypatch
):
    """Ключевое требование: в Gaming Mode ролик комнаты с сервера показывается.

    Что видит человек на Steam Deck: участник загрузил свой ролик в комнату,
    служба MDA начала скачивать его фрагментами, полоса дошла до «можно
    смотреть» — и вместо видео приходит «Локальная копия ролика не найдена»,
    окно в Steam пустое. Когда ролик докачивается до конца, ничего не
    меняется: повторного открытия нет. Показывается только свой ролик
    загрузившего (он лежит копией-файлом) и ролик, скачанный целиком
    раньше, — после выхода из комнаты и повторного входа.

    Причина: `LocalCopy` отдаёт плееру не файл, а loopback-адрес шлюза
    фрагментов (`local_copy.py:1115`, `fragmented.FragmentedMedia.playback_url`)
    — mpv так и смотрит недокачанный ролик. `BrowserPlayer.load`
    (`browser_player.py:163-166`) принимает только путь к файлу на диске:
    `Path("http://127.0.0.1:…/media").is_file()` ложно, источник не ставится.
    После полной докачки `_on_complete` (`local_copy.py:1160`) не шлёт `ready`
    второй раз — `_path` уже занят адресом шлюза, — и плеер так и остаётся
    без источника.
    """
    chunk = protocol.MEDIA_FRAGMENT_BYTES
    content = bytes(range(256)) * (chunk * 4 // 256)
    release = threading.Event()

    def probe(url: str, _fingerprint: str, *, stopped=None) -> pinned_http.RemoteFile:
        assert url == ROOM_CLIP_URL
        return pinned_http.RemoteFile(
            size=len(content), etag='"clip-v1"', content_type="video/mp4"
        )

    def read_range(_url, _fingerprint, start, end, *, stopped=None, on_bytes=None, **_kwargs):
        # Окно старта (два первых фрагмента и последний с оглавлением)
        # приходит сразу, третий ждёт: ролик смотрят, пока он ещё качается —
        # обычный вечер на медленном канале.
        if 2 * chunk <= start < 3 * chunk:
            while not release.wait(0.05):
                if stopped is not None and stopped():
                    raise pinned_http.Stopped
        payload = content[start : end + 1]
        if on_bytes is not None:
            on_bytes(len(payload))
        return payload

    monkeypatch.setattr(pinned_http, "probe_file", probe)
    monkeypatch.setattr(pinned_http, "read_range", read_range)

    copy = local_copy.LocalCopy(settings)
    ready: list[str] = []
    copy.ready.connect(lambda path, _title: ready.append(path))
    player = BrowserPlayer()
    failures: list[str] = []
    player.failed.connect(failures.append)
    try:
        assert player.start()
        # Тот же вызов, что делает комната: `_pinned_server` вернул "" —
        # ролик лежит на сервере комнаты с обычным сертификатом.
        copy.fetch(ROOM_CLIP_URL, "")
        qtbot.waitUntil(lambda: bool(ready), timeout=15000)

        # `_play_local` (watch_controller.py:2191) передаёт плееру ровно этот путь.
        player.load(ready[0], "")

        assert failures == [], (
            "веб-плеер Gaming Mode отверг ролик комнаты, который LocalCopy "
            f"объявила готовым к показу ({ready[0]!r}): {failures}"
        )
        source = player.web_state()["source"]
        assert source, "странице плеера в Steam нечего открыть: источник пуст"
        status, body = _get(source, "bytes=0-1023")
        assert status in (200, 206)
        assert body[:1024] == content[:1024]
    finally:
        release.set()
        copy.cancel()
        copy.release()
        player.stop()


# ---------------------------------------------------------------- CF1-2


def test_decky_is_handed_an_archive_it_can_open_outside_the_appimage_mount(
    tmp_path, monkeypatch
):
    """Ключевое требование: «Установить плагин» работает из установленного AppImage.

    Что видит человек: открыл MDA в Desktop Mode, согласился поставить плагин
    Decky — через несколько секунд «Decky Loader отказался установить
    плагин» (`Permission denied`) или трёхминутное ожидание и «новая версия
    плагина не появилась». Ручной zip README обещает не требовать.

    Причина: `install_plugin` (`decky_install.py:428`) передаёт Decky
    `file://` на встроенный `MDA.zip` прямо внутри `sys._MEIPASS`
    (`paths.decky_plugin_archive`, `paths.py:131-134`), то есть внутри
    FUSE-монтирования AppImage (`$APPDIR`, `/tmp/.mount_MDA…`). Decky Loader
    работает от root и открывает архив сам (`open(url[7:])`), а
    пользовательское FUSE-монтирование без `allow_other`/`allow_root`
    недоступно никому, кроме смонтировавшего, — в том числе root. Среда
    type-2 такого ключа не ставит: без `user_allow_other` в
    `/etc/fuse.conf` fusermount его и не разрешил бы.
    """
    mount = tmp_path / ".mount_MDAx1y2z3"
    internal = mount / "usr" / "lib" / "mda" / "_internal"
    archive = internal / "mediadl" / "MDA.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    monkeypatch.setenv("APPDIR", str(mount))
    monkeypatch.setenv("APPIMAGE", str(tmp_path / "opt" / "MDA.AppImage"))
    monkeypatch.setattr(sys, "_MEIPASS", str(internal), raising=False)

    homebrew = tmp_path / "home" / "homebrew"
    (homebrew / "services").mkdir(parents=True)
    (homebrew / "services" / "PluginLoader").write_bytes(b"\x7fELF")
    os_release = tmp_path / "os-release"
    os_release.write_text("NAME=SteamOS\nID=steamos\n", encoding="utf-8")

    offer = decky_install.detect_offer(
        platform="linux", os_release=os_release, homebrew=homebrew, version="0.5.0.9"
    )
    assert offer is not None
    assert offer.archive == archive, "предложение строится на встроенном архиве сборки"

    handed: list[tuple[str, str]] = []
    monkeypatch.setattr(
        decky_install,
        "_install_via_decky",
        lambda _offer, url, digest, **_kwargs: handed.append((url, digest)),
    )
    monkeypatch.setattr(decky_install, "_wait_for_installed_version", lambda *_args, **_kwargs: None)

    decky_install.install_plugin(offer)

    assert len(handed) == 1
    url, digest = handed[0]
    assert url.startswith("file://")
    given = Path(url[len("file://"):])
    assert not given.resolve().is_relative_to(mount.resolve()), (
        "Decky (root) получил путь внутри FUSE-монтирования AppImage, "
        f"которое ему не открыть: {given}"
    )
    assert given.read_bytes() == archive.read_bytes()
    assert hashlib.sha256(given.read_bytes()).hexdigest() == digest


# ---------------------------------------------------------------- CF1-3


_FAKE_SERVICE = textwrap.dedent(
    """
    import sys
    from types import SimpleNamespace

    from PySide6.QtCore import QCoreApplication, QTimer

    from mediadl.app.single_instance import SingleInstance
    from mediadl.ui.bridge import LocalApiBridge

    # Те же два механизма и в том же порядке, что у `main.py --service`:
    # замок каталога данных с каналом передачи окна и локальный API Decky.
    app = QCoreApplication(sys.argv)
    guard = SingleInstance()
    if not guard.acquire():
        print("lock-busy", flush=True)
        sys.exit(3)
    queue = SimpleNamespace(
        activeCount=0, paused=False, totalSpeedText="", model=SimpleNamespace(items=[])
    )
    # Поля, которые читает снимок `LocalApiBridge.snapshot()`. Комнаты нет:
    # `roomReserved` (`WatchController`) ложно. Без любого из полей снимок
    # падает `AttributeError`, и служба отвечает на `hello` отказом.
    watch = SimpleNamespace(
        servers=[], publicRooms=[], connected=False, status="", roomCode="",
        inRoom=False, roomReserved=False, isHost=False, roomPrivate=False,
        canControl=False, members=[], queue=[], roomRunning=False,
        playbackReady=False, position=0.0, duration=0.0, volume=60,
        downloading=False, downloadProgress=0.0, downloadText="",
        browserPlayerUrl="", overlayVisible=False, fullscreenExitRevision=0,
    )
    bridge = LocalApiBridge({"queue": queue, "watch": watch}, app)
    assert bridge.start()

    # Как у службы (`hand_over_to_window` в `main.py`): просьба окна ->
    # `prepare_room_handoff()` -> qt_app.quit. Комнаты нет, передавать нечего,
    # и `Application.prepare_room_handoff` отвечает True — служба уходит
    # сразу. API закрывается в `_on_quit` по aboutToQuit, замок уходит с
    # процессом.
    guard.activated.connect(app.quit)
    app.aboutToQuit.connect(bridge.close)
    QTimer.singleShot(60000, app.quit)
    print("service-ready", flush=True)
    app.exec()
    guard.release()
    """
)


# Номер пользователя Steam Deck в проверке CF1-3. Его каталог сессии
# создаёт и убирает сама проверка; настоящий номер хоста не используется.
# Не совпадает с `SESSION_UID` из `test_linux_regression_r1.py`.
DECKY_SESSION_UID = 48214


def _load_decky_backend(monkeypatch) -> types.ModuleType:
    fake = types.ModuleType("decky")
    # `decky.logger` у Decky Loader — `logging.Logger` со всеми уровнями.
    fake.logger = logging.getLogger("decky.mda-test")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "decky", fake)
    spec = importlib.util.spec_from_file_location(
        "mda_decky_backend_final_r1", ROOT / "linux" / "decky" / "main.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Decky и сессия — Linux")
def test_desktop_launch_takes_over_the_service_that_decky_started(
    tmp_path, qapp, monkeypatch
):
    """Ключевое требование: из Desktop Mode MDA открывается, даже если её службу поднял Decky.

    Что видит человек на Steam Deck: вечером смотрел комнату в Gaming Mode
    через плагин, переключился в Desktop Mode (Decky и поднятая им служба
    продолжают работать), нажал ярлык MDA — не происходит ничего. Ни окна,
    ни сообщения: «уже запущено, но не отвечает» уходит только в stderr
    (`app/main.py:93-101`, `_show_fatal_dialog` на Linux печатает).

    Причина: бэкенд Decky — системная служба root без сессии, у неё нет
    `XDG_RUNTIME_DIR` (`docs/LINUX_PLAN.md`, 8.2). `systemctl --user start`
    из такого окружения (`linux/decky/main.py:66`) не находит шину и молча
    проваливается, и служба запускается напрямую с окружением Decky
    (`main.py:92-99`). Канал передачи окна `SingleInstance` кладётся в
    `$XDG_RUNTIME_DIR/mda/`, а без переменной — по голому имени во
    временный каталог (`single_instance.py:106-108`). Оконный запуск в
    сессии стучится в `/run/user/<uid>/mda/…`, где никого нет; замок же
    общий (каталог данных), поэтому окно не открывается. Сокет API для
    проверки передачи (`app/main.py:84`) расходится так же
    (`ui/bridge.py:28-29` против `~/.cache/mda`).

    Каталог сессии здесь — `/run/user/<uid>` **подменённого** номера,
    созданный проверкой так, как его создаёт systemd-logind (как
    `session_dir` в `test_linux_regression_r1.py`). Настоящий
    `/run/user/<uid>` хоста трогать нельзя: на Steam Deck в нём работают
    служба MDA и сокет Decky человека, и прежде бэкенд плагина отсюда
    спрашивал настоящую службу, а поддельная служба могла занять её место.
    Создать каталог чужого номера может только root (контейнер
    `mda-linux-test`); у обычного пользователя проверка пропускается.
    """
    if os.geteuid() != 0:
        pytest.skip(
            "каталог /run/user/<uid> подменённого номера создаёт только root (контейнер); "
            "настоящий каталог сессии человека проверка не трогает"
        )
    home = tmp_path / "home"
    data_dir = home / ".local" / "share" / "MDA"
    data_dir.mkdir(parents=True)
    runtime = Path(f"/run/user/{DECKY_SESSION_UID}")
    shutil.rmtree(runtime, ignore_errors=True)
    runtime.mkdir(mode=0o700, parents=True)
    os.chown(runtime, DECKY_SESSION_UID, DECKY_SESSION_UID)
    # И приложение, и бэкенд Decky узнают свой каталог сессии по `os.getuid`.
    monkeypatch.setattr(os, "getuid", lambda: DECKY_SESSION_UID)

    service_script = tmp_path / "fake_service.py"
    service_script.write_text(_FAKE_SERVICE, encoding="utf-8")
    appimage = tmp_path / "opt" / "MDA.AppImage"
    appimage.parent.mkdir()
    appimage.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{service_script}" "$@"\n', encoding="utf-8"
    )
    appimage.chmod(0o755)
    # AppImage принадлежит человеку: бэкенд не запускает чужой файл.
    os.chown(appimage, DECKY_SESSION_UID, DECKY_SESSION_UID)
    (data_dir / "launcher.json").write_text(
        json.dumps({"schema": 1, "appimage": str(appimage)}), encoding="utf-8"
    )
    # systemctl --user без шины сессии: так он отвечает у бэкенда Decky.
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "systemctl").write_text(
        "#!/bin/sh\necho 'Failed to connect to bus: $DBUS_SESSION_BUS_ADDRESS and "
        "$XDG_RUNTIME_DIR not defined' >&2\nexit 1\n",
        encoding="utf-8",
    )
    (tools / "systemctl").chmod(0o755)

    # ---- окружение бэкенда Decky: HOME пользователя, сессии нет.
    for name in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_DATA_HOME",
                 "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")

    backend = _load_decky_backend(monkeypatch)
    plugin = backend.Plugin()
    plugin._request_id = 0
    plugin._spawned = None
    spawned: subprocess.Popen | None = None
    try:
        asyncio.run(plugin._ensure_service())
        spawned = plugin._spawned
        assert spawned is not None, "Decky должен был поднять службу сам"

        # ---- Desktop Mode: тот же человек, та же папка данных, сессия есть.
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        from mediadl.app.single_instance import SingleInstance
        from mediadl.ui import bridge
        from mediadl.utils import paths

        monkeypatch.setattr(paths, "app_data_dir", lambda: data_dir)

        guard = SingleInstance()
        try:
            assert not guard.acquire(), "замок общий: служба Decky держит каталог данных"
            # Пока служба жива, оконный запуск обязан видеть её API: по нему
            # `app/main.py:84` решает ждать передачи владения.
            assert Path(bridge.socket_name()).exists(), (
                "оконный запуск ищет API службы не там, где его открыла служба, "
                f"поднятая Decky: {bridge.socket_name()}"
            )
            answered = guard.wake_running_instance()
            assert answered, (
                "оконный запуск не достучался до службы, поднятой Decky: "
                f"канал {guard.name} ищется в сессии, а служба слушает без "
                "XDG_RUNTIME_DIR. Человек видит, что ярлык не делает ничего"
            )
        finally:
            guard.release()
    finally:
        if spawned is None:
            spawned = plugin._spawned
        if spawned is not None and spawned.poll() is None:
            spawned.kill()
            spawned.wait(timeout=5)
        shutil.rmtree(runtime, ignore_errors=True)


# ---------------------------------------------------------------- CF1-4


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="передача владения — Linux")
def test_window_launch_opens_after_the_service_hands_over(tmp_path, qapp, monkeypatch):
    """Ключевое требование: ярлык открывает окно, а служба уступает ему ядро.

    Окружение у службы и у оконного запуска здесь одинаковое (служба поднята
    systemd из той же сессии) — проверяется только сама передача.

    Что видит человек: в Desktop Mode работает служба MDA без окна (её
    поднял Decky или оставил Gaming Mode). Он нажимает ярлык — служба
    закрывается, а окно не появляется. Загрузки службы остановлены, комната
    покинута, и только второе нажатие открывает приложение.

    Причина: `app/main.py:76-103`. Оконный запуск сначала будит службу
    (`wake_running_instance`), служба по этой просьбе сразу выходит
    (`main.py:130`, `guard.activated -> qt_app.quit`) и первым делом
    закрывает API и удаляет его сокет (`application._on_quit` ->
    `LocalApiBridge.close`). Только после этого оконный запуск смотрит,
    есть ли сокет API (`main.py:84`), — его уже нет, ожидание замка
    пропускается, и запуск уходит через `else: return 0`.
    """
    from mediadl.app import main as app_main
    from mediadl.services import linux_integration
    from mediadl.utils import paths

    home = tmp_path / "home"
    data_dir = home / ".local" / "share" / "MDA"
    data_dir.mkdir(parents=True)
    runtime = tmp_path / "run-user"
    runtime.mkdir(mode=0o700)
    service_script = tmp_path / "fake_service.py"
    service_script.write_text(_FAKE_SERVICE, encoding="utf-8")

    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("PYTHONPATH", str(SRC))
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(paths, "app_data_dir", lambda: data_dir)

    service = subprocess.Popen(
        [sys.executable, str(service_script), "--service"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert service.stdout is not None
        assert service.stdout.readline().strip() == "service-ready"

        opened: list[list[str]] = []

        class WindowApplication:
            """Оконная часть приложения: всё, что идёт после замка."""

            qt_app = qapp

            def create(self, _arguments):
                return qapp

            def attach(self, _boot):
                return None

            def show_window(self):
                return None

            def run(self, arguments):
                opened.append(list(arguments))
                return 0

        monkeypatch.setattr(sys, "excepthook", sys.excepthook)
        # main() дописывает SSL_CERT_FILE через setdefault: вернуть как было.
        monkeypatch.setenv("SSL_CERT_FILE", "")
        monkeypatch.delenv("SSL_CERT_FILE")
        monkeypatch.setattr(app_main, "Application", WindowApplication)
        monkeypatch.setattr(app_main, "bootstrap", lambda: object())
        monkeypatch.setattr(app_main, "block_foreign_injections", lambda: False)
        monkeypatch.setattr(app_main.crash_reports, "start_fault_log", lambda: False)
        monkeypatch.setattr(linux_integration, "remember_launcher", lambda: None)

        started = time.monotonic()
        result = app_main.main(["MDA"])

        service.wait(timeout=10)
        assert service.returncode == 0, "служба уступила ядро по просьбе окна"
        assert opened, (
            "служба по просьбе окна закрылась, а окно так и не открылось "
            f"(main вернул {result} через {time.monotonic() - started:.2f} с): "
            "оконный запуск проверил сокет API уже после того, как служба его удалила"
        )
    finally:
        if service.poll() is None:
            service.kill()
            service.wait(timeout=5)


# ---------------------------------------------------------------- CF1-5


def _decky_plugin_tree(plugin: Path) -> None:
    """Каталог плагина таким, каким его оставляет Decky Loader после установки.

    Decky (root) распаковывает архив и выполняет `chown -R` на пользователя и
    `chmod -R 555` (`decky_loader/browser.py`, `_unzip_to_plugin_dir`):
    плагин нельзя ни изменить, ни удалить правами пользователя. Сам
    `~/homebrew/plugins` создаёт установщик Decky через `sudo mkdir`.
    """
    (plugin / "plugin.json").write_text(
        '{"name": "MDA", "author": "Dilichan", "flags": []}', encoding="utf-8"
    )
    (plugin / "main.py").write_text("# backend\n", encoding="utf-8")
    (plugin / "dist" / "index.js").write_text("// frontend\n", encoding="utf-8")
    owner = plugin.stat()
    for path in sorted(plugin.rglob("*"), reverse=True):
        os.chown(path, owner.st_uid, owner.st_gid)
        path.chmod(0o555)
    plugin.chmod(0o555)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="удаление .run — Linux")
def test_uninstall_does_not_silently_leave_the_decky_plugin():
    """Ключевое требование: «Удалить приложение» не оставляет плагин MDA в Decky молча.

    Что видит человек: удалил MDA из настроек, приложение сказало, что всё
    удалено. В Gaming Mode в меню Decky по-прежнему висит MDA и на каждое
    открытие пишет «Не найдена установленная MDA».

    Причина: `linux/installer/uninstall.sh:69-76` удаляет плагин обычным
    `rm -rf` от имени пользователя. Каталоги плагинов Decky защищены от
    пользователя (`chmod -R 555`, родитель создан root), `rm` получает
    «Permission denied», ошибка глушится, и скрипт завершается кодом 0.
    Проверка проекта `test_linux_installer.py` строит каталог плагина
    обычным пользовательским — заглушка удобнее настоящего Decky.
    """
    if os.geteuid() == 0:
        uid = gid = 65534  # nobody: деинсталлятор запускает человек, не root
    else:
        uid, gid = os.getuid(), os.getgid()

    # Каталог pytest закрыт для других пользователей (0700), поэтому дом
    # человека заводим отдельно во временном каталоге системы. Под root
    # деинсталлятор запускает `nobody`, а изолированный TMPDIR прогона
    # (`scripts/test_linux.ps1`) тоже закрыт 0700 — нужен общий `/tmp`
    # (в контейнере это tmpfs самого прогона).
    shared = "/tmp" if os.geteuid() == 0 else None
    base = Path(tempfile.mkdtemp(prefix="mda-uninstall-", dir=shared))
    home = base / "home"
    root = base / "install"
    app = root / "app"
    app.mkdir(parents=True)
    (app / "MDA.AppImage").write_bytes(b"#!/bin/sh\nexit 0\n")
    (app / "MDA.AppImage").chmod(0o755)
    uninstall = app / "uninstall.sh"
    uninstall.write_bytes((ROOT / "linux" / "installer" / "uninstall.sh").read_bytes())
    uninstall.chmod(0o755)
    homebrew_plugins = home / "homebrew" / "plugins"
    homebrew_plugins.mkdir(parents=True)

    plugin = homebrew_plugins / "MDA"
    plugin.mkdir()
    (plugin / "dist").mkdir()
    for path in (base, home, home / "homebrew", root, *root.rglob("*"), plugin, plugin / "dist"):
        os.chown(path, uid, gid)
    _decky_plugin_tree(plugin)
    if os.geteuid() == 0:
        os.chown(homebrew_plugins, 0, 0)
        homebrew_plugins.chmod(0o755)
    else:
        homebrew_plugins.chmod(0o555)

    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "MDA_INSTALL_ROOT": str(root),
    }
    extra = {"user": uid, "group": gid} if os.geteuid() == 0 else {}
    try:
        result = subprocess.run(
            [str(uninstall), "--yes", "--keep-data"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **extra,
        )
        assert not (app / "MDA.AppImage").exists(), "сама программа удалена"
        left = plugin.exists()
        told = result.returncode != 0 and "Decky" in (result.stderr + result.stdout)
        assert not left or told, (
            "деинсталлятор отчитался об успехе (код "
            f"{result.returncode}), а плагин MDA остался в Decky: {plugin}"
        )
    finally:
        for path in (homebrew_plugins, plugin, *plugin.rglob("*")):
            if path.exists():
                path.chmod(0o755)
        shutil.rmtree(base, ignore_errors=True)
