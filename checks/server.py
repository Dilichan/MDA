"""Сервер комнат на своём порту — для проверок, не для боя.

Поднимает тот же ``server/app``, что уезжает на VPS, но с временным
каталогом под видео и с потолком, который можно сделать нарочно маленьким:
так проверяется поведение при нехватке места, не дожидаясь, пока диск
заполнится по-настоящему.

Запуск::

    .venv\\Scripts\\python.exe -m checks.server --port 8123 --ceiling 8388608

Останавливается по Ctrl+C. Каталог с видео удаляется вместе с окончанием
работы: при старте сервер и так чистит хранилище целиком.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from checks import sandbox

# Уровень для сборщика (см. checks/registry.py).
# Это сам сервер для локальных проверок, а не проверка.
BUILD_CHECK = "manual"


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--ceiling", type=int, default=0,
                        help="потолок на один файл в байтах, ноль — как в бою")
    parser.add_argument("--uploads", type=Path, default=None,
                        help="относительный каталог внутри песочницы, по умолчанию uploads")
    arguments = parser.parse_args()

    uploads = (sandbox.ROOT / (arguments.uploads or "uploads")).resolve()
    diagnostics = sandbox.ROOT / "server-diagnostics"
    if (uploads == sandbox.ROOT or not uploads.is_relative_to(sandbox.ROOT)
            or uploads == diagnostics or diagnostics in uploads.parents
            or uploads in diagnostics.parents):
        parser.error("каталог видео должен быть отдельным подкаталогом песочницы проверки")
    if uploads.exists() and (not uploads.is_dir() or any(uploads.iterdir())):
        parser.error("проверка не очищает существующий непустой каталог")
    os.environ["WATCHSYNC_UPLOAD_DIR"] = str(uploads)
    os.environ["WATCHSYNC_DIAGNOSTICS_DIR"] = str(diagnostics)
    os.environ["WATCHSYNC_PORT"] = str(arguments.port)
    os.environ["WATCHSYNC_PUBLIC_BASE"] = f"http://127.0.0.1:{arguments.port}"
    if arguments.ceiling:
        os.environ["WATCHSYNC_MAX_FILE_BYTES"] = str(arguments.ceiling)

    print(f"сервер комнат на 127.0.0.1:{arguments.port}")
    print(f"видео складывается в {uploads}")
    if arguments.ceiling:
        print(f"потолок на файл: {arguments.ceiling} байт")
    print("адрес для приложения: ws://127.0.0.1:"
          f"{arguments.port}/ws\n")

    # Свои аргументы серверу показывать нельзя: он разбирает их сам и
    # ругается на чужие. Всё уже передано окружением.
    sys.argv = sys.argv[:1]
    from app.main import main as serve

    try:
        serve()
    except KeyboardInterrupt:
        print("\nостановлен")
    finally:
        failures = sandbox.cleanup()
    if failures:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
