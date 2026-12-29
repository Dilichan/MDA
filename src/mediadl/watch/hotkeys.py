"""Глобальные горячие клавиши.

Оверлей смотрят во время игры: мышь занята, а окно вдобавок прозрачно для
кликов. Значит, пауза, громкость и переключение режима должны работать,
когда активна игра, а не приложение. Обычные ``Shortcut`` из QML для этого
не годятся — они срабатывают только в своём окне.

Сочетание регистрируется в системе через ``RegisterHotKey``, а нажатие
приходит сообщением ``WM_HOTKEY``, которое перехватывает фильтр событий Qt.

Разбор строки вида ``Ctrl+Alt+Space`` вынесен в чистую функцию: она
покрыта тестами и не требует ни Windows, ни окна.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal

log = logging.getLogger(__name__)

_IS_WINDOWS = sys.platform == "win32"


def _is_wayland() -> bool:
    """DISPLAY may exist through XWayland in a Plasma Wayland session."""
    return sys.platform == "linux" and (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        or bool(os.environ.get("WAYLAND_DISPLAY"))
    )

# Сообщение о нажатии зарегистрированного сочетания.
WM_HOTKEY = 0x0312

# Модификаторы Win32.
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
# Без этого удержание клавиши сыплет событиями десятки раз в секунду.
MOD_NOREPEAT = 0x4000

MODIFIER_NAMES: dict[str, int] = {
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "alt": MOD_ALT,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "meta": MOD_WIN,
}

# Клавиши, у которых код не выводится из буквы.
NAMED_KEYS: dict[str, int] = {
    "space": 0x20,
    "пробел": 0x20,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "plus": 0xBB,
    "minus": 0xBD,
    "comma": 0xBC,
    "period": 0xBE,
}

for _index in range(1, 25):
    NAMED_KEYS[f"f{_index}"] = 0x6F + _index

# Запасные сочетания на случай, когда основное занято чужой программой.
# Порядок важен: сначала близкие по смыслу, потом заведомо редкие.
FALLBACKS: dict[str, list[str]] = {
    "toggle": ["Ctrl+Alt+P", "Ctrl+Shift+F9", "Ctrl+Alt+F9"],
    "volume_up": ["Ctrl+Shift+Up", "Ctrl+Alt+PageUp", "Ctrl+Alt+F11"],
    "volume_down": ["Ctrl+Shift+Down", "Ctrl+Alt+PageDown", "Ctrl+Alt+F10"],
    "overlay": ["Ctrl+Alt+O", "Ctrl+Shift+F8", "Ctrl+Alt+F8"],
    "clicks": ["Ctrl+Alt+K", "Ctrl+Shift+F7", "Ctrl+Alt+F7"],
    "seek_back": ["Ctrl+Alt+Left", "Ctrl+Shift+Left", "Ctrl+Alt+F5"],
    "seek_forward": ["Ctrl+Alt+Right", "Ctrl+Shift+Right", "Ctrl+Alt+F6"],
    "full_screen": ["Ctrl+Alt+F", "Ctrl+Shift+Enter", "Ctrl+Alt+F12"],
}


# Что говорят про пустое сочетание. Настройки показывали эти слова сами,
# не спросив разбор, — и разошлись бы с ним на первом же уточнении.
NO_HOTKEY = "Сочетание не задано"


class HotkeyError(ValueError):
    """Сочетание не удалось разобрать."""


def parse_hotkey(text: str) -> tuple[int, int]:
    """``Ctrl+Alt+Space`` → ``(модификаторы, код клавиши)``.

    Бросает :class:`HotkeyError` с внятным текстом: сочетание задаёт
    пользователь в настройках, и он должен понять, что не так.
    """
    if not text or not text.strip():
        raise HotkeyError(NO_HOTKEY)

    parts = [part.strip().lower() for part in text.replace("-", "+").split("+")]
    parts = [part for part in parts if part]

    if not parts:
        raise HotkeyError(NO_HOTKEY)

    modifiers = 0
    key_name = ""

    for part in parts:
        if part in MODIFIER_NAMES:
            modifiers |= MODIFIER_NAMES[part]
        elif key_name:
            raise HotkeyError(f"В сочетании больше одной клавиши: «{text}»")
        else:
            key_name = part

    if not key_name:
        raise HotkeyError(f"В сочетании нет клавиши, только модификаторы: «{text}»")

    if key_name in NAMED_KEYS:
        code = NAMED_KEYS[key_name]
    elif len(key_name) == 1 and key_name.isascii() and key_name.isalnum():
        code = ord(key_name.upper())
    else:
        raise HotkeyError(f"Неизвестная клавиша: «{key_name}»")

    if not modifiers:
        # Без модификатора сочетание перехватило бы клавишу у всей системы.
        raise HotkeyError(f"Нужен хотя бы один модификатор: «{text}»")

    return modifiers | MOD_NOREPEAT, code


# Как называются клавиши, которых нет на буквенном ряду. Ключ — код Qt,
# значение — то же имя, которое понимает `parse_hotkey`.
QT_KEY_NAMES: dict[int, str] = {
    0x01000000: "Esc",
    0x01000001: "Tab",
    0x01000003: "Backspace",
    0x01000004: "Enter",
    0x01000005: "Enter",
    0x01000006: "Insert",
    0x01000007: "Delete",
    0x01000010: "Home",
    0x01000011: "End",
    0x01000012: "Left",
    0x01000013: "Up",
    0x01000014: "Right",
    0x01000015: "Down",
    0x01000016: "PageUp",
    0x01000017: "PageDown",
    0x20: "Space",
}
for _number in range(1, 25):
    QT_KEY_NAMES[0x01000030 + _number - 1] = f"F{_number}"

# Модификаторы Qt.
QT_SHIFT = 0x02000000
QT_CONTROL = 0x04000000
QT_ALT = 0x08000000
QT_META = 0x10000000


def from_qt(key: int, modifiers: int) -> str:
    """Нажатие в интерфейсе → строка сочетания. Пусто — так нельзя.

    Клавиша без модификаторов сочетанием быть не может: она отберётся у
    всей системы, и человек лишится буквы «P» везде, где печатает.
    """
    parts: list[str] = []
    if modifiers & QT_CONTROL:
        parts.append("Ctrl")
    if modifiers & QT_ALT:
        parts.append("Alt")
    if modifiers & QT_SHIFT:
        parts.append("Shift")
    if modifiers & QT_META:
        parts.append("Win")
    if not parts:
        return ""

    name = QT_KEY_NAMES.get(key, "")
    if not name:
        # Буквы и цифры: код Qt совпадает с ASCII заглавной буквы.
        if 0x20 < key < 0x7F:
            name = chr(key).upper()
        else:
            return ""
    return "+".join([*parts, name])


def describe_hotkey(text: str) -> str:
    """Понятная подпись для интерфейса или объяснение, почему не годится."""
    try:
        parse_hotkey(text)
    except HotkeyError as exc:
        return str(exc)
    return text


class _HotkeyFilter(QAbstractNativeEventFilter):
    """Ловит WM_HOTKEY до того, как Qt его отбросит."""

    def __init__(self, dispatch: Callable[[int], None]) -> None:
        super().__init__()
        self._dispatch = dispatch

    def nativeEventFilter(self, event_type: Any, message: Any) -> tuple[bool, int]:
        if not _IS_WINDOWS or event_type not in (b"windows_generic_MSG", "windows_generic_MSG"):
            return False, 0

        # PySide отдаёт указатель на MSG числом либо объектом с __int__.
        try:
            address = int(message)  # type: ignore[call-overload]
            msg = ctypes.cast(address, ctypes.POINTER(wintypes.MSG)).contents
        except (TypeError, ValueError):
            return False, 0

        if msg.message == WM_HOTKEY:
            self._dispatch(int(msg.wParam))
            # Событие обработано, дальше его передавать некому.
            return True, 0

        return False, 0


class HotkeyManager(QObject):
    """Регистрация сочетаний и раздача нажатий по именам действий."""

    triggered = Signal(str)
    # Wayland portal replies asynchronously; the map is the actual binding.
    assignedChanged = Signal(dict)
    # Сочетание не удалось занять: скорее всего, его держит другая программа.
    rejected = Signal(str, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._actions: dict[int, str] = {}
        self._next_id = 1
        self._filter: _HotkeyFilter | None = None
        self._installed = False
        self._closing = False
        self._shutdown_started = False
        self._portal: Any = None
        if _is_wayland():
            from mediadl.watch.wayland_hotkeys import WaylandPortalHotkeys

            self._portal = WaylandPortalHotkeys(self)
            self._portal.triggered.connect(self.triggered.emit)
            self._portal.assignedChanged.connect(self.assignedChanged.emit)
            self._portal.rejected.connect(self.rejected.emit)

    @property
    def supported(self) -> bool:
        return _IS_WINDOWS or self._portal is not None

    @property
    def is_portal(self) -> bool:
        return self._portal is not None

    @property
    def pending(self) -> bool:
        return bool(self._portal is not None and self._portal.pending)

    @property
    def registered(self) -> dict[str, int]:
        """Какие действия сейчас заняты — по имени действия."""
        return {action: identifier for identifier, action in self._actions.items()}

    def install(self) -> None:
        """Подключить перехват сообщений. Вызывается один раз."""
        if self._closing or self._installed or not _IS_WINDOWS:
            return

        from PySide6.QtCore import QCoreApplication

        application = QCoreApplication.instance()
        if application is None:
            log.warning("Горячие клавиши: приложение Qt ещё не создано")
            return

        self._filter = _HotkeyFilter(self._on_hotkey)
        application.installNativeEventFilter(self._filter)
        self._installed = True

    def register(self, action: str, combination: str, *, quiet: bool = False) -> bool:
        """Занять сочетание под действие. Пустая строка отключает его.

        ``quiet`` глушит жалобу: при переборе запасных сочетаний неудача
        промежуточного варианта пользователя не касается.
        """
        if self._closing:
            return False
        if not combination.strip():
            return True

        try:
            modifiers, code = parse_hotkey(combination)
        except HotkeyError as exc:
            log.warning("Горячая клавиша «%s» не разобрана: %s", combination, exc)
            if not quiet:
                self.rejected.emit(action, str(exc))
            return False

        if not _IS_WINDOWS:
            return False

        self.install()
        identifier = self._next_id
        self._next_id += 1

        # Ветку выбирает `_IS_WINDOWS` (тесты подменяют его на Linux), а не
        # `sys.platform`, который понимает mypy.
        user32 = ctypes.windll.user32  # type: ignore[attr-defined,unused-ignore]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.RegisterHotKey.argtypes = [
            wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT
        ]

        if not user32.RegisterHotKey(None, identifier, modifiers, code):
            log.info("Сочетание «%s» занято другой программой", combination)
            if not quiet:
                self.rejected.emit(
                    action, f"Сочетание «{combination}» уже занято другой программой"
                )
            return False

        self._actions[identifier] = action
        log.info("Горячая клавиша «%s» → %s", combination, action)
        return True

    def register_all(
        self, bindings: dict[str, str], fallbacks: dict[str, list[str]] | None = None
    ) -> dict[str, str]:
        """Занять набор сочетаний. Возвращает то, что удалось занять.

        Если основное сочетание занято другой программой, пробуются
        запасные. Без этого пользователь остаётся без управления вовсе:
        окно висит поверх всего, мышь его не берёт, а клавиша не работает.
        """
        if self._closing:
            return {}
        if self._portal is not None:
            # The returned map cannot precede the permission dialog. The
            # controller receives actual bindings through assignedChanged.
            self._portal.register_all(bindings)
            return {}
        self.unregister_all()
        spare = fallbacks or {}
        assigned: dict[str, str] = {}

        for action, combination in bindings.items():
            for candidate in [combination, *spare.get(action, [])]:
                if candidate and self.register(action, candidate, quiet=True):
                    assigned[action] = candidate
                    break
            else:
                log.warning("Действие «%s» осталось без горячей клавиши", action)
                self.rejected.emit(
                    action, f"Сочетание «{combination}» занято, свободного не нашлось"
                )

        return assigned

    def unregister_all(self) -> None:
        if self._portal is not None:
            self._portal.unregister_all()
        if not _IS_WINDOWS or not self._actions:
            self._actions.clear()
            return

        # Ветку выбирает `_IS_WINDOWS` (тесты подменяют его на Linux), а не
        # `sys.platform`, который понимает mypy.
        user32 = ctypes.windll.user32  # type: ignore[attr-defined,unused-ignore]
        user32.UnregisterHotKey.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]

        for identifier in list(self._actions):
            user32.UnregisterHotKey(None, identifier)
        self._actions.clear()

    @property
    def drained(self) -> bool:
        return (self._closing and not self._installed and not self._actions
                and (self._portal is None or self._portal.drained))

    def seal_shutdown(self) -> None:
        self._closing = True
        if self._portal is not None:
            self._portal.seal_shutdown()

    def begin_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self.seal_shutdown()
        self._shutdown_started = True
        self.unregister_all()
        if self._portal is not None:
            self._portal.begin_shutdown()
        if self._filter is not None and self._installed:
            from PySide6.QtCore import QCoreApplication

            application = QCoreApplication.instance()
            if application is not None:
                application.removeNativeEventFilter(self._filter)
        self._filter = None
        self._installed = False

    def shutdown(self) -> None:
        self.begin_shutdown()

    def _on_hotkey(self, identifier: int) -> None:
        if self._closing:
            return
        action = self._actions.get(identifier)
        if action:
            self.triggered.emit(action)
