"""Во что обходится компьютеру запущенное приложение.

Тест этого измерить не может: расход виден только на настоящем окне с
настоящей отрисовкой. Проверка снимает три числа в каждом состоянии:

* **пробуждения** цикла событий в секунду — от них зависит, сможет ли
  процессор уйти в спящее состояние. Для ноутбука это батарея.
* **машинное время** — доля ядра.
* **рабочий набор и потоки** — сколько занято, пока приложение висит в трее.

Окно создаётся настоящим, но прозрачным и в углу экрана: отрисовка идёт
как обычно, а пользователю ничего не мешает. За пределами мониторов
измерять бесполезно — Windows считает такое окно закрытым и отрисовки
нет вовсе.

Запуск::

    .venv\\Scripts\\python.exe -m checks.idle
    .venv\\Scripts\\python.exe -m checks.idle --seconds 15
"""

from __future__ import annotations

import argparse
import sys

from checks.common import (  # isort: skip
    Report,
    block,
    count_frames,
    start_application,
    transparent_window,
)
from checks.metrics import cpu_seconds, thread_count, working_set_mb  # isort: skip

from PySide6.QtCore import (  # isort: skip
    QAbstractEventDispatcher,
    QTimer,
)
from PySide6.QtGui import QWindow  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Меряет доли процента ядра: на занятой сборкой машине даёт ложные отказы.
BUILD_CHECK = "manual"


# Пределы, за которыми расход перестаёт быть оправданным. Взяты с запасом
# от повторного измерения после правок: покой в трее — 5,5 пробуждения
# в секунду, загрузка в трее — 10,5 и 0% ядра.
IDLE_WAKEUPS = 6.0
TRAY_WAKEUPS = 20.0
TRAY_LOAD = 1.5          # процентов ядра
ACTIVE_QUEUE_LOAD = 3.0  # видимая карточка с четырьмя докладами в секунду
HIDDEN_PAGE_LOAD = 2.5   # закрытая страница во время загрузки
BACKGROUND_LOAD = 2.0    # окно на экране, но работают в другом приложении
ACTIVE_QUEUE_FRAMES = 12.0
HIDDEN_PAGE_FRAMES = 1.0

# Обновления приходят с той же частотой, что и от настоящего воркера.
PROGRESS_INTERVAL_MS = 250


# Блокирующее ожидание — общее со стендом чужого железа, см. common.block.
idle = block


def sample(seconds: float) -> tuple[float, float]:
    """Пробуждений в секунду и доля ядра за интервал."""
    wakeups = 0

    def tick() -> None:
        nonlocal wakeups
        wakeups += 1

    dispatcher = QAbstractEventDispatcher.instance()
    dispatcher.awake.connect(tick)
    before = cpu_seconds()
    idle(seconds)
    spent = cpu_seconds() - before
    dispatcher.awake.disconnect(tick)
    return wakeups / seconds, spent / seconds * 100


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", type=float, default=8.0,
                        help="длительность одного замера")
    parser.add_argument("--accent", default="static", choices=("static", "rgb", "pulse"),
                        help="поведение акцентного цвета во время замера")
    arguments = parser.parse_args()
    span = arguments.seconds
    live_accent = arguments.accent != "static"

    report = Report("Расход в покое")

    transparent_window(hidden=True)

    def prepare(boot) -> None:
        # Живой акцент перекрашивает весь интерфейс, и цена у него своя. Замер
        # ставится до создания окна: режим читается при сборке привязок.
        boot.settings.general.accent_mode = arguments.accent

    stand = start_application(prepare=prepare)
    controllers, window = stand.controllers, stand.window

    application = stand.application

    engine = stand.engine
    frames = count_frames(window)
    idle(1.5)

    queue = controllers["queue"]
    if not queue.property("paused"):
        queue.togglePauseAll()

    # ------------------------------------------------------- трей, покой
    report.section("Свёрнуто в трей, очередь пуста")
    wakeups, load = sample(span)
    report.note(f"память {working_set_mb():.0f} МБ, потоков {thread_count()}")
    report.check(f"процессор не будят зря ({wakeups:.1f} проб/с)",
                 wakeups <= IDLE_WAKEUPS,
                 f"допустимо {IDLE_WAKEUPS}")

    # ------------------------------------------------------- идёт загрузка
    from mediadl.core.models import TaskStage, TaskStatus

    task_id, _ = queue._manager.add(
        "http://127.0.0.1:9/idle-check", allow_duplicate=True
    )
    task = queue._manager.task(task_id)
    if task is None:
        raise RuntimeError("не удалось создать задачу для проверки")
    # Manager остаётся на паузе: реального сетевого worker нет. Меняем
    # источник истины и посылаем тот же сигнал, который приходит от него.
    task.status = TaskStatus.RUNNING
    task.stage = TaskStage.DOWNLOADING_VIDEO
    task.speed = 3_400_000
    task.eta = 42.0
    task.total_bytes = 100_000_000
    queue._manager.taskUpdated.emit(task_id)
    idle(0.5)

    progress = {"value": 0.0}

    def advance() -> None:
        progress["value"] = (progress["value"] + 0.01) % 1.0
        task.progress = progress["value"] * 100
        task.downloaded_bytes = int(task.total_bytes * progress["value"])
        queue._manager.taskUpdated.emit(task_id)

    pump = QTimer()
    pump.setInterval(PROGRESS_INTERVAL_MS)
    pump.timeout.connect(advance)
    pump.start()

    report.section("Открытое окно, идёт загрузка")
    window.setProperty("visible", True)
    window.requestActivate()
    idle(2.0)

    for index, title in ((1, "Очередь"), (3, "Настройки")):
        controllers["app"].navigate(index)
        idle(1.0)
        frame_before = frames()
        wakeups, load = sample(span)
        frame_rate = (frames() - frame_before) / span
        report.note(
            f"«{title}»: {wakeups:.1f} проб/с, {load:.1f}% ядра, "
            f"{frame_rate:.1f} кадр/с"
        )
        # Живой акцент перекрашивает интерфейс намеренно, и мерки покоя к
        # нему не подходят. Числа всё равно печатаются: за них пользователь
        # и платит, включая режим.
        if live_accent:
            continue
        if title == "Очередь":
            report.check(
                f"прогресс не держит render loop ({load:.1f}% ядра)",
                load <= ACTIVE_QUEUE_LOAD and frame_rate <= ACTIVE_QUEUE_FRAMES,
                f"допустимо {ACTIVE_QUEUE_LOAD}% и {ACTIVE_QUEUE_FRAMES} кадр/с",
            )
        else:
            report.check(
                f"закрытая страница не рисуется ({frame_rate:.1f} кадр/с)",
                load <= HIDDEN_PAGE_LOAD and frame_rate <= HIDDEN_PAGE_FRAMES,
                f"допустимо {HIDDEN_PAGE_LOAD}% и {HIDDEN_PAGE_FRAMES} кадр/с — "
                "модель закрытой очереди всё ещё будит сцену",
            )

    # ------------------------------------------------------- окно в фоне
    report.section("Окно на экране, работают в другом приложении")
    controllers["app"].navigate(1)
    thief = QWindow()
    thief.setGeometry(0, 0, 200, 120)
    thief.setOpacity(0.0)
    thief.show()
    thief.requestActivate()
    idle(2.0)

    if window.property("active"):
        report.note("фокус увести не удалось — режим проверен тестами")
    else:
        wakeups, load = sample(span)
        report.note(f"{wakeups:.1f} проб/с, {load:.1f}% ядра")
        # В фоне мерка одна и для живого акцента: на окно, которым не
        # пользуются, движение не тратится вовсе — оно замирает вместе с
        # остальными анимациями.
        report.check(f"плавность выключена в фоне ({load:.1f}% ядра)",
                     load <= BACKGROUND_LOAD, f"допустимо {BACKGROUND_LOAD}%")
    thief.hide()
    window.requestActivate()
    idle(1.5)

    # ------------------------------------------------- свёрнуто в панель
    report.section("Свёрнуто в панель задач, идёт загрузка")
    # Методом окна, а не `setProperty("visibility", ...)`: свойство молча
    # не принимает значение перечисления, и окно остаётся развёрнутым.
    window.showMinimized()
    idle(2.5)
    report.note(f"состояние окна {window.property('visibility')}, "
                f"режим {application._power.pace}")
    wakeups, load = sample(span)
    report.note(f"{wakeups:.1f} проб/с, {load:.1f}% ядра")
    report.check(
        f"миниатюра — не окно ({load:.1f}% ядра)",
        load <= TRAY_LOAD,
        f"допустимо {TRAY_LOAD}% — `visible` у свёрнутого окна остаётся "
        "истинным, и по нему одному этот случай не отличить",
    )
    window.showNormal()
    window.requestActivate()
    idle(1.5)

    # ------------------------------------------------------- трей и загрузка
    report.section("Свёрнуто в трей, идёт загрузка")
    open_memory, open_threads = working_set_mb(), thread_count()
    window.setProperty("visible", False)
    idle(3.5)          # даём PowerSaver освободить сцену и вернуть память

    wakeups, load = sample(span)
    tray_memory, tray_threads = working_set_mb(), thread_count()
    report.note(f"было {open_memory:.0f} МБ и {open_threads} потоков, "
                f"стало {tray_memory:.0f} МБ и {tray_threads} потоков")
    report.check(f"анимации остановлены ({wakeups:.1f} проб/с)",
                 wakeups <= TRAY_WAKEUPS,
                 f"допустимо {TRAY_WAKEUPS}")
    report.check(f"процессор свободен ({load:.1f}% ядра)",
                 load <= TRAY_LOAD, f"допустимо {TRAY_LOAD}%")
    report.check(f"память возвращена системе ({tray_memory:.0f} МБ)",
                 tray_memory < open_memory,
                 "рабочий набор не уменьшился")

    # ------------------------------------------------------- обратно
    report.section("Возврат из трея")
    window.setProperty("visible", True)
    idle(2.5)
    report.check("окно вернулось", bool(window.property("visible")))
    report.note(f"память {working_set_mb():.0f} МБ, потоков {thread_count()}")

    pump.stop()
    engine.deleteLater()
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
