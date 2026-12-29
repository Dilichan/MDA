"""Выбранные дорожки на настоящем файле: FFprobe, FFmpeg и mpv без заглушек.

Заглушка отдаёт те дорожки, которые ей положили, и принимает любой номер.
Настоящий контейнер устроен иначе: у дорожек свой порядок, свои языки и
свои названия, а FFmpeg считает их по-своему в каждом ключе. Ошибка в
номере на один даёт не отказ, а чужую озвучку — и увидеть это можно
только на файле.

Проверка делает четыре шага и на каждом спрашивает настоящую программу:

* собирает FFmpeg файл с двумя звуковыми дорожками и двумя текстовыми —
  каждая своим тоном и своим языком;
* спрашивает FFprobe и сверяет то, что увидело приложение, с тем, что
  клали;
* готовит ролик для комнаты настоящим ``_PrepareWorker`` и проверяет, что
  в готовом файле осталась ровно выбранная пара, а не первая попавшаяся;
* спрашивает сам mpv, какие главы он видит — в исходнике и в ролике
  комнаты: по ним лента перемотки ставит засечки.

Запуск::

    .venv\\Scripts\\python.exe -m checks.tracks
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from checks.common import (  # isort: skip
    CLIP_AUDIO_TITLES,
    clip_chapters,
    CLIP_SUBTITLE_TITLES,
    clip_with_tracks,
    components_present,
    FFMPEG,
    FFPROBE,
    Loop,
    Report,
    SANDBOX,
)

from mediadl.media.ffprobe_service import FFprobeService  # isort: skip
from mediadl.watch.chapters import chapter_name  # isort: skip
from mediadl.watch.player import NOTHING_PLAYING, MpvPlayer  # isort: skip
from mediadl.watch.personal_video import _PrepareWorker  # isort: skip
from mediadl.watch.playlist import audio_tracks, subtitle_tracks  # isort: skip

# Уровень для сборщика (см. checks/registry.py). Человек не нужен, сети
# не нужно, зато нужны компоненты — поэтому не «fast».
BUILD_CHECK = "full"

CLIP = SANDBOX / "две-дорожки.mkv"
SECONDS = 12


def build_clip(report: Report) -> bool:
    """Собрать файл: видео, две озвучки разным тоном, двое субтитров и главы."""
    trouble = clip_with_tracks(CLIP, seconds=SECONDS)
    return report.check("файл с четырьмя дорожками и главами собран", not trouble, trouble)


def main() -> int:
    report = Report("Выбранные дорожки на настоящем файле")
    if not report.check("компоненты на месте", components_present()):
        return report.finish()
    if not build_clip(report):
        return report.finish()

    probe = FFprobeService(FFPROBE).probe(CLIP)
    if probe is None:
        report.check("FFprobe разобрал файл", False)
        return report.finish()

    report.section("Что увидело приложение")
    sound = audio_tracks(probe)
    text = subtitle_tracks(probe)
    report.note("звук: " + " | ".join(track.label for track in sound))
    report.note("субтитры: " + " | ".join(track.label for track in text))

    report.check("обе звуковые дорожки на месте", len(sound) == 2, str(len(sound)))
    report.check("обе текстовые дорожки на месте", len(text) == 2, str(len(text)))
    report.check(
        "номера идут с нуля и по порядку",
        [track.ordinal for track in sound] == [0, 1],
        str([track.ordinal for track in sound]),
    )
    report.check(
        "дорожки различимы по имени",
        len({track.label for track in sound}) == 2,
        str([track.label for track in sound]),
    )

    report.section("Что уедет в комнату")
    # Тот же worker, что готовит ролик у человека: настоящий FFmpeg,
    # настоящий контейнер, никаких заглушек.
    worker = _PrepareWorker(
        CLIP, 800 * 1024 * 1024, FFMPEG, FFPROBE,
        subtitle_track=1, audio_track=1,
    )
    worker.run()
    ready = worker.output
    if not report.check("готовый файл появился", ready.is_file()):
        shutil.rmtree(worker.temp_dir, ignore_errors=True)
        return report.finish()

    made = FFprobeService(FFPROBE).probe(ready)
    made_sound = audio_tracks(made)
    made_text = subtitle_tracks(made)
    report.note("в готовом: " + " | ".join(track.label for track in made_sound))

    report.check("звуковая дорожка ровно одна", len(made_sound) == 1, str(len(made_sound)))
    report.check(
        "осталась выбранная озвучка, а не первая",
        bool(made_sound) and made_sound[0].language.lower().startswith("rus"),
        str([track.language for track in made_sound]),
    )
    report.check("дорожка субтитров ровно одна", len(made_text) == 1, str(len(made_text)))
    report.check(
        "остались выбранные субтитры, а не первые",
        bool(made_text) and made_text[0].language.lower().startswith("rus"),
        str([track.language for track in made_text]),
    )

    ask_mpv(report, ready)

    shutil.rmtree(worker.temp_dir, ignore_errors=True)
    return report.finish()


def ask_mpv(report: Report, prepared: Path) -> None:
    """Спросить у самого mpv, что он выбрал. Заглушка на это не ответит.

    Здесь и жила поломка, которую не увидели ни полторы тысячи тестов, ни
    два стенда: номер дорожки ставили числом, а `aid` и `sid` у mpv —
    «номер либо auto/no». Библиотека отвечала отказом, свойство
    оставалось прежним, играла первая дорожка. Отказ никто не смотрел.
    """
    loop = Loop()
    report.section("Что выбрал сам mpv")

    # Вывод отключён: окно и звук проверке не нужны, а выбор дорожек от
    # них не зависит.
    player = MpvPlayer(None, vo="null", ao="null")
    player.load(str(CLIP))
    if not report.check("mpv открыл исходник", loop.wait_for(lambda: player.ready, 30)):
        return

    player.set_audio_track(1)
    player.set_subtitle_track(1)
    loop.pump(1.0)

    # Спрашиваем тем же способом, каким приложение пишет это в журнал:
    # двух способов узнать «что играет» быть не должно.
    sound = player.playing_track("audio")
    text = player.playing_track("sub")
    report.note(f"играет: звук «{sound}», субтитры «{text}»")
    report.check("играет выбранная озвучка, а не первая", sound == CLIP_AUDIO_TITLES[1], sound)
    report.check("показаны выбранные субтитры, а не первые", text == CLIP_SUBTITLE_TITLES[1], text)
    report.check("субтитры включены", player._mpv.flag("sub-visibility"))
    same_chapters(report, "исходника", player)
    player.shutdown()
    loop.pump(0.3)

    # Ролик комнаты: выбор в него уже вшит, и спрашивать некого. Плеер
    # обязан показать дорожку сам — раньше её гасил восстановитель.
    room = MpvPlayer(None, vo="null", ao="null")
    room.load(str(prepared))
    if not report.check("mpv открыл ролик комнаты", loop.wait_for(lambda: room.ready, 30)):
        return
    loop.pump(1.0)
    # Название после перекладки в MP4 теряется, поэтому здесь важно не
    # какое оно, а что дорожка вообще выбрана.
    playing = room.playing_track("sub")
    report.check("у ролика комнаты субтитры показаны без всякого выбора",
                 playing != NOTHING_PLAYING and room._mpv.flag("sub-visibility"),
                 f"дорожка «{playing}», видимость {room._mpv.flag('sub-visibility')}")
    same_chapters(report, "ролика комнаты", room)
    room.shutdown()
    loop.pump(0.3)


def same_chapters(report: Report, whose: str, player: MpvPlayer) -> None:
    """Главы, которые видит сам mpv, — те, что положили в файл.

    Заглушка libmpv отвечает тем, что ей положили. Настоящий mpv читает
    главы из контейнера сам, и у MP4 после перекладки они записаны
    иначе, чем у MKV, — ответ здесь может оказаться любым.
    """
    wanted = clip_chapters(SECONDS)
    seen = [(chapter.start, chapter.title) for chapter in player.chapters]
    report.note(f"главы {whose}: {seen}")
    report.check(
        f"mpv видит главы {whose}: сколько и с какой секунды",
        len(seen) == len(wanted)
        and all(abs(got[0] - want[0]) < 0.05 for got, want in zip(seen, wanted, strict=True)),
        str(seen),
    )
    report.check(
        f"названия глав {whose} на месте, безымянная названа номером",
        [chapter_name(player.chapters, index) for index in range(len(seen))]
        == ["Вступление", "Погоня", "Глава 3"],
        str([chapter.title for chapter in player.chapters]),
    )


if __name__ == "__main__":
    sys.exit(main())
