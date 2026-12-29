"""Буфер обмена: одна дверь на всё приложение.

Мониторинг обращался к буферу осторожно: проверял живое приложение и ловил
`RuntimeError` от снесённого объекта. Три контроллера звали Qt напрямую и
без единой проверки — и «Ссылка скопирована» показывалась бы там, где
копировать оказалось некуда.
"""

from __future__ import annotations

import pytest

from mediadl.services import clipboard


class Broken:
    """Буфер, чей объект C++ уже снесён. Так ведёт себя Qt при закрытии."""

    def text(self) -> str:
        raise RuntimeError("wrapped C/C++ object of type QClipboard has been deleted")

    def setText(self, value: str) -> None:
        raise RuntimeError("wrapped C/C++ object of type QClipboard has been deleted")


class Working:
    def __init__(self) -> None:
        self.stored = ""

    def text(self) -> str:
        return self.stored

    def setText(self, value: str) -> None:
        self.stored = value


def fake_qt(monkeypatch, *, app: object | None, board: object | None) -> None:
    class FakeApplication:
        @staticmethod
        def instance() -> object | None:
            return app

        @staticmethod
        def clipboard() -> object | None:
            return board

    monkeypatch.setattr(clipboard, "QGuiApplication", FakeApplication)


class TestWhenThereIsNoClipboard:
    """Буфера может не быть — и это не повод падать и не повод врать."""

    def test_writing_admits_it_did_not_work(self, monkeypatch):
        fake_qt(monkeypatch, app=object(), board=None)

        assert clipboard.set_text("https://youtu.be/abc") is False

    def test_writing_without_an_application_does_not_reach_qt(self, monkeypatch):
        """До создания QGuiApplication обращение к буферу роняет Qt."""
        fake_qt(monkeypatch, app=None, board=Working())

        assert clipboard.set_text("https://youtu.be/abc") is False

    def test_reading_gives_an_empty_string(self, monkeypatch):
        fake_qt(monkeypatch, app=object(), board=None)

        assert clipboard.current_text() == ""


class TestWhenTheClipboardIsAlreadyGone:
    """Приложение закрывают — объект снесён, а вызов ещё в очереди."""

    def test_writing_answers_no_instead_of_raising(self, monkeypatch):
        fake_qt(monkeypatch, app=object(), board=Broken())

        assert clipboard.set_text("https://youtu.be/abc") is False

    def test_reading_answers_empty_instead_of_raising(self, monkeypatch):
        fake_qt(monkeypatch, app=object(), board=Broken())

        assert clipboard.current_text() == ""


class TestWhenEverythingIsFine:
    def test_the_text_gets_there_and_comes_back(self, monkeypatch):
        board = Working()
        fake_qt(monkeypatch, app=object(), board=board)

        assert clipboard.set_text("https://youtu.be/abc") is True
        assert board.stored == "https://youtu.be/abc"
        assert clipboard.current_text() == "https://youtu.be/abc"


@pytest.mark.parametrize("value", ["", "   ", "ссылка"])
def test_reading_never_returns_none(monkeypatch, value):
    """QML ждёт строку: `null` в поле ввода превращается в «null»."""
    board = Working()
    board.stored = value
    fake_qt(monkeypatch, app=object(), board=board)

    assert isinstance(clipboard.current_text(), str)
