#!/bin/sh
# Сборка AppImage внутри образа mda-linux-build (linux/build/Dockerfile).
#
# Зовёт scripts/build_linux.ps1: рабочая копия подключена в /mda только для
# чтения, готовые файлы ложатся в /out. AppImage служит payload установщика
# и автообновлений; человек получает тот же ELF под именем .run. AppRun
# выбирает внутри него установщик по имени запущенного файла.
set -eu
: "${MDA_APPIMAGE_NAME:?имя файла AppImage не задано}"
: "${MDA_RUN_NAME:?имя файла установщика не задано}"
: "${MDA_BUILD:?номер сборки не задан}"
: "${MDA_LINUX_VERSION:?версия Linux не задана}"
: "${MDA_LINUX_BUILD:?номер Linux-сборки не задан}"

work=/tmp/mda-build
rm -rf "$work"
mkdir -p "$work"

# Копия исходников с файлом сведений о сборке: в рабочую копию писать нельзя,
# а без _build.py приложение называло бы себя «из исходников».
cp -r /mda/src "$work/src"
cat > "$work/src/mediadl/_build.py" <<EOF
"""Сведения о сборке. Файл создаётся скриптом сборки — не редактируйте."""

BUILD_NUMBER = "$MDA_BUILD"
BUILD_DATE = "$(date '+%d.%m.%Y %H:%M')"
LINUX_VERSION = "$MDA_LINUX_VERSION"
LINUX_BUILD = "$MDA_LINUX_BUILD"
EOF

MDA_SRC="$work/src" MDA_LIBMPV=/opt/mpv/lib/libmpv.so.2 \
    pyinstaller /mda/linux/build/mda_linux.spec --noconfirm \
    --workpath "$work/pyi" --distpath "$work/dist"

app="$work/AppDir"
mkdir -p "$app/usr/lib"
mv "$work/dist/MDA" "$app/usr/lib/mda"

# Компоненты обязаны запускаться: бит исполнения ставим явно, по той же
# описи, по которой они попали в сборку.
python - "$app/usr/lib/mda/_internal" <<'EOF'
import json
import sys
from pathlib import Path

internal = Path(sys.argv[1])
manifest = json.loads(Path("/mda/packaging/components.json").read_text(encoding="utf-8"))
for component in manifest["linux"]:
    for entry in component["files"]:
        path = internal / component["destination"] / Path(entry["target"]).name
        path.chmod(0o755)
        print("исполняемый:", path.relative_to(internal))
EOF

cp /mda/linux/build/AppRun "$app/AppRun"
chmod 755 "$app/AppRun"
cp /mda/linux/desktop/mda.desktop "$app/mda.desktop"
cp /mda/src/mediadl/resources/icons/app.png "$app/mda.png"
cp /mda/linux/installer/uninstall.sh "$app/uninstall.sh"
python - "$MDA_LINUX_VERSION.$MDA_LINUX_BUILD" "$app/mda-installer.sh" <<'EOF'
import sys
from pathlib import Path

template = Path('/mda/linux/installer/mda-installer.sh').read_text(encoding='utf-8')
token = '@MDA_INSTALLER_VERSION@'
if template.count(token) != 1:
    raise SystemExit('В шаблоне установщика должна быть одна версия')
Path(sys.argv[2]).write_text(template.replace(token, sys.argv[1]), encoding='utf-8')
EOF
chmod 755 "$app/mda-installer.sh" "$app/uninstall.sh"
ln -s mda.png "$app/.DirIcon"

# Среда запуска — статическая type-2 из образа: appimagetool не ходит за ней
# в сеть, а AppImage не требует libfuse2.
ARCH=x86_64 /opt/appimage/appimagetool --no-appstream \
    --runtime-file /opt/appimage/runtime-x86_64 "$app" "/out/$MDA_APPIMAGE_NAME"

python /mda/linux/installer/build_run.py \
    --appimage "/out/$MDA_APPIMAGE_NAME" \
    --output "/out/$MDA_RUN_NAME"
echo "Готово: $MDA_RUN_NAME"
