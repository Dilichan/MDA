"""Сложить Linux-компоненты в vendor-linux/ — для запуска из исходников и сборки AppImage.

Windows-сборка берёт свои файлы из vendor/ (scripts/fetch_components.ps1),
и Linux они не годятся. Список здесь тот же — packaging/components.json,
раздел «linux»: версии и SHA-256 закреплены там.

Скачивание и распаковка — те же функции, которыми приложение обновляет
компоненты у человека (services/component_update): только HTTPS без
понижения, предел размера, сумма издателя, распаковка без выхода за
каталог. Своих правил у скрипта нет.

Запуск — с любой машины, где есть Python проекта:

    .venv\\Scripts\\python.exe linux\\fetch_components.py
    python linux/fetch_components.py --force
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import vendor_integrity  # noqa: E402

from mediadl.services import component_update  # noqa: E402

VENDOR = ROOT / "vendor-linux"
MANIFEST = ROOT / "packaging" / "components.json"
STAMP = vendor_integrity.STAMP


def linux_components(manifest: Path = MANIFEST) -> list[dict]:
    """Раздел «linux» описи компонентов."""
    return list(json.loads(manifest.read_text(encoding="utf-8"))["linux"])


def release_of(item: dict) -> component_update.Release:
    """Закреплённый выпуск компонента — в том виде, в каком его распаковывает приложение."""
    return component_update.Release(
        name=item["name"],
        version=item["version"],
        url=item["url"],
        archive=item["archive"],
        files=tuple(Path(file["target"]).name for file in item["files"]),
        sha256=item["sha256"].lower(),
        download_size=int(item.get("size", 0)),
    )


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(component_update.DOWNLOAD_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_archive(release: component_update.Release, cache: Path) -> Path | None:
    """Архив выпуска в кеше: уже лежащий с верной суммой или скачанный заново."""
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / release.url.rsplit("/", 1)[-1]
    if archive.is_file() and _sha256_of(archive) == release.sha256:
        return archive
    staged = cache / f".{archive.name}.{uuid.uuid4().hex}.part"
    try:
        if not component_update.download_verified(
            release.url, staged, sha256=release.sha256, size=release.download_size
        ):
            return None
        staged.replace(archive)
    finally:
        staged.unlink(missing_ok=True)
    return archive


def install(item: dict, vendor: Path) -> bool:
    """Скачать, распаковать и разложить компонент по местам из описи."""
    release = release_of(item)
    archive = fetch_archive(release, vendor / ".cache")
    if archive is None:
        return False
    with tempfile.TemporaryDirectory(dir=vendor, prefix=".распаковка-") as work:
        unpacked = Path(work)
        if not component_update._unpack(archive, release, unpacked):
            return False
        # Сначала убедиться, что архив отдал всё, и лишь потом раскладывать:
        # иначе первый файл встал бы новой версии, а второй остался старым.
        missing = [
            Path(file["target"]).name
            for file in item["files"]
            if not (unpacked / Path(file["target"]).name).is_file()
        ]
        if missing:
            logging.warning("В архиве %s нет файлов: %s", release.name, ", ".join(missing))
            return False
        # Два прохода: сначала все файлы ложатся рядом с местом под временными
        # именами, и только потом все разом встают на место. Отказ диска на
        # втором файле иначе оставил бы первый уже новой версии.
        staged: list[tuple[Path, Path]] = []
        try:
            for file in item["files"]:
                target = vendor / file["target"]
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                staged.append((temporary, target))
                shutil.move(unpacked / target.name, temporary)
                temporary.chmod(0o755)
            for temporary, target in staged:
                temporary.replace(target)
        except OSError as error:
            for temporary, _target in staged:
                temporary.unlink(missing_ok=True)
            logging.warning("Компонент %s не встал на место: %s", release.name, error)
            return False
    return True


def is_ready(item: dict, vendor: Path) -> bool:
    """Совпадают ли identity архива и SHA всех извлечённых файлов."""
    return vendor_integrity.is_ready(item, vendor)


def remember(item: dict, vendor: Path) -> None:
    archive = vendor / ".cache" / item["url"].rsplit("/", 1)[-1]
    vendor_integrity.remember(item, vendor, archive)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="перекачать, даже если всё на месте")
    options = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="   %(message)s")

    VENDOR.mkdir(exist_ok=True)
    failed = []
    for item in linux_components():
        if not options.force and is_ready(item, VENDOR):
            print(f"{item['title']} {item['version']}: уже на месте")
            continue
        print(f"{item['title']} {item['version']}: скачиваю…")
        if install(item, VENDOR):
            remember(item, VENDOR)
            print(f"{item['title']} {item['version']}: готово")
        else:
            failed.append(item["title"])
            print(f"{item['title']} {item['version']}: НЕ ПОЛУЧИЛОСЬ")
    if failed:
        print("Не скачались: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
