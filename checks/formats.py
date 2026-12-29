"""Что ступени повтора просят у видеохостинга и что он на них отвечает.

Отказ 403 приходит не на выбор формата, а на сами дорожки: yt-dlp честно
перечисляет форматы, отдаёт адреса — и по этим адресам видеохостинг
говорит «нельзя». Подменённый yt-dlp такого не покажет: на нём видно
только то, что строки ступеней разные.

Здесь ступени идут на живую ссылку. Каждая сначала разбирается (какой
формат за ней стоит сегодня), потом качается на несколько мегабайт —
ровно до того места, где и приходил отказ. Целиком не качается ничего.

Запуск::

    .venv\\Scripts\\python.exe -m checks.formats https://youtu.be/PPhXvIVH61E
    .venv\\Scripts\\python.exe -m checks.formats ССЫЛКА
"""

from __future__ import annotations

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from checks.common import Report

from mediadl.config.settings import AppSettings  # isort: skip
from mediadl.downloader import ytdlp_cli  # isort: skip
from mediadl.downloader.exceptions import ErrorCode, classify  # isort: skip
from mediadl.watch.local_copy import format_ladder  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужна ссылка от пользователя и сеть.
BUILD_CHECK = "manual"

# Сколько байт достаточно, чтобы понять: дорожку отдают. Отказ приходит на
# первом же запросе, а качать ролик целиком проверке незачем.
PROBE_BYTES = 2 * 1024 * 1024


class _EnoughError(Exception):
    """Байт набралось достаточно — дальше качать нечего."""


def options_for(selector: str, folder: Path) -> list[str]:
    """Та же команда, что у приложения: проверяем его поведение, а не своё."""
    return [
        *ytdlp_cli.base_arguments(AppSettings()),
        "-f", selector,
        "-o", str(folder / "%(title).60B.%(ext)s"),
        "--no-continue",
        "--force-overwrites",
    ]


def resolve(url: str, selector: str) -> str:
    """Какой формат стоит за ступенью сегодня. Ничего не качает."""
    try:
        info = ytdlp_cli.describe_link(
            url, AppSettings(), extra=["-f", selector, "--simulate"]
        )
    except Exception as exc:
        return f"нечего выбрать ({classify(exc, url=url).code.value})"
    return str(info.get("format_id") or "?")


def probe(url: str, selector: str) -> tuple[bool, str]:
    """Отдаёт ли видеохостинг первые мегабайты этой ступени."""
    reached = {"enough": False}

    def watch(step: ytdlp_cli.Progress) -> None:
        if step.status == "downloading" and step.downloaded >= PROBE_BYTES:
            reached["enough"] = True

    folder = Path(tempfile.mkdtemp(prefix="mda-formats-"))
    try:
        done = ytdlp_cli.run_download(
            [*options_for(selector, folder), "--", url],
            on_progress=watch,
            # Взяли достаточно — останавливаем процесс: качать ролик
            # целиком ради проверки «отдаёт ли» незачем.
            cancelled=lambda: reached["enough"],
        )
        if reached["enough"]:
            return True, f"отдаёт (взято {PROBE_BYTES // 1024 // 1024} МБ)"
        if done.returncode == 0:
            return True, "скачалось целиком"
        known = classify(ytdlp_cli.explain(done), url=url)
        refused = known.code is ErrorCode.SOURCE_REFUSED
        return False, "отказ 403 на дорожках" if refused else known.code.value
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="ссылка на ролик")
    parser.add_argument("--no-download", action="store_true", help="только разбор, без байтов")
    arguments = parser.parse_args()

    report = Report("Ступени повтора на живой ссылке")
    ladder = format_ladder()
    report.note(f"ссылка: {arguments.url}")
    report.note(f"ступеней: {len(ladder)}")

    chosen: list[str] = []
    working: list[str] = []

    for number, selector in enumerate(ladder, start=1):
        report.section(f"Ступень {number} из {len(ladder)}")
        report.note(selector.split("/")[0] + " …")

        format_id = resolve(arguments.url, selector)
        report.note(f"выбран формат: {format_id}")
        chosen.append(format_id)

        if arguments.no_download:
            continue
        ok, detail = probe(arguments.url, selector)
        report.check(f"ступень {number} отдаётся", ok, detail)
        if ok:
            report.note(detail)
            working.append(format_id)

    report.section("Итоги ступеней")
    report.check(
        "ступени просят разные дорожки",
        len(set(chosen)) > 1,
        f"все ступени свелись к {chosen[0]}" if chosen else "ступеней нет",
    )
    if not arguments.no_download:
        report.check(
            "хотя бы одна ступень скачивается",
            bool(working),
            "видеохостинг отказал на всех — нужны cookies браузера",
        )
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
