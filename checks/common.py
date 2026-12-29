"""Общее для живых проверок: песочница, ожидание, отчёт.

Импортировать этот модуль нужно **до** ``mediadl``: он подменяет каталог
данных приложения на временный. Иначе проверка сохранит свои настройки
поверх пользовательских — контроллеры пишут их при каждом изменении
громкости.

Ожидание здесь везде через опрос цикла событий Qt, а не через ``sleep``:
проверки работают с настоящими сигналами, таймерами и сетью.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from checks import sandbox
from checks.sandbox import cleanup as cleanup_sandbox
from checks.sandbox import register_cleanup

from PySide6.QtCore import QEventLoop, QtMsgType, qInstallMessageHandler  # isort: skip

# Песочница этого запуска: стенды кладут сюда свои файлы, а каталог данных
# приложения лежит внутри неё. Удаляется в Report.finish() и при выходе.
SANDBOX = sandbox.ROOT

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mediadl.utils import paths  # isort: skip # noqa: E402

_database_module = sys.modules.get("mediadl.database.connection")
if getattr(_database_module, "_instance", None) is not None:
    raise RuntimeError("Живые проверки запускаются в отдельном процессе до открытия SQLite")
paths.is_portable.cache_clear()
paths.app_data_dir.cache_clear()
if paths.is_portable():
    raise RuntimeError("Живые проверки не поддерживают marker portable рядом с executable")

from mediadl.services import components  # isort: skip # noqa: E402

# Страницы приложения в порядке StackLayout из Main.qml — не в порядке
# бокового меню. Список один на все стенды, а его длина сверяется с
# `app_controller.PAGE_COUNT` тестом: пока списков было три, hardware.py
# обходил семь страниц из восьми и никогда не открывал «Серверы».
PAGES = (
    (0, "Новая загрузка"),
    (1, "Очередь"),
    (2, "История"),
    (3, "Настройки"),
    (4, "Конвертер"),
    (5, "Совместный просмотр"),
    (6, "Плеер"),
    (7, "Серверы"),
)

# Что обязано быть отвергнуто на входе — одна таблица на плеер и комнату.
# Пока их было две, четвёртый случай появился в одной и не появился в
# другой, и один из двух путей остался непроверенным.
JUNK_LINKS = (
    ("файловая ссылка отклонена", "file:///C:/Windows/win.ini"),
    ("ссылка на localhost отклонена", "http://127.0.0.1:8123/admin"),
    ("не-ссылка отклонена", "просто текст"),
)

# Отпечаток, который никакому серверу не принадлежит.
WRONG_FINGERPRINT = "sha256:" + "ab" * 32

# Компоненты ищутся тем же правилом, что у приложения (`paths.find_binary`):
# обновлённый сильнее поставочного, из исходников — vendor/. Нет файла —
# путь остаётся относительным именем, и `exists()` честно отвечает «нет».
FFMPEG = paths.find_binary("ffmpeg") or Path("ffmpeg.exe")
FFPROBE = paths.find_binary("ffprobe") or Path("ffprobe.exe")


# Как называются дорожки пробного файла. Стенд дорожек сверяется с этими
# же именами: переименование в одном месте не разъедется со сверкой.
CLIP_AUDIO_TITLES = ("Оригинал", "Дубляж")
CLIP_SUBTITLE_TITLES = ("Signs", "Полные")
# Главы ролика: две с именем и одна без — так их кладут программы
# записи. У безымянной главы mpv не отдаёт `title` вовсе.
CLIP_CHAPTER_TITLES = ("Вступление", "Погоня", "")


def clip_chapters(seconds: int) -> list[tuple[float, str]]:
    """Главы ролика: с какой секунды и как названа. Равными долями."""
    share = seconds / len(CLIP_CHAPTER_TITLES)
    return [(round(index * share, 3), title)
            for index, title in enumerate(CLIP_CHAPTER_TITLES)]


def clip_with_tracks(target: Path, *, seconds: int = 12, size: str = "640x360") -> str:
    """Собрать ролик с двумя озвучками и двумя дорожками субтитров.

    Нужен нескольким стендам: один проверяет, что выбранная дорожка
    доезжает до готового файла, другой — что окно выбора переживает
    пользователя, который жмёт всё подряд, третий — что спрятанный
    проигрыватель переживает смену серии. Заводить второй такой же
    сборщик нельзя: разойдутся, и стенды будут проверять разные файлы.

    ``size`` — размер кадра. Серия другого размера заставляет mpv заново
    настроить вывод, как настоящая смена серии.

    Возвращает пустую строку при успехе и объяснение при отказе.
    """
    lines = []
    for name, text in (("jpn.srt", "japanese"), ("rus.srt", "russian")):
        path = target.parent / name
        path.write_text(
            f"1\n00:00:01,000 --> 00:00:10,000\n{text}\n", encoding="utf-8"
        )
        lines.append(str(path))

    # Главы — отдельным входом FFmpeg: их читает mpv и рисует лента.
    chapters = target.parent / "главы.txt"
    blocks = [";FFMETADATA1"]
    starts = clip_chapters(seconds)
    for index, (start, title) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else seconds
        blocks += ["[CHAPTER]", "TIMEBASE=1/1000",
                   f"START={int(start * 1000)}", f"END={int(end * 1000)}"]
        if title:
            blocks.append(f"title={title}")
    chapters.write_text("\n".join(blocks) + "\n", encoding="utf-8")

    arguments = [
        str(FFMPEG), '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', f'testsrc2=size={size}:rate=24:duration={seconds}',
        # Тон у дорожек разный: по нему слышно, какая из них осталась.
        '-f', 'lavfi', '-i', f'sine=frequency=440:duration={seconds}',
        '-f', 'lavfi', '-i', f'sine=frequency=880:duration={seconds}',
        '-i', lines[0], '-i', lines[1], '-i', str(chapters),
        '-map', '0:v:0', '-map', '1:a:0', '-map', '2:a:0',
        '-map', '3:s:0', '-map', '4:s:0', '-map_chapters', '5',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-c:s', 'srt',
        '-metadata:s:a:0', 'language=jpn', '-metadata:s:a:0', f'title={CLIP_AUDIO_TITLES[0]}',
        '-metadata:s:a:1', 'language=rus', '-metadata:s:a:1', f'title={CLIP_AUDIO_TITLES[1]}',
        '-metadata:s:s:0', 'language=jpn', '-metadata:s:s:0', f'title={CLIP_SUBTITLE_TITLES[0]}',
        '-metadata:s:s:1', 'language=rus', '-metadata:s:s:1', f'title={CLIP_SUBTITLE_TITLES[1]}',
        str(target),
    ]
    done = subprocess.run(arguments, capture_output=True, text=True)
    if done.returncode != 0 or not target.is_file():
        return done.stderr.strip()[:200] or 'FFmpeg не собрал файл'
    return ''


def answer_track_questions(control) -> None:
    """Отвечать за человека на вопрос о дорожках — первой дорожкой.

    Вопрос гасит само действие: пока на него не ответили, ролики не
    добавлены и ничего не играет. Разметки в стенде нет, отвечать некому,
    и любой файл с двумя озвучками превращал проверку в проверку пустого
    списка — молча и с зелёным итогом.
    """
    def answer() -> None:
        rows = control.trackClips
        control.chooseTracks(
            [row["audio"][0]["value"] if row["audio"] else -1 for row in rows],
            [row["subtitles"][0]["value"] if row["subtitles"] else -1 for row in rows],
        )

    # Ссылку держим сами: связь сигнала с обычной функцией её не спасает.
    control._stand_answers_about_tracks = answer
    control.trackChoiceNeeded.connect(answer)


def components_present() -> bool:
    """Есть ли распакованные компоненты. Без них проверять нечего."""
    return FFMPEG.exists() and components.mpv_library_path() is not None


class Report:
    """Счётчик проверок и печать в терминал.

    Формат один на все проверки: раздел, строки «OK / СБОЙ», итог. По нему
    видно, что именно сломалось, без чтения кода проверки.
    """

    def __init__(self, title: str) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []
        print(f"\n=== {title} ===")

    def section(self, title: str) -> None:
        print(f"\n== {title} ==")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        (self.passed if ok else self.failed).append(name)
        mark = "OK  " if ok else "СБОЙ"
        tail = f" — {detail}" if detail and not ok else ""
        print(f"  [{mark}] {name}{tail}")
        return ok

    def note(self, text: str) -> None:
        print(f"  · {text}")

    def finish(self) -> int:
        """Напечатать итог и вернуть код возврата процесса."""
        for failure in cleanup_sandbox():
            self.failed.append(failure)
        print("\n== Итог ==")
        print(f"  пройдено: {len(self.passed)}, сбоев: {len(self.failed)}")
        for name in self.failed:
            print(f"  не прошло: {name}")
        return 1 if self.failed else 0


class Loop:
    """Цикл событий Qt, который можно крутить вручную."""

    def __init__(self) -> None:
        from PySide6.QtCore import QCoreApplication

        self.app = QCoreApplication.instance() or QCoreApplication([])
        self._flag = QEventLoop.ProcessEventsFlag.AllEvents

    # Сколько цикл событий работает за один оборот. Спать между вызовами
    # нельзя: Qt двигает сеть только внутри `processEvents`, и сон в десять
    # миллисекунд обрезал загрузку до сотни порций в секунду — восемьдесят
    # килобайт. Настоящий файл в такой проверке полз бы часами, и виноват
    # был бы не он.
    SLICE_MS = 20

    def pump(self, seconds: float) -> None:
        """Дать приложению поработать указанное время."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents(self._flag, self.SLICE_MS)

    def wait_for(self, condition: Callable[[], bool], seconds: float = 20.0) -> bool:
        """Ждать условия, крутя цикл событий. ``False`` — не дождались."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.app.processEvents(self._flag, self.SLICE_MS)
            if condition():
                return True
        return False


def register_shutdown_cleanup(owner, loop: Loop) -> Callable[[], None]:
    """Register one physical shutdown barrier, also usable before final metrics."""
    def close() -> None:
        owner.begin_shutdown()
        if not loop.wait_for(lambda: owner.drained, 30):
            raise RuntimeError(f"{type(owner).__name__} не завершил фоновые работы")

    register_cleanup(close)
    return close


def register_upload_cleanup(uploads, loop: Loop) -> None:
    """Keep the upload owner alive through terminal ACK and physical pool exit."""
    register_shutdown_cleanup(uploads, loop)


def gone(item) -> bool:
    """Элемента больше нет.

    Строки списка Qt переиспользует и удаляет: пока проверка собирала
    список целей, часть строк исчезла. Обращение к удалённому даёт
    RuntimeError, и это обычная жизнь списка, а не поломка.
    """
    import shiboken6

    return not shiboken6.isValid(item)


def offspring(item) -> list:
    """Дети элемента — и обычные, и визуальные.

    Строки списка Qt подвешивает к содержимому **визуально**:
    ``setParentItem`` не меняет владельца QObject. Обход только по
    ``children()`` не видит ни одной строки — а внутри них живут кнопки
    «отменить», «повторить» и «удалить запись».
    """
    kids = list(item.children())
    visual = getattr(item, "childItems", None)
    if visual is not None:
        known = set(kids)
        kids.extend(kid for kid in visual() if kid not in known)
    return kids


def walk(item, *, only_visible: bool = False, limit: int = 16):
    """Дерево элементов приложения сверху вниз, каждый ровно один раз.

    Учёт посещённых обязателен: элемент виден и как потомок QObject, и как
    визуальный потомок другого родителя. Обход без учёта заходит в одни и
    те же поддеревья снова и снова и не заканчивается.

    Множество хранит сами объекты, а не их ``id``: PySide6 отдаёт новую
    обёртку на каждый вызов, адреса освобождённых переиспользуются, и
    обход по ``id`` начинает пропускать живые элементы.

    ``only_visible`` не просто фильтр: в невидимую ветку обход не заходит
    вовсе. Семь страниц лежат в одном StackLayout, и без этого пришлось бы
    каждый раз пересчитывать шесть скрытых экранов.
    """
    seen: set = set()
    stack = [(item, 0)]
    while stack:
        current, depth = stack.pop()
        if depth >= limit:
            continue
        for child in offspring(current):
            if child in seen:
                continue
            seen.add(child)
            if only_visible and child.property("visible") is False:
                continue
            yield child
            stack.append((child, depth + 1))


def require_components(report: Report) -> bool:
    """Проверки бесполезны без FFmpeg и libmpv — сказать об этом прямо."""
    if components_present():
        return True
    report.check(
        "компоненты на месте",
        False,
        "нет vendor/ffmpeg или vendor/mpv — выполните scripts\\fetch_components.ps1",
    )
    return False


# ---------------------------------------------------------------- жалобы QML


class QmlComplaints(list):
    """Жалобы Qt на разметку: они не исключения, но означают поломку.

    Фильтр один на все стенды. Их было три, и они не совпадали: у одного
    стенда жалоба была сбоем, у другого проходила — и разницы никто не
    видел.
    """

    SERIOUS = (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg)

    def __init__(self) -> None:
        super().__init__()
        qInstallMessageHandler(self._collect)

    def _collect(self, mode, _context, message: str) -> None:
        if mode in self.SERIOUS and (".qml" in message or "QML" in message):
            self.append(message)

    def take(self) -> list[str]:
        """Забрать накопленное и начать с чистого листа."""
        found = list(self)
        self.clear()
        return found


# ---------------------------------------------------------------- запуск приложения


@dataclass
class Stand:
    """Поднятое приложение: всё, к чему стенд обращается дальше."""

    boot: Any
    application: Any
    qt: Any
    controllers: dict
    engine: Any
    window: Any


def start_application(*, prepare=None, before_window=None) -> Stand:
    """Поднять настоящее приложение тем же порядком на всех стендах.

    ``prepare(boot)`` — правки до создания приложения: набор оформления,
    живой акцент, атрибуты Qt. ``before_window(controllers)`` — то, что
    нужно до загрузки разметки: обезвредить контроллеры.

    Порядок был переписан в пяти стендах, и в одном уже пропал
    ``configure_high_dpi``: стенд проверял приложение, запущенное не тем
    путём, что у пользователя, — и проходил.
    """
    from mediadl.app.application import Application, configure_high_dpi
    from mediadl.app.bootstrap import bootstrap

    configure_high_dpi()
    boot = bootstrap()
    if prepare is not None:
        prepare(boot)
    application = Application(boot)
    register_cleanup(application._on_quit)
    qt = application.create([sys.argv[0]])
    controllers = application.build_controllers()
    if before_window is not None:
        before_window(controllers)
    engine = application.load_qml()
    window = engine.rootObjects()[0]
    return Stand(boot, application, qt, controllers, engine, window)


def transparent_window(*, hidden: bool = False) -> None:
    """Окно не показывать, но рисовать по-настоящему: прозрачное в углу.

    Приём хрупкий — за пределами мониторов Windows не рисует вовсе, — и
    потому живёт в одном месте, а не копией в каждом стенде. ``hidden``
    прячет окно совсем: так меряют расход в трее.
    """
    from PySide6.QtQml import QQmlApplicationEngine

    original = QQmlApplicationEngine.load

    def load_transparent(self, url):
        properties: dict[str, Any] = {"x": 0, "y": 0, "opacity": 0.0}
        if hidden:
            properties["visible"] = False
        self.setInitialProperties(properties)
        return original(self, url)

    QQmlApplicationEngine.load = load_transparent  # type: ignore[method-assign]


def count_frames(window) -> Callable[[], int]:
    """Счётчик показанных кадров: сколько раз окно отрисовалось."""
    frames = {"count": 0}
    window.frameSwapped.connect(lambda: frames.__setitem__("count", frames["count"] + 1))
    return lambda: frames["count"]


def block(seconds: float) -> None:
    """Дать приложению поработать, блокируясь по-настоящему.

    Не ``Loop.pump``: опрос сам будит процесс сто раз в секунду и меряет
    собственный шум вместо приложения. Для замеров расхода — только так.
    """
    from PySide6.QtCore import QTimer

    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()


# ---------------------------------------------------------------- геометрия


def rectangle(item) -> tuple[float, float, float, float]:
    """Место элемента в окне: левый верх, ширина и высота — у Qt, через mapToItem."""
    spot = item.mapToItem(None, 0, 0)
    return (spot.x(), spot.y(),
            float(item.property("width") or 0), float(item.property("height") or 0))


def centre(item) -> tuple[float, float]:
    """Центр элемента в координатах окна.

    У Qt, а не суммой x/y по цепочке родителей: та не знала ни прокрутки,
    ни переподвешенных строк списков и кликала мимо кнопок в строках.
    """
    left, top, width, height = rectangle(item)
    return left + width / 2, top + height / 2
