"""Автоустановка Decky доступна только в требуемой среде."""

from __future__ import annotations

import json
from pathlib import Path

from mediadl.services import decky_install


def _steamos(tmp_path: Path) -> Path:
    release = tmp_path / "os-release"
    release.write_text('NAME="SteamOS"\nID=steamos\n', encoding="utf-8")
    return release


def _decky(tmp_path: Path) -> Path:
    homebrew = tmp_path / "homebrew"
    loader = homebrew / "services" / "PluginLoader"
    loader.parent.mkdir(parents=True)
    loader.write_bytes(b"loader")
    return homebrew


def test_offer_requires_linux_steamos_decky_and_bundled_archive(tmp_path: Path) -> None:
    release = _steamos(tmp_path)
    homebrew = _decky(tmp_path)
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"plugin")

    assert decky_install.detect_offer(
        platform="win32", os_release=release, homebrew=homebrew,
        archive=archive, version="0.3.0.1",
    ) is None
    other = tmp_path / "ubuntu-release"
    other.write_text("ID=ubuntu\n", encoding="utf-8")
    assert decky_install.detect_offer(
        platform="linux", os_release=other, homebrew=homebrew,
        archive=archive, version="0.3.0.1",
    ) is None
    assert decky_install.detect_offer(
        platform="linux", os_release=release, homebrew=tmp_path / "none",
        archive=archive, version="0.3.0.1",
    ) is None
    assert decky_install.detect_offer(
        platform="linux", os_release=release, homebrew=homebrew,
        archive=tmp_path / "missing.zip", version="0.3.0.1",
    ) is None

    offer = decky_install.detect_offer(
        platform="linux", os_release=release, homebrew=homebrew,
        archive=archive, version="0.3.0.1",
    )
    assert offer is not None
    assert not offer.update


def test_current_plugin_is_silent_and_old_plugin_is_an_update(tmp_path: Path) -> None:
    release = _steamos(tmp_path)
    homebrew = _decky(tmp_path)
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"plugin")
    package = homebrew / "plugins" / "MDA" / "package.json"
    package.parent.mkdir(parents=True)
    package.write_text(json.dumps({"version": "0.3.0.1"}), encoding="utf-8")

    assert decky_install.detect_offer(
        platform="linux", os_release=release, homebrew=homebrew,
        archive=archive, version="0.3.0.1",
    ) is None

    package.write_text(json.dumps({"version": "0.2.0.4"}), encoding="utf-8")
    offer = decky_install.detect_offer(
        platform="linux", os_release=release, homebrew=homebrew,
        archive=archive, version="0.3.0.1",
    )
    assert offer is not None and offer.update


def test_local_archive_url_keeps_path_exact_for_decky(tmp_path: Path) -> None:
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"exact plugin bytes")

    assert decky_install._local_archive_url(archive) == "file://" + archive.as_posix()


def test_decky_rpc_confirms_only_its_own_install_prompt(tmp_path: Path, monkeypatch) -> None:
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"plugin")
    offer = decky_install.DeckyOffer(archive, tmp_path / "homebrew", "0.3.0.1", "")

    class FakeSocket:
        instance = None

        def __init__(self, token: str, *, stop=None) -> None:
            assert token == "secret"
            self.sent = []
            self.messages = iter([
                {"type": 5, "event": "loader/add_plugin_install_prompt",
                 "args": ["Other", "1", "wrong", "hash", 0]},
                {"type": 5, "event": "loader/add_plugin_install_prompt",
                 "args": ["MDA", "wrong-version", "wrong", "digest", 0]},
                {"type": 5, "event": "loader/add_plugin_install_prompt",
                 "args": ["MDA", "0.3.0.1", "wrong", "wrong-hash", 0]},
                {"type": 5, "event": "loader/add_plugin_install_prompt",
                 "args": ["MDA", "0.3.0.1", "wrong", "digest", 2]},
                {"type": 5, "event": "loader/add_plugin_install_prompt",
                 "args": ["MDA", "0.3.0.1", "request-id", "digest", 0]},
                {"type": 1, "id": 999, "result": "foreign"},
                {"type": 1, "id": 101, "result": None},
                {"type": 1, "id": 102, "result": None},
            ])
            self.closed = False
            FakeSocket.instance = self

        def send_json(self, value):
            self.sent.append(value)

        def receive_json(self, _timeout: float):
            return next(self.messages)

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(decky_install, "_read_auth_token", lambda: "secret")
    monkeypatch.setattr(decky_install, "_DeckySocket", FakeSocket)
    monkeypatch.setattr(decky_install, "_rpc_ids", lambda: (101, 102))

    decky_install._install_via_decky(offer, "http://127.0.0.1/plugin", "digest")

    connection = FakeSocket.instance
    assert connection is not None and connection.closed
    calls = [message for message in connection.sent if message.get("type") == 0]
    assert calls[0]["route"] == "utilities/install_plugin"
    assert calls[0]["args"] == [
        "http://127.0.0.1/plugin", "MDA", "0.3.0.1", "digest", 0,
    ]
    assert calls[0]["id"] == 101
    assert calls[1] == {
        "type": 0,
        "route": "utilities/confirm_plugin_install",
        "args": ["request-id"],
        "id": 102,
    }
    assert {message.get("id") for message in connection.sent if message.get("type") == 3} == {
        101, 102,
    }


def test_install_survives_steam_ui_replacing_decky_socket(tmp_path: Path, monkeypatch) -> None:
    """Установка доходит до конца, даже если Steam UI забрал у MDA сокет Decky.

    Почему изменилось последнее утверждение. Прежде Decky получал `file://`
    на сам встроенный архив. Но архив сборки лежит внутри FUSE-монтирования
    AppImage, а Decky работает от root и такой файл открыть не может (находка
    CF1-2 финального критика, проверка
    `tests/regression/test_r1_linux.py::test_decky_is_handed_an_archive_it_can_open_outside_the_appimage_mount`).
    Теперь требование другое: Decky получает копию с теми же байтами в
    каталоге данных пользователя (`paths.app_data_dir()/decky/MDA.zip`), и
    SHA-256 для Decky считается по этой копии — по тому файлу, который он
    откроет. Остальное в проверке — как было.
    """
    from mediadl.utils import paths

    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"plugin")
    homebrew = tmp_path / "homebrew"
    offer = decky_install.DeckyOffer(archive, homebrew, "0.3.0.1", "")

    class ReplacedSocket:
        instance = None

        def __init__(self, _token: str, *, stop=None) -> None:
            self.sent = []
            self.after_prompt = False
            ReplacedSocket.instance = self

        def send_json(self, value) -> None:
            self.sent.append(value)

        def receive_json(self, _timeout: float):
            if not self.after_prompt:
                self.after_prompt = True
                return {
                    "type": 5,
                    "event": "loader/add_plugin_install_prompt",
                    "args": ["MDA", offer.version, "request-id", "digest", 0],
                }
            raise decky_install._DeckyConnectionLostError("Steam UI reconnected")

        def close(self) -> None:
            return None

    versions = iter(["", offer.version])
    hashed: list[Path] = []

    def sha256(path: Path) -> str:
        hashed.append(Path(path))
        return "digest"

    monkeypatch.setattr(decky_install, "_DeckySocket", ReplacedSocket)
    monkeypatch.setattr(decky_install, "_read_auth_token", lambda: "secret")
    monkeypatch.setattr(decky_install, "_sha256", sha256)
    monkeypatch.setattr(
        decky_install, "installed_plugin_version", lambda _homebrew: next(versions)
    )
    monkeypatch.setattr(decky_install.time, "sleep", lambda _seconds: None)

    decky_install.install_plugin(offer)

    connection = ReplacedSocket.instance
    assert connection is not None
    calls = [message for message in connection.sent if message.get("type") == 0]
    assert [message["route"] for message in calls] == [
        "utilities/install_plugin",
        "utilities/confirm_plugin_install",
    ]
    copy = (paths.app_data_dir() / "decky" / "MDA.zip").resolve()
    assert calls[0]["args"][0] == "file://" + copy.as_posix(), (
        "Decky получил не копию архива в каталоге данных пользователя"
    )
    assert copy.read_bytes() == archive.read_bytes(), "копия отличается от встроенного архива"
    assert [path.resolve() for path in hashed] == [copy], (
        "SHA-256 для Decky посчитан не по тому файлу, который он откроет"
    )
