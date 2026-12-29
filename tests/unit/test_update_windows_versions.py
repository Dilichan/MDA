"""Окно новой версии MDA и окно плагина Decky: по экрану и журналу видно, какое было.

Steam Deck, 10.10.2026: AppImage 1.24.0 (Linux 0.4.0, сборка 6) обновилась
до 1.26.0 (Linux 0.4.0.7), после чего человек видел «повторное предложение
обновления». Журнал не позволял понять, какое окно было. Окно MDA на Linux
писало «Вышла версия 0.4.0» — без сборки, не отличить от уже стоящей
0.4.0.6, — и «Сейчас у вас 1.24.0», номер ядра вместо версии Linux. Окно
плагина Decky версий не называло вовсе. Показ и «Позже» обоих окон в журнал
не попадали.

Оба запуска идут здесь так, как шли на Deck: собранная Linux-копия
спрашивает Releases (сеть подменена, подпись описи настоящая — ключ
временный), а плагин лежит в каталоге Decky Loader версии 0.4.0.6 при
встроенном в приложение 0.4.0.7.
"""

from __future__ import annotations

import base64
import logging
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import mediadl
from mediadl.services import app_update, component_update, decky_install
from mediadl.ui.controllers import update_controller
from mediadl.ui.controllers.app_controller import AppController
from mediadl.utils import paths

SHA = "ab" * 32


def _manifest() -> dict:
    """Опись выпуска 1.26.0.119: установщик Windows и AppImage Linux 0.4.0.7."""
    tag = f"{app_update.DOWNLOAD_PREFIX}v1.26.0.119"
    return {
        "schema": app_update.MANIFEST_SCHEMA,
        "windows": {
            "version": "1.26.0", "build": 119, "size": 190_000_000, "sha256": SHA,
            "url": f"{tag}/MDA-Setup-1.26.0.119.exe",
        },
        "linux": {
            "version": "0.4.0", "build": 7, "size": 180_000_000, "sha256": SHA,
            "url": f"{tag}/MDA-Windows-1.26.0.119-Linux-0.4.0.7-x86_64.AppImage",
        },
    }


@pytest.fixture
def published(monkeypatch):
    """Выпуск лежит в Releases: опись подписана, ответы сети подменены."""
    key = Ed25519PrivateKey.generate()
    raw = app_update.manifest_bytes(_manifest())
    answers = {
        app_update.MANIFEST_URL: raw,
        app_update.SIGNATURE_URL: base64.b64encode(key.sign(raw)),
    }
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    monkeypatch.setattr(app_update, "PUBLIC_KEY", base64.b64encode(public).decode("ascii"))
    monkeypatch.setattr(component_update, "fetch_bytes", lambda url, _limit, **_options: answers[url])


def _running(monkeypatch, *, platform: str, version: str, build: str,
             linux: tuple[str, str] = ("", "")) -> None:
    """Работает собранная копия: платформа, номер ядра MDA и номер Linux."""
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(paths, "is_frozen", lambda: True)
    monkeypatch.setattr(mediadl, "__version__", version)
    monkeypatch.setattr(mediadl, "BUILD_NUMBER", build)
    monkeypatch.setattr(mediadl, "LINUX_VERSION", linux[0])
    monkeypatch.setattr(mediadl, "LINUX_BUILD", linux[1])


@pytest.fixture
def journal(caplog):
    """Что записало в журнал приложения одно действие — тексты записей."""
    caplog.set_level(logging.INFO, logger="mediadl")

    def said(action: Callable[[], Any]) -> tuple[Any, list[str]]:
        caplog.clear()
        result = action()
        return result, [
            record.getMessage() for record in caplog.records
            if record.name.startswith("mediadl")
        ]

    return said


def _about_plugin(message: str) -> bool:
    folded = message.casefold()
    return "decky" in folded or "плагин" in folded


@pytest.fixture
def update(qapp, monkeypatch):
    monkeypatch.setattr(update_controller.single_instance, "stop_telling_the_installer", lambda: None)
    return update_controller.UpdateController()


@pytest.fixture
def decky(tmp_path, monkeypatch):
    """SteamOS с Decky Loader; плагин MDA нужной версии или его нет.

    Встроенную версию плагина приложение берёт из своей версии Linux — как
    в собранной AppImage, поэтому здесь её не подставляют отдельно.
    """
    release = tmp_path / "os-release"
    release.write_text("ID=steamos\n", encoding="utf-8")
    homebrew = tmp_path / "homebrew"
    loader = homebrew / "services" / "PluginLoader"
    loader.parent.mkdir(parents=True)
    loader.write_bytes(b"loader")
    archive = tmp_path / "MDA.zip"
    archive.write_bytes(b"archive")
    real_detect = decky_install.detect_offer

    def detect(**kwargs):
        return real_detect(platform="linux", os_release=release, homebrew=homebrew,
                           archive=archive, **kwargs)

    monkeypatch.setattr(decky_install, "detect_offer", detect)

    def plugin(version: str | None) -> Path:
        if version is not None:
            folder = homebrew / "plugins" / "MDA"
            folder.mkdir(parents=True)
            (folder / "plugin.json").write_text('{"name": "MDA", "author": "Dilichan"}')
            (folder / "package.json").write_text(f'{{"version": "{version}"}}')
        return homebrew

    return plugin


class TestTheAppWindowOnTheDeck:
    def test_the_offer_compares_linux_numbers_and_later_is_logged(self, update, monkeypatch,
                                                                published, journal):
        """Ключевое требование: в окне новой версии номера одной системы, «Позже» в журнале.

        AppImage 1.24.0 (Linux 0.4.0.6) находит выпуск Linux 0.4.0.7. Прежде
        заголовок говорил «Вышла версия 0.4.0», а текст — «Сейчас у вас
        1.24.0»: человек не мог сравнить одно с другим, и после обновления
        то же окно читалось как повтор. Журнал называл только найденный
        номер и молчал о «Позже».
        """
        _running(monkeypatch, platform="linux", version="1.24.0", build="117",
                 linux=("0.4.0", "6"))

        _found, found = journal(lambda: update._on_found(app_update.find_newer_release()))

        assert update.state == update_controller.OFFERED
        assert "0.4.0.7" in update.title, f"в заголовке нет сборки выпуска: {update.title!r}"
        assert "0.4.0.6" in update.detail, (
            f"в тексте нет стоящей версии Linux, сравнивать не с чем: {update.detail!r}"
        )
        assert any("0.4.0.7" in line and "0.4.0.6" in line for line in found), (
            f"журнал не говорит, что предложено и что стоит: {found}"
        )

        _later, postponed = journal(update.later)

        assert update.state == update_controller.IDLE
        assert any("0.4.0.7" in line for line in postponed), (
            f"«Позже» в окне новой версии журнал не заметил: {postponed}"
        )
        assert not any(_about_plugin(line) for line in found + postponed), (
            f"запись окна новой версии похожа на запись окна плагина: {found + postponed}"
        )

    def test_the_installed_release_is_not_offered_again(self, update, monkeypatch, published,
                                                       journal):
        """Сторож: после обновления до Linux 0.4.0.7 тот же выпуск не предлагается.

        Повтором на Deck не могло быть окно новой версии MDA: стоящая сборка
        равна выпуску, и окно не открывается.
        """
        _running(monkeypatch, platform="linux", version="1.26.0", build="119",
                 linux=("0.4.0", "7"))

        _found, found = journal(lambda: update._on_found(app_update.find_newer_release()))

        assert update.state == update_controller.IDLE
        assert update.title == ""
        assert not any("0.4.0.7" in line for line in found), found


class TestTheAppWindowOnWindows:
    def test_the_window_text_is_as_before(self, update, monkeypatch, published):
        """Сторож: на Windows окно называет прежние номера установщика.

        Версия Linux в той же копии (её нет у Windows-сборки, но пусть есть)
        не должна попасть ни в заголовок, ни в текст.
        """
        _running(monkeypatch, platform="win32", version="1.24.0", build="117",
                 linux=("0.4.0", "6"))

        update._on_found(app_update.find_newer_release())

        assert update.state == update_controller.OFFERED
        assert update.title == "Вышла версия 1.26.0"
        assert update.detail.startswith("Сейчас у вас 1.24.0. Обновление весит "), update.detail
        assert "Linux" not in update.title + update.detail


class TestThePluginWindow:
    def test_the_update_names_both_versions_and_is_logged(self, qapp, settings, decky,
                                                         update, monkeypatch, published,
                                                         journal):
        """Ключевое требование: окно плагина говорит «стоит → в приложении» и пишет о себе.

        Так было на Deck с 03:57 до 04:15: AppImage уже 1.26.0 (Linux
        0.4.0.7), плагин Decky ещё 0.4.0.6. Окно «Обновить плагин Decky» без
        версий сразу после обновления приложения выглядело тем же
        обновлением, а журнал о нём молчал — отличить его от окна новой
        версии MDA было нечем.
        """
        _running(monkeypatch, platform="linux", version="1.26.0", build="119",
                 linux=("0.4.0", "7"))
        decky("0.4.0.6")

        _found, found = journal(lambda: update._on_found(app_update.find_newer_release()))
        app = AppController(SimpleNamespace(settings=settings))
        shown, offered = journal(app.requestDeckyPluginIfNeeded)

        assert update.state == update_controller.IDLE, "окно новой версии открылось бы тоже"
        assert shown, "окно плагина не предложено"
        assert app.deckyPluginIsUpdate
        assert "0.4.0.6" in app.deckyPluginDetail and "0.4.0.7" in app.deckyPluginDetail, (
            f"окно плагина не называет обе версии: {app.deckyPluginDetail!r}"
        )
        assert any(
            _about_plugin(line) and "0.4.0.6" in line and "0.4.0.7" in line for line in offered
        ), f"показ окна плагина не записан с версиями: {offered}"
        assert not any(_about_plugin(line) for line in found), found

        _later, postponed = journal(app.laterDeckyPlugin)

        assert app.deckyPluginState == "hidden"
        assert postponed and all(_about_plugin(line) for line in postponed), (
            f"«Позже» в окне плагина журнал не заметил или не назвал плагин: {postponed}"
        )

    def test_the_install_names_the_version(self, qapp, settings, decky, monkeypatch, journal):
        """Плагина ещё нет: окно называет версию, которую поставит, и пишет о показе."""
        _running(monkeypatch, platform="linux", version="1.26.0", build="119",
                 linux=("0.4.0", "7"))
        decky(None)

        app = AppController(SimpleNamespace(settings=settings))
        shown, offered = journal(app.requestDeckyPluginIfNeeded)

        assert shown and not app.deckyPluginIsUpdate
        assert "0.4.0.7" in app.deckyPluginDetail, app.deckyPluginDetail
        assert any(_about_plugin(line) and "0.4.0.7" in line for line in offered), offered

    @pytest.mark.parametrize(
        ("installed", "bundled_build"),
        [("0.4.0.8", "7"), ("0.4.0.10", "9")],
    )
    def test_a_newer_installed_plugin_is_not_rolled_back(self, qapp, settings, decky,
                                                         monkeypatch, journal,
                                                         installed, bundled_build):
        """Ключевое требование: плагин новее встроенного не «обновляется» откатом.

        Плагин поставила более новая MDA, а запущена старая копия (например,
        прежний `.run`). Прежде она предлагала «Обновить плагин Decky» при
        каждом запуске — откат под видом обновления и ещё один источник
        «повторного предложения». Номера сравниваются как числа: 0.4.0.10
        новее 0.4.0.9. Ручная переустановка из настроек остаётся.
        """
        _running(monkeypatch, platform="linux", version="1.26.0", build="119",
                 linux=("0.4.0", bundled_build))
        decky(installed)

        app = AppController(SimpleNamespace(settings=settings))
        shown, offered = journal(app.requestDeckyPluginIfNeeded)

        assert decky_install.detect_offer() is None, "встроенный старый плагин предложен сам"
        assert not shown, f"предложено «обновить» плагин {installed} встроенным 0.4.0.{bundled_build}"
        assert app.deckyPluginState == "hidden" and not app.deckyPluginIsUpdate
        assert not any(_about_plugin(line) for line in offered), offered

        requested: list[bool] = []
        app.deckyPluginOfferRequested.connect(lambda: requested.append(True))
        app.requestDeckyPluginReinstall()

        assert app.deckyPluginInstalled, "установленный плагин не виден управлению из настроек"
        assert requested == [True] and app.deckyPluginIsReinstall

    @pytest.mark.parametrize(
        ("installed", "bundled_build"),
        [("0.4.0.6", "7"), ("0.4.0.9", "10"), ("0.4.0-beta", "7")],
    )
    def test_an_older_or_unreadable_plugin_is_still_offered(self, qapp, settings, decky,
                                                            monkeypatch, installed,
                                                            bundled_build):
        """Сторож: старый плагин или нечитаемый номер — предложение есть.

        В числах 0.4.0.9 старше 0.4.0.10, хотя строкой наоборот.
        """
        _running(monkeypatch, platform="linux", version="1.26.0", build="119",
                 linux=("0.4.0", bundled_build))
        decky(installed)

        app = AppController(SimpleNamespace(settings=settings))

        assert app.requestDeckyPluginIfNeeded(), f"плагин {installed} не предложен обновить"
        assert app.deckyPluginIsUpdate
