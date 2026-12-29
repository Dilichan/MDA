r"""Договор с yt-dlp: понимает ли она ещё те ключи, которыми мы говорим.

yt-dlp обновляется сама и без нас — в этом весь смысл внешнего файла. Но
её командная строка живёт своей жизнью: ключи объявляют устаревшими, а
через несколько выпусков убирают совсем. Убранный ключ — это не «стало
хуже», это отказ на каждой ссылке: yt-dlp не начинает работу вовсе.

Так уже было. Приложение годами передавало `--no-call-home`, а yt-dlp
отвечала «эти ключи устарели, уберите их, чтобы не получить ошибку в
будущем». Строку никто не читал: она уходила в журнал наравне с сотней
отладочных, а на работу пока не влияла. Там же нашёлся `--no-colors` —
он работает, но спрятан из справки, а спрятанные исчезают молча.

Спрашивается настоящая yt-dlp, и сети не нужно: пустая ссылка
разбирается **после** ключей, поэтому вся ругань на них уже напечатана,
а качать нечего.

Запуск::

    .venv\Scripts\python.exe -m checks.ytdlp
"""

from __future__ import annotations

import ast
import re
import sys

from checks.common import ROOT, Report

from mediadl.config.settings import AppSettings  # isort: skip
from mediadl.downloader import ytdlp_cli  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Сети не нужно, идёт секунды — гоняем в каждой сборке.
BUILD_CHECK = "fast"

# Так yt-dlp объявляет ключ доживающим последние выпуски.
DEPRECATION = "Deprecated Feature"

# Так она отвечает на ключ, которого больше нет.
NO_SUCH = "no such option"

# Ссылка, на которой yt-dlp останавливается сразу после разбора ключей.
# Сеть при этом не трогается вовсе.
NO_LINK = ""

# Кто в приложении собирает командную строку yt-dlp. Ключи ищутся здесь.
SPEAKS_TO_YTDLP = (
    *(ROOT / "src" / "mediadl" / "downloader").glob("*.py"),
    ROOT / "src" / "mediadl" / "services" / "cookies.py",
)


def ask(*arguments: str) -> str:
    """Спросить настоящую yt-dlp — тем же запуском, что и приложение.

    Свой subprocess.run здесь был бы вторым способом говорить с yt-dlp:
    без таймаута, без скрытия окна и без окружения, которое ей задаёт
    приложение, — и проверял бы ключи в среде, в которой их не запускают.
    """
    done = ytdlp_cli.run(["--ignore-config", *arguments], timeout=60)
    return f"{done.stdout}\n{done.stderr}"


def documented() -> set[str]:
    """Длинные ключи, о которых yt-dlp пишет в своей справке."""
    return set(re.findall(r"--[a-z0-9][a-z0-9-]+", ask("--help")))


def accepted(key: str) -> bool:
    """Принимает ли yt-dlp такой ключ вообще.

    Пустая строка после ключа годится обоим видам: ключу со значением она
    достанется значением, ключу-переключателю — ссылкой. В обоих случаях
    до сети дело не доходит, а «нет такого ключа» уже сказано.
    """
    return NO_SUCH not in ask(key, NO_LINK)


def ours() -> list[str]:
    """Ключи, которыми приложение разговаривает с yt-dlp.

    Собираются разбором исходников, а не переписываются сюда списком:
    копия разошлась бы с приложением на первой же правке — сторожила бы
    ключи, которых никто не передаёт, и пропускала новые.
    """
    found: set[str] = set()
    for source in sorted(SPEAKS_TO_YTDLP):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(r"--[a-z0-9][a-z0-9-]+", node.value)
            ):
                found.add(node.value)
    return sorted(found)


def main() -> int:
    report = Report("Договор с yt-dlp")
    report.note(f"yt-dlp {ytdlp_cli.version()} — {ytdlp_cli.binary()}")

    report.section("Ключи ещё существуют")
    known = documented()
    if not report.check("справка yt-dlp прочитана", bool(known)):
        return report.finish()

    hidden: list[str] = []
    for key in ours():
        if key in known:
            report.check(key, True)
            continue
        # Ключа нет в справке: либо это спрятанный синоним, либо его
        # убрали. Разницу знает только сама yt-dlp — спрашиваем её.
        alive = accepted(key)
        report.check(key, alive, "yt-dlp такого ключа больше не знает")
        if alive:
            hidden.append(key)

    if hidden:
        report.note(f"приняты, но спрятаны из справки: {', '.join(hidden)}")

    report.section("Устаревших ключей нет")
    said = ask(
        *ytdlp_cli.base_arguments(AppSettings()),
        "--dump-single-json", "--no-download", "--", NO_LINK,
    )
    guilty = [line.strip() for line in said.splitlines() if DEPRECATION in line]
    report.check(
        "yt-dlp не жалуется на наши ключи", not guilty, "; ".join(guilty)[:300]
    )
    report.check(
        "разбор ключей дошёл до ссылки",
        "is not a valid URL" in said,
        "yt-dlp остановилась раньше ссылки — ключи ей не понравились",
    )

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
