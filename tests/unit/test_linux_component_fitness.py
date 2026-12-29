"""Годность компонента по Linux-именам: `ffmpeg`, `ffprobe`, `libmpv.so.2`, `yt-dlp`.

`component_update.fit_for_us` и `works` решали, о чём спросить файл, по
Windows-имени: `ffmpeg.exe`, `ffprobe.exe`, суффикс `.dll`, `yt-dlp.exe`. На
Linux у программ нет `.exe`, а библиотека проигрывателя — `libmpv.so.2`.
С Windows-разбором Linux-FFmpeg без нашего кодировщика проходил проверку
как «просто программа», а библиотеку запускали бы как программу.

Каждая проверка идёт парой: Windows-имя (как раньше) и Linux-имя (новое).
Заглушки записывают, о чём их спросили, и отвечают только на свой вопрос.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mediadl.media import hardware_encoder as hw
from mediadl.services import component_update as cu

ENCODER_ROW = " {kind}....D {name:20} {name} encoder"
FILTER_ROW = " .. {name:16} V->V       {name} filter"


def ffmpeg_tables(monkeypatch, encoders: list[str], filters: list[str]) -> list[str]:
    """FFmpeg, который на `-encoders` и `-filters` отвечает такими таблицами."""
    asked: list[str] = []

    def run(command, **_rest):
        key = command[-1]
        asked.append(key)
        if key == "-encoders":
            rows = [ENCODER_ROW.format(kind="A" if name == "aac" else "V", name=name) for name in encoders]
            return subprocess.CompletedProcess(command, 0, "Encoders:\n" + "\n".join(rows) + "\n", "")
        if key == "-filters":
            rows = [FILTER_ROW.format(name=name) for name in filters]
            return subprocess.CompletedProcess(command, 0, "Filters:\n" + "\n".join(rows) + "\n", "")
        pytest.fail(f"FFmpeg спросили о том, чего приложение не спрашивает: {command}")

    monkeypatch.setattr(hw.HardwareEncoderDetector, "_run", lambda _self, command, **kwargs: run(command, **kwargs))
    return asked


@pytest.fixture
def answers_version(monkeypatch) -> list[str]:
    """Файл отвечает на «кто ты» — дальше решает вопрос о годности."""
    asked: list[str] = []

    def works(file: Path, called: str = "", *, stop=None) -> bool:
        asked.append(called or file.name)
        return True

    monkeypatch.setattr(cu, "works", works)
    return asked


@pytest.fixture
def component(tmp_path, monkeypatch):
    """Настоящий файл компонента достаточного размера — под тем именем, под каким он будет работать."""
    monkeypatch.setattr(cu, "LEAST_SIZE", 8)

    def make(name: str) -> Path:
        path = tmp_path / name
        path.write_bytes(b"\x7fELF" + b"\0" * 64)
        return path

    return make


class TestFfmpegIsAskedAboutUs:
    @pytest.mark.parametrize("name", ["ffmpeg.exe", "ffmpeg"])
    def test_ffmpeg_without_our_encoder_is_refused(self, monkeypatch, answers_version, name):
        """Ключевое требование: `ffmpeg` без `.exe` проверяется на кодировщики, как Windows-сборка.

        Linux-FFmpeg без libx264 печатает версию так же бодро, а ролики потом
        не собираются. С разбором по `ffmpeg.exe` он проходил как «просто
        программа».
        """
        asked = ffmpeg_tables(monkeypatch, encoders=["aac"], filters=["subtitles"])

        assert cu.fit_for_us(Path(name), called=name) is False
        assert "-encoders" in asked

    @pytest.mark.parametrize("name", ["ffmpeg.exe", "ffmpeg"])
    def test_ffmpeg_without_our_filter_is_refused(self, monkeypatch, answers_version, name):
        """Ключевое требование: `ffmpeg` без `.exe` проверяется и на фильтр `subtitles`."""
        asked = ffmpeg_tables(monkeypatch, encoders=["libx264", "aac"], filters=["scale"])

        assert cu.fit_for_us(Path(name), called=name) is False
        assert "-filters" in asked

    @pytest.mark.parametrize("name", ["ffmpeg.exe", "ffmpeg"])
    def test_a_complete_ffmpeg_passes(self, monkeypatch, answers_version, name):
        ffmpeg_tables(monkeypatch, encoders=["libx264", "aac"], filters=["subtitles"])

        assert cu.fit_for_us(Path(name), called=name) is True
        assert answers_version == [name]

    @pytest.mark.parametrize("name", ["ffmpeg.exe", "ffmpeg"])
    def test_ffmpeg_version_is_asked_the_way_the_application_asks(
        self, monkeypatch, component, name
    ):
        """Ключевое требование: «отвечает ли FFmpeg» спрашивает `FFmpegService`, и для `ffmpeg`.

        Иначе обновление признало бы годным файл, который приложение при
        запуске считает молчащим.
        """
        asked: list[Path] = []

        class Service:
            def __init__(self, file: Path) -> None:
                self.file = file

            def version(self, *, cancelled=None) -> str:
                asked.append(self.file)
                return "9.0.2"

        monkeypatch.setattr(cu, "FFmpegService", Service)
        monkeypatch.setattr(
            cu.processes, "run_owned", lambda *_a, **_k: pytest.fail("FFmpeg спросили мимо FFmpegService")
        )
        file = component(name)

        assert cu.works(file, called=name) is True
        assert asked == [file]


class TestFfprobeMustSpeakOurJson:
    @pytest.mark.parametrize("name", ["ffprobe.exe", "ffprobe"])
    def test_ffprobe_must_answer_our_json(self, monkeypatch, answers_version, name):
        """Ключевое требование: `ffprobe` без `.exe` обязан отвечать тем JSON, что мы читаем."""
        keys: list[list[str]] = []

        def say(_file: Path, asked: list[str], *, stop=None) -> str:
            keys.append(asked)
            return "это не json"

        monkeypatch.setattr(cu, "_say", say)

        assert cu.fit_for_us(Path(name), called=name) is False
        assert keys and "json" in keys[0], f"FFprobe спросили не о JSON: {keys}"

        monkeypatch.setattr(cu, "_say", lambda _file, _keys, **_kwargs: json.dumps({"program_version": {}}))

        assert cu.fit_for_us(Path(name), called=name) is True


class TestThePlayerLibraryIsLoadedNotStarted:
    @pytest.mark.parametrize("name", ["libmpv-2.dll", "libmpv.so.2"])
    def test_the_library_is_loaded_not_run(self, monkeypatch, component, name):
        """Ключевое требование: `libmpv.so.2` — библиотека: её загружают, а не запускают.

        Запуск `.so` как программы не отвечает ничем, и исправный
        проигрыватель объявлялся бы негодным.
        """
        asked: list[str] = []
        monkeypatch.setattr(cu, "_program_answers", lambda _file, **_rest: asked.append("запуск"))
        monkeypatch.setattr(cu, "_library_answers", lambda _file: asked.append("загрузка") or True)

        cu.works(component(name), called=name)

        assert asked == ["загрузка"]

    @pytest.mark.parametrize("name", ["libmpv-2.dll", "libmpv.so.2"])
    def test_a_foreign_abi_is_refused(self, monkeypatch, answers_version, name):
        """Ключевое требование: у `libmpv.so.2` проверяется ABI, как у `libmpv-2.dll`.

        Имена функций, которые приложение связывает, у чужого ABI не
        найдутся — падение случилось бы на первом ролике.
        """
        loaded: list[Path] = []

        def foreign(file: Path) -> int:
            loaded.append(file)
            return (cu.MPV_API_MAJOR + 1) << 16

        monkeypatch.setattr(cu, "_mpv_api_version", foreign)

        assert cu.fit_for_us(Path(name), called=name) is False
        assert loaded == [Path(name)]

        monkeypatch.setattr(cu, "_mpv_api_version", lambda _file: cu.MPV_API_MAJOR << 16)

        assert cu.fit_for_us(Path(name), called=name) is True


class TestYtdlpIsAskedThroughYtdlpCli:
    @pytest.mark.parametrize("name", ["yt-dlp.exe", "yt-dlp"])
    def test_ytdlp_version_comes_from_ytdlp_cli(self, monkeypatch, component, name):
        """Ключевое требование: версию `yt-dlp` без `.exe` спрашивает `ytdlp_cli.version_of`.

        Свой запуск с `--version` расходился бы с тем, как спрашивает
        приложение: файл проходил бы проверку и отвечал пусто при запуске.
        """
        asked: list[Path] = []
        monkeypatch.setattr(cu.ytdlp_cli, "version_of", lambda file, **_kwargs: asked.append(file) or "2026.08.19")
        monkeypatch.setattr(
            cu.processes, "run_owned", lambda *_a, **_k: pytest.fail("yt-dlp спросили мимо ytdlp_cli")
        )
        file = component(name)

        assert cu.works(file, called=name) is True
        assert asked == [file]

    @pytest.mark.parametrize("name", ["yt-dlp.exe", "yt-dlp"])
    def test_a_silent_ytdlp_is_unfit(self, monkeypatch, component, name):
        """Молчащий yt-dlp негоден под любым именем."""
        monkeypatch.setattr(cu.ytdlp_cli, "version_of", lambda _file, **_kwargs: "")
        monkeypatch.setattr(
            cu.processes, "run_owned", lambda *_a, **_k: pytest.fail("yt-dlp спросили мимо ytdlp_cli")
        )

        assert cu.fit_for_us(component(name), called=name) is False
