"""FFmpeg 9: таблица фильтров с двумя флагами, а не с тремя.

Годность FFmpeg решает `HardwareEncoderDetector.filters()`: фильтр
`subtitles` обязан найтись в ответе на `-filters`. До девятой версии строка
таблицы начиналась с трёх флагов (` T.C subtitles`), с девятой — с двух
(` .. subtitles`, ` TS aap`). Разбор, ждавший ровно три, у FFmpeg 9 не
находил ни одного фильтра, и обновление компонентов отвергало каждую его
сборку как «нет фильтра subtitles».

Подделывается сам вывод FFmpeg, а не разбор: годность обязана решаться тем
же разбором, что и выбор кодировщика.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mediadl.media import hardware_encoder as hw
from mediadl.services import component_update as cu

# Ответ FFmpeg 9.0.2 на `ffmpeg -hide_banner -filters` — начало таблицы как
# есть, с легендой. Легенда по-прежнему пишет флаги тройкой («T.. =»), а
# строки фильтров — уже парой.
FFMPEG9_FILTERS = """\
Filters:
  T.. = Timeline support
  .S. = Slice threading
  A = Audio input/output
  V = Video input/output
  N = Dynamic number and/or type of input/output
  | = Source or sink filter
  ------
 TS aap               AA->A      Apply Affine Projection algorithm to first audio stream.
 .. abench            A->A       Benchmark part of a filtergraph.
 .. subtitles         V->V       Render text subtitles onto input video using the libass library.
"""

# Та же таблица у FFmpeg до девятой версии: три флага, третий — команды.
FFMPEG8_FILTERS = """\
Filters:
  T.. = Timeline support
  .S. = Slice threading
  ..C = Command support
  A = Audio input/output
  V = Video input/output
  N = Dynamic number and/or type of input/output
  | = Source or sink filter
 ... abench            A->A       Benchmark part of a filtergraph.
 T.C subtitles         V->V       Render text subtitles onto input video using the libass library.
"""

ENCODERS = """\
Encoders:
 V..... = Video
 A..... = Audio
 ------
 V....D libx264              libx264 H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10 (codec h264)
 A....D aac                  AAC (Advanced Audio Coding)
"""


def ffmpeg_answers(monkeypatch, filters: str, encoders: str = ENCODERS) -> list[str]:
    """FFmpeg, который на `-filters` и `-encoders` отвечает вот так.

    Заглушка отвечает только на эти два вопроса и записывает, о чём её
    спросили: принимающая любой вызов подтвердила бы и вопрос, которого
    приложение не задаёт.
    """
    asked: list[str] = []

    def run(command, **_rest):
        key = command[-1]
        asked.append(key)
        if key == "-filters":
            return subprocess.CompletedProcess(command, 0, filters, "")
        if key == "-encoders":
            return subprocess.CompletedProcess(command, 0, encoders, "")
        pytest.fail(f"FFmpeg спросили о том, чего приложение не спрашивает: {command}")

    monkeypatch.setattr(hw.HardwareEncoderDetector, "_run", lambda _self, command, **kwargs: run(command, **kwargs))
    return asked


class TestTheFilterTableIsRead:
    def test_two_flag_rows_of_ffmpeg9_are_filters(self, monkeypatch):
        """Ключевое требование: у FFmpeg 9 фильтры находятся, и `subtitles` среди них.

        Разбор, ждавший три флага, отдавал у FFmpeg 9 пустой список: ни
        `aap` (флаги `TS`), ни `abench` и `subtitles` (флаги `..`).
        """
        asked = ffmpeg_answers(monkeypatch, FFMPEG9_FILTERS)

        found = hw.HardwareEncoderDetector(Path("ffmpeg")).filters()

        assert asked == ["-filters"]
        assert {"aap", "abench", "subtitles"} <= found, f"найдено: {sorted(found)}"

    def test_three_flag_rows_of_older_ffmpeg_still_count(self, monkeypatch):
        """Сторож: поставочный FFmpeg до девятой версии разбирается, как раньше."""
        ffmpeg_answers(monkeypatch, FFMPEG8_FILTERS)

        found = hw.HardwareEncoderDetector(Path("ffmpeg.exe")).filters()

        assert {"abench", "subtitles"} <= found, f"найдено: {sorted(found)}"


@pytest.fixture
def answers_version(monkeypatch) -> list[str]:
    """FFmpeg отвечает на вопрос о версии — остаётся спросить, годен ли он нам."""
    asked: list[str] = []

    def works(file: Path, called: str = "", *, stop=None) -> bool:
        asked.append(called or file.name)
        return True

    monkeypatch.setattr(cu, "works", works)
    return asked


class TestFfmpeg9IsFitForUs:
    @pytest.mark.parametrize("name", ["ffmpeg.exe", "ffmpeg"])
    def test_ffmpeg9_with_our_encoders_and_filter_is_fit(self, monkeypatch, answers_version, name):
        """Ключевое требование: FFmpeg 9 с libx264, aac и subtitles — годен.

        Так у человека выглядело обновление: вышел FFmpeg 9, в нём есть всё,
        чем мы пользуемся, а обновление отвергало его как «нет фильтра
        subtitles» — и оставалось на поставочной версии навсегда.
        """
        asked = ffmpeg_answers(monkeypatch, FFMPEG9_FILTERS)

        assert cu.fit_for_us(Path(name), called=name) is True
        assert answers_version == [name]
        assert "-filters" in asked, "о фильтрах FFmpeg не спросили"

    def test_ffmpeg9_without_subtitles_is_still_refused(self, monkeypatch, answers_version):
        """Сторож: годность у FFmpeg 9 решает настоящая строка `subtitles`, а не легенда.

        Без него «годен» выше прошёл бы и у разбора, который принимает
        что угодно.
        """
        without = "\n".join(
            line for line in FFMPEG9_FILTERS.splitlines() if " subtitles " not in line
        )
        ffmpeg_answers(monkeypatch, without + "\n")

        assert cu.fit_for_us(Path("ffmpeg.exe"), called="ffmpeg.exe") is False
