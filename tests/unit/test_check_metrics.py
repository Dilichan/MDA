"""Метрики стендов читаются и после того, как поработало приложение.

Типы аргументов у ctypes живут на объекте функции, а `ctypes.windll.kernel32`
отдаёт один объект на весь процесс. Приложение задаёт GetProcessTimes свои
типы (`utils/processes.age_ms`, возраст процесса для журнала), и стенд
расхода в покое после запуска приложения падал на первом же замере:
ArgumentError вместо числа. Стенд ручной, и сломан он был две недели —
заметили, только когда запустили.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="метрики через Win32")


def test_cpu_time_is_read_after_the_app_asked_its_age():
    """Ключевое требование: приложение не ломает стенду его замеры."""
    from checks import metrics

    from mediadl.utils import processes

    # Порядок как в стенде: модуль метрик загружен, потом поднимается
    # приложение и спрашивает возраст процесса, потом идёт замер.
    assert processes.age_ms() > 0
    assert metrics.cpu_seconds() > 0
