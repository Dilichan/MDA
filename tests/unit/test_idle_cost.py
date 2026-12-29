"""Приложение не должно нагружать компьютер, когда на него не смотрят.

Замер живого приложения показал, во что обходится покой:

* таймер обновления очереди тикал четыре раза в секунду всю жизнь
  процесса, даже с пустой очередью;
* сводка «Главной» отдавалась списком значений, и Repeater пересоздавал
  все карточки на каждое обновление прогресса — до 7% ядра при одной
  загрузке, причём и на закрытой странице;
* свёрнутое в трей приложение держало 190 МБ и три десятка потоков
  графического драйвера.

Здесь закреплена логика, которая из этого выросла. Расход в тактах
проверяется живой проверкой ``checks.idle``: тактовую частоту тест
измерить не может.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QObject, Signal
from PySide6.QtGui import QWindow

from mediadl.queue.manager import QueueManager
from mediadl.services.cookies import CookieService
from mediadl.services.power import (
    PACE_ACTIVE,
    PACE_BACKGROUND,
    PACE_OFFSCREEN,
    PowerSaver,
)
from mediadl.ui.controllers.queue_controller import (
    _HOME_PREVIEW,
    _REFRESH_BY_PACE,
    _REFRESH_INTERVAL_MS,
    QueueController,
)
from mediadl.utils.paths import qml_root


@pytest.fixture
def controller(settings, database):
    QCoreApplication.instance() or QCoreApplication([])
    manager = QueueManager(settings, CookieService(settings), object())
    instance = QueueController(manager, settings)
    yield instance
    manager.shutdown()


def view(task_id: str, progress: float = 0.0) -> dict:
    return {"id": task_id, "title": f"Ролик {task_id}", "progress": progress,
            "status": "running", "statusLabel": "Качается"}


class TestRefreshTimer:
    """Таймер работает, только пока есть что показывать."""

    def test_idle_queue_does_not_wake_the_process(self, controller):
        """Ключевое требование: пустой очереди таймер не нужен.

        Иначе процесс просыпается четыре раза в секунду круглые сутки и
        не даёт процессору уйти в спящее состояние.
        """
        assert not controller._timer.isActive()

    def test_update_starts_the_timer(self, controller):
        controller._on_task_updated("abc")

        assert controller._timer.isActive()

    def test_timer_stops_when_nothing_left_to_show(self, controller):
        controller._on_task_updated("abc")
        controller._flush()          # разобрал накопленное
        controller._flush()          # следующий такт — работы нет

        assert not controller._timer.isActive()

    def test_pace_sets_the_refresh_rate(self, controller):
        """Частота обновления идёт за тем, смотрит ли кто-нибудь."""
        for pace in (PACE_ACTIVE, PACE_BACKGROUND, PACE_OFFSCREEN):
            controller.setPace(pace)
            assert controller._timer.interval() == _REFRESH_BY_PACE[pace]

        assert (_REFRESH_BY_PACE[PACE_ACTIVE]
                < _REFRESH_BY_PACE[PACE_BACKGROUND]
                < _REFRESH_BY_PACE[PACE_OFFSCREEN])

    def test_unknown_pace_does_not_break_the_refresh(self, controller):
        controller.setPace("что-то новое")

        assert controller._timer.interval() == _REFRESH_INTERVAL_MS

    def test_hidden_queue_collects_updates_without_publishing_them(self, controller):
        """Настройки не должны перерисовываться из-за невидимых карточек."""
        controller._model.reset([view("abc")])
        changed: list[object] = []
        controller._model.dataChanged.connect(lambda *_: changed.append(object()))

        controller.setPresented(False)
        controller._on_task_updated("abc")
        controller._flush()

        assert controller._dirty == {"abc"}
        assert not controller._timer.isActive()
        assert changed == []

    def test_returning_to_queue_replaces_the_stale_snapshot_once(self, controller):
        controller._model.reset([view("already-gone")])
        controller.setPresented(False)
        controller._on_task_updated("new-state")
        resets: list[object] = []
        controller._model.modelReset.connect(lambda: resets.append(object()))

        controller.setPresented(True)

        # У тестового manager очередь пуста: устаревшая строка исчезает.
        assert len(controller._model) == 0
        assert controller._dirty == set()
        assert len(resets) == 1

    def test_repeating_current_page_does_not_reset_the_model(self, controller):
        resets: list[object] = []
        controller._model.modelReset.connect(lambda: resets.append(object()))

        controller.setPresented(True)

        assert resets == []


class TestPreview:
    """Сводка главного экрана обновляется, но не пересоздаётся."""

    def test_preview_holds_first_tasks_only(self, controller):
        controller._model.reset([view(str(i)) for i in range(10)])
        controller._sync_preview()

        assert len(controller._preview) == _HOME_PREVIEW
        assert controller._preview.get(0)["id"] == "0"

    def test_progress_arrives_without_rebuilding_rows(self, controller):
        """Ключевое требование: строка обновляется, а не создаётся заново.

        Замена списка заставляет QML выбросить готовые карточки и собрать
        их заново — на четырёх обновлениях в секунду это самая дорогая
        работа во всём приложении.
        """
        controller._model.reset([view("a"), view("b")])
        controller._sync_preview()

        rebuilt = []
        controller._preview.rowsInserted.connect(lambda *_: rebuilt.append("insert"))
        controller._preview.modelReset.connect(lambda *_: rebuilt.append("reset"))
        changed = []
        controller._preview.dataChanged.connect(lambda *_: changed.append("data"))

        controller._model.update_at(0, view("a", progress=0.5))
        controller._sync_preview()

        assert rebuilt == []
        assert changed
        assert controller._preview.get(0)["progress"] == 0.5

    def test_preview_shrinks_with_the_queue(self, controller):
        controller._model.reset([view("a"), view("b")])
        controller._sync_preview()

        controller._model.reset([view("a")])
        controller._sync_preview()

        assert len(controller._preview) == 1

    def test_identical_values_do_not_wake_qml_bindings(self, controller):
        controller._model.reset([view("a", progress=0.5)])
        changed: list[list[int]] = []
        controller._model.dataChanged.connect(
            lambda _top, _bottom, roles: changed.append(list(roles))
        )

        controller._model.update_at(0, view("a", progress=0.5))

        assert changed == []

    def test_only_the_changed_role_is_published(self, controller):
        controller._model.reset([view("a")])
        changed: list[list[int]] = []
        controller._model.dataChanged.connect(
            lambda _top, _bottom, roles: changed.append(list(roles))
        )

        controller._model.update_at(0, {"progress": 0.5})

        names = controller._model.roleNames()
        assert [[bytes(names[role]).decode() for role in roles] for roles in changed] == [
            ["progress"]
        ]

    def test_determinate_progress_does_not_hold_a_render_loop(self):
        text = (qml_root() / "components" / "ProgressLine.qml").read_text(
            encoding="utf-8"
        )

        assert "Behavior on width" not in text


class FakeWindow(QObject):
    """Окно, которому можно задать состояние так же, как это делает Qt."""

    visibleChanged = Signal()
    visibilityChanged = Signal()
    activeChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._state = {"visible": True, "active": True,
                       "visibility": QWindow.Visibility.Windowed}
        self.persistent: list[bool] = []

    def setPersistentGraphics(self, value: bool) -> None:
        self.persistent.append(value)

    def setPersistentSceneGraph(self, value: bool) -> None:
        self.persistent.append(value)

    def property(self, name: str):
        return self._state.get(name)

    def to_tray(self) -> None:
        self._state.update(visible=False, active=False,
                           visibility=QWindow.Visibility.Hidden)
        self.visibleChanged.emit()

    def minimize(self) -> None:
        """В панель задач: окно «видимо», но показывается миниатюра."""
        self._state.update(active=False, visibility=QWindow.Visibility.Minimized)
        self.visibilityChanged.emit()

    def to_background(self) -> None:
        """Пользователь ушёл в другое приложение — окно осталось на экране."""
        self._state.update(active=False, visibility=QWindow.Visibility.Windowed)
        self.activeChanged.emit()

    def restore(self) -> None:
        self._state.update(visible=True, active=True,
                           visibility=QWindow.Visibility.Windowed)
        self.visibleChanged.emit()


def counting_trim(calls: list[int]):
    return lambda: bool(calls.append(1)) or True


class TestPowerSaver:
    def test_graphics_released_when_window_hides(self):
        window = FakeWindow()
        PowerSaver(window)

        assert window.persistent == [False, False]

    def test_memory_returned_only_after_hiding(self):
        window = FakeWindow()
        calls: list[int] = []
        saver = PowerSaver(window, trim=counting_trim(calls))

        window.to_tray()
        assert calls == []          # сразу — нет, сцена ещё не освобождена
        saver._release()
        assert calls == [1]

    def test_window_shown_again_cancels_the_return(self):
        """Возврат памяти не должен догнать уже развёрнутое окно.

        Пользователь свернул приложение и тут же развернул: отдать
        рабочий набор в этот момент — значит заставить систему тут же
        читать его обратно.
        """
        window = FakeWindow()
        calls: list[int] = []
        saver = PowerSaver(window, trim=counting_trim(calls))

        window.to_tray()
        window.restore()
        saver._release()

        assert calls == []
        assert not saver._delay.isActive()

    def test_minimized_window_counts_as_hidden(self):
        """Ключевое требование: свёрнутое в панель задач окно не рисуется.

        Windows показывает вместо него миниатюру, а `visible` остаётся
        истинным — по нему одному этот случай не отличить от открытого
        окна, и приложение продолжало анимировать невидимое.
        """
        window = FakeWindow()
        calls: list[int] = []
        saver = PowerSaver(window, trim=counting_trim(calls))

        window.minimize()
        assert saver.pace == PACE_OFFSCREEN
        saver._release()
        assert calls == [1]

    def test_background_window_is_not_offscreen(self):
        """Окно позади другого приложения видно — память отдавать рано."""
        window = FakeWindow()
        calls: list[int] = []
        saver = PowerSaver(window, trim=counting_trim(calls))

        window.to_background()

        assert saver.pace == PACE_BACKGROUND
        assert not saver._delay.isActive()
        saver._release()
        assert calls == []

    def test_pace_is_announced_on_every_change(self):
        window = FakeWindow()
        saver = PowerSaver(window)
        seen: list[str] = []
        saver.paceChanged.connect(seen.append)

        window.to_background()
        window.to_tray()
        window.restore()

        assert seen == [PACE_BACKGROUND, PACE_OFFSCREEN, PACE_ACTIVE]

    def test_same_state_is_not_announced_twice(self):
        window = FakeWindow()
        saver = PowerSaver(window)
        seen: list[str] = []
        saver.paceChanged.connect(seen.append)

        window.to_background()
        window.to_background()

        assert seen == [PACE_BACKGROUND]


class TestVisibleNowIsOneRule:
    """«Видно ли окно» решается в PowerSaver, разметка только читает."""

    def test_the_flag_follows_the_window(self):
        """Ключевое требование: анимации и частота снимков смотрят на одно."""
        window = FakeWindow()
        saver = PowerSaver(window)
        window.restore()
        assert saver.visibleNow

        window.minimize()
        assert not saver.visibleNow, "миниатюра в панели задач — окно не видно"

        window.restore()
        assert saver.visibleNow

        window.to_background()
        assert not saver.visibleNow, "окно позади чужого — двигать в нём нечего"

    def test_the_markup_reads_it_from_here(self):
        """Своего выражения из свойств окна у разметки больше нет."""
        main = (Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"
                / "Main.qml").read_text(encoding="utf-8")
        binding = main[main.index('property: "visibleNow"'):][:300]

        assert "powerSaver.visibleNow" in binding
        assert "window.visibility" not in binding
