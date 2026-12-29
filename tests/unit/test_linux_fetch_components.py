"""Скрипт `linux/fetch_components.py` и раздел «linux» описи компонентов.

Скрипт кладёт Linux-сборки FFmpeg, Deno и yt-dlp в `vendor-linux/` — для
запуска из исходников и сборки AppImage. Версии и суммы закреплены в
`packaging/components.json`, раздел «linux». Своих правил у скрипта нет:
скачивание и распаковка — те же функции, которыми приложение обновляет
компоненты у человека (`component_update.download_verified`, `_unpack`).

Сеть подменена на уровне `download_verified`. Подмена повторяет договор
настоящей функции: пишет принятые байты в указанный файл и отвечает
«да» только при совпавших размере и SHA-256; при обрыве оставляет
недокачанный файл на месте — уборка за тем, кто её позвал.

Скрипт — не пакет, поэтому загружается по пути к файлу.
"""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import os
import re
import stat
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType

import pytest

from mediadl.services import component_update as cu

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "linux" / "fetch_components.py"
MANIFEST = ROOT / "packaging" / "components.json"

ON_WINDOWS = sys.platform == "win32"

FFMPEG = os.urandom(2048)
FFPROBE = os.urandom(2048)
YTDLP = os.urandom(2048)


@pytest.fixture
def fetch(monkeypatch) -> ModuleType:
    """Скрипт, загруженный по пути: он дописывает `src` в `sys.path` — список возвращается."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec = importlib.util.spec_from_file_location("_mda_linux_fetch_components", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module.component_update is cu, "скрипт взял не тот component_update, что приложение"
    return module


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tar_xz(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:xz") as pack:
        for name, data in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            pack.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as pack:
        for name, data in entries.items():
            pack.writestr(name, data)
    return buffer.getvalue()


FFMPEG_ARCHIVE = tar_xz({
    "ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffmpeg": FFMPEG,
    "ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffprobe": FFPROBE,
    "ffmpeg-n9.0.2-linux64-gpl-9.0/bin/ffplay": b"FFPLAY",
    "ffmpeg-n9.0.2-linux64-gpl-9.0/doc/ffmpeg.html": b"<html>",
})


def ffmpeg_item(payload: bytes = FFMPEG_ARCHIVE, version: str = "9.0.2", archive: str = "tar.xz") -> dict:
    """Запись описи в том виде, в каком она лежит в разделе «linux»."""
    return {
        "name": "ffmpeg",
        "startup": "required",
        "title": "FFmpeg",
        "version": version,
        "url": f"https://example.invalid/ffmpeg-{version}.{archive}",
        "sha256": sha256(payload).upper(),
        "size": len(payload),
        "archive": archive,
        "files": [
            {"name": "ffmpeg", "target": "ffmpeg/ffmpeg"},
            {"name": "ffprobe", "target": "ffmpeg/ffprobe"},
        ],
        "destination": "ffmpeg",
    }


def ytdlp_item(payload: bytes = YTDLP) -> dict:
    return {
        "name": "yt-dlp",
        "startup": "required",
        "title": "yt-dlp",
        "version": "2026.08.19",
        "url": "https://example.invalid/yt-dlp_linux",
        "sha256": sha256(payload),
        "size": len(payload),
        "archive": "file",
        "files": [{"name": "yt-dlp_linux", "target": "yt-dlp/yt-dlp"}],
        "destination": "yt-dlp",
    }


class Network:
    """Сеть, которая по адресу отдаёт заданные байты — или обрывается на полпути.

    Повторяет договор `download_verified`: байты пишутся в ``target``, «да» —
    только при совпавших размере и сумме, при обрыве недокачанное остаётся.
    """

    def __init__(self, monkeypatch, served: dict[str, bytes], *, drop: str = "") -> None:
        self.served = served
        self.drop = drop
        self.asked: list[str] = []
        monkeypatch.setattr(cu, "download_verified", self.download_verified)

    def download_verified(self, url: str, target: Path, *, sha256: str, size: int, **_rest) -> bool:
        self.asked.append(url)
        payload = self.served.get(url)
        if payload is None:
            return False
        if url == self.drop:
            target.write_bytes(payload[: len(payload) // 2])
            return False
        target.write_bytes(payload)
        if size and len(payload) != size:
            return False
        return hashlib.sha256(payload).hexdigest() == sha256.lower()


class TestReleaseOfTheManifestEntry:
    def test_the_release_is_built_from_the_entry(self, fetch):
        """Ключевое требование: выпуск — из записи описи, файлы — по имени цели.

        Распаковка достаёт файлы по имени (`ffmpeg`, `ffprobe`), а не по
        пути в `vendor-linux/`. Сумма издателя сравнивается в нижнем
        регистре — запись в описи может прийти и в верхнем.
        """
        item = ffmpeg_item()

        release = fetch.release_of(item)

        assert release == cu.Release(
            name="ffmpeg",
            version="9.0.2",
            url=item["url"],
            archive="tar.xz",
            files=("ffmpeg", "ffprobe"),
            sha256=sha256(FFMPEG_ARCHIVE),
            download_size=len(FFMPEG_ARCHIVE),
        )

    def test_a_single_file_release_takes_the_target_name(self, fetch):
        """У yt-dlp издатель зовёт файл `yt-dlp_linux`, а лечь он должен как `yt-dlp`."""
        assert fetch.release_of(ytdlp_item()).files == ("yt-dlp",)


class TestTheArchiveCache:
    def test_a_cached_archive_with_the_right_sum_is_not_downloaded(self, fetch, tmp_path, monkeypatch):
        """Ключевое требование: архив с верной суммой в кеше — сеть не нужна.

        FFmpeg — полторы сотни мегабайт: качать его при каждом запуске
        скрипта незачем.
        """
        release = fetch.release_of(ffmpeg_item())
        cache = tmp_path / "кеш"
        cache.mkdir()
        cached = cache / "ffmpeg-9.0.2.tar.xz"
        cached.write_bytes(FFMPEG_ARCHIVE)
        network = Network(monkeypatch, {})

        assert fetch.fetch_archive(release, cache) == cached
        assert network.asked == [], "архив из кеша качали заново"
        assert cached.read_bytes() == FFMPEG_ARCHIVE

    def test_a_cached_archive_with_a_wrong_sum_is_downloaded_again(self, fetch, tmp_path, monkeypatch):
        """Ключевое требование: сумма не совпала — архив перекачивается, а не берётся.

        Испорченный или чужой файл в кеше иначе распаковывался бы при
        каждом запуске как годный.
        """
        item = ffmpeg_item()
        release = fetch.release_of(item)
        cache = tmp_path / "кеш"
        cache.mkdir()
        cached = cache / "ffmpeg-9.0.2.tar.xz"
        cached.write_bytes(b"stale archive of another version")
        network = Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE})

        assert fetch.fetch_archive(release, cache) == cached
        assert network.asked == [item["url"]]
        assert cached.read_bytes() == FFMPEG_ARCHIVE

    def test_a_failed_download_leaves_no_part_file(self, fetch, tmp_path, monkeypatch):
        """Ключевое требование: оборванная загрузка не оставляет `.part` в кеше.

        `download_verified` при обрыве оставляет недокачанное в файле,
        который ему дали, — убрать его обязан скрипт. Иначе каждый неудачный
        запуск копил бы в кеше по куску FFmpeg.
        """
        item = ffmpeg_item()
        release = fetch.release_of(item)
        cache = tmp_path / "кеш"
        Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE}, drop=item["url"])

        assert fetch.fetch_archive(release, cache) is None
        assert sorted(path.name for path in cache.iterdir()) == []

    def test_an_exception_during_download_leaves_no_part_file(self, fetch, tmp_path, monkeypatch):
        """Обрыв, который вылетает исключением (`IncompleteRead`), тоже не оставляет `.part`."""
        item = ffmpeg_item()
        release = fetch.release_of(item)
        cache = tmp_path / "кеш"

        def torn(url: str, target: Path, **_rest) -> bool:
            target.write_bytes(FFMPEG_ARCHIVE[:100])
            raise http.client.IncompleteRead(FFMPEG_ARCHIVE[:100], len(FFMPEG_ARCHIVE) - 100)

        monkeypatch.setattr(cu, "download_verified", torn)

        with pytest.raises(http.client.IncompleteRead):
            fetch.fetch_archive(release, cache)

        assert sorted(path.name for path in cache.iterdir()) == []


class TestInstall:
    def test_files_land_in_vendor_by_their_targets(self, fetch, tmp_path, monkeypatch):
        """Ключевое требование: ffmpeg и ffprobe ложатся в `vendor-linux/ffmpeg/`, лишнее — нет.

        Там их ищет `utils/paths` при запуске из исходников.
        """
        item = ffmpeg_item()
        Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE})
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()

        assert fetch.install(item, vendor) is True
        assert (vendor / "ffmpeg" / "ffmpeg").read_bytes() == FFMPEG
        assert (vendor / "ffmpeg" / "ffprobe").read_bytes() == FFPROBE
        assert sorted(path.name for path in (vendor / "ffmpeg").iterdir()) == ["ffmpeg", "ffprobe"]
        leftovers = [path.name for path in vendor.iterdir() if path.name not in {"ffmpeg", ".cache"}]
        assert leftovers == [], f"после установки остались временные: {leftovers}"

    def test_a_single_file_component_lands_under_its_target_name(self, fetch, tmp_path, monkeypatch):
        """yt-dlp приходит одним файлом `yt-dlp_linux` и ложится как `vendor-linux/yt-dlp/yt-dlp`."""
        item = ytdlp_item()
        Network(monkeypatch, {item["url"]: YTDLP})
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()

        assert fetch.install(item, vendor) is True
        assert (vendor / "yt-dlp" / "yt-dlp").read_bytes() == YTDLP

    @pytest.mark.skipif(ON_WINDOWS, reason="бит исполнения есть только у POSIX-систем")
    def test_installed_programs_can_be_run(self, fetch, tmp_path, monkeypatch):
        """Ключевое требование: разложенные программы исполняемы — режим 0o755.

        В архиве у файла может не быть бита исполнения, а без него
        приложение не запустит ни FFmpeg, ни yt-dlp: «Permission denied».
        """
        ffmpeg, ytdlp = ffmpeg_item(), ytdlp_item()
        Network(monkeypatch, {ffmpeg["url"]: FFMPEG_ARCHIVE, ytdlp["url"]: YTDLP})
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()

        assert fetch.install(ffmpeg, vendor) is True
        assert fetch.install(ytdlp, vendor) is True

        for target in ("ffmpeg/ffmpeg", "ffmpeg/ffprobe", "yt-dlp/yt-dlp"):
            mode = stat.S_IMODE((vendor / target).stat().st_mode)
            assert mode == 0o755, f"{target}: режим {oct(mode)}"

    @pytest.mark.parametrize("archive", ["zip", "tar.xz"])
    def test_a_file_missing_from_the_archive_is_a_failure(self, fetch, tmp_path, monkeypatch, archive):
        """Ключевое требование: в архиве нет ffprobe — `False`, и ffprobe не появляется.

        Zip-распаковка сама не проверяет, что нашлось всё: недостачу обязан
        заметить скрипт, иначе компонент «встал» бы без половины.
        """
        entries = {"build/bin/ffmpeg": FFMPEG}
        payload = zip_bytes(entries) if archive == "zip" else tar_xz(entries)
        item = ffmpeg_item(payload, archive=archive)
        Network(monkeypatch, {item["url"]: payload})
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()

        try:
            installed = fetch.install(item, vendor)
        except Exception as raw:
            pytest.fail(f"недостача в архиве выбросила сырое {raw!r}")

        assert installed is False
        assert not (vendor / "ffmpeg" / "ffprobe").exists()

    def test_a_failed_download_installs_nothing(self, fetch, tmp_path, monkeypatch):
        item = ffmpeg_item()
        Network(monkeypatch, {item["url"]: FFMPEG_ARCHIVE}, drop=item["url"])
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()

        assert fetch.install(item, vendor) is False
        assert not (vendor / "ffmpeg").exists()


class TestReadiness:
    @staticmethod
    def installed(fetch, vendor: Path, item: dict) -> None:
        archive = vendor / ".cache" / item["url"].rsplit("/", 1)[-1]
        archive.parent.mkdir(parents=True, exist_ok=True)
        archive.write_bytes(FFMPEG_ARCHIVE)
        for file in item["files"]:
            target = vendor / file["target"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(FFMPEG if target.name == "ffmpeg" else FFPROBE)
        fetch.remember(item, vendor)

    def test_a_complete_component_of_this_version_is_ready(self, fetch, tmp_path):
        """Сторож: всё на месте и версия та — повторно не качается."""
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()
        item = ffmpeg_item()
        self.installed(fetch, vendor, item)

        assert fetch.is_ready(item, vendor) is True

    def test_a_new_version_in_the_manifest_is_not_ready(self, fetch, tmp_path):
        """Ключевое требование: смена версии в описи перекачивает компонент, хоть файлы и на месте.

        Иначе обновлённая опись так и осталась бы на старом FFmpeg у
        каждого, кто уже запускал скрипт.
        """
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()
        self.installed(fetch, vendor, ffmpeg_item(version="9.0.1"))

        assert fetch.is_ready(ffmpeg_item(version="9.0.2"), vendor) is False

    def test_a_missing_file_is_not_ready(self, fetch, tmp_path):
        """Ключевое требование: пропал хоть один файл — компонент не готов."""
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()
        item = ffmpeg_item()
        self.installed(fetch, vendor, item)
        (vendor / "ffmpeg" / "ffprobe").unlink()

        assert fetch.is_ready(item, vendor) is False

    def test_a_broken_stamp_means_not_ready(self, fetch, tmp_path):
        vendor = tmp_path / "vendor-linux"
        vendor.mkdir()
        item = ffmpeg_item()
        self.installed(fetch, vendor, item)
        (vendor / fetch.STAMP).write_text("не json", encoding="utf-8")

        assert fetch.is_ready(item, vendor) is False


class TestMain:
    @pytest.fixture
    def quiet_logging(self, monkeypatch):
        """`main` настраивает журнал под консоль — в проверке этого не нужно."""
        monkeypatch.setattr(cu.logging, "basicConfig", lambda **_kwargs: None)

    def test_a_failed_component_makes_the_exit_code_one(self, fetch, tmp_path, monkeypatch, quiet_logging):
        """Ключевое требование: компонент не встал — код выхода 1, и он не записан как готовый.

        Сборка AppImage идёт за скриптом следом: с кодом 0 она собрала бы
        приложение без FFmpeg.
        """
        ffmpeg, ytdlp = ffmpeg_item(), ytdlp_item()
        Network(monkeypatch, {ffmpeg["url"]: FFMPEG_ARCHIVE, ytdlp["url"]: YTDLP}, drop=ffmpeg["url"])
        vendor = tmp_path / "vendor-linux"
        monkeypatch.setattr(fetch, "VENDOR", vendor)
        monkeypatch.setattr(fetch, "linux_components", lambda *_args: [ffmpeg, ytdlp])

        assert fetch.main([]) == 1
        stamp = json.loads((vendor / fetch.STAMP).read_text(encoding="utf-8"))
        assert set(stamp) == {"yt-dlp"}, f"записано: {stamp}"
        assert stamp["yt-dlp"]["identity"] == fetch.vendor_integrity.identity(ytdlp)
        assert stamp["yt-dlp"]["files"] == {"yt-dlp/yt-dlp": sha256(YTDLP)}

    def test_everything_installed_is_exit_code_zero(self, fetch, tmp_path, monkeypatch, quiet_logging):
        """Сторож: всё встало — код 0, второй запуск ничего не качает."""
        ffmpeg, ytdlp = ffmpeg_item(), ytdlp_item()
        network = Network(monkeypatch, {ffmpeg["url"]: FFMPEG_ARCHIVE, ytdlp["url"]: YTDLP})
        vendor = tmp_path / "vendor-linux"
        monkeypatch.setattr(fetch, "VENDOR", vendor)
        monkeypatch.setattr(fetch, "linux_components", lambda *_args: [ffmpeg, ytdlp])

        assert fetch.main([]) == 0
        network.asked.clear()

        assert fetch.main([]) == 0
        assert network.asked == [], f"второй запуск качал: {network.asked}"


# ------------------------------------------------------------------ опись

# Что скрипт читает из записи: `release_of` — имя, версию, адрес, вид
# упаковки, цели файлов, сумму и размер; `main` — подпись.
REQUIRED_FIELDS = ("name", "title", "version", "url", "archive", "files", "sha256", "size")

# Что распаковывает `_unpack` на любой системе. 7z он отдаёт системному
# tar.exe Windows — на Linux, где скрипт тоже запускают, его нет.
PORTABLE_ARCHIVES = {"file", "zip", "tar.xz"}


def linux_section() -> list[dict]:
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert "linux" in data, "в описи компонентов нет раздела «linux»"
    section = data["linux"]
    assert isinstance(section, list) and section, "раздел «linux» пуст"
    return section


def linux_entry_ids() -> list[str]:
    try:
        return [str(item.get("name")) for item in linux_section()]
    except (AssertionError, OSError, ValueError, AttributeError):
        return ["раздел не читается"]


class TestTheLinuxSectionOfTheManifest:
    """Договор раздела «linux»: каждая запись годна для `release_of`, `install` и `download_verified`."""

    @pytest.fixture(params=linux_entry_ids())
    def item(self, request) -> dict:
        for item in linux_section():
            if str(item.get("name")) == request.param:
                return item
        pytest.fail(f"записи {request.param} нет в разделе «linux»")

    def test_every_field_the_script_reads_is_there(self, fetch, item):
        """Ключевое требование: у записи есть всё, что читает скрипт, — иначе он падает с KeyError."""
        missing = [field for field in REQUIRED_FIELDS if field not in item]
        assert missing == [], f"у {item.get('name')} нет полей {missing}"
        targets = [file.get("target") for file in item["files"]]
        assert item["files"] and all(isinstance(target, str) and target for target in targets), (
            f"у {item['name']} файлы без цели: {item['files']}"
        )

        release = fetch.release_of(item)

        assert release.name == item["name"]

    def test_the_sum_is_a_sha256(self, item):
        """Ключевое требование: сумма — 64 шестнадцатеричных знака, иначе загрузку не примут никогда."""
        assert re.fullmatch(r"[0-9a-fA-F]{64}", str(item["sha256"])), item["sha256"]

    def test_the_size_is_positive_and_within_the_download_limit(self, item):
        """Ключевое требование: размер больше нуля и не выше предела `download_verified`.

        Сверх предела загрузка обрывается всегда, а с нулём размер не
        сверяется вовсе.
        """
        size = item["size"]
        assert isinstance(size, int) and not isinstance(size, bool), size
        assert 0 < size <= cu.MAX_DOWNLOAD_BYTES, size

    def test_the_address_is_https(self, item):
        """Ключевое требование: только https — `download_verified` иное не примет."""
        assert str(item["url"]).startswith("https://"), item["url"]
        assert str(item["url"]).rsplit("/", 1)[-1], "по адресу не понять имени архива в кеше"

    def test_the_archive_kind_is_unpacked_on_any_system(self, item):
        """Ключевое требование: вид упаковки — из тех, что `_unpack` читает без чужих программ."""
        assert item["archive"] in PORTABLE_ARCHIVES, item["archive"]
        if item["archive"] == "file":
            assert len(item["files"]) == 1, "у одиночного файла распаковка кладёт только первый"

    def test_targets_stay_inside_vendor(self, item):
        """Ключевое требование: цели относительные и без `..` — файл ляжет внутри `vendor-linux/`."""
        for file in item["files"]:
            target = file["target"]
            for flavour in (PurePosixPath(target), PureWindowsPath(target)):
                assert not flavour.is_absolute() and not flavour.drive, f"абсолютная цель: {target}"
                assert ".." not in flavour.parts, f"цель выходит наверх: {target}"

    def test_target_names_are_unique_within_a_component(self, item):
        """Ключевое требование: имена целей внутри компонента разные.

        Распаковка достаёт файлы по имени в один каталог: два одинаковых
        имени — второй файл лёг бы поверх первого.
        """
        names = [PurePosixPath(file["target"]).name for file in item["files"]]
        assert len(names) == len(set(names)), names

    def test_targets_are_linux_files(self, item):
        """Windows-файлы Linux не годятся: ни `.exe`, ни `.dll` в разделе «linux»."""
        foreign = [
            file["target"] for file in item["files"]
            if PurePosixPath(file["target"]).suffix.lower() in {".exe", ".dll"}
        ]
        assert foreign == [], foreign

    def test_component_names_are_unique(self):
        """Готовность помнится по имени компонента — два одинаковых имени спутали бы её."""
        names = [item.get("name") for item in linux_section()]
        assert len(names) == len(set(names)), names
