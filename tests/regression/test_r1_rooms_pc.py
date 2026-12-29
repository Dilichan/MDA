"""Финальный критик 1, блок 2: комнаты на ПК (Protocol 14).

Контроллер — настоящий `WatchController` с настоящими `RoomClient`,
`WatchSession` и `LocalCopy`; поддельные только процесс проигрывателя
(договор `test_watch_controller_lifecycle.FakeProcess`) и сеть до VPS.
"""

from __future__ import annotations

import threading
import time

from mediadl.watch import local_copy, pinned_http, protocol
from tests.unit.test_personal_publication_ownership import publish_prepared
from tests.unit.test_round8_cowatch import (
    controller_with_real_copies,
    enter_empty_room_as_host,
    feed,
)

SERVER = "wss://room.test:8443/watch/ws"
OWN_URL = "https://room.test:8443/watch/media/ACD-EFG/0123456789abcdef0123456789abcdef/serial.mp4"


def test_uploader_does_not_download_the_clip_the_room_picked_right_after_upload(
    monkeypatch, settings, qtbot
):
    """CF1-8. Ключевое требование: свой только что отправленный ролик владелец не качает с сервера.

    Что видит человек: хозяин отправил в пустую комнату серию на 1,3 ГБ.
    Сразу после отправки комната сама выбирает её (Protocol 14, без
    «Старт»), и у хозяина появляется «Комната включила ролик — качаем его
    вам», полоса загрузки ползёт с нуля, а комната ждёт, пока он скачает с
    VPS ровно тот файл, который только что туда залил. Трафик — дважды,
    на медленном канале — минуты ожидания всей комнаты.

    Причина: сервер выбирает ролик в том же обработчике, который принял
    последний кусок, и рассылает SOURCE раньше, чем отвечает загрузчику
    (`server/app/main.py:2170` `promote_first_ready` → `announce_source`,
    потом `return web.json_response` с адресом). Приложение по SOURCE
    начинает загрузку (`watch_controller._on_open_requested` →
    `LocalCopy.fetch`, копии ещё нет), а `_on_published` → `keep_as_copy`
    (`watch_controller.py:2092`) приходит позже и уже идущую загрузку не
    останавливает. До Protocol 14 ролик включал хозяин кнопкой — после
    того, как ответ о загрузке давно пришёл.
    """
    chunk = protocol.MEDIA_FRAGMENT_BYTES
    size = 4 * chunk
    fragment_requests: list[int] = []
    release = threading.Event()

    def probe(url: str, _fingerprint: str, *, stopped=None) -> pinned_http.RemoteFile:
        assert url == OWN_URL
        return pinned_http.RemoteFile(size=size, etag='"own-v1"', content_type="video/mp4")

    def read_range(_url, _fingerprint, start, end, *, stopped=None, **_kwargs):
        # Канал до VPS медленный: фрагмент идёт долго, но идёт.
        fragment_requests.append(start)
        while not release.wait(0.05):
            if stopped is not None and stopped():
                raise pinned_http.Stopped
        return b"\0" * (end - start + 1)

    monkeypatch.setattr(pinned_http, "probe_file", probe)
    monkeypatch.setattr(pinned_http, "read_range", read_range)

    controller = controller_with_real_copies(monkeypatch, settings)
    controller._room._server_url = SERVER
    try:
        enter_empty_room_as_host(controller)
        prepared = local_copy.copies_root().parent / "prepared" / "serial.mp4"
        prepared.parent.mkdir(parents=True, exist_ok=True)
        prepared.write_bytes(b"\0" * (64 * 1024))

        # Порядок кадров текущего сервера: SOURCE по сокету, затем HTTP-ответ.
        feed(
            controller,
            protocol.SOURCE,
            kind=protocol.ITEM_PERSONAL,
            url=OWN_URL,
            title="Серия",
            revision=1,
            playback={
                "position": 0.0, "paused": True, "at_ms": int(time.time() * 1000),
                "intent": 1, "pending": True, "auto_resume": False,
            },
        )
        qtbot.wait(300)
        publish_prepared(controller, prepared, OWN_URL, "Серия", ours=True)
        kept = local_copy.find_copy(OWN_URL)
        assert kept is not None, "отправленный файл лёг копией, как и задумано"

        qtbot.waitUntil(lambda: controller._copy.path == str(kept.file), timeout=3000)
    except AssertionError:
        raise
    except Exception as error:  # waitUntil: по истечении срока — понятные слова
        raise AssertionError(
            "хозяин качает с сервера свой же только что отправленный ролик: "
            f"запрошено фрагментов {len(fragment_requests)}, проигрыватель "
            f"ждёт {controller._copy.path or 'загрузку'!r}, а готовый файл "
            "лежит копией на диске"
        ) from error
    finally:
        controller._copy.cancel()
        release.set()
        controller._copy.release()
