"""Строка состояния держит место: то, что под ней, не прыгает.

«Перемотка…», «Буферизация · запас 2,7 с», «расхождение +0,4 с» появляются
и исчезают по нескольку раз в минуту. Пока строка рождалась и пропадала
вместе с текстом, всё, что ниже, прыгало на её высоту — кнопки уезжали
из-под мыши в момент нажатия.

Проверяется замером, а не чтением разметки: ставится настоящая колонка с
настоящей строкой, и меряется, где оказывается элемент под ней при пустой
строке и при строке с текстом. Замер идёт в окне — без окна колонка не
раскладывает детей, и все координаты оставались бы нулями, то есть «ничего не
прыгает» при любой поломке. Окно не показывается: платформа `offscreen`.

Отдельный процесс: синглтон темы регистрируется один раз за жизнь процесса,
и делить его с другими проверками нельзя.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

TIMEOUT_SEC = 120

QML_DIR = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "ui" / "qml"


def _measure(case: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), case],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
    )


def test_what_is_below_does_not_move():
    """Ключевое требование: появилась надпись — ниже ничего не сдвинулось."""
    completed = _measure("замер")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_what_is_below_the_timeline_does_not_move():
    """Лента перемотки держит место, пока серия открывается.

    Проигрыватель несколько мгновений сообщает длительность 0 при смене
    серии, и спрятанная целиком лента роняла ряд кнопок под ней на всю свою
    высоту — вверх и обратно, на каждой серии.
    """
    completed = _measure("лента")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_without_a_clip_the_timeline_takes_no_room():
    """Ролика в проигрывателе нет — ленты нет, и места под неё тоже.

    Пока ролик качается, держать место нечему: под кнопками стояла пустота
    около сотни точек — в комнате между «Играть» и «Ждём Борю…», и так
    минутами. Это увидели только на снимке: замер «держит ли место» такую
    пустоту считал правильной.
    """
    completed = _measure("лента-без-ролика")

    assert completed.returncode == 0, completed.stdout + completed.stderr


class TestPagesUseTheSteadyLine:
    """Страницы не прячут строки состояния по пустому тексту.

    Прятать строку, когда сказать нечего, — это и есть прыжок: колонка
    отдаёт невидимому элементу ноль высоты. Три таких строки жили на двух
    страницах, каждая со своим `visible`.
    """

    def test_player_page(self):
        page = (QML_DIR / "pages" / "PlayerPage.qml").read_text(encoding="utf-8")

        assert "bufferingText.length > 0" not in page
        assert "text: playerController.bufferingText" in page
        assert "StatusLine {" in page

    def test_watch_page(self):
        page = (QML_DIR / "pages" / "WatchPage.qml").read_text(encoding="utf-8")

        assert "driftText.length > 0" not in page
        assert "bufferingText.length > 0" not in page
        assert page.count("StatusLine {") == 2
        # Полоса буферизации под расхождением мигала вместе с ним и тоже
        # отдавала колонке то ноль, то свою толщину.
        assert "implicitHeight: bufferingBar.implicitHeight" in page, (
            "полоса буферизации снова прыгает"
        )

    def test_the_line_itself_is_never_hidden_by_its_text(self):
        """Компонент не заводит того же `visible`, от которого уходили."""
        line = (QML_DIR / "components" / "StatusLine.qml").read_text(encoding="utf-8")

        assert "visible:" not in line

    def test_a_long_caption_stays_on_one_line(self):
        """Длинная подпись обрезается, а не уходит во вторую строку.

        Вторая строка дала бы тот же прыжок, только реже. Замером это не
        проверить: у платформы `offscreen` нет шрифтов, и переносов она не
        считает — первая версия замера «проверяла» перенос и проходила при
        любой поломке (см. «Чего проверки этого проекта не умеют» в
        CLAUDE.md). Поэтому здесь читается сам компонент.
        """
        line = (QML_DIR / "components" / "StatusLine.qml").read_text(encoding="utf-8")

        assert "maximumLineCount: 1" in line
        assert "elide: Text.ElideRight" in line
        assert "WordWrap" not in line and "WrapAnywhere" not in line


# --------------------------------------------------------------- отдельный процесс


# Что меряем: пробник, где стоит проверяемое, чем его трогаем, какие
# значения перебираем и держит ли блок место, когда сказать нечего (первое
# значение — как раз «нечего»).
PROBES = {
    "замер": ("StatusLine { id: target; objectName: \"target\"; Layout.fillWidth: true }",
              "text", ["", "Перемотка…", ""], True),
    "лента": ("PlaybackBar { id: target; objectName: \"target\"; Layout.fillWidth: true;"
              " controller: stubController; clipOpen: true }",
              "duration", [0.0, 1440.0, 0.0], True),
    "лента-без-ролика": ("PlaybackBar { id: target; objectName: \"target\";"
                         " Layout.fillWidth: true; controller: stubController;"
                         " clipOpen: false }",
                         "duration", [0.0, 1440.0, 0.0], False),
}


def _run(case: str) -> int:
    import os

    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

    from PySide6.QtCore import Property, QEventLoop, QObject, QTimer, QUrl, Signal, Slot
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
    from PySide6.QtQuick import QQuickWindow

    from mediadl.config.theme import load_pack
    from mediadl.utils.paths import qml_root

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubPlayer(QObject):
        """Ровно то, что ленте и кнопкам ±10 с нужно от контроллера."""

        changed = Signal()
        seekStep = Property(int, lambda _self: 10, notify=changed)

        # Глав у ролика нет: засечек нет, подпись точки — только время.
        chapterMarks = Property("QVariantList", lambda _self: [], notify=changed)

        @Slot(float, result=str)
        def timeText(self, _seconds: float) -> str:
            return "00:00"

        @Slot(float, "QVariantList", result=str)
        def timelineText(self, _seconds: float, _marks: list) -> str:
            return "00:00"

        @Slot(float)
        def seekBy(self, _seconds: float) -> None:
            pass

    application = QGuiApplication.instance() or QGuiApplication([])
    theme = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme)

    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    player = StubPlayer()
    engine.rootContext().setContextProperty("stubController", player)

    element, name, values, holds = PROBES[case]
    probe = f"""
        import QtQuick
        import QtQuick.Layouts
        import "components"

        ColumnLayout {{
            width: 400
            spacing: 0

            {element}

            Item {{ objectName: "below"; Layout.fillWidth: true; implicitHeight: 10 }}
        }}
    """.encode()
    component = QQmlComponent(engine)
    # Адрес — внутри каталога разметки: по нему разрешается `import "components"`.
    component.setData(probe, QUrl.fromLocalFile(str(qml_root() / "probe.qml")))
    column = component.create()
    if column is None:
        print("не собралось:", [error.toString() for error in component.errors()])
        return 1

    window = QQuickWindow()
    window.setWidth(400)
    window.setHeight(300)
    column.setParentItem(window.contentItem())
    window.show()

    below = column.findChild(QObject, "below")
    target = column.findChild(QObject, "target")
    if below is None or target is None:
        print("в пробе не нашлось проверяемого или элемента под ним")
        return 1

    # Колонка пересчитывает раскладку при отрисовке кадра, а не на
    # processEvents. Первая версия замера ждала processEvents и видела
    # только первую раскладку: строка, выраставшая вдвое от текста,
    # проходила замер как «не прыгает». Ждём кадр — по сигналу самого окна,
    # а не по часам; не пришёл кадр — это отказ замера, а не «всё стоит».
    frames = [0]
    window.frameSwapped.connect(lambda: frames.__setitem__(0, frames[0] + 1))

    def next_frame() -> bool:
        loop = QEventLoop()
        window.frameSwapped.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        before = frames[0]
        window.update()
        loop.exec()
        window.frameSwapped.disconnect(loop.quit)
        return frames[0] > before

    def where(value) -> float:
        target.setProperty(name, value)
        if not next_frame():
            raise SystemExit("окно не отрисовало кадр — замер не состоялся")
        return float(below.property("y"))

    places = [where(value) for value in values]

    trail = " → ".join(map(str, places))
    if not holds:
        # Сказать нечего — блока нет: элемент под ним стоит на самом верху.
        # А есть что — блок есть, и элемент ниже.
        if places[0] != 0 or places[1] <= 0:
            print(f"{case}: без ролика блок держит место — элемент под ним на {trail}")
            return 1
    elif places[0] <= 0:
        print(f"{case}: пустой блок не занимает места — элемент под ним на {places[0]}")
        return 1
    elif len(set(places)) != 1:
        print(f"{case}: элемент под блоком прыгает: {trail}")
        return 1

    window.close()
    # Окно не удаляем: на него ссылается `next_frame`, и после
    # `del` замыкание смотрело бы в пустое имя. Процесс и так завершается.
    del column, engine, application, theme, player
    return 0


if __name__ == "__main__":
    sys.exit(_run(sys.argv[1] if len(sys.argv) > 1 else "замер"))
