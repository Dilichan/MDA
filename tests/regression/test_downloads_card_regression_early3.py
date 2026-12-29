"""Критик 3, блок «Очередь»: карточка задачи, которую нельзя убрать.

Проверка идёт настоящей разметкой `TaskCard.qml` в отдельном процессе
(синглтон оформления регистрируется один раз на процесс) и настоящей
строкой модели — `queue.task.task_to_view`. Падает на нынешнем коде ровно
по причине дефекта.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TIMEOUT_SEC = 90


def test_restored_paused_task_can_be_removed_from_its_card():
    """Ключевое требование: ненужную восстановленную задачу можно убрать с её карточки.

    Что видит человек: закрыл приложение посреди загрузки, которая ему
    больше не нужна. После запуска задача на месте, «на паузе» (так
    восстанавливает `QueueManager.restore_pending`). На её карточке —
    только «Продолжить» и «Скопировать ссылку»: ни «Отменить», ни «Убрать
    из списка». Убрать её можно, лишь запустив загрузку заново и тут же
    отменив, — или клавишей Delete на выделенной строке, о которой нигде не
    сказано. Задача возвращается при каждом запуске, а её каталог с
    недокачанным (после исправления C2-1а он при выходе больше не
    стирается) держит гигабайты во временной папке навсегда: «Очистить
    кеш» его обходит (`busy_task_ids` включает приостановленные), уборка
    при запуске — тоже (задача в очереди). То же с задачей «В очереди»:
    у неё есть только «Приостановить».

    Причина: `TaskCard.qml:252-273` показывает «Отменить» только работающей
    задаче (`isActive`), «Убрать из списка» — только законченной
    (`isFinished`); у `PAUSED` и `QUEUED` нет ни того, ни другого, и
    `task_to_view` (`queue/task.py:236-246`) роли для этого не даёт.
    """
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_qml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _harness() -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickItem

    from mediadl.config.settings import AppSettings
    from mediadl.config.theme import load_pack
    from mediadl.core.models import TaskStatus
    from mediadl.queue.task import create_task, task_to_view
    from mediadl.utils.paths import qml_root

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class Queue(QObject):
        """Действия карточки — те же слоты, что у `QueueController`."""

        @Slot(str, result=bool)
        def retry(self, _task_id):
            return True

        @Slot(str, result=bool)
        def resumeTask(self, _task_id):
            return True

        @Slot(str, result=bool)
        def pauseTask(self, _task_id):
            return True

        @Slot(str, result=bool)
        def cancel(self, _task_id):
            return True

        @Slot(str, result=bool)
        def remove(self, _task_id):
            return True

        @Slot(str)
        def copyUrl(self, _task_id):
            pass

    class App(QObject):
        @Slot(str)
        def openPath(self, _path):
            pass

        @Slot(str)
        def revealInExplorer(self, _path):
            pass

    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source)

    # Задача прошлого сеанса ровно в том виде, в каком её восстанавливает очередь.
    task = create_task("https://youtu.be/unwanted01", AppSettings())
    task.status = TaskStatus.PAUSED
    view = task_to_view(task)

    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    queue, app = Queue(), App()
    engine.rootContext().setContextProperty("queueController", queue)
    engine.rootContext().setContextProperty("appController", app)
    engine.rootContext().setContextProperty("taskView", view)
    harness = """
        import QtQuick
        import QtQuick.Controls.Basic
        import themes
        import "components"

        ApplicationWindow {
            width: 760
            height: 200
            visible: true

            TaskCard {
                objectName: "card"
                width: parent.width
                task: taskView
            }
        }
    """
    component = QQmlComponent(engine)
    component.setData(
        harness.encode("utf-8"), QUrl.fromLocalFile(str(qml_root() / "CardHarness.qml"))
    )
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if errors or window is None:
        print("\n".join(errors) or "Тестовое окно не создалось")
        return 2
    application.processEvents()

    card = window.findChild(QQuickItem, "card")
    if card is None:
        print("Карточка не найдена")
        return 2

    def buttons(item):
        for child in item.childItems():
            tooltip = child.property("tooltip")
            if isinstance(tooltip, str) and tooltip and child.isVisible():
                yield tooltip
            yield from buttons(child)

    shown = list(buttons(card))
    if "Продолжить" not in shown:
        print(f"Карточка приостановленной задачи не отрисовалась как надо: кнопки {shown}")
        return 2
    removable = {"Отменить", "Убрать из списка"} & set(shown)
    if not removable:
        print(
            "На карточке восстановленной задачи на паузе нет ни «Отменить», ни «Убрать из "
            f"списка» — только {shown}: убрать задачу можно, лишь запустив её заново"
        )
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[-1] == "_qml":
        raise SystemExit(_harness())
