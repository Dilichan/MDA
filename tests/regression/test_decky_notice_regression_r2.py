"""Исправления финального критика 2: уведомление службы гаснет в панели Decky.

Что видит человек: в Gaming Mode панель MDA раз в секунду спрашивает у
службы снимок `state` и показывает строку `notice.text`, пока она есть
(`linux/decky/src/index.tsx`). Раньше служба отдавала последнее
уведомление всегда: «Ссылка скопирована» часовой давности висело в панели,
пока не придёт следующее. На ПК то же сообщение — всплывающее и гаснет
через `ToastArea.defaultTimeout` (5000 мс).

Где правка: `ui/bridge.LocalApiBridge` (коммит 6e668b2), `NOTICE_SECONDS`.
Мост настоящий, вопрос идёт тем же методом `call("state")`, которым его
задаёт сокет Decky; часы моста — подменённые, чтобы спрашивать в
известные мгновения, а не спать по пять секунд.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, Signal

from mediadl.ui import bridge as bridge_module
from mediadl.ui.bridge import LocalApiBridge
from tests.unit.test_local_api_bridge import Queue, Watch

ROOT = Path(__file__).resolve().parents[2]
TOAST_AREA = ROOT / "src" / "mediadl" / "ui" / "qml" / "components" / "ToastArea.qml"


class NoisyQueue(QObject, Queue):
    """Очередь загрузок со своим сигналом уведомлений, как `QueueController`."""

    notice = Signal(str, str)


class NoisyWatch(QObject, Watch):
    """Совместный просмотр со своим сигналом уведомлений, как `WatchController`."""

    notice = Signal(str, str)


class Clock:
    """Монотонные часы, которые идут только по команде проверки."""

    def __init__(self) -> None:
        self.now = 10_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def panel(qapp, monkeypatch):
    clock = Clock()
    # Только часы моста: остальной `time` модуля (если он есть) прежний.
    monkeypatch.setattr(bridge_module, "time", clock, raising=False)
    queue, watch = NoisyQueue(), NoisyWatch()
    instance = LocalApiBridge({"queue": queue, "watch": watch})  # type: ignore[dict-item]
    yield instance, queue, watch, clock
    instance.close()
    instance.deleteLater()
    QCoreApplication.sendPostedEvents(instance, QEvent.Type.DeferredDelete)
    qapp.processEvents()


def _shown(instance: LocalApiBridge) -> str:
    """Что панель Decky покажет строкой уведомления."""
    state = instance.call("state", {})
    notice = state.get("notice") or {}
    return str(notice.get("text") or "")


def test_service_notice_fades_from_the_decky_panel_like_a_desktop_toast(panel):
    """Ключевое требование: уведомление видно в панели пять секунд и гаснет, как всплывающее на ПК.

    Человек нажал «Скопировать ссылку» — панель показывает «Ссылка
    скопирована». Через 4 с строка ещё на месте, через 6 с её нет. Раньше
    она висела, пока не придёт следующее уведомление.
    """
    instance, _queue, watch, clock = panel

    watch.notice.emit("Ссылка скопирована", "success")
    first = _shown(instance)
    clock.now += 4.0
    later = _shown(instance)
    clock.now += 2.0
    expired = _shown(instance)

    assert first == later == "Ссылка скопирована", (
        f"свежее уведомление не видно в панели: сразу «{first}», через 4 с «{later}»"
    )
    assert expired == "", (
        f"через 6 с после появления панель Decky всё ещё показывает «{expired}» — "
        "на ПК то же сообщение уже погасло"
    )


def test_new_notice_after_an_old_one_faded_is_shown_again(panel):
    """Ключевое требование: новое уведомление показывается, даже если старое уже погасло.

    Загрузка закончилась («Готово»), через минуту — ошибка комнаты. Панель
    обязана показать вторую строку на свои пять секунд; и то же самое
    сообщение, пришедшее снова, — снова, а не считать его старым.
    """
    instance, queue, watch, clock = panel

    queue.notice.emit("Готово", "success")
    clock.now += 60.0
    faded = _shown(instance)
    watch.notice.emit("Сервер комнат недоступен", "error")
    fresh = _shown(instance)
    clock.now += 60.0
    watch.notice.emit("Сервер комнат недоступен", "error")
    repeated = _shown(instance)

    assert faded == "", f"уведомление минутной давности всё ещё в панели: «{faded}»"
    assert fresh == "Сервер комнат недоступен", (
        f"новое уведомление не показано, панель видит «{fresh}»"
    )
    assert repeated == "Сервер комнат недоступен", (
        "то же сообщение, пришедшее снова через минуту, не показано: "
        f"панель видит «{repeated}»"
    )


def test_panel_keeps_a_notice_as_long_as_the_desktop_toast():
    """Ключевое требование: срок в панели — тот же, что у всплывающего сообщения на ПК.

    Разойдутся — одно и то же сообщение в Desktop Mode и в Gaming Mode
    живёт разное время, и человек не поймёт, пропустил он его или нет.
    """
    match = re.search(r"property int defaultTimeout:\s*(\d+)", TOAST_AREA.read_text(encoding="utf-8"))
    assert match, "в ToastArea.qml не найден defaultTimeout"
    desktop_seconds = int(match.group(1)) / 1000
    panel_seconds = getattr(bridge_module, "NOTICE_SECONDS", None)
    assert panel_seconds == desktop_seconds, (
        "панель Decky держит уведомление "
        f"{'вечно' if panel_seconds is None else f'{panel_seconds} с'}, а ПК — {desktop_seconds} с"
    )
