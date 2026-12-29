"""Метрики процесса для замеров: время ЦП, память, потоки, дескрипторы.

Одним модулем на все стенды и обе платформы — через psutil. Прежний
Win32 ctypes работал только на Windows. Величины те же по смыслу:

* время ЦП — пользовательское и системное время самого процесса, без
  детей (Windows: GetProcessTimes, Linux: utime/stime из /proc);
* память — рабочий набор (Windows: WorkingSetSize, Linux: RSS);
* потоки — потоки этого процесса;
* дескрипторы — Windows: открытые описатели ядра (GetProcessHandleCount),
  Linux: открытые файловые дескрипторы. Абсолютные числа платформ не
  сравниваются: стенды меряют рост от круга к кругу.

Не стенд: у него нет BUILD_CHECK, и registry знает об этом.
"""

from __future__ import annotations

import os

import psutil

_PROCESS = psutil.Process()


def cpu_seconds() -> float:
    """Машинное время процесса — пользовательское и системное."""
    measured = _PROCESS.cpu_times()
    return measured.user + measured.system


def working_set_mb() -> float:
    return _PROCESS.memory_info().rss / 1048576


def thread_count() -> int:
    return _PROCESS.num_threads()


def handle_count() -> int:
    """Открытых описателей (Windows) или файловых дескрипторов (Linux)."""
    return _PROCESS.num_handles() if os.name == "nt" else _PROCESS.num_fds()
