"""Критик 3, блок «Конвертер»: падающие проверки найденных дефектов.

Каждая проверка падает на нынешнем коде ровно по причине дефекта.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest


def _audio_file(folder: Path, name: str) -> Path:
    """Настоящий короткий звуковой файл: его разбирает FFprobe и берёт FFmpeg."""
    from mediadl.utils import paths

    ffmpeg = paths.find_binary("ffmpeg")
    if ffmpeg is None:
        pytest.skip("нет FFmpeg")
    target = folder / name
    subprocess.run(
        [
            str(ffmpeg),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440",
            "-t",
            "1",
            "-c:a",
            "aac",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return target


class TestConverterKeepsDotsInName:
    """C3-4. Конвертер обрезает имя файла по последней точке."""

    def test_name_with_date_survives_the_name_field(self, tmp_path, settings, qtbot):
        """Ключевое требование: имя результата — то, что стоит в поле «Имя файла».

        Что видит человек: выбирает запись «Лекция 12.05.2026.m4a». Поле
        «Имя файла» показывает «Лекция 12.05.2026». Он щёлкает в поле (или
        дописывает что-то своё) и жмёт «Конвертировать» — поле теряет фокус,
        и имя тут же превращается в «Лекция 12.05»: «Результат:
        …\\Лекция 12.05.mp3». Так же «Выпуск 3.5» становится «Выпуск 3», а
        «Artist ft. Singer» — «Artist ft». Если такой файл уже был, человеку
        говорят «Файл с таким именем уже существует», хотя имя он вписал
        другое.

        Причина: `ConverterController.setOutputStem`
        (`ui/controllers/converter_controller.py:137`) берёт
        `Path(value).stem` — отрезает всё после последней точки, считая это
        расширением. Поле зовёт его на каждом `onEditingFinished`
        (`ConverterPage.qml:209`), а оно приходит и при простой потере
        фокуса — с тем же текстом.
        """
        from mediadl.ui.controllers.converter_controller import ConverterController
        from mediadl.utils import paths

        ffprobe = paths.find_binary("ffprobe")
        if ffprobe is None:
            pytest.skip("нет FFprobe")
        source = _audio_file(tmp_path, "Лекция 12.05.2026.m4a")
        out = tmp_path / "Результаты"
        controller = ConverterController(
            settings, SimpleNamespace(ffprobe_path=ffprobe, ffmpeg_path=None)
        )
        controller.setOutputDirectory(str(out))
        assert controller.selectFile(str(source))
        qtbot.waitUntil(lambda: not controller.analyzing, timeout=15_000)
        assert controller.outputStem == "Лекция 12.05.2026"

        # Человек щёлкнул в поле и ушёл из него: `onEditingFinished` с тем же текстом.
        controller.setOutputStem(controller.outputStem)

        result = Path(controller.outputPath).name
        assert result == "Лекция 12.05.2026.mp3", (
            f"имя «Лекция 12.05.2026» из поля превратилось в «{result}»"
        )
