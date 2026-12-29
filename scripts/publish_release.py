"""Выложить собранный выпуск в открытый репозиторий Dilichan/MDA.

Зовётся из `scripts\\build.ps1 -Publish` после сборки настольных платформ.

    .venv\\Scripts\\python.exe scripts\\publish_release.py --setup <exe> --appimage <AppImage> --linux-installer <run>

Что делает:

1. считает размеры и SHA-256 файлов и собирает опись `latest.json`
   тем же `app_update.manifest_bytes`, по которому её проверяет приложение;
2. подписывает опись ключом издателя (`latest.json.sig`);
3. создаёт выпуск GitHub `v<версия>.<сборка>` с файлами платформ, описью,
   ссылками на установщики и контрольными суммами. Приложения находят
   последний выпуск при запуске.

Ключ подписи живёт только на машине сборки, вне репозиториев. Создаётся
один раз (`--create-key`), и его открытая часть вписывается в
`services/app_update.PUBLIC_KEY`. Новый ключ вместо потерянного значит,
что уже раздавшиеся копии не примут ни одного обновления — поэтому сам
скрипт ключ не заводит никогда, а перед публикацией сверяет его с тем,
что зашит в приложение.
"""

from __future__ import annotations

import argparse
import base64
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from vendor_integrity import digest  # noqa: E402

import mediadl  # noqa: E402
from mediadl.release_notes import RELEASES  # noqa: E402
from mediadl.services import app_update  # noqa: E402

KEY_FILE = Path.home() / ".mda-release" / "update-signing-key.pem"


def create_key(path: Path = KEY_FILE) -> str:
    """Завести ключ издателя. Возвращает открытую часть для приложения."""
    if path.exists():
        raise SystemExit(f"Ключ уже есть: {path}. Второй ключ отрезал бы все раздавшиеся копии.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        if path.parent.is_symlink() or path.parent.stat().st_uid != os.getuid():
            raise SystemExit("Каталог ключа должен принадлежать текущему пользователю.")
        path.parent.chmod(0o700)
    key = Ed25519PrivateKey.generate()
    encoded = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
    )
    # The first visible inode already has private permissions; exclusive
    # creation also rejects a concurrent publisher and a dangling symlink.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise SystemExit("Ключ уже существует; создание отменено.") from None
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return public_part(key)


def load_key(path: Path = KEY_FILE) -> Ed25519PrivateKey:
    if not path.is_file():
        raise SystemExit(
            f"Нет ключа подписи: {path}. Без него выпуск не примет ни одна копия приложения. "
            "Верните ключ из резервной копии."
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise SystemExit("Ключ должен быть обычным файлом.")
        if os.name != "nt" and (
            info.st_uid != os.getuid() or info.st_mode & 0o077
            or path.parent.stat().st_mode & 0o077
        ):
            raise SystemExit("Небезопасные права ключа: нужны 0700 для каталога и 0600 для файла.")
        key = serialization.load_pem_private_key(stream.read(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"В {path} лежит не ключ Ed25519")
    return key


def public_part(key: Ed25519PrivateKey) -> str:
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def sign(key: Ed25519PrivateKey, data: bytes) -> bytes:
    return base64.b64encode(key.sign(data)) + b"\n"


def read_properties(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip()
    return values


def tag_of(version: str, build: int) -> str:
    return f"v{version}.{build}"


def build_manifest(
    setup: Path,
    *,
    version: str,
    build: int,
    published: str,
    appimage: Path | None = None,
    linux_installer: Path | None = None,
    linux: dict[str, str] | None = None,
) -> dict:
    """Опись выпуска — то, что приложения читают при запуске.

    Раздел ``linux`` сохраняет AppImage как payload автообновления: так
    обновятся и уже розданные переносимые копии. Страница выпуска предлагает
    ``installer`` — пользовательский .run, который ставит payload в
    постоянный домашний путь. Старые клиенты лишнее поле молча игнорируют.
    """
    base = f"{app_update.DOWNLOAD_PREFIX}{tag_of(version, build)}/"
    manifest = {
        "schema": app_update.MANIFEST_SCHEMA,
        "published": published,
        "windows": {
            "version": version,
            "build": build,
            "url": base + setup.name,
            "size": setup.stat().st_size,
            "sha256": digest(setup),
        },
    }
    if appimage is not None and linux is not None:
        manifest["linux"] = {
            "version": linux["linuxVersion"],
            "build": int(linux["linuxBuild"]),
            "url": base + appimage.name,
            "size": appimage.stat().st_size,
            "sha256": digest(appimage),
        }
        if linux_installer is not None:
            manifest["linux"]["installer"] = {
                "url": base + linux_installer.name,
                "size": linux_installer.stat().st_size,
                "sha256": digest(linux_installer),
            }
    return manifest


def release_notes(version: str) -> str:
    note = RELEASES.get(version)
    if note is None:
        return f"MDA {version}"
    lines: list[str] = []
    for section in note.sections:
        lines.append(f"### {section.title}")
        lines.extend(f"- {fact}" for fact in section.facts)
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def readme(manifest: dict) -> str:
    """Ссылки на установщики и их контрольные суммы в заметках выпуска."""
    windows = manifest["windows"]
    systems = [("Windows", windows)]
    if "linux" in manifest:
        # AppImage остаётся техническим payload автообновления. Первичная
        # установка идёт через .run: он создаёт постоянный путь и ярлык.
        systems.append(
            ("Linux и SteamOS", manifest["linux"].get("installer", manifest["linux"]))
        )
    files = "".join(
        f"- **{name}:** [{Path(entry['url']).name}]({entry['url']})\n" for name, entry in systems
    )
    sums = "".join(f"- `{Path(entry['url']).name}`: `{entry['sha256']}`\n" for _, entry in systems)
    return (
        "### Установщики\n\n"
        f"{files}\n"
        "### Контрольные суммы SHA-256\n\n"
        f"{sums}"
    )


def gh_executable() -> str:
    found = shutil.which("gh")
    if found:
        return found
    winget = Path.home() / "AppData" / "Local" / "Microsoft" / "WinGet" / "Packages"
    for candidate in winget.glob("GitHub.cli_*/bin/gh.exe"):
        return str(candidate)
    raise SystemExit("Нет GitHub CLI (gh). Поставьте: winget install GitHub.cli")


def run(command: list[str]) -> None:
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
        raise SystemExit(f"Не выполнилось: {' '.join(command[:3])}… (код {completed.returncode})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--setup", type=Path, help="установщик Windows")
    parser.add_argument("--appimage", type=Path, help="AppImage для автообновления Linux")
    parser.add_argument("--linux-installer", type=Path, help=".run-установщик Linux")
    parser.add_argument(
        "--update-existing", action="store_true",
        help="обновить Linux-файлы уже существующего выпуска",
    )
    parser.add_argument("--create-key", action="store_true", help="один раз: завести ключ подписи")
    parser.add_argument("--dry-run", action="store_true", help="собрать опись, ничего не выкладывая")
    arguments = parser.parse_args(argv)

    if arguments.create_key:
        print(f"Ключ заведён: {KEY_FILE}")
        print(f"Открытая часть для app_update.PUBLIC_KEY: {create_key()}")
        print("Сохраните копию ключа: без него обновления больше не выпустить.")
        return 0

    if arguments.setup is None:
        parser.error("нужен --setup")
    setup = arguments.setup.resolve()
    if not setup.is_file():
        raise SystemExit(f"Нет файла: {setup}")

    key = load_key()
    if public_part(key) != app_update.PUBLIC_KEY:
        raise SystemExit(
            "Ключ подписи не совпадает с зашитым в приложение (app_update.PUBLIC_KEY): "
            "такой выпуск не примет ни одна копия."
        )

    version = mediadl.__version__
    build = int((ROOT / "packaging" / "build_number.txt").read_text(encoding="utf-8").strip())
    if setup.name != f"MDA-Setup-{version}.{build}.exe":
        raise SystemExit(f"Установщик {setup.name} не от сборки {version}.{build}")
    appimage = arguments.appimage.resolve() if arguments.appimage else None
    linux_installer = (
        arguments.linux_installer.resolve() if arguments.linux_installer else None
    )
    linux = None
    if appimage is not None:
        if not appimage.is_file():
            raise SystemExit(f"Нет файла: {appimage}")
        linux = read_properties(ROOT / "linux" / "version.properties")
        expected = f"-Windows-{version}.{build}-Linux-{linux['linuxVersion']}.{linux['linuxBuild']}-"
        if expected not in appimage.name:
            raise SystemExit(f"AppImage {appimage.name} собран не для {expected.strip('-')}")
        if linux_installer is None or not linux_installer.is_file():
            raise SystemExit("Рядом с AppImage нужен собранный .run-установщик Linux")
        if linux_installer.suffix != ".run" or expected not in linux_installer.name:
            raise SystemExit(
                f"Linux-установщик {linux_installer.name} собран не для {expected.strip('-')}"
            )
    elif linux_installer is not None:
        raise SystemExit("Linux-установщик нельзя публиковать без AppImage автообновления")
    published = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    manifest = build_manifest(
        setup, version=version, build=build, published=published,
        appimage=appimage, linux_installer=linux_installer, linux=linux,
    )
    data = app_update.manifest_bytes(manifest)
    signature = sign(key, data)
    # Проверяем опись тем же кодом, каким её проверит приложение.
    checked = app_update.read_manifest(data, signature)
    app_update.windows_release(checked)
    if appimage is not None:
        app_update.linux_release(checked)

    with tempfile.TemporaryDirectory() as temporary:
        folder = Path(temporary)
        (folder / app_update.MANIFEST_NAME).write_bytes(data)
        (folder / app_update.SIGNATURE_NAME).write_bytes(signature)
        notes = f"{release_notes(version).rstrip()}\n\n{readme(manifest)}"
        (folder / "notes.md").write_text(notes, encoding="utf-8")
        if arguments.dry_run:
            print(data.decode("utf-8"))
            return 0

        tag = tag_of(version, build)
        gh = gh_executable()
        common_assets = [
            *([str(appimage)] if appimage is not None else []),
            *([str(linux_installer)] if linux_installer is not None else []),
            str(folder / app_update.MANIFEST_NAME),
            str(folder / app_update.SIGNATURE_NAME),
        ]
        if arguments.update_existing:
            run([
                gh, "release", "upload", tag,
                "--repo", app_update.RELEASES_REPO, "--clobber", *common_assets,
            ])
            run([
                gh, "release", "edit", tag,
                "--repo", app_update.RELEASES_REPO,
                "--title", f"MDA {version} (сборка {build})",
                "--notes-file", str(folder / "notes.md"), "--latest",
            ])
        else:
            run([
                gh, "release", "create", tag,
                "--repo", app_update.RELEASES_REPO,
                "--title", f"MDA {version} (сборка {build})",
                "--notes-file", str(folder / "notes.md"),
                "--latest", str(setup), *common_assets,
            ])

    print(f"Выпуск {tag} опубликован: https://github.com/{app_update.RELEASES_REPO}/releases/tag/{tag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
