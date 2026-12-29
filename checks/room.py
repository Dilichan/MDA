"""Отказоустойчивость комнаты: настоящий клиент против настоящего сервера.

Тесты в ``server/tests`` гоняют собственную заглушку клиента. Здесь
наоборот: работает настоящий ``RoomClient`` и настоящий ``UploadQueue``
приложения — то есть проверяется и клиентская половина протокола, которую
серверными тестами не достать.

Запуск::

    .venv\\Scripts\\python.exe -m checks.room wss://ваш-сервер/watch/ws C:\\видео\\клип.mp4

Для локального сервера сначала поднимите его: ``checks.server``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from checks.common import FFMPEG, FFPROBE, JUNK_LINKS, Loop, Report, register_cleanup, register_upload_cleanup, require_components, WRONG_FINGERPRINT  # isort: skip

from mediadl.watch import protocol  # isort: skip
from mediadl.watch.room_client import FAILED_WRONG_SERVER, RoomClient  # isort: skip
from mediadl.watch.upload_queue import UploadQueue  # isort: skip

# Уровень для сборщика (см. checks/registry.py).
# Нужен живой сервер комнат.
BUILD_CHECK = "manual"



def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("server", help="адрес вида wss://хост/watch/ws")
    parser.add_argument("clip", type=Path, help="небольшой видеофайл для загрузки")
    parser.add_argument("--fingerprint", default="",
                        help="отпечаток сертификата своего сервера (sha256:...)")
    return parser.parse_args()


def main() -> int:
    arguments = parse_arguments()
    report = Report("Отказоустойчивость комнаты")
    if not require_components(report):
        return report.finish()
    if not arguments.clip.is_file():
        report.check("файл для загрузки существует", False, str(arguments.clip))
        return report.finish()

    loop = Loop()

    def connect(name: str, fingerprint: str | None = None) -> RoomClient:
        client = RoomClient()
        register_cleanup(client.close)
        client.open(
            arguments.server,
            name,
            arguments.fingerprint if fingerprint is None else fingerprint,
        )
        loop.wait_for(lambda: client.connected, 15)
        return client

    report.section("Связь и версия протокола")
    host = connect("Аня")
    report.check("подключились и поздоровались", host.connected)
    report.check("сервер выдал пропуск", loop.wait_for(lambda: bool(host.upload_token), 10))

    host.create_room()
    report.check("комната создана", loop.wait_for(lambda: bool(host.room_code), 15))
    report.check("создавший стал хозяином", host.is_host)

    guest = connect("Боря")
    guest.join_room(host.room_code)
    report.check("гость вошёл по коду",
                 loop.wait_for(lambda: guest.room_code == host.room_code, 15))
    report.check("гость не хозяин", not guest.is_host)

    # Отказы собираем с обоих: сервер отвечает тому, кто спросил.
    errors: list[str] = []
    host.failed.connect(lambda _t, message, details: errors.append(details or message))
    guest.failed.connect(lambda _t, message, details: errors.append(details or message))

    report.section("Очередь общая")
    guest.queue_add_link("https://youtu.be/zOhH8cp93lE", "Борин ролик")
    report.check("гость поставил ссылку", loop.wait_for(lambda: len(host.queue) == 1, 15))
    report.check("ссылка готова сразу", host.queue[0]["state"] == protocol.ITEM_READY)
    report.check("виден автор", host.queue[0]["ownerName"] == "Боря")
    report.check("чужой ролик помечен не своим", not host.queue[0]["mine"])

    report.section("Отказы прав")
    errors.clear()
    guest.play_next()
    report.check("гость не переключает ролики", loop.wait_for(lambda: bool(errors), 10))

    errors.clear()
    host.queue_add_link("https://youtu.be/dQw4w9WgXcQ", "Анин ролик")
    # Ждём ту очередь, которую сейчас и прочитаем. Рассылка доходит до
    # двоих не одновременно, и ожидание чужой очереди — гонка: она
    # молчала, пока цикл событий крутился медленно.
    loop.wait_for(
        lambda: any(item["ownerName"] == "Аня" for item in guest.queue), 15
    )
    strangers = next(item for item in guest.queue if item["ownerName"] == "Аня")
    guest.queue_remove(strangers["id"])
    report.check("гость не убирает чужое", loop.wait_for(lambda: bool(errors), 10))

    errors.clear()
    guest.queue_report(strangers["id"], protocol.ITEM_PREPARING, 0.5)
    report.check("нельзя докладывать о чужом", loop.wait_for(lambda: bool(errors), 10))

    report.section("Мусор в сообщениях")
    for label, url in JUNK_LINKS:
        errors.clear()
        host.queue_add_link(url, "Опасное")
        report.check(label, loop.wait_for(lambda: bool(errors), 10))

    before = len(host.queue)
    errors.clear()
    host.queue_remove("../../etc/passwd")
    report.check("обход пути отклонён", loop.wait_for(lambda: bool(errors), 10))
    report.check("очередь не пострадала", len(host.queue) == before)

    report.section("Переполнение очереди")
    errors.clear()
    for index in range(protocol.MAX_QUEUE_PER_PEER):
        host.queue_add_link("https://youtu.be/zOhH8cp93lE", f"Анин {index}")
        loop.pump(0.15)
    report.check("личный предел сработал", loop.wait_for(lambda: bool(errors), 15))

    report.section("Личное видео")
    uploads = UploadQueue(guest, FFMPEG, FFPROBE)
    register_upload_cleanup(uploads, loop)
    uploads.add_file(str(arguments.clip))
    report.check("файл встал в очередь", loop.wait_for(
        lambda: any(item["kind"] == protocol.ITEM_PERSONAL for item in guest.queue), 15))
    report.check("сервер принял и объявил готовым", loop.wait_for(
        lambda: any(item["kind"] == protocol.ITEM_PERSONAL
                    and item["state"] == protocol.ITEM_READY for item in guest.queue), 300),
        f"состояния: {[item['state'] for item in guest.queue]}")
    report.check("планировщик освободился", loop.wait_for(lambda: not uploads.busy, 15))

    report.section("Переключение и уборка")
    personal = next(item for item in host.queue if item["kind"] == protocol.ITEM_PERSONAL)
    host.queue_move(personal["id"], 0)
    loop.wait_for(lambda: host.queue and host.queue[0]["id"] == personal["id"], 15)
    report.check("хозяин поменял порядок", host.queue[0]["id"] == personal["id"])

    sources: list[dict] = []
    host.sourceReceived.connect(sources.append)
    guest.sourceReceived.connect(
        lambda data: guest.set_loaded_revision(protocol.clean_revision(data.get("revision")))
    )

    host.play_next()
    report.check("первый ролик включился", loop.wait_for(lambda: bool(sources), 15))
    if sources:
        host.set_loaded_revision(protocol.clean_revision(sources[0].get("revision")))
    report.check("ролик ушёл из очереди", loop.wait_for(
        lambda: all(item["id"] != personal["id"] for item in host.queue), 15))

    host.play_next()
    report.check("второй ролик включился", loop.wait_for(lambda: len(sources) >= 2, 15))
    if sources:
        host.set_loaded_revision(protocol.clean_revision(sources[-1].get("revision")))
    loop.pump(4)

    if arguments.fingerprint:
        report.section("Свой сертификат")
        report.check(
            "по отпечатку соединение есть",
            host.connected,
            "приложение не поверило своему серверу",
        )

        # Обратная сторона того же правила и есть вся его ценность: с
        # чужим отпечатком соединения быть не должно.
        stranger = RoomClient()
        register_cleanup(stranger.close)
        refused: list[str] = []
        stranger.failed.connect(lambda title, _message, _details: refused.append(title))
        stranger.open(arguments.server, "Чужой", WRONG_FINGERPRINT)
        answered = loop.wait_for(lambda: bool(refused) or stranger.connected, 15)
        report.check(
            "с чужим отпечатком не пускает",
            answered and FAILED_WRONG_SERVER in refused and not stranger.connected,
            "не получен явный отказ по чужому сертификату",
        )
        stranger.close()
        loop.pump(0.5)

    report.section("Опоздавшие и вышедшие")
    commands: list[dict] = []
    host.playbackReceived.connect(commands.append)
    # Барьер запускает комнату, только когда ролик готов у всех. Без
    # докладов «Играть» лишь открывал ожидание: комната стояла, опоздавшему
    # нечего было останавливать, а «просмотр идёт» засчитывался по любой
    # команде, в том числе по отложенному запуску.
    for viewer in (host, guest):
        viewer.report_download(protocol.DOWNLOAD_READY, 1.0)
    loop.pump(1)
    # Позицию открытого барьера держит сервер: «Играть» с другой секундой её
    # не подменяет. Смотреть с 42-й секунды — это перемотка, а потом запуск.
    host.send_control(protocol.SEEK, 42.0)
    host.send_control(protocol.PLAY, 42.0)
    report.check(
        "просмотр идёт",
        loop.wait_for(
            lambda: any(
                not item.get("paused") and float(item.get("position") or 0.0) >= 42.0
                for item in commands
            ),
            10,
        ),
        f"комната не тронулась с 42-й секунды: "
        f"{[(item.get('paused'), item.get('position')) for item in commands]}",
    )

    commands.clear()
    late = connect("Витя")
    late.join_room(host.room_code)
    report.check("опоздавший вошёл",
                 loop.wait_for(lambda: late.room_code == host.room_code, 15))
    report.check(
        "ради него комната остановилась",
        loop.wait_for(lambda: any(item.get("paused") for item in commands), 15),
        "остальные продолжили смотреть, пока он качает",
    )
    stop = next((item for item in commands if item.get("paused")), {})
    report.check(
        "пауза встала там, где смотрели",
        float(stop.get("position") or 0.0) >= 42.0,
        f"позиция {stop.get('position')}",
    )
    report.check(
        "опоздавшего ждут",
        loop.wait_for(
            lambda: any(
                item.get("name") == "Витя"
                and item.get("download") in protocol.DOWNLOAD_AWAITED
                for item in host.members
            ),
            15,
        ),
    )

    late.leave_room()
    report.check(
        "вышедшего не ждут",
        loop.wait_for(
            lambda: all(item.get("name") != "Витя" for item in host.members), 15
        ),
    )
    late.close()

    report.section("Обрыв связи")
    code = guest.room_code
    guest._socket.abort()
    report.check("клиент заметил обрыв", loop.wait_for(lambda: not guest.connected, 15))
    report.check("клиент вернулся в ту же комнату",
                 loop.wait_for(lambda: guest.connected and guest.room_code == code, 30))

    uploads.cancel_all()
    host.close()
    guest.close()
    loop.pump(1)
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
