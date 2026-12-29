"""Окно плеера Linux: Qt владеет окном и выводом кадра.

В Plasma Wayland Qt использует XWayland, а libmpv рисует кадр через render API
в OpenGL-поверхность Qt. XWayland сохраняет прозрачность и сквозной ввод,
которые Qt Wayland на этом устройстве не предоставляет.
На Windows остаётся прежний, проверенный Win32-путь player_host.
"""

from __future__ import annotations

import ctypes
import logging
import math
from collections.abc import Callable

from PySide6.QtCore import QEvent, QPointF, QRect, QSize, Qt, QTimer, Signal, SignalInstance
from PySide6.QtGui import (
    QCloseEvent,
    QExposeEvent,
    QGuiApplication,
    QKeyEvent,
    QMouseEvent,
    QMoveEvent,
    QOffscreenSurface,
    QOpenGLContext,
    QResizeEvent,
    QSurface,
    QWheelEvent,
    QWindow,
)

log = logging.getLogger(__name__)

# Подгонка растягиваемого окна: (left, top, right, bottom) и тянутые края.
ResizeFit = Callable[[tuple[int, int, int, int], Qt.Edge], tuple[int, int, int, int]]


class _RenderParam(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("data", ctypes.c_void_p)]


_GetProc = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)
_FrameReady = ctypes.CFUNCTYPE(None, ctypes.c_void_p)


class _OpenGLInit(ctypes.Structure):
    _fields_ = [("get_proc_address", _GetProc), ("get_proc_address_ctx", ctypes.c_void_p)]


class _OpenGLFbo(ctypes.Structure):
    _fields_ = [
        ("fbo", ctypes.c_int), ("w", ctypes.c_int),
        ("h", ctypes.c_int), ("internal_format", ctypes.c_int),
    ]


class _MpvRenderer:
    """Render API mpv; все вызовы кроме уведомления идут с текущим GL-контекстом."""

    def __init__(self, library: ctypes.CDLL, handle: int, redraw: SignalInstance) -> None:
        library.mpv_render_context_create.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
            ctypes.POINTER(_RenderParam),
        ]
        library.mpv_render_context_create.restype = ctypes.c_int
        library.mpv_render_context_set_update_callback.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        library.mpv_render_context_render.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_RenderParam),
        ]
        library.mpv_render_context_render.restype = ctypes.c_int
        library.mpv_render_context_update.argtypes = [ctypes.c_void_p]
        library.mpv_render_context_update.restype = ctypes.c_uint64
        library.mpv_render_context_free.argtypes = [ctypes.c_void_p]
        self._library = library
        self._get_proc = _GetProc(self._resolve_proc)
        self._on_frame = _FrameReady(lambda _data: redraw.emit())
        init = _OpenGLInit(self._get_proc, None)
        api = ctypes.create_string_buffer(b"opengl")
        params = (_RenderParam * 3)(
            _RenderParam(1, ctypes.cast(api, ctypes.c_void_p)),
            _RenderParam(2, ctypes.cast(ctypes.pointer(init), ctypes.c_void_p)),
            _RenderParam(0, None),
        )
        context = ctypes.c_void_p()
        code = library.mpv_render_context_create(
            ctypes.byref(context), handle, params,
        )
        if code < 0 or not context.value:
            raise RuntimeError(f"libmpv не создала OpenGL-вывод (код {code})")
        self._context = context
        library.mpv_render_context_set_update_callback(
            context, ctypes.cast(self._on_frame, ctypes.c_void_p), None,
        )

    @staticmethod
    def _resolve_proc(_ctx: int, name: bytes) -> int | None:
        context = QOpenGLContext.currentContext()
        return context.getProcAddress(name) if context else None

    def draw(self, width: int, height: int) -> None:
        self._library.mpv_render_context_update(self._context)
        fbo = _OpenGLFbo(0, width, height, 0)
        flip = ctypes.c_int(1)
        params = (_RenderParam * 3)(
            _RenderParam(3, ctypes.cast(ctypes.pointer(fbo), ctypes.c_void_p)),
            _RenderParam(4, ctypes.cast(ctypes.pointer(flip), ctypes.c_void_p)),
            _RenderParam(0, None),
        )
        code = self._library.mpv_render_context_render(self._context, params)
        if code < 0:
            raise RuntimeError(f"libmpv не нарисовала кадр (код {code})")

    def close(self) -> None:
        self._library.mpv_render_context_set_update_callback(self._context, None, None)
        self._library.mpv_render_context_free(self._context)


class _X11VideoInput:
    """Убрать область ввода у дочернего окна mpv, сохранив его изображение.

    ``wid`` на X11 создаёт дочернее окно. Без пустой Input Shape оно
    перехватывает мышь поверх Qt-родителя даже при ``input-cursor=no``.
    Отдельное соединение Xlib используется только в потоке окна Qt.
    """

    def __init__(self, parent: int) -> None:
        x11 = ctypes.CDLL("libX11.so.6")
        xext = ctypes.CDLL("libXext.so.6")
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XQueryTree.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.POINTER(ctypes.c_ulong)), ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XQueryTree.restype = ctypes.c_int
        x11.XGrabServer.argtypes = [ctypes.c_void_p]
        x11.XUngrabServer.argtypes = [ctypes.c_void_p]
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XFlush.argtypes = [ctypes.c_void_p]
        xext.XShapeQueryExtension.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ]
        xext.XShapeQueryExtension.restype = ctypes.c_int
        xext.XShapeCombineRectangles.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        display = x11.XOpenDisplay(None)
        if not display:
            raise RuntimeError("X11 display недоступен для окна проигрывателя")
        event_base = ctypes.c_int()
        error_base = ctypes.c_int()
        if not xext.XShapeQueryExtension(display, ctypes.byref(event_base), ctypes.byref(error_base)):
            x11.XCloseDisplay(display)
            raise RuntimeError("X11 Shape недоступен для окна проигрывателя")
        self._x11 = x11
        self._xext = xext
        self._display = display
        self._parent = parent
        self._shaped: set[int] = set()

    def sync(self) -> None:
        root = ctypes.c_ulong()
        parent = ctypes.c_ulong()
        children = ctypes.POINTER(ctypes.c_ulong)()
        count = ctypes.c_uint()
        # libmpv работает через другое X11-соединение. Между QueryTree и
        # Shape дочернее окно может исчезнуть; BadWindow у Xlib по умолчанию
        # завершил бы процесс. Держим сервер лишь на эти две короткие операции.
        self._x11.XGrabServer(self._display)
        try:
            if not self._x11.XQueryTree(
                self._display, self._parent, ctypes.byref(root), ctypes.byref(parent),
                ctypes.byref(children), ctypes.byref(count),
            ):
                return
            try:
                current = {int(children[index]) for index in range(count.value)}
            finally:
                if children:
                    self._x11.XFree(children)
            for child in current - self._shaped:
                # ShapeInput=2, ShapeSet=0: ноль прямоугольников означает
                # отсутствие области ввода. Кадры mpv остаются видимыми.
                self._xext.XShapeCombineRectangles(
                    self._display, child, 2, 0, 0, None, 0, 0, 0,
                )
            if current != self._shaped:
                self._x11.XFlush(self._display)
            self._shaped = current
        finally:
            self._x11.XUngrabServer(self._display)
            self._x11.XFlush(self._display)

    def close(self) -> None:
        self._x11.XCloseDisplay(self._display)


class LinuxOverlayWindow(QWindow):
    """Управляемое окно видео для Wayland render API или X11 wid."""

    userGeometryChanged = Signal()
    geometrySettled = Signal()
    fullScreenAsked = Signal()
    leaveFullScreenAsked = Signal()
    wheelTurned = Signal(int)
    frameReady = Signal()
    renderFailed = Signal(str)

    def __init__(
        self, title: str = "MDA", *, render: bool = False, fit_resize: ResizeFit | None = None,
    ) -> None:
        super().__init__()
        self._render = render
        # С подгонкой окно растягивает себя само: KWin 6 не держит пропорции
        # X11-окна (`X11Window::constrainClientSize` проверяет лишь min/max),
        # и кадр 4:3 оставался с полями. Шаги подгоняет владелец пропорций —
        # тот же расчёт, что и в WM_SIZING на Windows.
        self._fit_resize = fit_resize
        self._resizing: tuple[Qt.Edge, QPointF, QRect] | None = None
        # Последний размер, запрошенный рукой, пока о нём не пришло событие:
        # X11 сообщает его позже, и отпущенная кнопка не должна отбросить
        # это сообщение как чужое.
        self._resize_asked: QRect | None = None
        self._renderer: _MpvRenderer | None = None
        self._gl: QOpenGLContext | None = None
        self._offscreen: QOffscreenSurface | None = None
        if render:
            self.setSurfaceType(QSurface.SurfaceType.OpenGLSurface)
            self.frameReady.connect(self._request_frame, Qt.ConnectionType.QueuedConnection)
        self.setTitle(title)
        self.setFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setMinimumSize(QSize(240, 135))
        self.setGeometry(100, 100, 640, 360)
        self._applying = False
        self._user_gesture = False
        self._click_through = False
        self._requested: tuple[int, int, int, int] | None = (
            self.x(), self.y(), self.width(), self.height(),
        )
        self._input_refresh = QTimer(self)
        self._input_refresh.setSingleShot(True)
        self._input_refresh.timeout.connect(self._refresh_input_region)
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(250)
        self._settle.timeout.connect(self.geometrySettled)
        self._gesture_guard = QTimer(self)
        self._gesture_guard.setSingleShot(True)
        self._gesture_guard.setInterval(5000)
        self._gesture_guard.timeout.connect(self._finish_user_gesture)
        # Native X11 id нужен libmpv до её инициализации; create() не
        # показывает окно и не вызывает краткой вспышки поверх игры.
        self.create()
        self._video_input = (
            _X11VideoInput(int(self.winId())) if not render and QGuiApplication.platformName() == "xcb"
            else None
        )

    def attach_player(self, library: ctypes.CDLL, handle: int) -> None:
        if not self._render:
            return
        context = QOpenGLContext(self)
        if not context.create():
            raise RuntimeError("Qt не создал OpenGL-контекст проигрывателя")
        offscreen = QOffscreenSurface()
        offscreen.setFormat(context.format())
        offscreen.create()
        if not offscreen.isValid() or not context.makeCurrent(offscreen):
            raise RuntimeError("Qt не активировал OpenGL-контекст проигрывателя")
        try:
            self._renderer = _MpvRenderer(library, handle, self.frameReady)
        finally:
            context.doneCurrent()
        self._gl = context
        self._offscreen = offscreen

    def detach_player(self) -> None:
        if self._renderer is None or self._gl is None or self._offscreen is None:
            return
        if not self._gl.makeCurrent(self._offscreen):
            log.error("Не удалось активировать OpenGL при закрытии проигрывателя")
            return
        try:
            self._renderer.close()
            self._renderer = None
        finally:
            self._gl.doneCurrent()

    def _request_frame(self) -> None:
        if self.isExposed():
            self.requestUpdate()

    def _draw(self) -> None:
        if self._renderer is None or self._gl is None or not self.isExposed():
            return
        if not self._gl.makeCurrent(self):
            self.renderFailed.emit("Qt не активировал окно проигрывателя")
            return
        try:
            scale = self.devicePixelRatio()
            self._renderer.draw(
                max(1, round(self.width() * scale)),
                max(1, round(self.height() * scale)),
            )
            self._gl.swapBuffers(self)
        except RuntimeError as exc:
            self.renderFailed.emit(str(exc))
        finally:
            self._gl.doneCurrent()

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.UpdateRequest and self._render:
            self._draw()
            return True
        if event.type() == QEvent.Type.Leave:
            self.unsetCursor()
        return super().event(event)

    def exposeEvent(self, event: QExposeEvent) -> None:
        super().exposeEvent(event)
        self._request_frame()

    def sync_video_input(self) -> None:
        if self._video_input is not None:
            self._video_input.sync()

    def shutdown(self) -> None:
        self._input_refresh.stop()
        self.detach_player()
        if self._video_input is not None:
            self._video_input.close()
            self._video_input = None
        self.destroy()

    def set_requested_geometry(self, x: int, y: int, width: int, height: int) -> None:
        # X11 доставляет move/resize позже setGeometry, когда _applying уже
        # снят. Сверяем событие с целью, чтобы не считать его жестом мыши.
        self._requested = (x, y, width, height)
        self._applying = True
        try:
            rect = QRect(x, y, width, height)
            full_screen = any(
                rect == screen.geometry() for screen in QGuiApplication.screens()
            )
            if full_screen:
                # KWin в Wayland-сеансе не разворачивает XWayland Tool-окно:
                # оставляет панель и ограничивает высоту рабочей областью.
                # Смена типа на Window сохраняет тот же native id и GL-вывод.
                if self.type() != Qt.WindowType.Window:
                    self.setFlags(
                        (self.flags() & ~Qt.WindowType.WindowType_Mask)
                        | Qt.WindowType.Window
                    )
                self.setGeometry(rect)
                if not self.windowState() & Qt.WindowState.WindowFullScreen:
                    self.setWindowState(Qt.WindowState.WindowFullScreen)
            else:
                if self.windowState() & Qt.WindowState.WindowFullScreen:
                    self.setWindowState(Qt.WindowState.WindowNoState)
                if self.type() != Qt.WindowType.Tool:
                    self.setFlags(
                        (self.flags() & ~Qt.WindowType.WindowType_Mask)
                        | Qt.WindowType.Tool
                    )
                self.setGeometry(rect)
        finally:
            self._applying = False

    def set_click_through(self, enabled: bool) -> None:
        self._click_through = enabled
        self._input_refresh.stop()
        self.setFlag(Qt.WindowType.WindowTransparentForInput, enabled)
        if not enabled and QGuiApplication.platformName() == "xcb":
            self._input_refresh.start(0)

    def _refresh_input_region(self) -> None:
        if self._click_through or QGuiApplication.platformName() != "xcb":
            return
        # Qt/Xcb оставляет Input Shape прежнего размера после перехода
        # Tool -> Window/fullscreen в KWin. Повторная установка флага после
        # resizeEvent создаёт область ввода по фактическому размеру окна.
        self.setFlag(Qt.WindowType.WindowTransparentForInput, True)
        self.setFlag(Qt.WindowType.WindowTransparentForInput, False)

    def set_alpha(self, opacity: float) -> None:
        self.setOpacity(max(0.0, min(1.0, opacity)))

    def _geometry_changed(self) -> None:
        if (
            self._applying or not self._user_gesture
            or self.geometry().getRect() == self._requested
        ):
            return
        self._requested = None
        # Намерение человека обновляется сразу. Таймер лишь собирает
        # несколько событий перетаскивания в одну запись настроек.
        self.userGeometryChanged.emit()
        self._settle.start()
        self._gesture_guard.start()
        if self._resize_asked is not None and self.geometry() == self._resize_asked:
            # Пришло событие о последнем запрошенном размере.
            self._resize_asked = None
            if self._resizing is None:
                self._finish_user_gesture()

    def _finish_user_gesture(self) -> None:
        self._user_gesture = False
        if self._resizing is None:
            self._resize_asked = None

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._end_resize()
        super().mouseReleaseEvent(event)

    def _end_resize(self) -> None:
        """Закончить жест; размер, ещё не подтверждённый X11, — дождаться.

        Касание отпускают сразу после последнего рывка, а KWin отвечает на
        запрос размера позже. Снятый сразу жест отбрасывал этот ответ как
        чужой: окно оставалось большим, а приложение помнило прежний
        размер и при следующем ролике возвращало его. Ответ не пришёл —
        жест снимет сторож.
        """
        self._resizing = None
        if self._resize_asked is None:
            self._finish_user_gesture()

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        self._geometry_changed()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._geometry_changed()
        if not self._click_through and QGuiApplication.platformName() == "xcb":
            self._input_refresh.start(0)
        if self._render:
            self._request_frame()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        edge = self._resize_edge(event.position().x(), event.position().y())
        full_screen = bool(self.windowState() & Qt.WindowState.WindowFullScreen)
        if edge and self._fit_resize is not None and not full_screen:
            # Пока кнопка нажата, указатель принадлежит этому окну и за его
            # краем (неявный захват X11, его держит и XWayland).
            self._resizing = (edge, event.globalPosition(), self.geometry())
            self._user_gesture = True
        elif edge:
            self._user_gesture = bool(self.startSystemResize(edge))
        else:
            self._user_gesture = bool(self.startSystemMove())
        if self._user_gesture:
            self._gesture_guard.start()
        event.accept()

    def _resize_edge(self, x: float, y: float) -> Qt.Edge:
        edge = Qt.Edge(0)
        if x <= 14:
            edge |= Qt.Edge.LeftEdge
        elif x >= self.width() - 14:
            edge |= Qt.Edge.RightEdge
        if y <= 14:
            edge |= Qt.Edge.TopEdge
        elif y >= self.height() - 14:
            edge |= Qt.Edge.BottomEdge
        return edge

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._resizing is not None and self._fit_resize is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._resize_to(event.globalPosition())
                event.accept()
                return
            # Отпускание ушло мимо окна: жест закончен.
            self._end_resize()
        edge = self._resize_edge(event.position().x(), event.position().y())
        if edge in {Qt.Edge.LeftEdge, Qt.Edge.RightEdge}:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edge in {Qt.Edge.TopEdge, Qt.Edge.BottomEdge}:
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        elif edge in {
            Qt.Edge.LeftEdge | Qt.Edge.TopEdge,
            Qt.Edge.RightEdge | Qt.Edge.BottomEdge,
        }:
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edge:
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def _resize_to(self, pointer: QPointF) -> None:
        assert self._resizing is not None and self._fit_resize is not None
        edge, start, origin = self._resizing
        dx = round(pointer.x() - start.x())
        dy = round(pointer.y() - start.y())
        left, top = origin.x(), origin.y()
        right, bottom = left + origin.width(), top + origin.height()
        least = self.minimumSize()
        if edge & Qt.Edge.LeftEdge:
            left = min(left + dx, right - least.width())
        if edge & Qt.Edge.RightEdge:
            right = max(right + dx, left + least.width())
        if edge & Qt.Edge.TopEdge:
            top = min(top + dy, bottom - least.height())
        if edge & Qt.Edge.BottomEdge:
            bottom = max(bottom + dy, top + least.height())
        left, top, right, bottom = self._fit_resize((left, top, right, bottom), edge)
        width, height = max(1, right - left), max(1, bottom - top)
        # Подгонка по формату могла увести другую сторону ниже минимума:
        # 4:3 у нижнего края — 180×135. Приложение такое окно всё равно
        # подняло бы до минимума, и вокруг кадра снова остались бы поля.
        # Растим обе стороны в одной пропорции от закреплённых сторон.
        scale = max(least.width() / width, least.height() / height, 1.0)
        if scale > 1.0:
            width = math.ceil(width * scale)
            height = math.ceil(height * scale)
            if edge & Qt.Edge.LeftEdge:
                left = right - width
            if edge & Qt.Edge.TopEdge:
                top = bottom - height
        # Рука может замереть дольше сторожа жеста, не отпуская края.
        self._user_gesture = True
        self._gesture_guard.start()
        asked = QRect(left, top, width, height)
        # `geometry()` Qt меняет сразу, а событие о размере приходит позже —
        # ждём именно его. Тот же размер события не даст.
        if asked != self.geometry():
            self._resize_asked = asked
            self.setGeometry(asked)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.fullScreenAsked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta:
            self.wheelTurned.emit(1 if delta > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # Steam Input часто переводит B в Back/Backspace, а клавиатура — Esc.
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Back, Qt.Key.Key_Backspace):
            self.leaveFullScreenAsked.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        # Alt+F4 не должен уничтожить wid под работающей libmpv.
        event.ignore()
