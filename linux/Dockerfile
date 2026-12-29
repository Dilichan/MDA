# Окружение Linux для проверок MDA на машине сборки (Docker Desktop, WSL2).
#
# Образ несёт Python и библиотеки, а код проекта в него не копируется: его
# подключают томом при запуске (scripts/test_linux.ps1). Так правка кода не
# требует пересборки образа — только правка зависимостей.
#
# База — Debian 12 с Python 3.12: для проверок годится. Для сборки
# AppImage используется отдельный образ linux/build/Dockerfile.
FROM python:3.12-bookworm AS base

# Библиотеки, без которых Qt не поднимается даже на платформе offscreen,
# и шрифты с кириллицей. Cantarell — ради цифр разной ширины: у DejaVu все
# цифры одинаковые, и проверке ширины ленты перемотки мерить нечем.
# libmpv2 — проигрыватель для проверок из исходников. AppImage несёт свои
# компоненты; здесь utils/paths.find_library находит библиотеку Debian.
# Node/npm выполняют настоящий frontend Decky, иначе эти проверки уходят в skip.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libgl1 libegl1 libxkbcommon0 libxkbcommon-x11-0 libfontconfig1 \
      libdbus-1-3 libglib2.0-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
      libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 libxcb-shape0 \
      libxcb-xinerama0 libxcb-xkb1 libxrender1 libxi6 libsm6 libice6 \
      fonts-dejavu-core fonts-cantarell xvfb xauth libmpv2 ffmpeg libxtst6 nodejs npm \
 && rm -rf /var/lib/apt/lists/*

# Клиентские и тестовые зависимости берём из pyproject.toml. Совместные
# сценарии комнаты также поднимают настоящий локальный aiohttp-сервер,
# поэтому нужны также серверные тестовые зависимости (pytest-asyncio).
COPY pyproject.toml /tmp/pyproject.toml
RUN python - <<'EOF'
import subprocess
import sys
import tomllib

with open("/tmp/pyproject.toml", "rb") as source:
    project = tomllib.load(source)["project"]
wanted = project["dependencies"] + project["optional-dependencies"]["dev"]
subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", *wanted], check=True)
EOF
COPY server/requirements.txt server/requirements-dev.txt /tmp/mda-server/
RUN python -m pip install --no-cache-dir -r /tmp/mda-server/requirements-dev.txt

# Exercise the shipped reverse-proxy fragment against a real local nginx.
RUN apt-get update \
 && apt-get install -y --no-install-recommends nginx \
 && rm -rf /var/lib/apt/lists/*

# Код проекта не ставится пакетом: проверки, которые запускают себя
# отдельным процессом, находят mediadl по PYTHONPATH.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/mda/src \
    QT_QPA_PLATFORM=offscreen \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /mda

# Same compiled guard as the AppImage; source tests must exercise the native
# boundary, without building a tool in the GUI or using an insecure fallback.
COPY linux/media_probe_sandbox.c linux/build_media_probe.py /tmp/mda-media-probe/
RUN python /tmp/mda-media-probe/build_media_probe.py --output /usr/local/libexec/mda-media-probe \
 && rm -rf /tmp/mda-media-probe

FROM base AS wayland
RUN apt-get update \
 && apt-get install -y --no-install-recommends weston xwayland x11-utils pulseaudio pulseaudio-utils \
 && rm -rf /var/lib/apt/lists/*

FROM base AS standard
