"""Synthetic resize hit zones and cursor feedback, without a live display."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from mediadl.watch.linux_window import LinuxOverlayWindow

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


class _WindowSize:
    def width(self):
        return 320

    def height(self):
        return 180


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        ((0, 90), "LeftEdge"),
        ((319, 90), "RightEdge"),
        ((160, 0), "TopEdge"),
        ((160, 179), "BottomEdge"),
        ((0, 0), "LeftEdge|TopEdge"),
        ((319, 0), "RightEdge|TopEdge"),
        ((160, 90), ""),
    ],
)
def test_resize_hit_zone(position, expected):
    from PySide6.QtCore import Qt

    edge = LinuxOverlayWindow._resize_edge(_WindowSize(), *position)
    flags = [name for name in ("LeftEdge", "RightEdge", "TopEdge", "BottomEdge")
             if edge & getattr(Qt.Edge, name)]
    assert "|".join(flags) == expected


def test_cursor_tracks_resize_edges_in_hidden_offscreen_window():
    code = """
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent
from mediadl.watch.linux_window import LinuxOverlayWindow

app = QGuiApplication([])
window = LinuxOverlayWindow()
window.set_requested_geometry(100, 100, 320, 180)
for (x, y), expected in [
    ((0, 90), Qt.CursorShape.SizeHorCursor),
    ((319, 90), Qt.CursorShape.SizeHorCursor),
    ((160, 0), Qt.CursorShape.SizeVerCursor),
    ((160, 179), Qt.CursorShape.SizeVerCursor),
    ((0, 0), Qt.CursorShape.SizeFDiagCursor),
    ((319, 179), Qt.CursorShape.SizeFDiagCursor),
    ((319, 0), Qt.CursorShape.SizeBDiagCursor),
    ((160, 90), Qt.CursorShape.ArrowCursor),
]:
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(x, y),
                        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier)
    window.mouseMoveEvent(event)
    assert window.cursor().shape() == expected, (x, y, expected)
window.shutdown()
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)


def test_press_on_each_edge_requests_resize_instead_of_move():
    """A 14 px side zone must remain resizable while the video owns the window."""
    code = """
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QGuiApplication, QMouseEvent
from mediadl.watch.linux_window import LinuxOverlayWindow

app = QGuiApplication([])
window = LinuxOverlayWindow()
window.set_requested_geometry(100, 100, 320, 180)
requests = []
window.startSystemResize = lambda edge: requests.append(("resize", edge)) or True
window.startSystemMove = lambda: requests.append(("move", None)) or True
for (x, y), edge in [
    ((10, 90), Qt.Edge.LeftEdge),
    ((309, 90), Qt.Edge.RightEdge),
    ((160, 10), Qt.Edge.TopEdge),
    ((160, 169), Qt.Edge.BottomEdge),
    ((160, 90), None),
]:
    event = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(x, y),
                        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier)
    window.mousePressEvent(event)
    assert requests.pop(0) == (("resize", edge) if edge else ("move", None)), (x, y)
    assert event.isAccepted(), (x, y)
window.shutdown()
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
