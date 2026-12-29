"""Запуск, когда компонентам приехало обновление: одно окно на всё ожидание.

Экранов было три: пустота на несколько секунд, отдельное окно обновления
и, наконец, главное окно. Теперь окно ожидания открывается первым, в нём
же идёт обновление компонентов, и оно гаснет, когда главное окно готово.

Здесь же ловится и старая поломка. Оформление для QML регистрировалось
готовым экземпляром (`qmlRegisterSingletonInstance`), Qt отдавал его
первому спросившему движку и отвечал второму «must only be accessed from
one engine». `ThemeSource` пропадал, следом становились недоступны `Theme`
и `Icons` — а на них держится вся разметка, — и главное окно не собиралось
вовсе:

    Ошибка создания QML-объекта: .../Main.qml
    Критическая ошибка при запуске: Не удалось создать главное окно

Приложение падало на запуске у каждого, кому в этот раз приехало
обновление yt-dlp, FFmpeg или проигрывателя. Второй запуск
проходил: обновление к тому времени уже стояло, второго движка не
появлялось.

Тем же заходом ловится и второе: движок, живой в момент регистрации,
ломает `Theme.qml` всему процессу — и себе, и созданным после него.
Оформление бралось строкой `setContextProperty(...)`, то есть уже после
создания движка, и окно ожидания не собиралось ни разу ни у кого.

Проверка идёт отдельным процессом: QtQuick требует графического
``QGuiApplication``, а другие тесты создают обычное ``QCoreApplication``.
Кому какое достанется, решал бы порядок запуска.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TIMEOUT_SEC = 120


def test_the_window_waits_for_the_update_and_then_gives_way():
    """Ключевое требование: приложение запускается, когда есть что обновить."""
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_qml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


# --------------------------------------------------------------- сам запуск


def _startup() -> int:
    import atexit
    import os
    import shutil
    import tempfile

    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    # Каталог данных — временный: контроллер оформления кладёт в него
    # образец набора и руководство для художника. Убираем за собой, как
    # это делают живые проверки: иначе к сотому прогону во временной папке
    # лежит сотня наборов оформления.
    sandbox = tempfile.mkdtemp(prefix="mda-startup-")
    os.environ["LOCALAPPDATA"] = sandbox
    atexit.register(shutil.rmtree, sandbox, ignore_errors=True)

    from types import SimpleNamespace

    from PySide6.QtCore import QtMsgType, QUrl, qInstallMessageHandler
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlApplicationEngine, QQmlComponent
    from PySide6.QtTest import QTest

    from mediadl.app.application import Application
    from mediadl.config.settings import AppSettings
    from mediadl.services import component_update
    from mediadl.ui.controllers import startup_controller as words
    from mediadl.utils import paths

    complaints: list[str] = []

    # Берём любую жалобу Qt, а не только со словом QML: главную строку —
    # «Singleton registered by registerSingletonInstance must only be
    # accessed from one engine» — отбор по слову «QML» не поймал бы вовсе.
    # Шрифтов у платформы offscreen нет ни одного, и эта жалоба к делу не
    # относится.
    def collect(mode, _context, message: str) -> None:
        noisy = (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
        if mode in noisy and message.strip() and "QFontDatabase" not in message:
            complaints.append(message)

    qInstallMessageHandler(collect)
    qt = QGuiApplication([sys.argv[0]])

    # Приехали два обновления: проигрыватель нужен главному окну, а Deno —
    # необязательный помощник и не должен задерживать открытие приложения.
    required = component_update.Release(
        "mpv", "тест", "https://example.invalid/mpv.zip", "zip", ()
    )
    optional = component_update.Release(
        "deno", "тест", "https://example.invalid/deno.zip", "zip", (),
        startup_required=False,
    )
    installed: list[str] = []
    component_update.what_is_new = lambda **_kwargs: [optional, required]
    component_update.install = lambda item, **_kwargs: installed.append(item.name) or True
    component_update.drop_broken = lambda: None

    settings = AppSettings.load(Path(sandbox) / "settings.json")
    boot = SimpleNamespace(settings=settings, refresh_tools=lambda **_kwargs: None)
    application = Application(boot)

    # Ровно то, что делает `run()`: окно ожидания, потом обновление в нём же.
    splash = application.open_startup_window()
    if splash is None or complaints:
        print("Окно ожидания не собралось:\n" + "\n".join(complaints))
        return 1
    if not splash.property("visible"):
        print("Окно ожидания собралось, но человек его не увидит")
        return 1

    application.update_components()
    if installed != ["mpv"]:
        print(f"До главного окна установлены не те компоненты: {installed}")
        return 1
    if complaints:
        print("Qt пожаловался во время обновления:\n" + "\n".join(complaints))
        return 1
    if application.startup().what == words.PREPARING:
        print("Окно ожидания молчало всё обновление — человек не знает, что идёт")
        return 1

    # Дальше `run()` строит главное окно вторым движком. Собирать здесь
    # весь `Main.qml` не за чем: он падал не сам по себе, а на первой же
    # иконке — `Main.qml → AppIcon → Icons → Theme`.
    complaints.clear()
    engine = QQmlApplicationEngine()
    engine.addImportPath(str(paths.qml_root()))
    component = QQmlComponent(engine)
    component.setData(
        b'import QtQuick\n'
        b'import themes\n'
        b'import "components"\n'
        b'Item {\n'
        b'    property int gap: Theme.spacing\n'
        b'    AppIcon { name: Icons.play }\n'
        b'}\n',
        QUrl.fromLocalFile(str(paths.qml_root() / "ВторойДвижок.qml")),
    )
    probe = component.create()

    errors = [error.toString() for error in component.errors()]
    if errors:
        print("Главное окно не собралось после окна ожидания:\n" + "\n".join(errors))
        return 1
    if probe is None:
        print("Главное окно не создалось, а об ошибках QML не сообщил")
        return 1
    if complaints:
        print("Qt пожаловался на разметку главного окна:\n" + "\n".join(complaints))
        return 1

    # Собраться мало: без `ThemeSource` привязки молча дают ноль, и на
    # экране остаётся пустота без единой ошибки.
    gap = probe.property("gap")
    expected = application.theme().tokens["metrics"]["spacing"]
    if gap != expected:
        print(f"Оформление во втором движке пустое: Theme.spacing = {gap}, ждали {expected}")
        return 1

    # Только теперь, когда главное окно уже создано, можно отдать Deno
    # фоновому потоку. Обязательный mpv второй раз туда попасть не должен.
    application._start_background_component_updates()
    for _attempt in range(100):
        if installed == ["mpv", "deno"]:
            break
        QTest.qWait(10)
    if installed != ["mpv", "deno"]:
        print(f"Фоновое обновление нарушило порядок: {installed}")
        return 1

    # Надпись должна оставаться читаемой, независимо от скорости анимаций темы.
    initial_phrase = splash.property("phraseIndex")
    QTest.qWait(2000)
    assert splash.property("phraseIndex") == initial_phrase
    QTest.qWait(2100)
    assert splash.property("phraseIndex") != initial_phrase

    # Окно сначала заполняет полосу и даёт прочитать «Готово».
    application.close_startup_window()
    qt.processEvents()
    assert splash.property("visible"), "окно исчезло раньше завершения полосы"
    QTest.qWait(500)
    assert splash.property("displayedShare") == 1.0
    assert splash.property("visible"), "нет паузы для чтения результата"
    QTest.qWait(1200)
    if splash.property("visible"):
        print("Окно ожидания осталось висеть поверх приложения")
        return 1

    # При ошибке разметки цикл событий уже не запустится: ждать нельзя.
    splash.setProperty("visible", True)
    application._splash = splash
    application.close_startup_window(immediate=True)
    assert not splash.property("visible")
    assert not complaints, complaints

    del probe, component, engine, qt
    return 0


if __name__ == "__main__":
    sys.exit(_startup())
