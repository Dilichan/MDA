"""Окно не собралось — в журнале сказано, почему.

У собранного приложения нет stderr, и жалобы Qt на разметку уходили в
никуда. В журнале пользователя оставались две строки:

    Ошибка создания QML-объекта: .../Main.qml
    Критическая ошибка при запуске: Не удалось создать главное окно

Причина — «Type AppIcon unavailable → Type Icons unavailable → Type Theme
unavailable» — не попадала никуда, хотя таблица «Где что искать при
поломке» обещает искать её именно в журнале. Разбор чужого отказа
начинался с воспроизведения на своей машине.

Отдельным процессом: QtQuick требует графического ``QGuiApplication``, а
другие тесты создают обычное ``QCoreApplication``.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from tests.unit.isolated_child import run_isolated_child

TIMEOUT_SEC = 120


def test_the_log_says_why_the_window_did_not_build(tmp_path):
    """Ключевое требование: отказ разметки объяснён в журнале, а не только назван."""
    if os.environ.get("MDA_QML_FAILURE_CHILD") != "1":
        run_isolated_child(
            __file__, "test_the_log_says_why_the_window_did_not_build", tmp_path,
            timeout=TIMEOUT_SEC, env={**os.environ, "MDA_QML_FAILURE_CHILD": "1"},
        )
        return
    assert _startup() == 0


# --------------------------------------------------------------- сам запуск

# Модуля с таким именем нет ни у Qt, ни у нас: разметка ниже не соберётся
# никогда, и Qt обязан сказать об этом словами.
MISSING = "ЧегоНет"

BROKEN = f"""import QtQuick
import {MISSING} 1.0

Item {{ }}
"""

# Разметка, которая собирается, но жалуется при каждом пересчёте привязки.
# Зависимость читается до ошибки — иначе привязка пересчитывается один раз
# и проверка ничего не увидит.
NOISY = """import QtQuick

Item {
    property int tick: 0
    property var box: ({})
    property int bad: tick + box.nothing.deep
}
"""


def _startup() -> int:
    import atexit
    import logging
    import shutil
    import tempfile

    def sandbox(prefix: str) -> str:
        """Временный каталог, который убирается за собой при выходе."""
        folder = tempfile.mkdtemp(prefix=prefix)
        atexit.register(shutil.rmtree, folder, ignore_errors=True)
        return folder

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["LOCALAPPDATA"] = sandbox("mda-broken-qml-")

    from types import SimpleNamespace

    from mediadl.app import application as app_module
    from mediadl.config.settings import AppSettings

    said: list[str] = []

    class Listener(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            said.append(record.getMessage())

    logging.getLogger("mediadl").addHandler(Listener())
    logging.getLogger("mediadl").setLevel(logging.DEBUG)

    # Своя разметка вместо настоящей: оба окна берут её через `paths`.
    root = Path(sandbox("mda-qml-"))
    (root / "Main.qml").write_text(BROKEN, encoding="utf-8")
    (root / "SplashWindow.qml").write_text(BROKEN, encoding="utf-8")
    app_module.paths.qml_root = lambda: root  # type: ignore[assignment]

    settings = AppSettings.load(Path(os.environ["LOCALAPPDATA"]) / "settings.json")
    boot = SimpleNamespace(
        settings=settings, refresh_tools=lambda *, cancelled=None: not (cancelled and cancelled()),
    )
    application = app_module.Application(boot)
    application.create([sys.argv[0]])

    # Окно ожидания: приложение переживает его отказ и запускается дальше.
    if application.open_startup_window() is not None:
        print("Окно ожидания собралось на заведомо сломанной разметке")
        return 1

    if not any(MISSING in line for line in said):
        print("Окно ожидания не собралось, а причина в журнал не попала:")
        print("\n".join(said) or "  (в журнале пусто)")
        return 1

    # Окна нет — компоненты всё равно обновляются: человек не должен
    # остаться со сломанным yt-dlp из-за того, что не собралась разметка.
    from mediadl.services import component_update

    put: list[str] = []
    release = component_update.Release(
        "mpv", "тест", "https://example.invalid/mpv.zip", "zip", ()
    )
    def available(*, stop=None):
        return [] if stop is not None and stop.is_set() else [release]

    def install(item, into=None, *, stop=None):
        del into
        if stop is not None and stop.is_set():
            return False
        put.append(item.name)
        return True

    component_update.what_is_new = available
    component_update.install = install
    component_update.drop_broken = lambda: None
    application.update_components()

    if put != ["mpv"]:
        print(f"Без окна ожидания обновление не пошло: поставлено {put}")
        return 1

    # Главное окно: отказ смертельный, и объяснение нужно тем более.
    # Контроллеры ему здесь не нужны — разметка ломается на первой строке.
    said.clear()
    application._vps_installer = None
    try:
        application.load_qml()
    except RuntimeError:
        pass
    else:
        print("Главное окно собралось на заведомо сломанной разметке")
        return 1

    if not any(MISSING in line for line in said):
        print("Главное окно не собралось, а причина в журнал не попала:")
        print("\n".join(said) or "  (в журнале пусто)")
        return 1

    # Собранное окно жалоб больше не копит: иначе сборщик держал бы в
    # памяти по строке на каждый пересчёт сломанной привязки — весь сеанс.
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine

    (root / "Шумит.qml").write_text(NOISY, encoding="utf-8")
    engine = QQmlApplicationEngine()
    with app_module.watching_qml_errors(engine) as heard:
        engine.load(QUrl.fromLocalFile(str(root / "Шумит.qml")))
    noisy = engine.rootObjects()[0]
    at_first = len(heard)

    qt = QGuiApplication.instance()
    for tick in range(1, 51):
        noisy.setProperty("tick", tick)
        qt.processEvents()

    if at_first == 0:
        print("Проверка ничего не измеряет: сломанная привязка не пожаловалась ни разу")
        return 1
    if len(heard) != at_first:
        print(f"Сборщик жалоб остался подключённым: было {at_first}, стало {len(heard)}")
        return 1

    return 0
