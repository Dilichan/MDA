"""Скопировать готовый ELF AppImage под пользовательским именем ``.run``.

В AppDir уже лежит установщик. AppRun выбирает его по суффиксу ARGV0;
обычное имя ``.AppImage`` по-прежнему запускает приложение. Копирование
потоковое и атомарное: пользователь не увидит недописанный установщик.
"""

from __future__ import annotations

import argparse
import os
import shutil
from pathlib import Path

ELF_MAGIC = b"\x7fELF"


def build(*, appimage: Path, output: Path) -> None:
    if not appimage.is_file():
        raise FileNotFoundError(appimage)
    with appimage.open("rb") as source:
        if source.read(4) != ELF_MAGIC:
            raise ValueError("установщик .run должен начинаться с ELF AppImage")
        source.seek(0)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_name(f".{output.name}.{os.getpid()}.new")
        try:
            with temporary.open("wb") as destination:
                shutil.copyfileobj(source, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
            temporary.chmod(0o755)
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--appimage", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    build(**vars(arguments))
    print(f"Готово: {arguments.output.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
