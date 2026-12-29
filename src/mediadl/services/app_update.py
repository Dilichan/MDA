"""Обновление самого приложения: опись выпуска, её подпись и установщик.

Выпуски лежат в открытом репозитории `Dilichan/MDA` на GitHub (раздел
Releases), исходники — в закрытом. У каждого выпуска рядом с файлами —
опись `latest.json` и её подпись `latest.json.sig`. Опись подписывает ключ,
который живёт только на машине сборки (`scripts/publish_release.py`): чужой
доступ к репозиторию не даёт подсунуть людям свой exe — приложение не
примет опись без верной подписи, а в описи записаны размер и SHA-256
установщика.

Приложение само ничего не ставит без спроса: находит выпуск, говорит о нём
и по согласию человека скачивает установщик и запускает его тихо. Тот
дожидается выхода приложения, снимает прежнюю версию с сохранением данных
и запускает новую (`services/installer.update_command`).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.error
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

import mediadl
from mediadl.services import component_update, installer
from mediadl.utils import paths, processes

log = logging.getLogger(__name__)

RELEASES_REPO = "Dilichan/MDA"
_RELEASES = f"https://github.com/{RELEASES_REPO}/releases"
MANIFEST_NAME = "latest.json"
SIGNATURE_NAME = "latest.json.sig"
# «Последний выпуск» GitHub отдаёт перенаправлением на файлы самого выпуска:
# опись и установщик всегда приходят из одного выпуска.
MANIFEST_URL = f"{_RELEASES}/latest/download/{MANIFEST_NAME}"
SIGNATURE_URL = f"{_RELEASES}/latest/download/{SIGNATURE_NAME}"
# Установщик берётся только из выпусков этого репозитория.
DOWNLOAD_PREFIX = f"{_RELEASES}/download/"

MANIFEST_SCHEMA = 1
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 1024
MAX_SETUP_BYTES = 1024**3

# Открытый ключ издателя. Закрытый — только на машине сборки; потерять его
# значит больше не выпустить обновление, которое примут уже раздавшиеся
# копии: людям пришлось бы ставить новую версию руками.
PUBLIC_KEY = "Oi17+zpl6oLTpA6RZ+g1PjZ2Uyta2mHZpAmfTm3kPH8="

_VERSION = re.compile(r"^\d{1,4}\.\d{1,4}\.\d{1,4}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_UPDATE_FOLDER = "app-update"


class UpdateRefusedError(Exception):
    """Опись выпуска негодна: подпись, формат или адрес. Только для журнала."""


@dataclass(frozen=True)
class AppRelease:
    """Файл новой версии из описи: установщик Windows или AppImage Linux."""

    version: str
    build: int
    url: str
    size: int
    sha256: str

    @property
    def file_name(self) -> str:
        """Имя файла — из адреса: его проверила ``_release_entry``."""
        return self.url.rsplit("/", 1)[-1]


def manifest_bytes(manifest: dict[str, Any]) -> bytes:
    """Опись в том виде, в каком её подписывают и публикуют.

    Подпись считается по байтам, поэтому вид один: издатель собирает опись
    этой функцией, приложение проверяет подпись по полученным байтам.
    """
    return json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")


def read_manifest(
    data: bytes, signature: bytes, public_key: str | None = None
) -> dict[str, Any]:
    """Проверить подпись и разобрать опись. Негодная — `UpdateRefusedError`."""
    try:
        encoded = PUBLIC_KEY if public_key is None else public_key
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(encoded, validate=True))
        key.verify(base64.b64decode(signature.strip(), validate=True), data)
    except (InvalidSignature, ValueError, binascii.Error) as error:
        raise UpdateRefusedError("подпись описи выпуска не сошлась") from error
    try:
        manifest = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise UpdateRefusedError("опись выпуска не читается") from error
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise UpdateRefusedError("опись выпуска другого вида")
    return manifest


def windows_release(manifest: dict[str, Any]) -> AppRelease:
    """Установщик Windows из проверенной описи. Негодный — `UpdateRefusedError`."""
    return _release_entry(manifest, "windows", ".exe")


def linux_release(manifest: dict[str, Any]) -> AppRelease:
    """AppImage Linux из проверенной описи. Негодный — `UpdateRefusedError`.

    Версия здесь — собственная версия Linux (``linux/version.properties``),
    а не версия Windows, на которой собрана сборка.
    """
    return _release_entry(manifest, "linux", ".AppImage")


def _release_entry(manifest: dict[str, Any], system: str, suffix: str) -> AppRelease:
    """Запись одной системы из описи — по одним правилам для всех систем."""
    entry = manifest.get(system)
    if not isinstance(entry, dict):
        raise UpdateRefusedError(f"в описи нет файла для {system}")
    version = entry.get("version")
    build = entry.get("build")
    url = entry.get("url")
    size = entry.get("size")
    sha256 = entry.get("sha256")
    if not isinstance(version, str) or not _VERSION.match(version):
        raise UpdateRefusedError("неверная версия в описи")
    if not isinstance(build, int) or isinstance(build, bool) or build <= 0:
        raise UpdateRefusedError("неверный номер сборки в описи")
    if (
        not isinstance(url, str)
        or not url.startswith(DOWNLOAD_PREFIX)
        or not url.endswith(suffix)
        or "/" in url[len(DOWNLOAD_PREFIX):].split("/", 1)[-1]
    ):
        raise UpdateRefusedError("установщик не из выпусков приложения")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_SETUP_BYTES:
        raise UpdateRefusedError("неверный размер установщика")
    if not isinstance(sha256, str) or not _SHA256.match(sha256):
        raise UpdateRefusedError("неверная контрольная сумма установщика")
    return AppRelease(version, build, url, size, sha256)


def _order(version: str, build: int) -> tuple[int, ...]:
    return (*(int(part) for part in version.split(".")), build)


def is_newer(release: AppRelease, version: str, build: int) -> bool:
    """Выпуск новее работающей копии: по версии, при равной — по сборке."""
    return _order(release.version, release.build) > _order(version, build)


def running_build() -> int | None:
    """Номер сборки этой копии. ``None`` — запуск из исходников."""
    number = str(mediadl.BUILD_NUMBER)
    return int(number) if number.isdigit() else None


def running_linux_build() -> tuple[str, int] | None:
    """Версия и сборка этой Linux-копии. ``None`` — не собранный AppImage.

    Из исходников и на Windows ответ ``None``: там обновляется установщик,
    а не AppImage.
    """
    if not sys.platform.startswith("linux") or not paths.is_frozen():
        return None
    version, build = str(mediadl.LINUX_VERSION), str(mediadl.LINUX_BUILD)
    if not _VERSION.match(version) or not build.isdigit():
        return None
    return version, int(build)


def release_label(release: AppRelease) -> str:
    """Номер выпуска в той же системе, в которой его сравнивает `find_newer_release`.

    У AppImage своя версия Linux со сборкой; без сборки «0.4.0» не отличить
    от уже стоящей «0.4.0.6», а с номером ядра MDA её не сравнить вовсе.
    """
    if running_linux_build() is not None:
        return f"Linux {release.version}.{release.build}"
    return release.version


def running_label() -> str:
    """Номер этой копии для сравнения с `release_label`."""
    linux = running_linux_build()
    if linux is not None:
        return f"Linux {linux[0]}.{linux[1]} (MDA {mediadl.__version__})"
    return mediadl.__version__


def find_newer_release(*, cancelled: Callable[[], bool] | None = None) -> AppRelease | None:
    """Спросить GitHub, нет ли выпуска новее. Долго: только из рабочего потока."""
    linux = running_linux_build()
    build = running_build()
    if build is None and linux is None:
        return None
    try:
        data = component_update.fetch_bytes(MANIFEST_URL, MAX_MANIFEST_BYTES, cancelled=cancelled)
        signature = component_update.fetch_bytes(SIGNATURE_URL, MAX_SIGNATURE_BYTES, cancelled=cancelled)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        log.info("Выпуски приложения недоступны: %s", error)
        return None
    try:
        manifest = read_manifest(data, signature)
        release = linux_release(manifest) if linux else windows_release(manifest)
    except UpdateRefusedError as error:
        log.warning("Выпуск приложения отвергнут: %s", error)
        return None
    current = linux if linux else (mediadl.__version__, build or 0)
    if not is_newer(release, *current):
        return None
    log.info(
        "Вышла новая версия приложения: %s.%s (сейчас %s)",
        release.version, release.build, running_label(),
    )
    return release


def update_dir() -> Path:
    return paths.app_data_dir() / _UPDATE_FOLDER


def sweep() -> None:
    """Убрать установщик прошлого обновления: он уже отработал или не понадобится."""
    folder = update_dir()
    if folder.exists():
        shutil.rmtree(folder, ignore_errors=True)


def download(
    release: AppRelease, progress: Callable[[int], None] | None = None, *,
    cancelled: Callable[[], bool] | None = None,
) -> Path | None:
    """Скачать установщик и принять его, только если совпали размер и SHA-256.

    Отказ — всегда ``None``, а не исключение: окно обновления ждёт ответа и
    без него висело бы на «Скачиваем…» без единой кнопки. Так бывает, когда
    прежний установщик под тем же именем ещё занят — его держит антивирус
    или он сам ещё не закрылся.
    """
    folder = update_dir()
    target = folder / release.file_name
    partial = target.with_name(target.name + ".part")
    complete = False
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not component_update.download_verified(
            release.url,
            partial,
            sha256=release.sha256,
            size=release.size,
            limit=MAX_SETUP_BYTES,
            progress=progress,
            cancelled=cancelled,
        ):
            return None
        if cancelled is not None and cancelled():
            return None
        partial.replace(target)
        complete = True
    except Exception as error:
        log.error("Установщик новой версии не сохранился: %s", type(error).__name__)
        return None
    finally:
        if not complete:
            with contextlib.suppress(OSError):
                partial.unlink(missing_ok=True)
    return target


def start_installer(
    setup: Path, *, stop: Event | None = None, approve: Callable[[], bool] | None = None,
) -> bool:
    """Запустить установщик новой версии. Дальше приложению пора выйти."""
    if stop is not None and stop.is_set():
        return False
    if running_linux_build() is not None:
        return _replace_appimage(setup, stop=stop, approve=approve)
    if sys.platform != "win32":
        return False
    if approve is not None and not approve():
        return False
    try:
        subprocess.Popen(installer.update_command(setup, pid=os.getpid()), cwd=str(setup.parent))
    except OSError as error:
        log.error("Установщик обновления не запустился: %s", error)
        return False
    log.info("Запущена установка версии: %s", setup.name)
    return True


def _replace_appimage(
    downloaded: Path, *, stop: Event | None = None, approve: Callable[[], bool] | None = None,
) -> bool:
    """Поставить новый AppImage на место нынешнего и перезапуститься после выхода.

    Файл встаёт под прежним именем: на него указывают ярлык автозапуска и
    ярлыки, сделанные человеком. Работающая копия замены не замечает — её
    образ смонтирован с прежнего файла, а замена переименованием даёт
    новому файлу новый узел. Новый файл сначала целиком ложится рядом и
    лишь потом подменяет старый: оборванная запись не оставит человека без
    приложения.
    """
    current = os.environ.get("APPIMAGE", "")
    if not current:
        log.error("Не знаю, где лежит этот AppImage: переменной APPIMAGE нет")
        return False
    target = Path(current)
    staged = target.with_name(f".{target.name}.{os.getpid()}.mda-update")
    if not Path("/bin/bash").is_file():
        log.error("Для безопасного перезапуска обновления нужен /bin/bash")
        return False
    try:
        with installer.maintenance_lease() as maintenance_fd:
            try:
                try:
                    with downloaded.open("rb") as source:
                        component_update.copy_capped(source, staged, stop=stop)
                    staged.chmod(0o755)
                    if (stop is not None and stop.is_set()) or (approve is not None and not approve()):
                        return False
                    # Admission is the cancellation boundary, as for a component
                    # publication transaction. Once admitted, finish rename/restart.
                    staged.replace(target)
                except InterruptedError:
                    log.debug("Подготовка обновления отменена до публикации")
                    return False
                except (OSError, ValueError) as error:
                    log.error("Новый AppImage не встал на место: %s", error)
                    return False
                try:
                    processes.launch_detached(
                        installer.appimage_restart_command(
                            target, pid=os.getpid(), maintenance_fd=maintenance_fd,
                        ),
                        pass_fds=(maintenance_fd,),
                    )
                except OSError as error:
                    # The new inode is already installed; a manual launch is safe.
                    log.error("Перезапуск после обновления не запланирован: %s", error)
                    return False
            finally:
                # Clean our stage before releasing the exclusive maintenance
                # lease. A refused parallel attempt must not remove this file.
                with contextlib.suppress(OSError):
                    staged.unlink(missing_ok=True)
    except OSError as error:
        log.error("Не удалось начать обслуживание MDA для обновления: %s", error)
        return False
    log.info("AppImage обновлён: %s", target.name)
    return True
