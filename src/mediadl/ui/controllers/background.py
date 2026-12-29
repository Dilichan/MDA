"""Долгая работа контроллеров — в пуле потоков, чтобы окно не замирало."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QRunnable

from mediadl.services.background_jobs import LatestJob as LatestJob


class Job(QRunnable):
    """Долгая работа в пуле: окно остаётся живым.

    Результат работа отдаёт сигналом своего контроллера: сигнал сам
    переходит в поток интерфейса.
    """

    def __init__(self, work: Callable[[], None]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._work = work

    def run(self) -> None:
        self._work()
