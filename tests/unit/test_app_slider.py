"""Единый ползунок остаётся доступным мышью, клавиатурой и на узком окне."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from mediadl.utils.paths import qml_root

TIMEOUT_SEC = 60


def test_all_sliders_use_the_shared_component():
    """Сырые Slider быстро расходятся по цветам, фокусу и размеру ручки."""
    offenders: list[str] = []
    looked_at = 0
    for path in qml_root().rglob("*.qml"):
        if path.name == "AppSlider.qml":
            continue
        looked_at += 1
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*Slider\s*\{", text, re.MULTILINE):
            offenders.append(str(path.relative_to(qml_root())))

    # Проверка из одних отрицаний молчит и тогда, когда смотреть было не на
    # что: сменился каталог разметки — и «нарушений нет» на пустом обходе.
    assert looked_at >= 30, f"обойдено файлов разметки: {looked_at}"
    assert not offenders, "Обойдены стили AppSlider: " + ", ".join(offenders)


def test_full_width_setting_and_keyboard_step_work_at_runtime():
    """Проверить не только синтаксис: controlWidth=0 раньше скрывал контрол."""
    completed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_qml"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_playback_bar_commits_keyboard_moves_as_seek_requests():
    text = (qml_root() / "components" / "PlaybackBar.qml").read_text(encoding="utf-8")

    assert "stepSize: 5" in text
    assert "onPressedChanged" not in text, (
        "обработчик экземпляра может затереть внутренний commit AppSlider"
    )
    handler = re.search(
        r"onValueCommitted:\s*function\([^)]*\)\s*\{(.+?)\n\s*\}",
        text,
        re.DOTALL,
    )
    assert handler and "seekRequested" in handler.group(1)


def _build_harness() -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import (
        Property,
        QObject,
        QPointF,
        Qt,
        QtMsgType,
        QUrl,
        Signal,
        qInstallMessageHandler,
    )
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    from mediadl.config.theme import load_pack

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    complaints: list[str] = []

    def collect(mode, context, message):
        noisy = (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
        if mode in noisy and ".qml:" in message:
            complaints.append(message)

    qInstallMessageHandler(collect)
    application = QGuiApplication.instance() or QGuiApplication([])
    theme_source = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme_source)

    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    harness = """
        import QtQuick
        import QtQuick.Controls.Basic
        import themes
        import "components"

        ApplicationWindow {
            id: window
            objectName: "window"
            width: 500
            height: 280
            visible: true

            property int commits: 0
            property real committedValue: -1
            property bool hintShown: keySlider.ToolTip.visible
            property int seeks: 0
            property real seekValue: -1
            property bool canControl: true
            property int stepped: 0
            property color brightBackground: "#F5B843"
            property color darkBackground: "#171A21"
            property color brightForeground: Theme.contrastForeground(brightBackground)
            property color darkForeground: Theme.contrastForeground(darkBackground)

            Column {
                anchors.fill: parent
                spacing: 12

                SettingsRow {
                    objectName: "fullWidthRow"
                    width: parent.width
                    label: "Прозрачность"
                    controlWidth: 0

                    AppSlider {
                        objectName: "settingsSlider"
                        width: parent.width
                        from: 0.2
                        to: 1.0
                        value: 0.9
                    }
                }

                AppSlider {
                    id: keySlider
                    objectName: "keySlider"
                    width: parent.width
                    from: 0
                    to: 10
                    stepSize: 1
                    value: 5
                    accessibilityLabel: "Перемотка"
                    valueText: value.toString()
                    onValueCommitted: function(newValue) {
                        window.commits += 1;
                        window.committedValue = newValue;
                    }
                }

                // Контроллер нужен обоим: кнопкам ±10 с он даёт шаг, а
                // времени под лентой — слова. Заглушка обещает ровно то
                // же, что настоящий: число на входе, строка на выходе.
                QtObject {
                    id: fakeController
                    property int seekStep: 10
                    property var chapterMarks: []
                    function seekBy(seconds) { window.stepped += seconds; }
                    function timeText(seconds) { return "00:00"; }
                    function timelineText(seconds, marks) { return "00:00"; }
                }

                PlaybackBar {
                    objectName: "playbackBar"
                    width: parent.width
                    controller: fakeController
                    clipOpen: true
                    position: 20
                    duration: 100
                    enabled: window.canControl
                    onSeekRequested: function(newValue) {
                        window.seeks += 1;
                        window.seekValue = newValue;
                    }
                }
            }
        }
    """
    component = QQmlComponent(engine)
    component.setData(
        harness.encode("utf-8"),
        QUrl.fromLocalFile(str(qml_root() / "SliderHarness.qml")),
    )
    window = component.create()
    errors = [error.toString() for error in component.errors()]
    if errors or window is None:
        print("\n".join(errors) or "Тестовое окно не создалось")
        return 1

    application.processEvents()
    row = window.findChild(QObject, "fullWidthRow")
    settings_slider = window.findChild(QQuickItem, "settingsSlider")
    key_slider = window.findChild(QQuickItem, "keySlider")
    playback_bar = window.findChild(QQuickItem, "playbackBar")
    timeline_slider = window.findChild(QQuickItem, "timelineSlider")
    if (
        row is None
        or settings_slider is None
        or key_slider is None
        or playback_bar is None
        or timeline_slider is None
    ):
        print("Не найдены элементы тестового окна")
        return 1
    if not row.property("hasControl") or not row.property("fullWidthControl"):
        print("SettingsRow не распознал полноширинный дочерний контрол")
        return 1
    if not settings_slider.property("visible") or settings_slider.property("width") <= 0:
        print("Полноширинный ползунок остался скрыт или схлопнулся")
        return 1

    window.requestActivate()
    key_slider.forceActiveFocus()
    application.processEvents()
    QTest.keyClick(window, Qt.Key.Key_Right)
    application.processEvents()
    if window.property("commits") != 1 or window.property("committedValue") != 6:
        print(
            "Стрелка не дала один commit: "
            f"count={window.property('commits')}, value={window.property('committedValue')}"
        )
        return 1
    # Подсказка открывается с задержкой в четверть секунды — ждём её.
    QTest.qWait(400)
    if not window.property("hintShown"):
        print("Шаг клавишами не показал подсказку со значением")
        return 1
    QTest.qWait(1600)
    if window.property("hintShown"):
        print("Подсказка после шага клавишами не спряталась сама: её держит фокус")
        return 1

    # Жест мышью даёт предпросмотр во время движения, но commit — ровно
    # один, при отпускании. Это закрепляет внутренний onPressedChanged.
    window.setProperty("commits", 0)
    start = key_slider.mapToScene(QPointF(30, key_slider.property("height") / 2)).toPoint()
    finish = key_slider.mapToScene(
        QPointF(key_slider.property("width") - 30, key_slider.property("height") / 2)
    ).toPoint()
    QTest.mousePress(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(window, finish, 10)
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, finish)
    application.processEvents()
    if window.property("commits") != 1:
        print(f"Жест мышью дал commit раз: {window.property('commits')}")
        return 1

    # Мышь ушла с ползунка, а фокус на нём остался — так после щелчка по
    # ленте подсказка со временем висела над ней до щелчка куда-то ещё.
    away = QPointF(window.property("width") - 5, window.property("height") - 5).toPoint()
    QTest.mouseMove(window, away, 10)
    QTest.qWait(400)
    if not window.property("hintShown"):
        print("Подсказка пропала сразу после жеста, не дав прочитать значение")
        return 1
    QTest.qWait(1600)
    if window.property("hintShown"):
        print("Подсказка со значением осталась висеть после щелчка: её держит фокус")
        return 1

    timeline_slider.forceActiveFocus()
    application.processEvents()
    QTest.keyClick(window, Qt.Key.Key_Right)
    application.processEvents()
    if window.property("seeks") != 1 or window.property("seekValue") != 25:
        print(
            "PlaybackBar не передал клавиатурную перемотку: "
            f"count={window.property('seeks')}, value={window.property('seekValue')}"
        )
        return 1

    window.setProperty("seeks", 0)
    start = timeline_slider.mapToScene(
        QPointF(80, timeline_slider.property("height") / 2)
    ).toPoint()
    finish = timeline_slider.mapToScene(
        QPointF(timeline_slider.property("width") - 80, timeline_slider.property("height") / 2)
    ).toPoint()
    QTest.mousePress(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(window, finish, 10)
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, finish)
    application.processEvents()
    if window.property("seeks") != 1:
        print(f"PlaybackBar дал seek после жеста раз: {window.property('seeks')}")
        return 1

    # У live/unseekable источника длительность всё ещё объясняет состояние,
    # но интерактивная дорожка обязана быть недоступна.
    window.setProperty("canControl", False)
    application.processEvents()
    if not playback_bar.property("visible") or timeline_slider.property("enabled"):
        print("Неперематываемый таймлайн скрыт или остался интерактивным")
        return 1
    if window.property("brightForeground").name().lower() != "#000000":
        print(
            "Для светлого status background выбран не чёрный текст: "
            + window.property("brightForeground").name()
        )
        return 1
    if window.property("darkForeground").name().lower() != "#ffffff":
        print(
            "Для тёмного background выбран не белый текст: "
            + window.property("darkForeground").name()
        )
        return 1
    if complaints:
        print("\n".join(complaints))
        return 1

    window.close()
    del window, engine, application, theme_source
    return 0


if __name__ == "__main__":
    sys.exit(_build_harness())
