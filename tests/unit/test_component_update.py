"""Обновление компонентов: до запуска, с проверкой годности, с откатом.

FFmpeg, проигрыватель, Deno и yt-dlp приезжают с установщиком — офлайн
всё работает сразу. Но видеосервисы ломают чужие клиенты каждую неделю, и
ждать нашей сборки ради чужой починки бессмысленно.

Обновление идёт **до** запуска приложения: пока окна нет и проигрыватель
не загружен, файлы никто не держит, и заменить их можно просто. Здесь
проверяется защита: скачанное спрашивают, годно ли оно **для нас**, а не
«запускается ли вообще», и негодное не встаёт на место.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import sys
import zipfile
from pathlib import Path

import pytest

from mediadl.media import hardware_encoder as hw
from mediadl.services import component_update as cu


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch) -> Path:
    """Каталог обновлений — свой на каждую проверку."""
    monkeypatch.setattr(cu.paths, "app_data_dir", lambda: tmp_path)
    folder = tmp_path / "bin"
    folder.mkdir()
    return folder


def answering(monkeypatch, verdict: bool = True) -> list[str]:
    """Файл, который на вопрос «кто ты» отвечает так.

    Заглушка записывает, о чём её спросили: принимающая любой вызов не
    заглушка, а поблажка — она подтвердила бы и вопрос, которого не бывает.
    """
    asked: list[str] = []

    def decide(file: Path, called: str = "", *, stop=None) -> bool:
        asked.append(called or file.name)
        return verdict

    monkeypatch.setattr(cu, "works", decide)
    return asked


def deciding(monkeypatch, verdict: bool) -> list[str]:
    """Годность, о которой заранее известен ответ."""
    asked: list[str] = []

    def decide(file: Path, called: str = "", *, stop=None) -> bool:
        asked.append(called or file.name)
        return verdict

    monkeypatch.setattr(cu, "fit_for_us", decide)
    return asked


def serving(monkeypatch, payload: bytes) -> None:
    """Сеть, которая отдаёт вот это."""
    class Answer:
        def __init__(self) -> None:
            self._left = payload
            self.headers = {}

        def read(self, _size=-1):
            data, self._left = self._left, b""
            return data

        def __enter__(self):
            return self

        def __exit__(self, *_error):
            return False

        def geturl(self):
            return "https://cdn.example/update"

    monkeypatch.setattr(cu, "_open_url", lambda *_a, **_k: Answer())


def trusted_release(
    name: str,
    version: str,
    url: str,
    archive: str,
    files: tuple[str, ...],
    payload: bytes,
) -> cu.Release:
    return cu.Release(
        name,
        version,
        url,
        archive,
        files,
        sha256=hashlib.sha256(payload).hexdigest(),
        download_size=len(payload),
    )


@pytest.mark.parametrize("case", ["default", "small-exact", "wrong-sha", "wrong-size", "over-limit"])
def test_small_locked_build_input_keeps_default_floor_size_limit_and_digest_checks(
    tmp_path, monkeypatch, case,
):
    payload = b"small hash-locked wheel fixture"
    serving(monkeypatch, payload)
    options = {"sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload), "limit": len(payload)}
    if case != "default":
        options["minimum_size"] = 1
    if case == "wrong-sha":
        options["sha256"] = "0" * 64
    if case == "wrong-size":
        options["size"] = len(payload) + 1
    if case == "over-limit":
        options["limit"] = len(payload) - 1
    target = tmp_path / "build-input.whl"
    accepted = cu.download_verified("https://publisher.example/locked.whl", target, **options)
    assert accepted is (case == "small-exact")
    if accepted:
        assert target.read_bytes() == payload


ENCODER_ROW = " {kind}....D {name:20} {words}"
FILTER_ROW = " T.C {name:16} V->V       {words}"


def ffmpeg_tables(monkeypatch, encoders: list[str], filters: list[str]) -> None:
    """FFmpeg, который на -encoders и -filters отвечает такими таблицами.

    Подделывается сам вывод, а не разбор: годность обязана решаться тем
    же разбором, что и выбор кодировщика, — иначе они разойдутся.
    """
    from types import SimpleNamespace

    def answer(command, **_rest):
        if "-encoders" in command:
            rows = [ENCODER_ROW.format(kind="A" if "aac" in n else "V", name=n,
                                       words=f"{n} (описание, где есть слово aac)")
                    for n in encoders]
            return SimpleNamespace(stdout="Encoders:\n" + "\n".join(rows) + "\n", returncode=0)
        rows = [FILTER_ROW.format(name=n, words=f"{n} filter") for n in filters]
        return SimpleNamespace(stdout="Filters:\n" + "\n".join(rows) + "\n", returncode=0)

    monkeypatch.setattr(hw.HardwareEncoderDetector, "_run", lambda _self, command, **kwargs: answer(command, **kwargs))



class TestFitnessIsAskedAboutUs:
    """«Запускается» — мало: спрашивать надо о том, чем мы пользуемся.

    FFmpeg без libx264 бодро печатает версию, а ролики после обновления
    перестают собираться — и виноватым выглядит приложение.
    """

    def test_ffmpeg_without_our_encoder_is_refused(self, monkeypatch):
        """Ключевое требование: нет кодировщика — нет и обновления."""
        answering(monkeypatch)
        ffmpeg_tables(monkeypatch, encoders=["aac"], filters=["subtitles"])

        assert cu.fit_for_us(Path("ffmpeg.exe"), called="ffmpeg.exe") is False

    def test_a_lookalike_name_is_not_our_encoder(self, monkeypatch):
        """Ключевое требование: «libx264rgb» и «aac» в описании — не наши кодировщики.

        Проверка подстрокой признавала такой FFmpeg годным, а ролики
        после обновления переставали собираться.
        """
        answering(monkeypatch)
        ffmpeg_tables(monkeypatch, encoders=["libx264rgb", "aac"], filters=["subtitles"])

        assert cu.fit_for_us(Path("ffmpeg.exe"), called="ffmpeg.exe") is False

    def test_ffmpeg_without_our_filter_is_refused(self, monkeypatch):
        answering(monkeypatch)
        ffmpeg_tables(monkeypatch, encoders=["libx264", "aac"], filters=["scale", "crop"])

        assert cu.fit_for_us(Path("ffmpeg.exe"), called="ffmpeg.exe") is False

    def test_a_complete_ffmpeg_passes(self, monkeypatch):
        answering(monkeypatch)
        ffmpeg_tables(monkeypatch, encoders=["libx264", "aac"], filters=["subtitles"])

        assert cu.fit_for_us(Path("ffmpeg.exe"), called="ffmpeg.exe") is True

    def test_ffprobe_must_answer_our_json(self, monkeypatch):
        """Разбор сведений о файле читает именно этот JSON."""
        answering(monkeypatch)
        monkeypatch.setattr(cu, "_say", lambda _file, _keys, **_kwargs: "не json вовсе")

        assert cu.fit_for_us(Path("ffprobe.exe"), called="ffprobe.exe") is False

        monkeypatch.setattr(
            cu, "_say", lambda _file, _keys, **_kwargs: json.dumps({"program_version": {}})
        )

        assert cu.fit_for_us(Path("ffprobe.exe"), called="ffprobe.exe") is True

    def test_a_player_with_a_foreign_abi_is_refused(self, monkeypatch):
        """Ключевое требование: чужой ABI библиотеки не принимаем.

        Имена функций, которые приложение связывает при загрузке, у другого
        ABI просто не найдутся — и падение случится на первом же ролике, а
        не при обновлении.
        """
        answering(monkeypatch)
        monkeypatch.setattr(cu, "_mpv_api_version", lambda _file: (cu.MPV_API_MAJOR + 1) << 16)

        assert cu.fit_for_us(Path("libmpv-2.dll"), called="libmpv-2.dll") is False

        monkeypatch.setattr(cu, "_mpv_api_version", lambda _file: cu.MPV_API_MAJOR << 16)

        assert cu.fit_for_us(Path("libmpv-2.dll"), called="libmpv-2.dll") is True

    def test_the_name_it_will_have_decides_the_question(self, monkeypatch, tmp_path):
        """Библиотеку не запускают как программу, даже под чужим именем."""
        asked: list[str] = []
        monkeypatch.setattr(cu, "_program_answers", lambda _file, **_rest: asked.append("запуск"))
        monkeypatch.setattr(cu, "_library_answers", lambda _file: asked.append("загрузка"))
        big = tmp_path / "что-то"
        big.write_bytes(b"x" * (cu.LEAST_SIZE + 1))

        cu.works(big, called="libmpv-2.dll")

        assert asked == ["загрузка"]


class TestNothingUnfitIsInstalled:
    def test_only_https_is_followed(self, bin_dir, monkeypatch):
        """Адрес приходит от чужого сервера, а файл мы потом запустим."""
        monkeypatch.setattr(
            cu.urllib.request, "urlopen",
            lambda *_a, **_k: pytest.fail("пошли по незащищённому адресу"),
        )

        assert cu.install(cu.Release("deno", "1", "http://x/a.zip", "file", ("a.exe",))) is False

    def test_a_truncated_download_is_thrown_away(self, bin_dir, monkeypatch):
        payload = b"MZ" + b"0" * 16
        serving(monkeypatch, payload)

        release = trusted_release(
            "yt-dlp", "2030", "https://x/y.exe", "file", ("yt-dlp.exe",), payload
        )

        assert cu.install(release) is False
        assert not (bin_dir / "yt-dlp.exe").exists()

    def test_an_unfit_component_never_takes_its_place(self, bin_dir, monkeypatch):
        """Ключевое требование: негодное до места не доходит.

        Проверять его позже было бы поздно — им уже начали работать.
        """
        payload = b"MZ" + b"0" * cu.LEAST_SIZE
        serving(monkeypatch, payload)
        deciding(monkeypatch, False)

        release = trusted_release(
            "yt-dlp", "2030", "https://x/y.exe", "file", ("yt-dlp.exe",), payload
        )

        assert cu.install(release) is False
        assert not (bin_dir / "yt-dlp.exe").exists()
        assert cu.installed_versions() == {}, "запомнили то, чего не поставили"

    def test_a_fit_one_is_installed_and_remembered(self, bin_dir, monkeypatch):
        payload = b"MZ" + b"0" * cu.LEAST_SIZE
        serving(monkeypatch, payload)
        deciding(monkeypatch, True)

        release = trusted_release(
            "yt-dlp", "2030.01.01", "https://x/y.exe", "file",
            ("yt-dlp.exe",), payload,
        )

        assert cu.install(release) is True
        assert (bin_dir / "yt-dlp.exe").is_file()
        assert cu.installed_versions()["yt-dlp"] == "2030.01.01"

    def test_a_binary_without_a_trusted_digest_is_never_downloaded(
        self, bin_dir, monkeypatch
    ):
        monkeypatch.setattr(
            cu,
            "_open_url",
            lambda *_a, **_k: pytest.fail("пошли за неподтверждённым бинарником"),
        )
        release = cu.Release(
            "yt-dlp", "2030", "https://x/y.exe", "file", ("yt-dlp.exe",)
        )

        assert cu.install(release) is False

    def test_a_wrong_digest_is_rejected_before_the_binary_is_started(
        self, bin_dir, monkeypatch
    ):
        payload = b"MZ" + b"0" * cu.LEAST_SIZE
        serving(monkeypatch, payload)
        asked = deciding(monkeypatch, True)
        release = cu.Release(
            "yt-dlp",
            "2030",
            "https://x/y.exe",
            "file",
            ("yt-dlp.exe",),
            sha256="0" * 64,
            download_size=len(payload),
        )

        assert cu.install(release) is False
        assert asked == []

    def test_a_declared_oversized_download_is_refused_without_reading_it(
        self, tmp_path, monkeypatch
    ):
        class TooLarge:
            def __init__(self):
                self.headers = {
                    "Content-Length": str(cu.MAX_DOWNLOAD_BYTES + 1)
                }

            def __enter__(self):
                return self

            def __exit__(self, *_error):
                return False

            def geturl(self):
                return "https://cdn.example/huge"

            def read(self, _size=-1):
                pytest.fail("тело слишком большого ответа начали читать")

        monkeypatch.setattr(cu, "_open_url", lambda *_a, **_k: TooLarge())
        release = cu.Release(
            "huge", "1", "https://x/huge", "file", ("huge.exe",),
            sha256="a" * 64,
        )

        assert cu._pull(release, tmp_path / "huge") is False


class TestArchivesStayInsideTheirBudget:
    @staticmethod
    def archive(path: Path, name: str, payload: bytes) -> None:
        with zipfile.ZipFile(path, "w") as pack:
            pack.writestr(name, payload)

    def test_a_parent_path_in_zip_is_rejected(self, tmp_path):
        archive = tmp_path / "bad.zip"
        self.archive(archive, "../tool.exe", b"safe-looking")
        release = cu.Release(
            "tool", "1", "https://x/tool.zip", "zip", ("tool.exe",)
        )

        assert cu._unpack(archive, release, tmp_path / "out") is False
        assert not (tmp_path / "tool.exe").exists()

    def test_expanded_zip_size_has_a_hard_limit(self, tmp_path, monkeypatch):
        archive = tmp_path / "large.zip"
        self.archive(archive, "tool.exe", b"1234")
        monkeypatch.setattr(cu, "MAX_UNPACKED_BYTES", 3)
        release = cu.Release(
            "tool", "1", "https://x/tool.zip", "zip", ("tool.exe",)
        )

        assert cu._unpack(archive, release, tmp_path / "out") is False


def test_https_redirect_cannot_downgrade_to_plain_http(monkeypatch):
    requested = []

    class Transfer:
        def __init__(self, _stopped):
            pass

        @contextlib.contextmanager
        def open_response(self, url, **_options):
            requested.append(url)
            yield type("Redirect", (), {"status": 302, "headers": {"Location": "http://untrusted.example/archive"}})()

    monkeypatch.setattr(cu.network, "HttpTransfer", Transfer)
    with pytest.raises(cu.urllib.error.URLError):
        with cu._open_url("https://trusted.example/archive", 1):
            pytest.fail("HTTPS downgrade yielded a response")
    assert requested == ["https://trusted.example/archive"]


class TestBrokenOnesStepAsideSilently:
    def test_a_torn_install_is_removed(self, bin_dir, monkeypatch):
        """Ключевое требование: файлы без записи о версии — оборванная установка.

        Выключили питание посреди копирования: ffmpeg.exe уже на месте,
        ffprobe.exe нет, записи о версии нет. Работать половиной нельзя —
        возвращаемся на поставочное.
        """
        (bin_dir / "ffmpeg.exe").write_bytes(b"half")
        asked = deciding(monkeypatch, True)
        monkeypatch.setattr(cu, "manifest", lambda: [
            {"name": "ffmpeg", "files": [{"target": "ffmpeg/ffmpeg.exe"},
                                          {"target": "ffmpeg/ffprobe.exe"}]}
        ])

        assert cu.drop_broken() == ["ffmpeg.exe"]
        assert not (bin_dir / "ffmpeg.exe").exists()
        assert asked == [], "программу запускали, хотя ответ известен без неё"

    def test_a_recorded_install_is_trusted_without_launching_it(self, bin_dir, monkeypatch):
        """Годность решена при установке — при запуске её не спрашивают заново.

        Иначе каждый старт платил десятком чужих процессов в главном потоке
        до первого кадра.
        """
        (bin_dir / "ffmpeg.exe").write_bytes(b"works")
        asked = deciding(monkeypatch, False)
        monkeypatch.setattr(cu, "manifest", lambda: [
            {"name": "ffmpeg", "files": [{"target": "ffmpeg/ffmpeg.exe"}],
             "свежее": {"вид": "gyan"}}
        ])
        cu.remember_version("ffmpeg", "9.9.9")

        assert cu.drop_broken() == []
        assert (bin_dir / "ffmpeg.exe").is_file()
        assert asked == []

    def test_an_update_of_a_pinned_component_is_dropped(self, bin_dir, monkeypatch):
        """Ключевое требование: закреплённый компонент работает поставочным файлом.

        Прежняя версия приложения обновила проигрыватель ночной сборкой, а
        та роняла процесс плеера в USER32.dll каждые несколько минут. Новая
        версия проигрыватель закрепила — но обновлённый файл сильнее
        поставочного, и без уборки человек так и остался бы на падающей
        сборке, обновившись ради починки.
        """
        (bin_dir / "libmpv-2.dll").write_bytes(b"nightly")
        monkeypatch.setattr(cu, "manifest", lambda: [
            {"name": "mpv", "files": [{"target": "mpv/libmpv-2.dll"}],
             "закреплён": "ночные сборки роняли плеер"}
        ])
        cu.remember_version("mpv", "2026-09-29-b4b5d69a44")

        assert cu.drop_broken() == ["libmpv-2.dll"]
        assert not (bin_dir / "libmpv-2.dll").exists()
        assert "mpv" not in cu.installed_versions(), "запись о версии осталась без файла"

    def test_a_repeated_update_is_published_only_after_the_full_copy(
        self, bin_dir, monkeypatch
    ):
        """Читающий процесс видит целый старый либо целый новый EXE."""
        target = bin_dir / "yt-dlp.exe"
        target.write_bytes(b"old-complete")
        cu.remember_version("yt-dlp", "old")
        payload = b"MZ" + b"n" * cu.LEAST_SIZE
        serving(monkeypatch, payload)
        deciding(monkeypatch, True)
        copied_to: list[Path] = []
        real_copy = cu.copy_capped

        def observe_copy(source, destination: Path, **kwargs):
            copied_to.append(Path(destination))
            assert target.read_bytes() == b"old-complete"
            return real_copy(source, destination, **kwargs)

        monkeypatch.setattr(cu, "copy_capped", observe_copy)
        release = trusted_release(
            "yt-dlp", "new", "https://x/y.exe", "file", ("yt-dlp.exe",), payload,
        )

        assert cu.install(release) is True
        assert target.read_bytes() == payload
        assert copied_to and copied_to[-1].name.startswith(cu.STAGED_FILE_PREFIX)
        assert cu.installed_versions()["yt-dlp"] == "new"

    def test_a_failed_repeated_publish_cannot_keep_the_old_version_marker(
        self, bin_dir, monkeypatch
    ):
        """Обрыв повторного обновления возвращает поставочный компонент."""
        target = bin_dir / "yt-dlp.exe"
        target.write_bytes(b"old-complete")
        cu.remember_version("yt-dlp", "old")
        payload = b"MZ" + b"n" * cu.LEAST_SIZE
        serving(monkeypatch, payload)
        deciding(monkeypatch, True)
        real_replace = Path.replace

        def interrupt_publish(source: Path, destination: Path):
            if source.name.startswith(cu.STAGED_FILE_PREFIX):
                assert "yt-dlp" not in cu.installed_versions(), (
                    "старой записи доверят после аварии"
                )
                raise OSError("питание пропало")
            return real_replace(source, destination)

        monkeypatch.setattr(Path, "replace", interrupt_publish)
        release = trusted_release(
            "yt-dlp", "new", "https://x/y.exe", "file", ("yt-dlp.exe",), payload,
        )

        assert cu.install(release) is False
        assert not target.exists(), "повреждённое обновление заслонило поставочный файл"
        assert "yt-dlp" not in cu.installed_versions()

    def test_the_next_launch_removes_abandoned_update_archives(
        self, bin_dir, monkeypatch, tmp_path
    ):
        managed = cu.work_root() / f"{cu.UPDATE_DIR_PREFIX}past-run"
        managed.mkdir(parents=True)
        (managed / "архив").write_bytes(b"x" * 1024)
        system_temp = tmp_path / "system-temp"
        legacy = system_temp / f"{cu.LEGACY_DIR_PREFIX}past-run"
        legacy.mkdir(parents=True)
        (legacy / "архив").write_bytes(b"x" * 1024)
        monkeypatch.setattr(cu.tempfile, "gettempdir", lambda: str(system_temp))
        monkeypatch.setattr(cu, "manifest", lambda: [])

        cu.drop_broken()

        assert not managed.exists()
        assert not legacy.exists()


class TestAskingIsRareAndHonest:
    def test_a_recent_check_asks_nothing(self, bin_dir):
        cu.remember_check()

        assert cu.what_is_new() == []

    def test_a_broken_mark_is_read_as_never(self, bin_dir):
        (bin_dir / "проверено.json").write_text("не json", encoding="utf-8")

        assert cu.checked_recently() is False

    def test_the_same_version_is_not_an_update(self, bin_dir, monkeypatch):
        """Иначе приложение таскало бы сотню мегабайт при каждом запуске."""
        release = {
            "tag_name": "2026.08.19",
            "assets": [{"name": "yt-dlp.exe",
                        "browser_download_url": "https://x/yt-dlp.exe", "size": 1,
                        "digest": "sha256:" + "a" * 64}],
        }
        monkeypatch.setattr(cu, "_ask_json", lambda _url, **_kwargs: release)
        item = {
            "name": "yt-dlp", "version": "2026.08.19", "archive": "file",
            "files": [{"target": "yt-dlp/yt-dlp.exe"}],
            "свежее": {"вид": "github", "хранилище": "yt-dlp/yt-dlp", "файл": "yt-dlp.exe"},
        }

        assert cu.look_for_update(item) is None

        item["version"] = "2026.01.01"

        assert cu.look_for_update(item) is not None

    def test_an_updated_component_is_compared_against_what_is_installed(
        self, bin_dir, monkeypatch
    ):
        """Ключевое требование: сравниваем с тем, что стоит, а не с поставкой.

        Иначе уже обновлённый компонент качался бы заново при каждом
        запуске: в манифесте навсегда записана версия из установщика.
        """
        cu.remember_version("yt-dlp", "2026.08.19")
        item = {"name": "yt-dlp", "version": "2026.01.01"}

        assert cu.current_version(item) == "2026.08.19"

    def test_github_release_without_a_publisher_digest_is_not_an_update(
        self, bin_dir, monkeypatch
    ):
        monkeypatch.setattr(
            cu,
            "_ask_json",
            lambda _url, **_kwargs: {
                "tag_name": "2030.01.01",
                "assets": [{
                    "name": "yt-dlp.exe",
                    "browser_download_url": "https://x/yt-dlp.exe",
                    "size": 12_000_000,
                }],
            },
        )
        item = {
            "name": "yt-dlp",
            "version": "2026.01.01",
            "archive": "file",
            "files": [{"target": "yt-dlp/yt-dlp.exe"}],
            "свежее": {
                "вид": "github",
                "хранилище": "yt-dlp/yt-dlp",
                "файл": "yt-dlp.exe",
            },
        }

        assert cu.look_for_update(item) is None


class TestTheSourcesAreDescribedOnce:
    def test_the_manifest_travels_with_the_application(self):
        """Список источников один: по нему собран установщик, им же живёт
        обновление. Две копии разошлись бы на первом переезде компонента."""
        from mediadl.utils import paths

        found = paths.components_manifest()

        assert found is not None and found.is_file()
        expected = {"ffmpeg", "deno", "yt-dlp"}
        if sys.platform == "win32":
            # Linux пока берёт системную libmpv; своя закреплённая сборка
            # войдёт в опись вместе с AppImage (LINUX_PLAN, этап 2).
            expected.add("mpv")
        assert {item["name"] for item in cu.manifest()} >= expected

    def test_only_the_optional_helper_may_update_after_the_main_window(self):
        """Плеер и обработчики нельзя оставлять недогруженными в меню."""
        priority = {item["name"]: item.get("startup") for item in cu.manifest()}

        expected = {
            "ffmpeg": "required",
            "deno": "background",
            "yt-dlp": "required",
        }
        if sys.platform == "win32":
            expected["mpv"] = "required"
        assert priority == expected

    def test_unknown_priority_is_safe_by_default(self):
        """Новый компонент без пометки блокирует запуск, а не прячется в фон."""
        required = cu.Release("new", "1", "https://x/new", "file", ())
        optional = cu.Release(
            "helper", "1", "https://x/helper", "file", (), startup_required=False,
        )

        assert cu.blocks_startup(required) is True
        assert cu.blocks_startup(optional) is False


class TestABrokenStateFileIsNotSilent:
    """Испорченный файл состояния — в журнал, а не в «обновлений не было».

    Молча вернув пустоту, обновление сочло бы поставочную версию текущей и
    качало бы одно и то же при каждом запуске — десятки мегабайт зря.
    """

    def test_a_corrupt_record_is_reported_and_removed(self, bin_dir, caplog):
        """Ключевое требование: причина видна в журнале, файл не мешает дальше."""
        state = bin_dir / "установлено.json"
        state.write_text("{не json", encoding="utf-8")

        with caplog.at_level(logging.WARNING):
            assert cu.installed_versions() == {}

        assert "установлено.json" in caplog.text
        assert not state.exists(), "битый файл остался и будет ломать каждый запуск"

    def test_a_missing_file_is_quiet(self, bin_dir, caplog):
        """Нет файла — обновлений не было. Это норма, а не жалоба."""
        with caplog.at_level(logging.WARNING):
            assert cu.installed_versions() == {}

        assert caplog.text == ""


class TestTheVersionIsAskedTheWayTheApplicationAsks:
    def test_ytdlp_is_asked_through_ytdlp_cli(self, monkeypatch, tmp_path):
        """Ключевое требование: «что за версия у yt-dlp» — ytdlp_cli.version_of.

        Обновление спрашивало само, своим subprocess.run и с иным
        критерием ответа: файл мог пройти проверку и отвечать пусто при
        запуске — «yt-dlp не найдена» при живой yt-dlp.
        """
        asked: list[Path] = []
        monkeypatch.setattr(cu.ytdlp_cli, "version_of", lambda file, **_kwargs: asked.append(file) or "2030")
        file = tmp_path / "загрузка"
        file.write_bytes(b"x" * (cu.LEAST_SIZE + 1))

        assert cu.works(file, called="yt-dlp.exe") is True
        assert asked == [file]

    def test_the_library_is_loaded_once_for_both_questions(self, monkeypatch):
        """«Загружается» и «наш ли ABI» отвечает одна функция — одной загрузкой."""
        loads: list[Path] = []
        monkeypatch.setattr(
            cu, "_mpv_api_version", lambda file: loads.append(file) or (cu.MPV_API_MAJOR << 16)
        )

        assert cu._library_answers(Path("libmpv-2.dll"))
        assert cu._mpv_abi_is_ours(Path("libmpv-2.dll"))
        assert len(loads) == 2, "каждый вопрос — своя загрузка, но одна реализация"
        assert not hasattr(cu, "_mpv_major"), "вторая реализация загрузки осталась"


class TestASilentRefusalIsNamed:
    """Отказ распаковки обязан оставить строку в журнале.

    У пользователя проигрыватель не обновлялся, а в журнале между
    «Обновляются компоненты» и запуском не было ни строки: `_unpack`
    возвращал `done.returncode == 0` и молчал. Приложение бралось за одно
    и то же каждые двенадцать часов, и понять почему было нечем.
    """

    def test_tar_that_refuses_says_so(self, monkeypatch, caplog, tmp_path):
        release = cu.Release("mpv", "2026", "https://x/y.7z", "7z", ("libmpv-2.dll",))
        tar = tmp_path / "System32/tar.exe"
        tar.parent.mkdir()
        tar.write_bytes(b"fixture tar")
        monkeypatch.setattr(cu.paths, "system_root", lambda: tmp_path)

        class Refused:
            returncode = 2
            stdout = b""
            stderr = b"tar: Error opening archive: Unrecognized archive format"

        monkeypatch.setattr(cu.processes, "run_owned", lambda *_a, **_k: Refused())

        # Каталог назначения — во временный: `_unpack` создаёт его сам, и
        # с относительным путём папка появлялась в корне проекта.
        with caplog.at_level(logging.WARNING, logger="mediadl.services.component_update"):
            assert cu._unpack(tmp_path / "архив.7z", release, tmp_path / "куда") is False

        assert any("не распаковался" in record.getMessage() for record in caplog.records), (
            "распаковка отказала молча"
        )
        assert any("Unrecognized archive format" in record.getMessage() for record in caplog.records)
