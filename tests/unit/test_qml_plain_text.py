"""Пользовательские строки в QML никогда не становятся HTML или сетевым ресурсом."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from mediadl.utils.paths import qml_root

TIMEOUT_SEC = 60
TEXT_OPEN = re.compile(r"^\s*(?:contentItem:\s*)?Text\s*\{\s*$")
TEXT_EDIT_OPEN = re.compile(r"^\s*(?:TextArea|TextEdit)\s*\{\s*$")
QUOTED_OR_COMMENT = re.compile(
    r'''//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`''', re.DOTALL)


def _qml_code(text):
    return QUOTED_OR_COMMENT.sub(lambda match: "".join(
        "\n" if char == "\n" else " " for char in match.group()), text)


def _has_own_plain_text(lines, index, enum):
    depth = 0
    property_line = re.compile(r"^\s*textFormat\s*:\s*" + enum + r"\.PlainText\b")
    for line in lines[index:]:
        if depth == 1 and property_line.match(line):
            return True
        depth += line.count("{") - line.count("}")
        if depth <= 0:
            return False
    return False


@pytest.mark.parametrize(("text", "expected"), [
    ("Text {\n" + "    objectName: 'a'\n" * 8 + "    textFormat: Text.PlainText\n}", True),
    ("Text {\n    text: 'textFormat: Text.PlainText }'\n}", False),
    ("Text {\n    // textFormat: Text.PlainText\n}", False),
    ("Text {\n    Text {\n        textFormat: Text.PlainText\n    }\n}", False),
    ("Text {\n    text: '}'\n    textFormat: Text.PlainText\n}", True),
    ("Text {\n    textFormat: Text.AutoText\n    Text {\n        textFormat: Text.PlainText\n    }\n}", False),
])
def test_scope_scanner_does_not_borrow_a_nested_or_quoted_format(text, expected):
    assert _has_own_plain_text(_qml_code(text).splitlines(), 0, "Text") is expected


def test_every_qml_text_explicitly_uses_plain_text():
    """Default AutoText распознаёт ``<img src=...>`` и делает сетевой запрос."""
    missing: list[str] = []
    forbidden: list[str] = []

    looked_at = 0
    for path in sorted(qml_root().rglob("*.qml")):
        looked_at += 1
        lines = _qml_code(path.read_text(encoding="utf-8")).splitlines()
        for index, line in enumerate(lines):
            if not TEXT_OPEN.match(line):
                if not TEXT_EDIT_OPEN.match(line):
                    continue
                if not _has_own_plain_text(lines, index, "TextEdit"):
                    missing.append(f"{path.relative_to(qml_root())}:{index + 1}")
                continue
            if not _has_own_plain_text(lines, index, "Text"):
                missing.append(f"{path.relative_to(qml_root())}:{index + 1}")
        text = "\n".join(lines)
        if re.search(
            r"textFormat:\s*(?:Text|TextEdit)\."
            r"(?:AutoText|RichText|StyledText|MarkdownText)",
            text,
        ):
            forbidden.append(str(path.relative_to(qml_root())))

    # Обход, не нашедший ни одного файла, «нарушений» тоже не найдёт.
    assert looked_at >= 30, f"обойдено файлов разметки: {looked_at}"
    assert not missing, "Text без явного PlainText: " + ", ".join(missing)
    assert not forbidden, "Rich/AutoText запрещён: " + ", ".join(forbidden)


def test_remote_markup_stays_literal_in_the_real_toast_component():
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_qml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def _runtime_check() -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QUrl, Signal
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import (
        QQmlComponent,
        QQmlEngine,
        QQmlExpression,
        qmlRegisterSingletonInstance,
    )
    from PySide6.QtQuick import QQuickItem, QQuickWindow
    from PySide6.QtTest import QTest

    from mediadl.config.theme import load_pack

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source)
    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    markup = "<img src='https://attacker.invalid/track'> <b>Чужое имя</b>"
    harness = f"""
        import QtQuick
        import QtQuick.Controls.Basic
        import "components"

        ApplicationWindow {{
            width: 520
            height: 260
            visible: true

            ToastArea {{
                id: toasts
                anchors.fill: parent
            }}

            Component.onCompleted: toasts.show({markup!r}, "info", 0)
        }}
    """
    component = QQmlComponent(engine)
    component.setData(
        harness.encode("utf-8"),
        QUrl.fromLocalFile(str(qml_root() / "PlainTextHarness.qml")),
    )
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if errors or window is None:
        print("\n".join(errors) or "Тестовое окно не создалось")
        return 1
    application.processEvents()
    QTest.qWait(100)
    application.processEvents()

    def visual_children(item: QQuickItem):
        for child in item.childItems():
            yield child
            yield from visual_children(child)

    visual = list(visual_children(window.contentItem())) if isinstance(window, QQuickWindow) else []
    message = next((child for child in visual if child.property("text") == markup), None)
    if message is None:
        print("Toast потерял исходную строку с разметкой")
        print([child.property("text") for child in visual if child.property("text") is not None])
        return 1
    plain, undefined = QQmlExpression(
        engine.rootContext(), message, "textFormat === 0"
    ).evaluate()
    if undefined or plain is not True:
        print(f"Toast интерпретирует разметку: plain={plain}, undefined={undefined}")
        return 1

    window.close()
    del window, engine, application, theme_source
    return 0


if __name__ == "__main__":
    sys.exit(_runtime_check())
