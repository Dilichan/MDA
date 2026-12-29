"""Совместный просмотр глазами приложения: поломки восьмого взлома.

Контроллер здесь с настоящими ``RoomClient``, ``WatchSession`` и настоящей
``LocalCopy`` — копии роликов лежат на диске во временном каталоге данных
(его подменяет ``conftest.isolated_app_data``), файлы разреженные. Поддельный
только процесс проигрывателя: его договор тот же, что у настоящего
(``test_watch_controller_lifecycle.FakeProcess``). Каждая проверка описывает
то, что видел человек, и падает на нынешнем коде.
"""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import QCoreApplication

from mediadl.services.cookies import CookieService
from mediadl.ui.controllers import playback_controller as playback_module
from mediadl.ui.controllers.watch_controller import WatchController
from mediadl.watch import local_copy, protocol
from tests.unit.test_personal_publication_ownership import publish_prepared
from tests.unit.test_round7_cowatch import GB, sparse_file
from tests.unit.test_watch_controller_lifecycle import FakeProcess, InstantLooker

ME = "me0000000001"
BORYA = "borya0000001"


def now_ms() -> int:
    return int(time.time() * 1000)


def controller_with_real_copies(monkeypatch, settings) -> WatchController:
    """Контроллер комнаты, у которого копии роликов — настоящие `LocalCopy`."""
    QCoreApplication.instance() or QCoreApplication([])
    FakeProcess.instances.clear()
    local_copy._IN_USE.clear()
    monkeypatch.setattr(playback_module.components, "mpv_library_path", lambda: Path("mpv.dll"))
    monkeypatch.setattr(playback_module, "PlayerProcess", FakeProcess)
    controller = WatchController(settings, CookieService(settings), object())
    monkeypatch.setattr(controller, "_install_hotkeys", lambda: None)
    controller._looker = InstantLooker()
    controller._looker.ready.connect(controller._on_clips_looked_at)
    room = controller._room
    room._want_connection = True
    # Сокета нет: всё, что клиент отправил бы, пропадает, а «на связи» —
    # после приветствия, как у настоящего клиента.
    monkeypatch.setattr(type(room), "connected", property(lambda self: self._greeted))
    monkeypatch.setattr(type(room), "transport_connected", property(lambda _self: True))
    monkeypatch.setattr(room._socket, "sendTextMessage", lambda text: len(text.encode("utf-8")))
    return controller


def feed(controller: WatchController, kind: str, /, **fields) -> None:
    """Кадр сервера — в разбор клиента, как пришёл бы по сокету."""
    controller._room._on_message(protocol.encode(protocol.message(kind, **fields)))


def member(peer_id: str, name: str, *, host: bool = False) -> dict:
    return {
        "id": peer_id,
        "name": name,
        "host": host,
        "download": protocol.DOWNLOAD_IDLE,
        "downloadShare": -1.0,
        "downloadBytes": 0,
        "downloadTotal": 0,
        "downloadSpeed": 0,
        "bufferIntent": 0,
        "canControl": False,
        "awaited": False,
    }


def enter_empty_room_as_host(controller: WatchController) -> None:
    """Хозяин вошёл в свою комнату, где ещё ничего не включено."""
    feed(
        controller,
        protocol.WELCOME,
        peer_id=ME,
        name="Я",
        server_ms=now_ms(),
        version=protocol.PROTOCOL_VERSION,
        upload_token="t" * 40,
        resume_token="r" * 40,
    )
    controller._room.join_room("ACD-EFG")
    feed(
        controller,
        protocol.ROOM,
        code="ACD-EFG",
        host=ME,
        private=False,
        members=[member(ME, "Я", host=True), member(BORYA, "Боря")],
        source={},
        playback={
            "position": 0.0, "paused": True, "at_ms": now_ms(),
            "intent": 0, "pending": False, "auto_resume": False,
        },
        queue=[],
        queue_revision=0,
    )


# ------------- R8-1: свой непоказанный ролик лежит копией до закрытия приложения


class TestTheOwnersUnshownCopiesDoNotOutliveTheRoom:
    def test_leaving_the_room_takes_the_unshown_own_clips_with_it(self, monkeypatch, settings):
        """Ключевое требование: копия своего ролика не лежит на диске, когда показать её уже негде.

        Сценарий: обычный вечер. Хозяин ставит в очередь папку с сезоном;
        серии пережимаются и уезжают на сервер по две («текущий и
        следующий»), и каждая после отправки остаётся у него копией
        (`WatchController._on_published` → `local_copy.keep_as_copy`,
        watch_controller.py:1948; опись с ``shown=False``,
        local_copy.py:388). Досмотрели две серии, все разошлись спать —
        хозяин жмёт «Выйти из комнаты». Сервер тут же убирает из очереди всё,
        что принёс ушедший (`announce_departure` → `drop_queue_of`,
        server/app/main.py:1042), так что ссылки этих серий больше не
        включит никто: в другой комнате у тех же серий будут новые адреса.

        Седьмой взлом вывел непоказанные свои копии из-под бюджета целиком
        (`trim_cache`, local_copy.py:463-466: ``keep > 0 and not shown`` —
        оставить), а убирает их только `trim_cache(keep=0)` при закрытии
        приложения (`LocalCopy.shutdown`, local_copy.py:995). Приложение же
        живёт в трее неделями. Выход из комнаты (`_stop_session` →
        `_stop_download` → `LocalCopy.release` → `trim_cache()`) их не
        трогает: во временной папке остаются гигабайты пережатых серий, и
        каждый такой вечер прибавляет новые — пока не кончится место на
        системном диске. Тот же путь у серии, убранной из очереди, и у
        уступившей место (`Room.take_place_from`): после повторной отправки
        у неё новый адрес, а прежняя копия не понадобится уже никогда.
        """
        controller = controller_with_real_copies(monkeypatch, settings)
        enter_empty_room_as_host(controller)
        assert controller.inRoom, "исходно хозяин в комнате"

        own_url = "https://example.com/media/ACDEFG/0005eeee/s01e03.mp4"
        prepared = sparse_file(local_copy.copies_root().parent / "prepared" / "s01e03.mp4", int(1.3 * GB))
        # Серия уехала на сервер — так её отдаёт `UploadQueue.published`.
        publish_prepared(controller, prepared, own_url, "Серия 3", ours=True)
        kept = local_copy.find_copy(own_url)
        assert kept is not None, "исходно отправленная серия легла копией"

        controller.leaveRoom()
        assert not controller.inRoom, "исходно хозяин вышел из комнаты"

        deadline = time.monotonic() + 6
        while kept.folder.exists() and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(.003)

        assert local_copy.find_copy(own_url) is None and not kept.folder.exists(), (
            "хозяин вышел из комнаты, сервер убрал его серии из очереди, а копия "
            f"непоказанной серии ({kept.file.stat().st_size / GB:.1f} ГБ) осталась "
            "во временной папке до закрытия приложения"
        )
