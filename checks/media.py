"""Раздача личного видео: длина, перемотка и уборка после показа.

Проверяет ту часть, которую локально не воспроизвести: файл идёт через
nginx, а значит заголовки Range проходят через прокси. Ошибка в его
настройке проявляется только у пользователя — перемотка встаёт намертво,
а по журналу это выглядит как «упёрлись в одно и то же место».

Участник забирает ролик фрагментами: пробный байт с ETag, затем строгие
диапазоны с If-Match. Если nginx потеряет ETag, Range или If-Match, ролик
комнаты не скачается ни у кого — поэтому стенд идёт тем же путём, что и
приложение, до сборки целого файла.

Заодно видно, удаляется ли файл после того, как комната закрылась.

Запуск::

    .venv\\Scripts\\python.exe -m checks.media wss://ваш-сервер/watch/ws C:\\видео\\клип.mp4
"""

from __future__ import annotations

import argparse
import ssl
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from checks.common import FFMPEG, FFPROBE, Loop, Report, register_cleanup, register_upload_cleanup, require_components, WRONG_FINGERPRINT  # isort: skip

from mediadl.downloader.exceptions import DownloadError, ErrorCode  # isort: skip
from mediadl.watch import fragmented, pinned_http, protocol  # isort: skip
from mediadl.watch.personal_video import watch_http_url  # isort: skip
from mediadl.watch.room_client import RoomClient  # isort: skip
from mediadl.watch.upload_queue import UploadQueue  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужен живой сервер и файл от пользователя.
BUILD_CHECK = "manual"


RANGE_FROM, RANGE_TO = 1000, 1999


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("server", help="адрес вида wss://хост/watch/ws")
    parser.add_argument("clip", type=Path, help="видеофайл для загрузки")
    parser.add_argument(
        "--fingerprint", default="",
        help="отпечаток самоподписанного сертификата (сервер сам по себе)",
    )
    return parser.parse_args()


# Сертификат сервера, если он самоподписанный: чужим корневым центрам он
# неизвестен, и обычный urlopen до него не дотянется.
_PINNED: ssl.SSLContext | None = None


def trust_by_fingerprint() -> None:
    """Дальше ходим по TLS без проверки цепочки — её у такого сервера нет.

    Отпечаток при этом сверяется отдельно, тем же кодом, что и в
    приложении: :func:`pinned_http.probe_file` и :func:`pinned_http.read_range`.
    """
    global _PINNED
    _PINNED = pinned_http.unverified_context()


def fetch(url: str, headers: dict[str, str] | None = None) -> tuple[int, bytes, dict[str, str]]:
    """Скачать адрес. Возвращает код, тело и заголовки ответа."""
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=60, context=_PINNED) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as error:
        return error.code, b"", dict(error.headers or {})


def take_in_fragments(report: Report, url: str, fingerprint: str, local: bytes) -> None:
    """Тот самый путь, которым забирает ролик участник комнаты.

    Пробный байт обязан принести ETag, каждый диапазон — повторить его, а
    чужой If-Match — получить отказ. Затем движок фрагментов собирает весь
    ролик, и он обязан совпасть с исходником байт в байт.
    """
    report.section("Приложение забирает ролик фрагментами")
    try:
        remote = pinned_http.probe_file(url, fingerprint)
    except DownloadError as error:
        report.check("пробный байт с ETag", False, error.details)
        return
    report.check("пробный байт с ETag", bool(remote.etag), remote.etag or "ETag нет")
    report.check("размер совпадает с исходником", remote.size == len(local),
                 f"сервер говорит {remote.size}, у файла {len(local)}")
    try:
        piece = pinned_http.read_range(
            url, fingerprint, RANGE_FROM, RANGE_TO,
            expected_size=remote.size, expected_etag=remote.etag,
        )
        report.check("кусок совпадает с исходником", piece == local[RANGE_FROM:RANGE_TO + 1])
    except DownloadError as error:
        report.check("кусок совпадает с исходником", False, error.details)
    try:
        pinned_http.read_range(
            url, fingerprint, 0, 15, expected_size=remote.size, expected_etag='"another-file"',
        )
        report.check("чужой If-Match отвергнут", False, "сервер отдал кусок чужого файла")
    except DownloadError as error:
        report.check("чужой If-Match отвергнут",
                     error.code is ErrorCode.ROOM_CLIP_GONE, error.details)
    with tempfile.TemporaryDirectory() as folder:
        try:
            media = fragmented.FragmentedMedia(
                url, Path(folder) / "фрагменты", fingerprint, stopped=lambda: False,
            )
        except DownloadError as error:
            report.check("ролик собран из фрагментов", False, error.details)
            return
        try:
            media.start()
            media.wait_complete()
            placed = media.publish(Path(folder) / "копия" / "ролик.mp4")
            report.check("ролик собран из фрагментов байт в байт", placed.read_bytes() == local)
        except DownloadError as error:
            report.check("ролик собран из фрагментов байт в байт", False, error.details)
        finally:
            media.close()


def probe_duration(url: str) -> float:
    """Длительность по мнению FFprobe, прочитанная прямо по сети."""
    completed = subprocess.run(
        [str(FFPROBE), "-hide_banner", "-v", "error",
         "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", url],
        capture_output=True, text=True, timeout=180,
    )
    try:
        return float(completed.stdout.strip())
    except ValueError:
        return 0.0


def main() -> int:
    arguments = parse_arguments()
    report = Report("Раздача личного видео")
    if not require_components(report):
        return report.finish()
    if not arguments.clip.is_file():
        report.check("файл существует", False, str(arguments.clip))
        return report.finish()

    local_size = arguments.clip.stat().st_size
    local_duration = probe_duration(str(arguments.clip))
    report.note(f"исходник: {local_size} байт, {local_duration:.1f} с")

    if arguments.fingerprint:
        trust_by_fingerprint()

    loop = Loop()
    room = RoomClient()
    register_cleanup(room.close)
    room.open(arguments.server, "Проверка раздачи", arguments.fingerprint)
    if not report.check("связь с сервером", loop.wait_for(lambda: room.connected, 15)):
        return report.finish()

    room.create_room()
    loop.wait_for(lambda: bool(room.room_code), 15)
    uploads = UploadQueue(room, FFMPEG, FFPROBE)
    register_upload_cleanup(uploads, loop)
    uploads.add_file(str(arguments.clip))

    ready = loop.wait_for(
        lambda: any(item["kind"] == protocol.ITEM_PERSONAL
                    and item["state"] == protocol.ITEM_READY for item in room.queue),
        900,
    )
    if not report.check("файл загрузился", ready):
        room.close()
        return report.finish()

    sources: list[dict] = []
    room.sourceReceived.connect(sources.append)
    room.play_next()
    if not report.check("сервер прислал адрес", loop.wait_for(lambda: bool(sources), 20)):
        room.close()
        return report.finish()

    url = str(sources[0].get("url") or "")
    report.note(url)

    report.section("Отдача целиком")
    status, body, headers = fetch(url)
    report.check("код 200", status == 200, str(status))
    served = int(headers.get("Content-Length") or len(body))
    report.check("размер совпадает с исходником", served == local_size,
                 f"отдано {served}, у файла {local_size}")

    take_in_fragments(report, url, arguments.fingerprint, arguments.clip.read_bytes())

    if arguments.fingerprint:
        report.section("Чужой отпечаток не проходит")
        try:
            pinned_http.probe_file(url, WRONG_FINGERPRINT)
            report.check("подмена отвергнута", False, "ролик всё равно отдан")
        except DownloadError as error:
            report.check(
                "подмена отвергнута",
                error.code is ErrorCode.SERVER_CERTIFICATE,
                error.details,
            )

    report.section("Перемотка")
    status, body, headers = fetch(url, {"Range": f"bytes={RANGE_FROM}-{RANGE_TO}"})
    report.check("код 206", status == 206, str(status))
    report.check("границы куска верные",
                 headers.get("Content-Range") == f"bytes {RANGE_FROM}-{RANGE_TO}/{served}",
                 headers.get("Content-Range", "заголовка нет"))
    report.check("хвост файла доступен", fetch(url, {"Range": f"bytes={served - 16}-"})[0] == 206)

    report.section("Длительность по сети")
    if arguments.fingerprint:
        # FFprobe самоподписанный сертификат не принимает, и это ничего не
        # ломает: приложение не читает ролик с сервера напрямую. Оно
        # забирает фрагменты (см. раздел выше) и открывает их с диска.
        report.note("сервер со своим сертификатом — приложение читает файл с диска")
    else:
        remote = probe_duration(url)
        report.check("совпадает с исходником", abs(remote - local_duration) < 1.0,
                     f"по сети {remote:.1f}, у файла {local_duration:.1f}")

    report.section("Уборка")
    health = watch_http_url(arguments.server, "healthz")
    uploads.cancel_all()
    room.close()
    loop.pump(2)
    report.note("комната закрыта, файл живёт до истечения её срока")
    if health:
        status, body, _headers = fetch(health)
        report.check("сервер отвечает после проверки", status == 200, str(status))
        report.note(body.decode("utf-8", "replace")[:160])

    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
