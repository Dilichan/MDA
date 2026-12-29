"""Живой акцент: идёт ли цвет и замирает ли вне экрана.

Акцентный цвет умеет три вещи: стоять на месте, идти по кругу (RGB) и
дышать яркостью. На него завязан весь интерфейс — рамки, кнопки, полосы,
значки, — поэтому у движения две стороны.

Первая: оно должно быть. Привязку легко разорвать переименованием, и цвет
молча замрёт: ошибки не будет, а режим перестанет работать.

Вторая, важнее: движения не должно быть, когда окно свёрнуто. Таймер сам
не останавливается, а перекраска всего интерфейса семнадцать раз в
секунду ради миниатюры в панели задач — это разряженная батарея
пользователя и ни одной строки в журнале.

Заглушкой это не проверяется: цвет считает настоящий движок QML по
настоящему таймеру. Окно не показывается — платформа ``offscreen``.

Запуск::

    .venv\\Scripts\\python.exe -m checks.accent
"""

from __future__ import annotations

import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from checks.common import Loop, Report, start_application  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Без сети и без компонентов, секунды.
BUILD_CHECK = "fast"

# Сколько разных цветов должно встретиться за полтора десятка замеров.
# Меньше — значит движение либо стоит, либо идёт рывками.
MIN_DISTINCT = 4


def main() -> int:
    report = Report("Поведение акцентного цвета")

    stand = start_application()
    controllers, engine = stand.controllers, stand.engine

    engine = stand.engine
    loop = Loop()
    loop.pump(1)

    theme = engine.singletonInstance("themes", "Theme")
    if not report.check("тема доступна как синглтон", theme is not None):
        return report.finish()

    app = controllers["app"]

    def accent() -> str:
        return theme.property("accent").name()

    def distinct(seconds: float = 0.25, times: int = 6) -> set[str]:
        seen = set()
        for _ in range(times):
            loop.pump(seconds)
            seen.add(accent())
        return seen

    report.section("Обычный режим")
    app.setProperty("accentColor", "#4F7CFF")
    app.setProperty("accentMode", "static")
    loop.pump(0.5)
    resting = accent()
    loop.pump(0.5)
    report.check("цвет стоит на месте", resting == accent(), f"{resting} → {accent()}")
    report.check("акцент равен выбранному", resting == "#4f7cff", resting)

    report.section("RGB")
    app.setProperty("accentMode", "rgb")
    loop.pump(0.3)
    colors = distinct()
    report.check("цвет идёт по кругу", len(colors) >= MIN_DISTINCT,
                 f"разных цветов за полтора замера: {len(colors)}")

    report.section("Пульсация")
    app.setProperty("accentMode", "pulse")
    loop.pump(0.3)
    tones = distinct()
    report.check("яркость дышит", len(tones) >= MIN_DISTINCT,
                 f"разных оттенков: {len(tones)}")
    # Пульсация меняет яркость, но не сам цвет: синий не должен уезжать
    # в зелёный, иначе это второй RGB, а не пульсация выбранным цветом.
    hue = theme.property("accent").hueF()
    report.check("тон остаётся выбранным", abs(hue - 0.62) < 0.03, f"тон {hue:.2f}")

    report.section("Длительность пульсации")
    beat = theme.property("motion")
    for seconds in (1.0, 6.5):
        app.setProperty("accentPulseSeconds", seconds)
        loop.pump(0.2)
        period = beat.property("period")
        report.check(
            f"{seconds} с задают период {period:.0f} мс",
            abs(period - seconds * 1000) < 1,
            f"получилось {period:.0f}",
        )

    # Слишком быстрое — это мигание, слишком медленное незаметно вовсе.
    app.setProperty("accentPulseSeconds", 0.05)
    loop.pump(0.2)
    report.check("слишком быстрая пульсация не принимается",
                 app.property("accentPulseSeconds") >= 0.5,
                 f"осталось {app.property('accentPulseSeconds')}")

    app.setProperty("accentPulseSeconds", 2.4)
    loop.pump(0.2)

    report.section("Свёрнутое окно")
    theme.setProperty("visibleNow", False)
    loop.pump(0.4)
    frozen = accent()
    loop.pump(0.8)
    report.check("вне экрана ничего не перекрашивается", frozen == accent(),
                 f"{frozen} → {accent()}")
    report.check("замирает на выбранном цвете", frozen == "#4f7cff", frozen)

    theme.setProperty("visibleNow", True)
    app.setProperty("accentMode", "static")
    engine.deleteLater()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
