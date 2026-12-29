"""Что приложение сделает с конкретным файлом перед отправкой в комнату.

Ничего не кодирует и никуда не ходит: вызывается настоящий
``_PrepareWorker``, а подменяется только запуск FFmpeg. На выходе — решение
(«отправляется как есть» или «пережатие») и полный список аргументов.

Это отвечает на самый частый вопрос: «а качество мы теряем?». Второй режим
печатает таблицу — какое разрешение достанется ролику каждой длительности.

Запуск::

    .venv\\Scripts\\python.exe -m checks.quality "C:\\видео\\серия.mkv"
    .venv\\Scripts\\python.exe -m checks.quality --table --ceiling 838860800
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from checks.common import FFMPEG, FFPROBE, Report

from mediadl.services.vps_install import DEFAULT_ROOM_MB  # isort: skip

from mediadl.media.ffmpeg_service import FFmpegResult  # isort: skip
from mediadl.watch.personal_video import (  # isort: skip
    TARGET_FILL,
    RoomTooSmallError,
    _PrepareWorker,
    plan_encode,
)

# Уровень для сборщика (см. checks/registry.py).
# Нужна ссылка от пользователя.
BUILD_CHECK = "manual"

# Потолок по умолчанию — тот же, что предлагает установщик: гигабайт на
# ролик. Число берётся у него, чтобы таблица не показывала несуществующее.
DEFAULT_CEILING = DEFAULT_ROOM_MB * 1024 * 1024


def plan_for(path: Path, ceiling: int, report: Report) -> None:
    """Прогнать настоящую подготовку, подменив только запуск FFmpeg."""
    from PySide6.QtCore import QCoreApplication

    _application = QCoreApplication.instance() or QCoreApplication([])
    captured: dict[str, object] = {}
    finished: list[bool] = []
    errors: list[str] = []
    # The planner receives track choices before construction. This preview
    # uses its defaults: no subtitles and the first audio track.
    worker = _PrepareWorker(path, ceiling, FFMPEG, FFPROBE)

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["duration"] = kwargs.get("duration")
        worker.output.parent.mkdir(parents=True, exist_ok=True)
        worker.output.write_bytes(b"")
        return FFmpegResult(True, worker.output)

    worker.ffmpeg.run = fake_run  # type: ignore[method-assign]
    worker.signals.finished.connect(lambda _path, temporary: finished.append(temporary))
    worker.signals.failed.connect(errors.append)
    try:
        worker.run()
    finally:
        shutil.rmtree(worker.temp_dir, ignore_errors=True)

    if not report.check("план подготовки получен", bool(finished) and not errors,
                        "; ".join(errors) or "worker не сообщил результат"):
        return
    report.note("ПОДГОТОВКА FFmpeg" if finished[0] else "ОТПРАВЛЯЕТСЯ КАК ЕСТЬ")

    report.note(f"размер {path.stat().st_size} байт, потолок {ceiling} байт")
    if captured:
        report.note(f"длительность {captured['duration']} с")
        report.note("аргументы FFmpeg:")
        print(json.dumps(captured["args"], ensure_ascii=False, indent=1))


def table(ceiling: int, report: Report) -> None:
    """Что достанется ролику каждой длительности.

    Решение спрашивается у самого приложения. Своя копия расчёта разошлась
    бы с ним на первой же правке лестницы качества, и таблица показывала бы
    несуществующее — а верить ей перестали бы не сразу.
    """
    report.note(
        f"потолок {ceiling / 1024 / 1024:.0f} МиБ, из них под ролик "
        f"{ceiling * TARGET_FILL / 1024 / 1024:.0f} МиБ"
    )
    print(f"\n    {'длина':>9}  {'кадр':<11} {'размер':>10}  видео")

    for minutes in (10, 20, 30, 45, 60, 90, 120, 180, 240, 360, 480, 720):
        duration = minutes * 60
        try:
            plan = plan_encode(duration, ceiling, has_audio=True)
        except RoomTooSmallError as refusal:
            # Отказ — тот же, что увидит человек: таблица его не пересказывает.
            print(f"    {minutes:>5} мин  отказ: {refusal}")
            continue
        # Латинская «x», а не знак умножения: таблица уходит и в файл, и в
        # консоль, а «×» в кодировке Windows-1251 не существует —
        # проверка падала на нём вместо того, чтобы показать таблицу.
        frame = f"{plan.width}x{plan.height}"
        print(
            f"    {minutes:>5} мин  {frame:<11} {plan.target_bytes / 1024 / 1024:>7.0f} МБ  "
            f"{plan.video_kbps:>5} кбит/с"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", nargs="?", type=Path, help="файл, который хотят показать")
    parser.add_argument("--ceiling", type=int, default=DEFAULT_CEILING,
                        help="потолок сервера на один файл, байт")
    parser.add_argument("--table", action="store_true", help="таблица вместо разбора файла")
    arguments = parser.parse_args()

    report = Report("Что будет с файлом перед отправкой")
    if arguments.table:
        table(arguments.ceiling, report)
        return report.finish()
    if arguments.file is None or not arguments.file.is_file():
        report.check("файл существует", False, str(arguments.file))
        return report.finish()

    plan_for(arguments.file, arguments.ceiling, report)
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
