"""Обновление самого приложения: подпись описи, выбор выпуска, установщик.

Установщик новой версии запускается с правами человека и ставит программу
целиком — подмена здесь стоит дороже любой другой ошибки. Поэтому опись
без верной подписи, с чужим адресом или с неверным размером отвергается
до того, как скачан хоть байт установщика.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import sys
import urllib.error
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mediadl.services import app_update, component_update, installer

ROOT = Path(__file__).resolve().parents[2]
SHA = "ab" * 32


def public_of(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def manifest(version: str = "1.22.0", build: int = 120, **windows) -> dict:
    entry = {
        "version": version,
        "build": build,
        "url": f"{app_update.DOWNLOAD_PREFIX}v{version}.{build}/MDA-Setup-{version}.{build}.exe",
        "size": 190_000_000,
        "sha256": SHA,
    }
    entry.update(windows)
    return {"schema": app_update.MANIFEST_SCHEMA, "windows": entry}


def signed(data: dict, key: Ed25519PrivateKey) -> tuple[bytes, bytes]:
    raw = app_update.manifest_bytes(data)
    return raw, base64.b64encode(key.sign(raw))


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


class TestTheSignatureGuardsTheInstaller:
    def test_a_signed_manifest_is_read(self, key):
        raw, signature = signed(manifest(), key)

        release = app_update.windows_release(app_update.read_manifest(raw, signature, public_of(key)))

        assert (release.version, release.build, release.sha256) == ("1.22.0", 120, SHA)

    def test_a_changed_byte_is_refused(self, key):
        """Ключевое требование: опись, изменённая после подписи, не принимается.

        Чужой доступ к репозиторию позволил бы заменить адрес и сумму
        установщика — подпись ключом, которого на GitHub нет, это ловит.
        """
        raw, signature = signed(manifest(), key)
        tampered = raw.replace(SHA.encode(), ("cd" * 32).encode())

        with pytest.raises(app_update.UpdateRefusedError):
            app_update.read_manifest(tampered, signature, public_of(key))

    def test_someone_elses_key_is_refused(self, key):
        raw, signature = signed(manifest(), Ed25519PrivateKey.generate())

        with pytest.raises(app_update.UpdateRefusedError):
            app_update.read_manifest(raw, signature, public_of(key))

    def test_garbage_instead_of_a_signature_is_refused(self, key):
        raw, _signature = signed(manifest(), key)

        with pytest.raises(app_update.UpdateRefusedError):
            app_update.read_manifest(raw, b"<html>404</html>", public_of(key))


class TestOnlyOurInstallerIsAccepted:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("url", "https://example.com/MDA-Setup-1.22.0.120.exe"),
            ("url", "http://github.com/Dilichan/MDA/releases/download/v1/MDA-Setup.exe"),
            ("url", f"{app_update.DOWNLOAD_PREFIX}v1.22.0.120/MDA-Setup.msi"),
            ("size", 0),
            ("size", app_update.MAX_SETUP_BYTES + 1),
            ("sha256", "ab" * 31),
            ("build", True),
            ("build", 0),
            ("version", "1.22"),
        ],
    )
    def test_a_suspicious_field_is_refused(self, field, value):
        with pytest.raises(app_update.UpdateRefusedError):
            app_update.windows_release(manifest(**{field: value}))


class TestWhichReleaseIsNewer:
    def test_a_higher_version_is_newer(self):
        release = app_update.windows_release(manifest("1.22.0", 5))

        assert app_update.is_newer(release, "1.21.0", 110)

    def test_the_same_version_counts_by_build(self):
        release = app_update.windows_release(manifest("1.21.0", 111))

        assert app_update.is_newer(release, "1.21.0", 110)
        assert not app_update.is_newer(release, "1.21.0", 111)

    def test_versions_compare_as_numbers(self):
        """1.10.0 новее 1.9.0 — строкой было бы наоборот."""
        release = app_update.windows_release(manifest("1.10.0", 1))

        assert app_update.is_newer(release, "1.9.0", 500)

    def test_an_older_release_is_not_offered(self):
        release = app_update.windows_release(manifest("1.20.1", 200))

        assert not app_update.is_newer(release, "1.21.0", 110)


class TestLookingForAnUpdate:
    def test_running_from_sources_asks_nobody(self, monkeypatch):
        """Из исходников ставить поверх нечего: сеть даже не спрашиваем."""
        monkeypatch.setattr(app_update.mediadl, "BUILD_NUMBER", "dev")
        monkeypatch.setattr(component_update, "fetch_bytes", pytest.fail)

        assert app_update.find_newer_release() is None

    def test_a_newer_signed_release_is_found(self, monkeypatch, key):
        raw, signature = signed(manifest("9.0.0", 1), key)
        answers = {app_update.MANIFEST_URL: raw, app_update.SIGNATURE_URL: signature}
        monkeypatch.setattr(app_update.mediadl, "BUILD_NUMBER", "110")
        monkeypatch.setattr(app_update, "PUBLIC_KEY", public_of(key))
        monkeypatch.setattr(component_update, "fetch_bytes", lambda url, _limit, **_options: answers[url])

        release = app_update.find_newer_release()

        assert release is not None and release.version == "9.0.0"

    def test_the_running_version_is_not_offered_again(self, monkeypatch, key):
        """Ключевое требование: уже стоящая версия не предлагается при каждом запуске."""
        raw, signature = signed(manifest(app_update.mediadl.__version__, 110), key)
        answers = {app_update.MANIFEST_URL: raw, app_update.SIGNATURE_URL: signature}
        monkeypatch.setattr(app_update.mediadl, "BUILD_NUMBER", "110")
        monkeypatch.setattr(app_update, "PUBLIC_KEY", public_of(key))
        monkeypatch.setattr(component_update, "fetch_bytes", lambda url, _limit, **_options: answers[url])

        assert app_update.find_newer_release() is None

    def test_a_bad_signature_offers_nothing(self, monkeypatch, key):
        raw, signature = signed(manifest("9.0.0", 1), Ed25519PrivateKey.generate())
        answers = {app_update.MANIFEST_URL: raw, app_update.SIGNATURE_URL: signature}
        monkeypatch.setattr(app_update.mediadl, "BUILD_NUMBER", "110")
        monkeypatch.setattr(app_update, "PUBLIC_KEY", public_of(key))
        monkeypatch.setattr(component_update, "fetch_bytes", lambda url, _limit, **_options: answers[url])

        assert app_update.find_newer_release() is None

    def test_no_network_offers_nothing(self, monkeypatch):
        def offline(_url, _limit, **_options):
            raise urllib.error.URLError("нет сети")

        monkeypatch.setattr(app_update.mediadl, "BUILD_NUMBER", "110")
        monkeypatch.setattr(component_update, "fetch_bytes", offline)

        assert app_update.find_newer_release() is None


class TestDownloadingTheInstaller:
    def test_a_verified_installer_gets_its_name(self, monkeypatch, tmp_path):
        monkeypatch.setattr(app_update.paths, "app_data_dir", lambda: tmp_path)
        seen: dict = {}

        def fake(url, target, **kwargs):
            seen.update(kwargs, url=url)
            target.write_bytes(b"MZ")
            return True

        monkeypatch.setattr(component_update, "download_verified", fake)
        release = app_update.windows_release(manifest())

        setup = app_update.download(release)

        assert setup is not None and setup.name == release.file_name and setup.is_file()
        assert seen["sha256"] == SHA and seen["size"] == release.size
        assert seen["limit"] == app_update.MAX_SETUP_BYTES

    def test_a_failed_check_leaves_nothing_to_run(self, monkeypatch, tmp_path):
        """Ключевое требование: непроверенный установщик не остаётся на диске под своим именем."""
        monkeypatch.setattr(app_update.paths, "app_data_dir", lambda: tmp_path)

        def broken(_url, target, **_kwargs):
            target.write_bytes(b"not ours")
            return False

        monkeypatch.setattr(component_update, "download_verified", broken)

        assert app_update.download(app_update.windows_release(manifest())) is None
        assert not any(app_update.update_dir().iterdir())

    def test_a_busy_old_installer_ends_in_a_refusal_not_a_hang(self, monkeypatch, tmp_path):
        """Ключевое требование: занятый прежний установщик — отказ, а не зависшее окно.

        Исключение из загрузки не доходило до окна обновления: оно висело на
        «Скачиваем…» без кнопок, и выйти из него можно было только закрыв
        приложение.
        """
        monkeypatch.setattr(app_update.paths, "app_data_dir", lambda: tmp_path)

        def fake(_url, target, **_kwargs):
            target.write_bytes(b"MZ")
            return True

        def busy(_self, _target):
            raise PermissionError("файл занят другим процессом")

        monkeypatch.setattr(component_update, "download_verified", fake)
        monkeypatch.setattr(app_update.Path, "replace", busy)

        assert app_update.download(app_update.windows_release(manifest())) is None

    def test_the_installer_is_started_quietly_and_restarts_the_app(self, monkeypatch, tmp_path):
        started: list[list[str]] = []
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(app_update.subprocess, "Popen", lambda command, **_k: started.append(command))
        setup = tmp_path / "MDA-Setup-1.22.0.120.exe"

        assert app_update.start_installer(setup)
        command = started[0]
        assert command[0] == str(setup)
        assert installer.SILENTLY in command and installer.RESTART_AFTER in command
        assert any(part.startswith(installer.AFTER_PROCESS) for part in command)


def publisher():
    spec = importlib.util.spec_from_file_location("publish_release", ROOT / "scripts" / "publish_release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_what_the_publisher_signs_the_app_accepts(tmp_path, key):
    """Ключевое требование: опись из сборщика принимает приложение — один вид на обе стороны."""
    script = publisher()
    setup = tmp_path / "MDA-Setup-1.22.0.120.exe"
    setup.write_bytes(b"MZ" * 1000)

    data = script.build_manifest(
        setup, version="1.22.0", build=120, published="2026-10-01T00:00:00Z"
    )
    raw = app_update.manifest_bytes(data)
    release = app_update.windows_release(
        app_update.read_manifest(raw, script.sign(key, raw), public_of(key))
    )

    assert data["windows"]["sha256"] == hashlib.sha256(setup.read_bytes()).hexdigest()
    assert release.url.endswith("/v1.22.0.120/MDA-Setup-1.22.0.120.exe")
    assert release.size == setup.stat().st_size
    assert set(data) == {"schema", "published", "windows"}


def test_linux_release_updates_from_appimage_but_offers_run_installer(tmp_path):
    script = publisher()
    setup = tmp_path / "MDA-Setup-1.22.1.116.exe"
    appimage = tmp_path / "MDA-Windows-1.22.1.116-Linux-0.2.0.4-x86_64.AppImage"
    linux_installer = tmp_path / "MDA-Windows-1.22.1.116-Linux-0.2.0.4-x86_64.run"
    for path in (setup, appimage, linux_installer):
        path.write_bytes(path.name.encode("utf-8"))
    manifest = script.build_manifest(
        setup, version="1.22.1", build=116,
        published="2026-10-02T00:00:00Z", appimage=appimage,
        linux_installer=linux_installer,
        linux={"linuxVersion": "0.2.0", "linuxBuild": "4"},
    )

    assert manifest["linux"]["sha256"] == hashlib.sha256(appimage.read_bytes()).hexdigest()
    assert manifest["linux"]["url"].endswith(appimage.name)
    assert manifest["linux"]["installer"]["url"].endswith(linux_installer.name)
    assert "decky" not in manifest
    assert "Плагин Decky Loader" not in script.readme(manifest)
    assert "MDA.zip" not in script.readme(manifest)
    assert linux_installer.name in script.readme(manifest)
    assert appimage.name not in script.readme(manifest)


def test_the_key_on_this_machine_is_the_one_in_the_app():
    """Выпуск, подписанный не тем ключом, не примет ни одна копия — сборщик обязан это видеть."""
    script = publisher()
    if not script.KEY_FILE.is_file():
        pytest.skip("ключа издателя на этой машине нет")

    assert script.public_part(script.load_key()) == app_update.PUBLIC_KEY
