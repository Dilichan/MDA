"""Лента перемотки и кнопки при ней.

Проверок четыре, и они про разное:

* «место» — длина строки со временем. Время слева от ленты меняется
  каждую секунду, и надпись под него подстраивалась по ширине, а лента
  уезжала следом. `59:59` и `1:02:05` отличаются на два знака, и на
  переходе через час лента прыгала у всех и на любом шрифте. Идёт на
  платформе `offscreen`, где метрики выдуманные: длину строки это не
  меняет;
* «шрифт» — ширина цифр. На Windows 11 приложение пишет шрифтом
  `Segoe UI Variable`, а у него «1» на две точки уже остальных цифр,
  и лента дёргалась на каждой единице во времени. Эту разницу видно
  только на настоящих шрифтах, поэтому проверка идёт отдельным процессом
  с настоящей платформой. Окно при этом не создаётся: надпись меряет
  себя сама, рисовать её не нужно;
* «кнопки» — перемотка на шаг. Круглые кнопки с одной стрелкой человек
  не понял; теперь это обычные кнопки с подписью. Жмём их мышью, как
  человек, и смотрим, куда просили перемотать;
* «главы» — засечки глав из файла. Стоят там, куда перемотает щелчок,
  мышь над лентой называет главу под собой, и перематывать они не
  мешают — как на YouTube.

Жалоба QML на привязку — тоже поломка. Под Windows Qt пишет такие жалобы
в отладочный вывод, а не в stderr, и заглушка без свойства, которое
читает лента, проходила проверку молча. Поэтому жалобы собираются здесь
и роняют любой заход.

Все заходы — отдельным процессом: QtQuick требует графического
``QGuiApplication``, а другие тесты создают ``QCoreApplication``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

TIMEOUT_SEC = 120

BAR_WIDTH = 600

# Ролик длиннее часа: бегущее время у него бывает и `00:05`, и `1:02:05`.
LONG_CLIP_SEC = 3725.0

# Шрифты Windows, у которых цифры разной ширины. Берём первый нашедшийся:
# на машине без ни одного из них проверять нечего, и проверка об этом
# скажет, а не промолчит.
PROPORTIONAL_FONTS = ("Georgia", "Candara", "Corbel", "Constantia", "Comic Sans MS")

# Код выхода дочернего процесса «мерить нечем»: ни у одного установленного
# шрифта цифры не разной ширины. На Windows так не бывает (Georgia есть
# всегда) — там это поломка окружения и падение. Под Linux в контейнере
# стоит только DejaVu с цифрами одинаковой ширины — там это пропуск.
NO_PROPORTIONAL_FONT = 3

# Кегль после смены шрифта: заметно крупнее встроенного, чтобы место,
# оставшееся от прежнего шрифта, ему было мало.
FONT_AFTER_CHANGE_PX = 20

# Шаг перемотки у заглушки — не десять, как у настоящего контроллера:
# так видно, что подпись и перемотка берут шаг у контроллера, а не
# пишут число сами.
STUB_SEEK_STEP = 15

# Фильм с главами — так их отдаёт контроллер. Первая глава с нуля засечки
# не даёт: резать ленту в самом начале незачем.
FILM_SEC = 600.0
FILM_MARKS = [
    {"start": 0.0, "name": "Вступление"},
    {"start": 150.0, "name": "Погоня"},
    {"start": 450.0, "name": "Финал"},
]

# Жалобы QML, собранные за заход.
COMPLAINTS: list[str] = []


def _run(mode: str) -> subprocess.CompletedProcess:
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if mode == "шрифт":
        # Настоящая платформа: у `offscreen` нет ни одного шрифта, и все
        # цифры там одинаковой ширины — проверять было бы нечего.
        environment.pop("QT_QPA_PLATFORM", None)

    return subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), mode],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=TIMEOUT_SEC,
        env=environment,
    )


def test_the_timeline_keeps_its_place_when_the_hour_starts():
    """Ключевое требование: час пошёл — лента не сдвинулась.

    На старом коде надпись `00:05` вырастала до `1:02:05`, и лента
    уезжала вправо на два знака.
    """
    completed = _run("место")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_place_is_measured_by_the_widest_digit():
    """Ключевое требование: место считается по самой широкой цифре шрифта.

    Иначе надпись, отмеренная по `11:11`, не вмещает `88:88` — и на
    шрифте с разными цифрами лента дёргается каждую секунду.
    """
    if sys.platform != "win32" and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        pytest.skip("нет экрана: настоящей платформе Qt негде открыться (под Linux — xvfb-run)")

    completed = _run("шрифт")

    if completed.returncode == NO_PROPORTIONAL_FONT and sys.platform != "win32":
        pytest.skip(completed.stdout.strip())
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_the_seek_buttons_say_what_they_do():
    """Ключевое требование: у кнопок перемотки есть подпись, и они делают написанное.

    На старом коде под лентой стояли две круглые кнопки с одной стрелкой,
    и ни одной кнопки с подписью.
    """
    completed = _run("кнопки")

    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_chapters_are_marked_and_named_under_the_mouse():
    """Ключевое требование: засечки глав на месте, мышь называет главу, перемотка как была."""
    completed = _run("главы")

    assert completed.returncode == 0, completed.stdout + completed.stderr


# --------------------------------------------------------------- отдельный процесс


def _prepare(offscreen: bool):
    """Движок QML с оформлением и путями проекта."""
    root = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(root / "src"))
    if offscreen:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import Property, QObject, QtMsgType, Signal, Slot, qInstallMessageHandler
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import QQmlEngine, qmlRegisterSingletonInstance

    from mediadl.config.theme import load_pack
    from mediadl.utils.formatting import format_duration
    from mediadl.utils.paths import qml_root
    from mediadl.watch.chapters import name_at

    def collect(mode, _context, message):
        noisy = (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)
        if mode in noisy and ".qml:" in message:
            COMPLAINTS.append(message)

    qInstallMessageHandler(collect)

    class StubTheme(QObject):
        changed = Signal()
        _pack = load_pack().tokens()

        tokens = Property("QVariantMap", lambda _self: StubTheme._pack, notify=changed)

    class StubPlayback(QObject):
        """Ровно то, что читает лента: время, главы, шаг и перемотка."""

        changed = Signal()

        def __init__(self) -> None:
            super().__init__()
            # Куда просили перемотать — по порядку нажатий.
            self.sought: list[float] = []
            # Главы открытого файла — так, как их отдаёт контроллер.
            self.marks: list[dict] = []

        def show_chapters(self, marks: list[dict]) -> None:
            self.marks = marks
            self.changed.emit()

        seekStep = Property(int, lambda _self: STUB_SEEK_STEP, notify=changed)
        chapterMarks = Property("QVariantList", lambda self: self.marks, notify=changed)

        @Slot(float, result=str)
        def timeText(self, seconds: float) -> str:
            return format_duration(max(0.0, seconds))

        @Slot(float, "QVariantList", result=str)
        def timelineText(self, seconds: float, marks: list) -> str:
            # Договор тот же — строка из секунды и засечек, — но по этой
            # строке видно и главу, и секунду под мышью.
            return f"{name_at(marks, seconds) or 'без главы'} @ {seconds:.0f}"

        @Slot(float)
        def seekBy(self, seconds: float) -> None:
            self.sought.append(seconds)

    application = QGuiApplication.instance() or QGuiApplication([])
    # Ссылку на оформление держим сами: Qt её на синглтон не берёт.
    theme = StubTheme()
    qmlRegisterSingletonInstance(StubTheme, "MdaTheme", 1, 0, "ThemeSource", theme)
    engine = QQmlEngine()
    engine.addImportPath(str(qml_root()))
    return application, engine, theme, StubPlayback(), qml_root()


def _verdict(problems: list[str]) -> int:
    """Итог захода: свои находки и жалобы QML. Ноль — всё хорошо."""
    found = problems + COMPLAINTS
    if found:
        print("\n".join(found))
        return 1
    return 0


def _open_bar(engine, qml, stub, properties: dict):
    """Лента в окне `offscreen`: без окна ряды не раскладывают детей.

    Окно не показывается человеку — платформа `offscreen`. Компонент
    возвращается вместе с лентой, чтобы жить столько же, сколько она.
    """
    from PySide6.QtCore import QUrl
    from PySide6.QtQml import QQmlComponent
    from PySide6.QtQuick import QQuickWindow

    component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml / "components/PlaybackBar.qml")))
    bar = component.createWithInitialProperties({
        "width": BAR_WIDTH,
        "controller": stub,
        "clipOpen": True,
        **properties,
    })
    errors = [error.toString() for error in component.errors()]
    if errors:
        raise SystemExit("\n".join(errors))
    if bar is None:
        raise SystemExit("Лента не создалась, а об ошибках QML не сообщил")

    window = QQuickWindow()
    window.setWidth(BAR_WIDTH)
    window.setHeight(200)
    # Через свойство: лента собрана до того, как PySide узнал про QtQuick.
    bar.setProperty("parent", window.contentItem())
    window.show()
    return component, bar, window, _count_frames(window)


def _count_frames(window) -> list[int]:
    """Счётчик отрисованных кадров окна."""
    frames = [0]
    window.frameSwapped.connect(lambda: frames.__setitem__(0, frames[0] + 1))
    return frames


def _settle(window, frames: list[int]) -> None:
    """Дождаться двух кадров.

    Раскладка пересчитывается при отрисовке кадра, а не по processEvents:
    без кадра координаты остаются нулями. Кадра два — ряд меняет ширину
    надписи, и лента раскладывается уже после неё.
    """
    from PySide6.QtCore import QEventLoop, QTimer

    for _ in range(2):
        loop = QEventLoop()
        window.frameSwapped.connect(loop.quit)
        QTimer.singleShot(5000, loop.quit)
        before = frames[0]
        window.update()
        loop.exec()
        window.frameSwapped.disconnect(loop.quit)
        if frames[0] == before:
            raise SystemExit("окно не отрисовало кадр — замер не состоялся")


def _timeline_of(bar):
    """Ползунок ленты — ровно один."""
    from PySide6.QtQuick import QQuickItem

    sliders = [
        item for item in bar.findChildren(QQuickItem)
        if item.property("objectName") == "timelineSlider"
    ]
    if len(sliders) != 1:
        raise SystemExit(f"на ленте нашлось {len(sliders)} полос перемотки вместо одной")
    return sliders[0]


def _measure_place() -> int:
    """Сдвиг ленты, когда бегущее время переходит через час. Ноль — стоит."""
    application, engine, theme, stub, qml = _prepare(offscreen=True)
    component, bar, window, frames = _open_bar(
        engine, qml, stub, {"duration": LONG_CLIP_SEC, "position": 5.0}
    )
    slider = _timeline_of(bar)

    _settle(window, frames)
    started = slider.property("x")
    bar.setProperty("position", LONG_CLIP_SEC)
    _settle(window, frames)
    after_an_hour = slider.property("x")

    window.close()
    del slider, bar, component, engine, window, application, theme

    problems: list[str] = []
    if abs(after_an_hour - started) > 0.5:
        problems.append(
            f"Лента уехала на {after_an_hour - started:.0f} точек: "
            f"{started:.0f} → {after_an_hour:.0f}. "
            "Место под время задаётся длительностью (TimeLabel.roomFor)."
        )
    return _verdict(problems)


def _press_seek_buttons() -> int:
    """Кнопки перемотки подписаны, стоят по краям и перематывают на шаг."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtQuick import QQuickItem
    from PySide6.QtTest import QTest

    application, engine, theme, stub, qml = _prepare(offscreen=True)
    component, bar, window, frames = _open_bar(
        engine, qml, stub, {"duration": 600.0, "position": 300.0}
    )
    _settle(window, frames)

    # Лента — аргументом по умолчанию, а не замыканием: в конце её
    # убирают раньше приложения, и замыкание осталось бы без неё.
    def left_edge(item, parent=bar) -> float:
        return item.mapToItem(parent, QPointF(0, 0)).x()

    buttons = sorted(
        (
            item for item in bar.findChildren(QQuickItem)
            if item.metaObject().className().startswith("AppButton")
            and item.property("visible")
        ),
        key=left_edge,
    )
    if len(buttons) != 2:
        return _verdict([
            f"Под лентой {len(buttons)} обычных кнопок с подписью вместо двух: "
            "перемотка снова без слов (SeekButtons.qml)."
        ])

    problems: list[str] = []
    texts = [button.property("text") for button in buttons]
    wanted = [f"−{STUB_SEEK_STEP} сек", f"+{STUB_SEEK_STEP} сек"]
    if texts != wanted:
        problems.append(f"подписи {texts}, а нужны {wanted}")

    icons = [button.property("iconName") for button in buttons]
    if icons != ["seekBack", "seekForward"]:
        problems.append(f"значки {icons}, а нужны стрелки по кругу")

    back, forward = buttons
    if abs(left_edge(back)) > 0.5:
        problems.append(f"«назад» стоит не у левого края, а на {left_edge(back):.0f}")
    right_edge = left_edge(forward) + forward.property("width")
    if abs(right_edge - BAR_WIDTH) > 0.5:
        problems.append(f"«вперёд» кончается на {right_edge:.0f}, а не у правого края")

    for button in buttons:
        middle = button.mapToScene(
            QPointF(button.property("width") / 2, button.property("height") / 2)
        ).toPoint()
        QTest.mouseClick(
            window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, middle
        )
        application.processEvents()
    if stub.sought != [-STUB_SEEK_STEP, STUB_SEEK_STEP]:
        problems.append(
            f"щелчки попросили перемотку {stub.sought}, "
            f"а нужно [-{STUB_SEEK_STEP}, {STUB_SEEK_STEP}]"
        )

    window.close()
    del back, forward, buttons, bar, component, engine, window, application, theme
    return _verdict(problems)


def _chapters_on_the_bar() -> int:
    """Засечки — там, куда перемотает щелчок; мышь называет главу под собой."""
    from PySide6.QtCore import QObject, QPointF, Qt
    from PySide6.QtTest import QTest

    application, engine, theme, stub, qml = _prepare(offscreen=True)
    stub.show_chapters(FILM_MARKS)
    component, bar, window, frames = _open_bar(
        engine, qml, stub, {"duration": FILM_SEC, "position": 0.0}
    )
    _settle(window, frames)
    slider = _timeline_of(bar)
    handle = slider.property("handle")
    sought: list[float] = []
    bar.seekRequested.connect(sought.append)

    tips = {
        item.objectName() or item.metaObject().className(): item
        for item in bar.findChildren(QObject)
        if "ToolTip" in item.metaObject().className()
    }
    chapter_tip = tips.get("chapterTip")
    slider_hint = tips.get("QQuickToolTipAttached")
    if chapter_tip is None or slider_hint is None:
        return _verdict([f"на ленте не нашлось обеих подсказок: {sorted(tips)}"])

    def middle_x(item, parent=slider) -> float:
        return item.mapToItem(parent, QPointF(item.property("width") / 2, 0)).x()

    def marks_shown(root=slider) -> list:
        # По дереву отрисовки, а не по детям-объектам: у элементов,
        # созданных Repeater, родителя-объекта нет, и `findChildren` их не
        # видит — проверка молча нашла бы ноль засечек при любой поломке.
        found = []
        waiting = list(root.childItems())
        while waiting:
            item = waiting.pop()
            waiting.extend(item.childItems())
            if item.property("objectName") == "sliderMark" and item.isVisible():
                found.append(item)
        return sorted(found, key=middle_x)

    def point_at(x: float, parent=slider):
        return parent.mapToScene(QPointF(x, parent.property("height") / 2)).toPoint()

    problems: list[str] = []
    marks = marks_shown()
    if len(marks) != 2:
        return _verdict([
            f"на ленте {len(marks)} засечек вместо двух: глава с нуля засечки не даёт, "
            "остальные две — дают"
        ])
    chase, finale = (middle_x(mark) for mark in marks)

    # Засечка стоит там же, где встала бы ручка на этой секунде: иначе
    # щелчок по засечке перематывал бы не к началу главы.
    for place, start in ((chase, 150.0), (finale, 450.0)):
        bar.setProperty("position", start)
        _settle(window, frames)
        if abs(place - middle_x(handle)) > 1.0:
            problems.append(
                f"засечка {start:.0f} с стоит на {place:.0f}, "
                f"а ручка на этой секунде — на {middle_x(handle):.0f}"
            )
    bar.setProperty("position", 0.0)
    _settle(window, frames)

    # Мышь над «Финалом», чуть правее засечки. Какая там секунда — по
    # самим засечкам, а не по формуле ленты: проверка своя, не списанная.
    x = finale + 30
    expected = 150.0 + (x - chase) * (450.0 - 150.0) / (finale - chase)
    QTest.mouseMove(window, point_at(x), 10)
    # Своя подсказка ползунка показывается через четверть секунды —
    # ждём дольше, чтобы её отсутствие что-то значило.
    QTest.qWait(400)
    said = str(chapter_tip.property("text") or "")
    name, _at, second = said.partition(" @ ")
    if not chapter_tip.property("visible"):
        problems.append("мышь над лентой с главами, а подсказки с главой нет")
    elif name != "Финал" or abs(float(second or "nan") - expected) > 1.0:
        problems.append(f"под мышью «{said}», а ждали «Финал @ {expected:.0f}»")
    if slider_hint.property("visible"):
        problems.append("над лентой с главами висят две подсказки: глава и нынешнее место")

    # Щелчок ровно по засечке перематывает к началу главы. Засечка внутри
    # ползунка мышь не отнимет — ползунок сам перехватывает нажатия своих
    # детей. Отнять может слой поверх ленты, и тогда щелчок не дойдёт.
    QTest.mouseClick(
        window, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point_at(chase)
    )
    application.processEvents()
    if len(sought) != 1 or abs(sought[0] - 150.0) > 2.0:
        problems.append(f"щелчок по засечке «Погони» попросил перемотку {sought}, а не ~150")

    # Глав нет — нет ни засечек, ни подсказки с главой, а над лентой снова
    # видно нынешнее место, как было до глав.
    stub.show_chapters([])
    _settle(window, frames)
    QTest.mouseMove(window, point_at(10), 10)
    QTest.mouseMove(window, point_at(x), 10)
    QTest.qWait(400)
    if marks_shown():
        problems.append("глав нет, а засечки на ленте остались")
    if chapter_tip.property("visible"):
        problems.append("глав нет, а подсказка с главой показывается")
    if not slider_hint.property("visible"):
        problems.append("глав нет, а над лентой не видно нынешнего места")

    window.close()
    del marks, handle, slider, chapter_tip, slider_hint, tips
    del bar, component, engine, window, application, theme
    return _verdict(problems)


def _any_proportional_family(families: list[str]) -> str:
    """Первый установленный шрифт, у которого цифры разной ширины.

    Список Windows-шрифтов выше — предпочтение, а не условие: на Linux их
    нет, а шрифт с разными цифрами там бывает. Для выбора шрифта грубой
    меры хватает; саму проверку ведёт надпись своим замером.
    """
    from PySide6.QtGui import QFont, QFontMetricsF

    for name in families:
        font = QFont(name)
        font.setPixelSize(FONT_AFTER_CHANGE_PX)
        metrics = QFontMetricsF(font)
        if len({metrics.horizontalAdvance(digit) for digit in "0123456789"}) > 1:
            return name
    return ""


def _measure_font() -> int:
    """Хватает ли отведённого места самой широкой цифре. Ноль — хватает.

    Меряем одним и тем же способом: `neededWidth` — сколько надпись
    занимает в ряду, `implicitWidth` — сколько она занимает на самом деле
    нынешней строкой. Второе спрашивать у `QFontMetrics` нельзя: он
    округляет глифы по-своему, и разница в четыре точки взялась бы из
    способа замера, а не из шрифта.
    """
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtQml import QQmlComponent

    application, engine, theme, _stub, qml = _prepare(offscreen=False)

    installed = QFontDatabase.families()
    family = next((name for name in PROPORTIONAL_FONTS if name in installed), "")
    family = family or _any_proportional_family(installed)
    if not family:
        print(
            "Не нашлось ни одного шрифта с цифрами разной ширины: ни "
            + ", ".join(PROPORTIONAL_FONTS)
            + ", ни среди установленных — мерить нечем"
        )
        return NO_PROPORTIONAL_FONT

    component = QQmlComponent(engine, QUrl.fromLocalFile(str(qml / "components/TimeLabel.qml")))
    # Место отмеряно по самым узким цифрам: если ширину считают по строке,
    # а не по самой широкой цифре, на `00:00` его не хватит.
    label = component.createWithInitialProperties({"text": "11:11", "roomFor": "11:11"})
    errors = [error.toString() for error in component.errors()]
    if errors:
        return _verdict(errors)
    if label is None:
        return _verdict(["Надпись не создалась, а об ошибках QML не сообщил"])
    before = label.property("neededWidth")

    # Набор оформления сменил шрифт — на заметно более крупный, чем
    # встроенный: место, оставшееся от прежнего, ему точно мало.
    font = QFont(family)
    font.setPixelSize(FONT_AFTER_CHANGE_PX)
    label.setProperty("font", font)
    room = label.property("neededWidth")

    widths: dict[str, float] = {}
    for digit in "0123456789":
        label.setProperty("text", f"{digit}{digit}:{digit}{digit}")
        widths[digit] = label.property("implicitWidth")

    chosen = label.property("widestDigit")
    del label, component, engine, application, theme

    if len(set(widths.values())) == 1:
        return _verdict([f"у шрифта {family} цифры одинаковой ширины — проверять нечего"])

    problems: list[str] = []
    widest = max(widths, key=lambda digit: widths[digit])
    if room + 0.5 < widths[widest]:
        problems.append(
            f"Надпись заняла {room:.1f} точек (до смены шрифта {before:.1f}), "
            f"а {widest * 2}:{widest * 2} шрифта {family} требует {widths[widest]:.1f}; "
            f"самой широкой цифрой надпись сочла {chosen}. Место считается по "
            "самой широкой цифре и перемеряется при смене шрифта (TimeLabel.measureRoom)."
        )
    return _verdict(problems)


MODES = {
    "место": _measure_place,
    "шрифт": _measure_font,
    "кнопки": _press_seek_buttons,
    "главы": _chapters_on_the_bar,
}


if __name__ == "__main__":
    sys.exit(MODES[sys.argv[1] if len(sys.argv) > 1 else "место"]())
