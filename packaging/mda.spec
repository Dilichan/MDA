# -*- mode: python ; coding: utf-8 -*-
"""Сборка MDA в каталог приложения.

Результат — папка `dist/MDA` со всем необходимым. Из неё установщик
Inno Setup собирает единственный файл для раздачи:
`Windows/builds/MDA-Setup-<версия>.exe`.

Режим каталога, а не одного файла. Раньше приложение раздавалось одним `.exe`,
и тогда FFmpeg приходилось скачивать при первом запуске: onefile распаковывает
всё содержимое во временный каталог при каждом старте, а с 383 МБ компонентов
запуск занимал бы минуты. С установщиком этой развилки нет — файлы лежат
распакованными, стартует приложение мгновенно, и из интернета оно ничего
не тянет.

Запуск:  pyinstaller packaging/mda.spec --noconfirm
"""

import json
import sys
from pathlib import Path


# ------------------------------------------------------------------ пути

SPEC_DIR = Path(SPECPATH).resolve()
ROOT = SPEC_DIR.parent
SRC = ROOT / "src"
VENDOR = ROOT / "vendor"

APP_NAME = "MDA"
ICON = SRC / "mediadl" / "resources" / "icons" / "app.ico"

# ------------------------------------------------------------------ данные

datas = [
    # Уведомления о лицензиях должны ехать в каждой готовой сборке, а не
    # оставаться только на странице исходников.
    (str(ROOT / "LICENSE"), "licenses"),
    (str(ROOT / "THIRD_PARTY_NOTICES.md"), "licenses"),
    (str(SRC / "mediadl" / "ui" / "qml"), "mediadl/ui/qml"),
    # Описание компонентов едет с приложением: по нему оно ищет свежие
    # версии FFmpeg, проигрывателя, Deno и yt-dlp. Держать этот список во
    # второй раз внутри кода — значит однажды разойтись с тем, по чему
    # собран установщик.
    (str(SPEC_DIR / "components.json"), "mediadl"),
    (str(SRC / "mediadl" / "resources"), "mediadl/resources"),
    # Сервер комнат едет вместе с приложением: оно ставит его на VPS
    # пользователя по одной кнопке. Это несколько сотен килобайт кода на
    # Python — тесты и окружение сюда не попадают.
    (str(ROOT / "server" / "app"), "mediadl/server/app"),
    (str(ROOT / "server" / "deploy"), "mediadl/server/deploy"),
    (str(ROOT / "server" / "requirements.txt"), "mediadl/server"),
]

# ------------------------------------------------------------------ компоненты
#
# FFmpeg, проигрыватель и Deno кладутся внутрь сборки, а не скачиваются приложением.
# Пути совпадают с тем, где их ищет `utils/paths.py`: в собранном виде
# `sys._MEIPASS` указывает на каталог `_internal`, поэтому FFmpeg попадает
# в `_internal/ffmpeg`, а libmpv — в корень `_internal`.
#
# Через `datas`, а не `binaries`: PyInstaller не станет разбирать
# стомегабайтные статические файлы в поисках зависимостей, которых у них нет.

# Список файлов и каталог назначения — из манифеста компонентов: пока они
# были переписаны здесь, переименование в манифесте оставляло сборку с
# прежним списком, а узнавали об этом по отсутствующему файлу при запуске.
_manifest = json.loads((ROOT / "packaging" / "components.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(ROOT / "scripts"))
from vendor_integrity import is_ready

for component in _manifest["components"]:
    if not is_ready(component, VENDOR):
        raise SystemExit(
            "Компоненты не соответствуют закреплённой описи. "
            "Выполните scripts\\fetch_components.ps1 перед сборкой."
        )
_components = [
    (VENDOR / entry["target"], component["destination"])
    for component in _manifest["components"]
    for entry in component["files"]
]

for source, destination in _components:
    if not source.is_file():
        raise SystemExit(
            f"Не найден компонент {source.name}.\n"
            f"Выполните: .\\scripts\\fetch_components.ps1"
        )
    datas.append((str(source), destination))

# ------------------------------------------------------------------ импорты

# yt-dlp внутри приложения больше нет: она приходит отдельным .exe со
# своими зависимостями внутри и обновляется сама. Собирать её сюда значило
# бы возить вторую копию — и ту, что нельзя обновить.
hiddenimports = [
    # Qt-модули, используемые из QML.
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickControls2",
    "PySide6.QtNetwork",
    "PySide6.QtWebSockets",
    "PySide6.QtDBus",  # logind PrepareForSleep импортируется в Linux-ветке
    "PySide6.QtSvg",
    "PySide6.QtOpenGL",
    # Прочее.
    "sqlite3",
]

# `distutils` исключать нельзя: собственный хук PyInstaller импортирует его
# первым и падает с ValueError. `shiboken6` — ядро биндингов PySide6.
excludes = [
    "tkinter", "pydoc_data", "test",
    "matplotlib", "numpy", "pandas", "PIL", "scipy", "IPython",
    # Инструменты разработки: pydantic тянет за собой mypy, а тот — ещё
    # мегабайт расширений. В готовом приложении им делать нечего.
    "mypy", "mypy_extensions", "ruff", "pytest", "_pytest", "setuptools", "pip",
    # yt-dlp и то, что она тянет за собой. Всё это уже лежит внутри
    # yt-dlp.exe, который приезжает с установщиком: вшитая копия не
    # обновляется и только весит.
    "yt_dlp", "yt_dlp_ejs", "curl_cffi", "websockets", "requests", "urllib3",
    "mutagen", "brotli", "certifi",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.Qt3DExtras", "PySide6.Qt3DAnimation",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtMultimediaWidgets",
    "PySide6.QtBluetooth", "PySide6.QtNfc", "PySide6.QtSerialPort", "PySide6.QtSensors",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtUiTools", "PySide6.QtTest",
    "PySide6.QtSql", "PySide6.QtPdf", "PySide6.QtPdfWidgets", "PySide6.QtSpatialAudio",
]

# ------------------------------------------------------------------ анализ

a = Analysis(
    [str(SRC / "mediadl" / "app" / "main.py")],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# ------------------------------------------------------------------ отсев лишнего
#
# Список `excludes` действует на уровне модулей Python, но хуки Qt тянут
# библиотеки как бинарные зависимости — так в сборку попадал
# Qt6WebEngineCore.dll на 190 МБ. Поэтому готовые списки файлов фильтруются
# по имени. Приложению нужны только Qt Quick, Qml и Quick Controls.
#
# opengl32sw.dll оставлен намеренно: это программный вывод на случай, когда
# Direct3D 11 недоступен (виртуальная машина, RDP).

_UNWANTED = (
    "qt6webengine", "qtwebengine", "webengineprocess",
    "qt6pdf", "qtpdf",
    "qt6quick3d", "qtquick3d",
    "qt63d", "qml/qt3d",
    "qt6charts", "qtcharts",
    "qt6datavisualization", "qtdatavisualization",
    "qt6graphs", "qtgraphs",
    "qt6sensors", "qt6serialport", "qt6bluetooth", "qt6nfc",
    "qt6designer", "qt6help", "qt6uitools", "qt6test",
    "qt6sql", "qt6spatialaudio",
)


def _is_unwanted(destination: str) -> bool:
    lowered = destination.lower().replace("\\", "/")
    return any(marker in lowered for marker in _UNWANTED)


_before = len(a.binaries) + len(a.datas)
a.binaries = [entry for entry in a.binaries if not _is_unwanted(entry[0])]
a.datas = [entry for entry in a.datas if not _is_unwanted(entry[0])]
print(f"Отсеяно неиспользуемых файлов Qt: {_before - len(a.binaries) - len(a.datas)}")

pyz = PYZ(a.pure)

# ------------------------------------------------------------------ каталог приложения

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                     # оконное приложение, без консоли
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON) if ICON.is_file() else None,
    version=str(SPEC_DIR / "version_info.txt"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
