"""Потоки Qt без следов: задачи пула и объекты чужих потоков.

Задача ``QThreadPool`` в MDA создаётся с ``setAutoDelete(True)``. PySide 6
делает пул Python-родителем задачи при ``start()`` (typesystem
``QThreadPool.start``: ``<parent index="this" action="add"/>``), и связь
снимается, только когда Qt удаляет задачу. С ``setAutoDelete(False)`` пул
держал каждую запущенную задачу вместе со всем, на что она ссылается, до
своего разрушения: круг «локальная загрузка и отмена» оставлял
``FragmentedMedia``, сокет, потоки и 15 описателей Semaphore. Пока работа
идёт, ссылку держит владелец. Ещё не начатую задачу снимает
:func:`take_queued`.

Поток, запущенный не Python, а Qt (``QThreadPool``) или libmpv, получает
``threading._DummyThread`` при первом ``threading.current_thread()``. Его
зовут сам код, ``logging`` (поле ``threadName`` каждой записи) и
``Thread.join()``. CPython до 3.13 не удаляет такой объект никогда: конец
чужого потока он не видит. На Windows номера потоков не повторяются, и
каждый новый поток пула навсегда оставлял объект с блокировкой — описатель
Semaphore, +15 за круг «локальная загрузка и отмена». На Linux номер
переиспользуется, и новый поток получал объект прежнего с чужим
``native_id``.

CPython 3.13 исправил это (gh-114423, PR GH-114424): помощник в
thread-local исчезает вместе с состоянием потока и убирает его запись из
``threading._active``. Здесь тот же механизм для 3.12. На 3.13 и новее
модуль ничего не делает; когда минимальной станет 3.13, его можно удалить.
"""

from __future__ import annotations

import sys
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PySide6.QtCore import QRunnable, QThreadPool


def take_queued(pool: QThreadPool, task: QRunnable) -> bool:
    """Снять с пула ещё не начатую задачу; ``False`` — она идёт или прошла.

    Завершённую задачу Qt уже удалил, и PySide отказывает на её обёртке —
    это «не снята». Qt сравнивает задачи в очереди только по указателю,
    поэтому удаление в потоке пула между проверкой и вызовом безопасно.
    Снятую задачу Qt больше не удалит, а PySide держит её ребёнком пула:
    её C++ часть удаляется здесь, Python-атрибуты остаются доступны.
    """
    # Не на уровне модуля: ``import mediadl`` ставит исправление потоков
    # ниже и не должен тянуть Qt в процессы и сценарии без него.
    import shiboken6

    if not shiboken6.isValid(task):
        return False
    try:
        taken = pool.tryTake(task)
    except RuntimeError:
        return False
    if taken:
        shiboken6.delete(task)
    return taken

# Признак установки живёт на самом классе, а не в модуле: повторное
# исполнение модуля (reload, вторая копия под другим именем) иначе обернуло
# бы конструктор дважды. Второй помощник вытеснил бы первого из того же
# thread-local, и тот убрал бы из ``threading._active`` объект живого потока.
_MARKER = "_mda_removed_when_thread_dies"


def _install() -> None:
    module: Any = threading
    dummy_class = module._DummyThread
    if sys.version_info >= (3, 13) or getattr(dummy_class, _MARKER, False):
        return
    # Внутренние имена CPython 3.12; их же использует исправление 3.13.
    # Ссылки берутся сразу: при завершении интерпретатора глобальные имена
    # модуля threading уже могут быть очищены, а ``__del__`` ещё вызовется.
    active: dict[Any, threading.Thread] = module._active
    lock = module._active_limbo_lock
    # Помощник живёт только здесь: состояние чужого потока уничтожается, его
    # thread-local очищается, и помощник удаляется. Любая другая ссылка на
    # помощника держала бы объект потока вечно — как без исправления.
    thread_local_info = threading.local()

    class _DeleteDummyThreadOnDel:
        __slots__ = ("_dummy_thread", "_tident")

        def __init__(self, dummy_thread: threading.Thread) -> None:
            self._dummy_thread = dummy_thread
            self._tident = dummy_thread.ident
            thread_local_info._track_dummy_thread_ref = self

        def __del__(self) -> None:
            with lock:
                # Номер мог уже достаться новому потоку со своим объектом.
                if active.get(self._tident) is self._dummy_thread:
                    active.pop(self._tident, None)

    original_init = dummy_class.__init__

    def init_tracked(self: threading.Thread) -> None:
        original_init(self)
        _DeleteDummyThreadOnDel(self)

    dummy_class.__init__ = init_tracked
    setattr(dummy_class, _MARKER, True)


_install()
