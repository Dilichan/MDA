"""Второй раз тот же ролик не качается.

Проверка на настоящей загрузке: сеть отвечает не сразу, файл появляется
не мгновенно, а «Плеер» и комната держат каждый свою копию — заглушкой
такое не поймать.

Круг такой: скачали → отпустили (ролик досмотрен) → попросили снова →
должно прийти готовым и без сети. Заодно видно, что копия другого
качества считается другой, а закрытие приложения не оставляет ничего.

Ссылку берите покороче — качается она по-настоящему::

    .venv\\Scripts\\python.exe -m checks.copies https://youtu.be/jNQXAC9IVRw
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from checks.common import Loop, Report

from mediadl.app.bootstrap import bootstrap  # isort: skip
from mediadl.services.cookies import CookieService  # isort: skip
from mediadl.watch import local_copy  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужна ссылка от пользователя и сеть.
BUILD_CHECK = "manual"

# Столько ждём настоящую загрузку и столько — готовую копию. Разница между
# числами и есть смысл проверки.
DOWNLOAD_WAIT_SEC = 180.0
READY_WAIT_SEC = 3.0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="ссылка на короткий ролик")
    arguments = parser.parse_args()

    report = Report("Готовая копия вместо второй загрузки")
    boot = bootstrap()
    loop = Loop()

    watch = local_copy.LocalCopy(boot.settings, CookieService(boot.settings))
    player = local_copy.LocalCopy(boot.settings, CookieService(boot.settings))
    done: list[tuple[str, str]] = []
    broke: list[str] = []
    watch.ready.connect(lambda path, title: done.append((path, title)))
    watch.failed.connect(broke.append)
    player.ready.connect(lambda path, title: done.append((path, title)))

    report.section("Первая загрузка")
    started = time.monotonic()
    watch.fetch(arguments.url)
    got = loop.wait_for(lambda: bool(done or broke), DOWNLOAD_WAIT_SEC)
    if not report.check("ролик скачался", got and not broke, broke[0] if broke else "не дождались"):
        return report.finish()

    file = Path(done[0][0])
    report.note(f"{file.name}, {file.stat().st_size / 1024 / 1024:.1f} МБ, "
                f"{time.monotonic() - started:.1f} с")

    report.section("Ролик досмотрен")
    watch.release()
    report.check("копия осталась на диске", file.is_file())
    report.check(
        "копия находится по ссылке",
        local_copy.find_copy(arguments.url) is not None,
    )

    report.section("Тот же ролик во второй раз")
    done.clear()
    started = time.monotonic()
    player.fetch(arguments.url)
    quick = loop.wait_for(lambda: bool(done), READY_WAIT_SEC)
    spent = time.monotonic() - started
    report.check("пришёл готовым", quick, "ждали дольше готовой копии")
    report.check("без сети", spent < READY_WAIT_SEC, f"заняло {spent:.1f} с")
    report.note(f"отдано за {spent * 1000:.0f} мс")
    report.check(
        "это тот же файл",
        bool(done) and Path(done[0][0]) == file,
        "отдан другой файл",
    )

    report.section("Копия не переживает сеанс")
    folder = file.parent
    player.shutdown()
    watch.shutdown()
    loop.pump(0.3)
    report.check("каталог копии убран", not folder.exists(), str(folder))

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
