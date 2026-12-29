"""Память свёрнутого в трей приложения под Linux возвращается системе.

``services/power.release_working_set`` зовут, когда окно ушло с экрана. Под
Windows она отдаёт системе рабочий набор, под Linux — свободные страницы
кучи glibc через ``malloc_trim(0)``. Без этого приложение, которое висит в
трее часами, держит за собой всё, что когда-то занимало окно.

Договор ``ctypes``, который повторяют заглушки: ``ctypes.CDLL(имя)`` бросает
``OSError``, если библиотеки нет, а обращение к отсутствующему символу —
``AttributeError``. Функция библиотеки зовётся с аргументами и возвращает
целое; ``argtypes`` и ``restype`` задаются атрибутами.
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any

import pytest

from mediadl.services import power

ON_LINUX = sys.platform.startswith("linux")


class _Function:
    """Функция библиотеки ``ctypes``: помнит вызовы, отвечает целым."""

    def __init__(self, answer: int) -> None:
        self.answer = answer
        self.calls: list[tuple[Any, ...]] = []
        self.argtypes: list[Any] | None = None
        self.restype: Any = ctypes.c_int

    def __call__(self, *args: Any) -> int:
        self.calls.append(args)
        return self.answer


class _Library:
    """Загруженная библиотека: известные символы есть, прочих — ``AttributeError``."""

    def __init__(self, symbols: dict[str, _Function]) -> None:
        self._symbols = symbols

    def __getattr__(self, name: str) -> _Function:
        try:
            return self._symbols[name]
        except KeyError:
            raise AttributeError(f"undefined symbol: {name}") from None


class _Loader:
    """Подмена ``ctypes.CDLL``: какие библиотеки есть на «этой машине»."""

    def __init__(self, libraries: dict[str, _Library]) -> None:
        self._libraries = libraries
        self.loaded: list[str] = []

    def __call__(self, name: str, *_args: Any, **_kwargs: Any) -> _Library:
        self.loaded.append(name)
        try:
            return self._libraries[name]
        except KeyError:
            raise OSError(f"{name}: cannot open shared object file: No such file") from None


@pytest.fixture
def as_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")


def _glibc(monkeypatch: pytest.MonkeyPatch, answer: int) -> tuple[_Loader, _Function]:
    trim = _Function(answer)
    loader = _Loader({"libc.so.6": _Library({"malloc_trim": trim})})
    monkeypatch.setattr(ctypes, "CDLL", loader)
    return loader, trim


class TestLinuxAsksGlibc:
    """Под Linux память отдаёт ``malloc_trim`` из glibc."""

    @pytest.mark.usefixtures("as_linux")
    def test_malloc_trim_is_called_with_zero(self, monkeypatch):
        """Ключевое требование: под Linux свободная куча отдаётся системе.

        Ноль — «оставить в куче ничего сверх необходимого». Тип аргумента
        задаётся явно: без ``argtypes`` ctypes передал бы int, а функция
        ждёт ``size_t``.
        """
        loader, trim = _glibc(monkeypatch, answer=1)

        released = power.release_working_set()

        assert loader.loaded == ["libc.so.6"], f"загружали: {loader.loaded}"
        assert trim.calls == [(0,)], f"malloc_trim звали так: {trim.calls}"
        assert trim.argtypes == [ctypes.c_size_t], f"argtypes: {trim.argtypes}"
        assert released is True, f"ответ 1 должен стать True, а не {released!r}"

    @pytest.mark.usefixtures("as_linux")
    def test_nothing_to_give_is_false(self, monkeypatch):
        """Ответ glibc «отдавать нечего» (0) — это ``False``, а не 0."""
        _loader, trim = _glibc(monkeypatch, answer=0)

        released = power.release_working_set()

        assert trim.calls == [(0,)], "malloc_trim не звался"
        assert released is False, f"ответ 0 должен стать False, а не {released!r}"

    @pytest.mark.usefixtures("as_linux")
    def test_no_glibc_is_a_quiet_false(self, monkeypatch):
        """Ключевое требование: без glibc (musl) — ``False`` без исключения.

        Свернуть окно в трей на такой системе обязано получиться: исключение
        из таймера свёртки ушло бы мимо интерфейса прямо в журнал ошибок.
        """
        loader = _Loader({})
        monkeypatch.setattr(ctypes, "CDLL", loader)

        assert power.release_working_set() is False
        assert loader.loaded == ["libc.so.6"], "библиотеку даже не пробовали загрузить"

    @pytest.mark.usefixtures("as_linux")
    def test_libc_without_the_symbol_is_a_quiet_false(self, monkeypatch):
        """libc есть, а ``malloc_trim`` в ней нет — тоже ``False`` без исключения."""
        loader = _Loader({"libc.so.6": _Library({})})
        monkeypatch.setattr(ctypes, "CDLL", loader)

        assert power.release_working_set() is False
        assert loader.loaded == ["libc.so.6"]


def test_windows_never_reaches_the_linux_branch(monkeypatch):
    """Под Windows работает своя ветка, glibc не ищется вовсе.

    Рабочий набор Windows подменён: настоящий вызов ``SetProcessWorkingSetSize``
    на Linux невозможен, а на Windows проверке не нужен.
    """
    monkeypatch.setattr(sys, "platform", "win32")
    loader = _Loader({"libc.so.6": _Library({"malloc_trim": _Function(1)})})
    monkeypatch.setattr(ctypes, "CDLL", loader)
    windows_calls: list[int] = []

    def trim_working_set() -> bool:
        windows_calls.append(1)
        return True

    monkeypatch.setattr(power, "_trim_working_set", trim_working_set)

    assert power.release_working_set() is True
    assert windows_calls == [1], "ветка Windows не позвалась"
    assert loader.loaded == [], f"под Windows искали Linux-библиотеку: {loader.loaded}"


def test_other_systems_answer_false(monkeypatch):
    """Ни Windows, ни Linux (например, macOS): честное «не умею», ничего не зовётся."""
    monkeypatch.setattr(sys, "platform", "darwin")
    loader = _Loader({"libc.so.6": _Library({"malloc_trim": _Function(1)})})
    monkeypatch.setattr(ctypes, "CDLL", loader)

    assert power.release_working_set() is False
    assert loader.loaded == []


@pytest.mark.skipif(not ON_LINUX, reason="настоящая glibc есть только под Linux")
def test_real_glibc_gives_freed_heap_back(monkeypatch):
    """Ключевое требование: настоящий ``malloc_trim`` зовётся и отдаёт освобождённое.

    Сто мегабайт мелких блоков берутся из кучи glibc и освобождаются; после
    этого ей точно есть что вернуть, и ответ — ``True``. Загрузка libc
    подсматривается, но идёт к настоящей ``ctypes.CDLL``.
    """
    real_cdll = ctypes.CDLL
    try:
        real_cdll("libc.so.6").malloc_trim  # noqa: B018 — есть ли символ у этой libc
    except (OSError, AttributeError):
        pytest.skip("libc этой системы не glibc: malloc_trim нет")

    loaded: list[str] = []

    def spying_cdll(name: str, *args: Any, **kwargs: Any) -> Any:
        loaded.append(name)
        return real_cdll(name, *args, **kwargs)

    monkeypatch.setattr(ctypes, "CDLL", spying_cdll)
    blocks = [bytearray(1000) for _ in range(100_000)]
    del blocks

    released = power.release_working_set()

    assert loaded == ["libc.so.6"], f"glibc не спрашивали: {loaded}"
    assert released is True, "после освобождения ста мегабайт отдавать было нечего?"
