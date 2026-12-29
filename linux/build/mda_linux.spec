# -*- mode: python ; coding: utf-8 -*-
"""Сборка Linux-версии MDA в каталог приложения — основа AppImage.

Запускается внутри образа linux/build/Dockerfile скриптом linux/build/build.sh,
а тот — из scripts/build_linux.ps1. Руками звать незачем.

Что у сборок общее — данные, скрытые импорты, исключения, отсев лишнего
Qt, — читается из packaging/mda.spec разбором, а не переписывается сюда:
две копии списков разошлись бы на первой же правке одной из них, и
узнали бы об этом по пропавшему файлу у человека. Своё у Linux только
три вещи: компоненты из раздела «linux» описи, libmpv своей сборки и
отсев системных библиотек, которые обязана дать сама система.
"""

import ast
import json
import os
import sys
from pathlib import Path

# ------------------------------------------------------------------ пути

SPEC_DIR = Path(SPECPATH).resolve()
ROOT = SPEC_DIR.parents[1]
WINDOWS_SPEC = ROOT / "packaging" / "mda.spec"
# Сборщик кладёт копию исходников с файлом _build.py рядом: рабочая копия
# подключена в контейнер только для чтения.
SRC = Path(os.environ.get("MDA_SRC") or ROOT / "src")
VENDOR = ROOT / "vendor-linux"
LIBMPV = Path(os.environ.get("MDA_LIBMPV") or "/opt/mpv/lib/libmpv.so.2")

APP_NAME = "MDA"


def _shared(name):
    """Значение из Windows-спеки: одно на обе сборки."""
    tree = ast.parse(WINDOWS_SPEC.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == name for target in node.targets
        ):
            # Списки там — литералы, кроме datas: у него пути от корня
            # проекта. Вычисляется он с теми же именами, что и там.
            scope = {"str": str, "SRC": SRC, "ROOT": ROOT, "SPEC_DIR": WINDOWS_SPEC.parent}
            return eval(compile(ast.Expression(node.value), str(WINDOWS_SPEC), "eval"), scope)
    raise SystemExit(f"В packaging/mda.spec нет {name} — Linux-сборке не из чего взять список")


# ------------------------------------------------------------------ данные и компоненты

datas = _shared("datas")

# Совместимый плагин едет внутри AppImage. Приложение показывает установку
# только на SteamOS с уже установленным Decky и передаёт архив его локальному
# API; отдельный файл пользователю больше не нужен.
DECKY_ARCHIVE = ROOT / "linux" / "builds" / "MDA.zip"
if not DECKY_ARCHIVE.is_file():
    raise SystemExit("Не собран встроенный плагин Decky: linux/builds/MDA.zip")
datas.append((str(DECKY_ARCHIVE), "mediadl"))

# Компоненты — из раздела «linux» описи, как Windows берёт свой раздел.
# Статические файлы идут данными: PyInstaller не станет искать у них
# зависимостей, которых нет.
_manifest = json.loads((ROOT / "packaging" / "components.json").read_text(encoding="utf-8"))
sys.path.insert(0, str(ROOT / "scripts"))
from vendor_integrity import is_ready

for component in _manifest["linux"]:
    if not is_ready(component, VENDOR):
        raise SystemExit(
            f"Нарушена целостность компонента {component['name']}.\n"
            "Выполните: python linux/fetch_components.py"
        )
    for entry in component["files"]:
        source = VENDOR / entry["target"]
        if not source.is_file():
            raise SystemExit(
                f"Не найден компонент {source.name}.\n"
                f"Выполните: python linux/fetch_components.py"
            )
        datas.append((str(source), component["destination"]))

# libmpv — наоборот, двоичной зависимостью: тогда PyInstaller соберёт и её
# библиотеки (FFmpeg 4.4, libass и прочие) в корень _internal, где их
# найдёт загрузчик. Сама libmpv ложится туда же — там её ищет utils/paths.
if not LIBMPV.is_file():
    raise SystemExit(f"Не найдена libmpv своей сборки: {LIBMPV}")
binaries = [(str(LIBMPV), ".")]
MEDIA_PROBE = Path(os.environ.get("MDA_MEDIA_PROBE") or "/opt/mda-media-probe")
if not MEDIA_PROBE.is_file():
    raise SystemExit(f"Не собран native media guard: {MEDIA_PROBE}")
binaries.append((str(MEDIA_PROBE), "."))

hiddenimports = _shared("hiddenimports")
excludes = _shared("excludes")

# ------------------------------------------------------------------ анализ

a = Analysis(
    [str(SRC / "mediadl" / "app" / "main.py")],
    pathex=[str(SRC)],
    binaries=binaries,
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

_UNWANTED = _shared("_UNWANTED")

# Библиотеки, которые обязана дать система, а не мы. Своя копия здесь хуже
# отсутствующей: драйвер видеокарты (Mesa) грузится в наш процесс и ждёт
# libstdc++ и libdrm своей системы, а не старше; fontconfig и ALSA читают
# системные настройки своего же формата. Список — по образцу excludelist
# проекта AppImage. Всё это есть в любом Linux с рабочим столом.
_HOST_LIBRARIES = (
    "libGL.so", "libEGL.so", "libGLX.so", "libGLX_", "libGLdispatch.so", "libOpenGL.so",
    "libdrm.so", "libgbm.so",
    "libX11.so", "libX11-xcb.so", "libxcb.so.",
    "libwayland-client.so", "libwayland-cursor.so", "libwayland-egl.so", "libwayland-server.so",
    "libasound.so", "libfontconfig.so", "libfreetype.so", "libharfbuzz.so",
    # Аудио на Linux идёт через PulseAudio/ALSA. Старая libpipewire из образа
    # Ubuntu несовместима с загружаемыми ею SPA-модулями SteamOS и роняет
    # player-host при перечислении устройств. Не позволяем ей вернуться в
    # AppImage транзитивно даже после изменения пакетов сборочного образа.
    "libpipewire-0.3.so", "libspa-",
    "libexpat.so", "libz.so", "libstdc++.so", "libgcc_s.so",
)


def _is_unwanted(destination):
    lowered = destination.lower().replace("\\", "/")
    if any(marker in lowered for marker in _UNWANTED):
        return True
    return Path(destination).name.startswith(_HOST_LIBRARIES)


_before = len(a.binaries) + len(a.datas)
a.binaries = [entry for entry in a.binaries if not _is_unwanted(entry[0])]
a.datas = [entry for entry in a.datas if not _is_unwanted(entry[0])]
print(f"Отсеяно лишнего и системного: {_before - len(a.binaries) - len(a.datas)}")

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
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)
