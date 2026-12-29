# Образ сборки Linux-версии MDA: AppImage для x86_64.
#
# База — Ubuntu 22.04: на ней glibc 2.35, и собранное здесь запускается на
# всём, что новее, — Ubuntu 22.04 и 24.04, Fedora, SteamOS 3.7 (glibc 2.37).
# Собранное на системе новее не запустилось бы на тех, что старше
# (docs/LINUX_PLAN.md, раздел 5.2).
#
# Код проекта в образ не копируется: его подключает scripts/build_linux.ps1
# томом только для чтения. Образ несёт инструменты и закреплённую libmpv.
FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Python 3.12 — тот же, на котором собирается Windows-версия. В Ubuntu 22.04
# своего 3.12 нет, он приходит из PPA deadsnakes.
RUN apt-get update \
 && apt-get install -y --no-install-recommends software-properties-common gpg-agent ca-certificates \
 && add-apt-repository -y ppa:deadsnakes/ppa \
 && apt-get update \
 && apt-get install -y --no-install-recommends python3.12 python3.12-dev python3.12-venv \
 && rm -rf /var/lib/apt/lists/*

# Чем собирается libmpv и что ей нужно. FFmpeg — системный 4.4: его
# библиотеки уедут внутрь AppImage вместе с libmpv.
#
# Библиотеки Qt, без которых PyInstaller не разберёт зависимости модулей
# PySide6, — тоже здесь: что найдено при сборке, то и уедет. libxcb-cursor0
# нужна Qt на X11 с версии 6.5, а в чистой Ubuntu её нет — пусть едет с нами.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential meson ninja-build pkg-config python3 file xz-utils \
      libavcodec-dev libavformat-dev libavutil-dev libswscale-dev \
      libswresample-dev libavfilter-dev libass-dev zlib1g-dev libjpeg-dev \
      liblcms2-dev libuchardet-dev \
      libx11-dev libxext-dev libxinerama-dev libxrandr-dev libxss-dev \
      libxpm-dev libxv-dev libxkbcommon-dev libwayland-dev wayland-protocols \
      libegl-dev libgl-dev libgbm-dev libdrm-dev libva-dev libvdpau-dev \
      libpulse-dev libasound2-dev \
      libgl1 libegl1 libxkbcommon-x11-0 libfontconfig1 libdbus-1-3 \
      libglib2.0-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
      libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 \
      libxcb-xinerama0 libxcb-xkb1 libxrender1 libxi6 libsm6 libice6 \
 && rm -rf /var/lib/apt/lists/*

# libmpv — своя сборка, закреплена так же, как проигрыватель Windows: новая
# версия приходит только сборкой приложения после живых проверок (CLAUDE.md,
# «что проверка годности не видит, на лету не обновляется»). 0.35.1 — первая
# с ABI 2 (MPV_API_MAJOR) и последняя, что собирается с FFmpeg 4.4 без
# libplacebo. Lua и прочее лишнее выключено: ссылки разбирает приложение
# через yt-dlp (`ytdl=no`).
ARG MPV_VERSION=0.35.1
ARG MPV_SHA256=41df981b7b84e33a2ef4478aaf81d6f4f5c8b9cd2c0d337ac142fc20b387d1a9
ADD --checksum=sha256:${MPV_SHA256} \
    https://github.com/mpv-player/mpv/archive/refs/tags/v${MPV_VERSION}.tar.gz /tmp/mpv.tar.gz
RUN mkdir /tmp/mpv && tar -xzf /tmp/mpv.tar.gz -C /tmp/mpv --strip-components=1 \
 && cd /tmp/mpv \
 && meson setup build --prefix=/opt/mpv --libdir=lib --buildtype=release \
      -Dlibmpv=true -Dcplayer=false \
      -Dlua=disabled -Djavascript=disabled -Dlibplacebo=disabled \
      -Dvulkan=disabled -Dshaderc=disabled -Dspirv-cross=disabled \
      -Dpipewire=disabled \
      -Dlibarchive=disabled -Dcdda=disabled -Ddvdnav=disabled -Dlibbluray=disabled \
      -Dsdl2=disabled -Dvapoursynth=disabled -Drubberband=disabled -Dzimg=disabled \
      -Dcaca=disabled -Dsixel=disabled -Djack=disabled -Dopenal=disabled \
      -Dmanpage-build=disabled -Dhtml-build=disabled -Dpdf-build=disabled \
 && ninja -C build install \
 && rm -rf /tmp/mpv /tmp/mpv.tar.gz \
 && test -f /opt/mpv/lib/libmpv.so.2

# Зависимости приложения — ровно те, что в pyproject.toml, и PyInstaller той
# же версии, что собирает Windows-сборку.
ARG PYINSTALLER_VERSION=6.22.3
COPY pyproject.toml /tmp/pyproject.toml
COPY packaging/security-constraints.txt /tmp/security-constraints.txt
RUN python3.12 -m venv /opt/venv \
 && /opt/venv/bin/python - <<'EOF'
import os
import subprocess
import sys
import tomllib

with open("/tmp/pyproject.toml", "rb") as source:
    project = tomllib.load(source)["project"]
subprocess.run(
    [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-c", "/tmp/security-constraints.txt",
     *project["dependencies"], f"pyinstaller=={os.environ['PYINSTALLER_VERSION']}"],
    check=True,
)
EOF

COPY linux/media_probe_sandbox.c linux/build_media_probe.py /tmp/mda-media-probe/
RUN python3.12 /tmp/mda-media-probe/build_media_probe.py --output /opt/mda-media-probe \
 && rm -rf /tmp/mda-media-probe

# appimagetool и среда запуска type-2. Среда — статическая: ей не нужна
# libfuse2, которую SteamOS собирается убрать (раздел 5.2 плана). Обе
# закреплены суммой издателя; appimagetool сам запускается распаковкой,
# потому что FUSE в контейнере нет.
ARG APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
ARG RUNTIME_SHA256=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
ADD --checksum=sha256:${APPIMAGETOOL_SHA256} \
    https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage \
    /opt/appimage/appimagetool
ADD --checksum=sha256:${RUNTIME_SHA256} \
    https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64 \
    /opt/appimage/runtime-x86_64
RUN chmod 755 /opt/appimage/appimagetool

ENV APPIMAGE_EXTRACT_AND_RUN=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    QT_QPA_PLATFORM=offscreen \
    PATH=/opt/venv/bin:$PATH
