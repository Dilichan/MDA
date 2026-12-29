"""Переключение между серверами в главном меню.

Серверов у человека несколько: свой и по одному от каждого друга. Значит
экран комнаты обязан честно говорить, к какому он сейчас подключён, а
переключение — не оставлять его в чужой комнате с чужими правами.
"""

from __future__ import annotations

import inspect
import logging
from pathlib import Path

import pytest

from mediadl.config.settings import ServerEntry
from mediadl.watch import protocol, room_client, server_load, track_choice
from mediadl.watch.playlist import SubtitleTrack
from mediadl.watch.room_client import _MembershipPhase
from tests.unit.room_client_state import joined_room, transport_ready

from .test_watch_controller_lifecycle import make_controller

ROOT = Path(__file__).resolve().parents[2]
FINGERPRINT = "sha256:" + "ab" * 32


def subtitle_choice_track(ordinal: int = 0) -> SubtitleTrack:
    """Дорожка так, как её отдаёт разбор файла."""
    return SubtitleTrack(ordinal=ordinal, language="rus", title="Полные")


@pytest.fixture
def controller(monkeypatch, settings):
    made = make_controller(monkeypatch, settings)
    yield made
    made.shutdown()


def add(settings, name: str, url: str, mine: bool = False) -> str:
    entry = ServerEntry(id=name, name=name, url=url, mine=mine)
    settings.watch.servers.append(entry)
    if not settings.watch.current_server:
        settings.watch.current_server = entry.id
    return entry.id


class TestTheList:
    def test_a_fresh_install_has_no_servers(self, controller):
        """Общего сервера нет: подставить чужой адрес значило бы решить
        за человека, кому доверять."""
        assert controller.servers == []
        assert controller.serverCount == 0
        assert controller.serverUrl == ""

    def test_the_list_says_which_one_is_chosen(self, controller, settings):
        add(settings, "мой", "wss://example.com/ws")
        add(settings, "друга", "ws://203.0.113.7:8443/ws")

        rows = controller.servers

        assert [row["name"] for row in rows] == ["мой", "друга"]
        assert [row["current"] for row in rows] == [True, False]
        assert controller.serverCount == 2

    def test_an_open_connection_is_not_hidden(self, controller, settings):
        """Ключевое требование: про открытую связь говорим прямо.

        Сервер по `ws://` виден любому по дороге — и человек должен это
        видеть, а не догадываться.
        """
        add(settings, "по IP", "ws://203.0.113.7:8443/ws")

        assert controller.servers[0]["secure"] is False


class TestSwitching:
    def test_choosing_another_server_changes_the_address(self, controller, settings):
        add(settings, "мой", "wss://example.com/ws")
        second = add(settings, "друга", "wss://друг.example/ws")

        controller.selectServer(second)

        assert controller.serverUrl == "wss://друг.example/ws"
        assert settings.watch.current_server == second

    def test_an_unknown_server_is_ignored(self, controller, settings):
        add(settings, "мой", "wss://example.com/ws")

        controller.selectServer("такого нет")

        assert controller.serverUrl == "wss://example.com/ws"

    def test_removing_the_chosen_one_falls_back_to_the_rest(self, controller, settings):
        first = add(settings, "мой", "wss://example.com/ws")
        add(settings, "друга", "wss://друг.example/ws")

        controller.removeServer(first)

        assert [row["name"] for row in controller.servers] == ["друга"]
        assert controller.serverUrl == "wss://друг.example/ws"


class TestAddingByLink:
    def test_a_link_adds_a_server_and_selects_it(self, controller, settings):
        added = controller.addServer(
            f"mda://join?server=wss%3A%2F%2F203.0.113.7%3A8443%2Fws&fp={FINGERPRINT}"
        )

        assert added is True
        assert controller.serverUrl == "wss://203.0.113.7:8443/ws"
        assert controller.serverFingerprint == FINGERPRINT

    def test_the_link_gives_a_server_and_nothing_more(self, controller, settings):
        """Код комнаты в ссылке не ездит — его присылают отдельно."""
        controller.addServer(
            "mda://join?server=wss%3A%2F%2Fexample.com%2Fws&room=ABC-123"
        )

        assert controller.serverUrl == "wss://example.com/ws"
        assert settings.watch.last_room_code == ""

    def test_the_link_to_copy_can_be_read_back(self, controller, settings):
        """Ключевое требование: свою же ссылку приложение понимает.

        Её копируют и отдают другу, у которого такое же приложение. Если
        разбор не сойдётся со сборкой, друг увидит «это не похоже на
        ссылку» — и никто не поймёт почему.
        """
        controller.rememberInstalled(
            "wss://203.0.113.7:8443/ws", FINGERPRINT, "мой"
        )

        link = controller.serverLink
        controller.removeServer(controller.servers[0]["id"])

        assert controller.addServer(link) is True
        assert controller.serverUrl == "wss://203.0.113.7:8443/ws"
        assert controller.serverFingerprint == FINGERPRINT

    def test_the_same_server_is_not_added_twice(self, controller, settings):
        controller.addServer("wss://example.com/ws")
        controller.addServer("wss://example.com/ws/")

        assert len(controller.servers) == 1

    def test_garbage_is_refused_and_says_so(self, controller, settings):
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))

        assert controller.addServer("привет") is False
        assert controller.servers == []
        assert said and said[-1][1] == "warning"


class TestOwnServer:
    def test_the_installed_one_is_remembered_with_its_fingerprint(
        self, controller, settings
    ):
        """Ключевое требование: поставленный сервер сразу готов к работе."""
        controller.rememberInstalled(
            "wss://203.0.113.7:8443/ws", FINGERPRINT, "203.0.113.7"
        )

        assert controller.serverUrl == "wss://203.0.113.7:8443/ws"
        assert controller.serverFingerprint == FINGERPRINT
        assert controller.servers[0]["mine"] is True

    def test_reinstalling_does_not_double_the_entry(self, controller, settings):
        controller.rememberInstalled("wss://203.0.113.7:8443/ws", FINGERPRINT, "мой")
        controller.rememberInstalled("wss://203.0.113.7:8443/ws", FINGERPRINT, "мой")

        assert len(controller.servers) == 1

    def test_updating_replaces_the_old_entry_even_if_its_port_changed(
        self, controller, settings
    ):
        old_id = add(settings, "старый", "wss://203.0.113.7:8443/ws", mine=True)
        controller._load.unreachable.emit(old_id, "", server_load.MISMATCH)

        controller.rememberReinstalled(
            old_id, "wss://203.0.113.7:9443/ws", FINGERPRINT, "Мой VPS"
        )

        assert len(controller.servers) == 1
        assert controller.servers[0]["url"] == "wss://203.0.113.7:9443/ws"
        assert controller.servers[0]["name"] == "Мой VPS"
        assert controller.servers[0]["needsUpdate"] is False


class TestTheOldSetting:
    def test_the_address_from_the_previous_version_survives(self, tmp_path):
        """Ключевое требование: вписанный адрес не пропадает при обновлении.

        Он лежал в настройках одним полем. Потерять его значило бы оставить
        человека без сервера и без объяснения, куда тот делся.
        """
        import json

        from mediadl.config.settings import AppSettings

        path = tmp_path / "settings.json"
        path.write_text(
            json.dumps({"version": 10, "watch": {"server_url": "wss://старый/ws"}}),
            encoding="utf-8",
        )

        loaded = AppSettings.load(path)

        assert [entry.url for entry in loaded.watch.servers] == ["wss://старый/ws"]
        assert loaded.watch.current_server == loaded.watch.servers[0].id


class TestWhenTheServerVersionDiffers:
    """Версия сервера разошлась с приложением — и оно говорит, что делать.

    «Обновитесь» само по себе непонятно: обновлять приложение или сервер?
    Свой сервер человек переустанавливает той же кнопкой, что и ставил,
    чужой — просит хозяина.

    Сторона расхождения совета не меняет: сервер приезжает в комплекте
    приложения, и переустановка приводит его ровно к нужной версии. Пока
    совет говорил «сервер старее», в половине случаев он звал откатить
    машину, на которой у кого-то работает приложение свежее.
    """

    def test_for_my_server_it_offers_to_reinstall(self, controller):
        controller.remember_server(
            "wss://203.0.113.10:8444/ws", "sha256:" + "ab" * 32, "мой"
        )

        advice = controller._version_advice()

        assert "«Обновить»" in advice
        assert "Серверы" in advice

    def test_for_someone_elses_it_names_the_owner(self, controller):
        controller.addServer("wss://чужой.example/ws")

        advice = controller._version_advice()

        assert "хозяин" in advice.lower()

    def test_the_advice_never_names_a_side(self, controller):
        """Ключевое требование: совет не говорит, чья версия старше.

        Приложение этого и не знает: приговор один на оба случая. Слово
        «старее» в совете чужому серверу новее нашего — прямая неправда,
        а своему — призыв к откату.
        """
        controller.remember_server(
            "wss://203.0.113.10:8444/ws", "sha256:" + "ab" * 32, "мой"
        )
        mine = controller._version_advice()
        controller.addServer("wss://чужой.example/ws")
        controller.selectServer(controller.servers[-1]["id"])
        theirs = controller._version_advice()

        for advice in (mine, theirs):
            assert "старее" not in advice and "новее" not in advice, advice

    def test_the_card_and_the_refusal_say_the_same_thing(self, controller, settings):
        """Ключевое требование: совет один, а не два похожих.

        Копий было две — слова карточки и текст отказа комнаты. Они уже
        расходились: карточка звала жать кнопку даже на чужом сервере.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._load.unreachable.emit(server_id, "", server_load.MISMATCH)

        words = controller.servers[0]["stateText"]

        assert controller._version_advice() == words[:1].upper() + words[1:]

    def test_my_old_server_stays_visible_as_updatable(self, controller, settings):
        """Несовместимый протокол запрещает комнаты, но не обновление VPS."""
        server_id = add(settings, "мой", "wss://example.com:8443/ws", mine=True)

        controller._load.unreachable.emit(server_id, "", server_load.MISMATCH)

        row = controller.servers[0]
        assert row["protocolMismatch"] is True
        assert row["needsUpdate"] is True

    def test_someone_elses_old_server_cannot_be_updated_by_me(self, controller, settings):
        server_id = add(settings, "чужой", "wss://example.org/ws", mine=False)

        controller._load.unreachable.emit(server_id, "", server_load.MISMATCH)

        row = controller.servers[0]
        assert row["protocolMismatch"] is True
        assert row["needsUpdate"] is False

    def test_the_refusal_carries_that_advice(self, controller, monkeypatch):
        """Ключевое требование: человек видит совет, а не «обновитесь»."""
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        controller.remember_server(
            "wss://203.0.113.10:8444/ws", "sha256:" + "ab" * 32, "мой"
        )

        controller._on_room_error(
            "Версия сервера", "Версия приложения не совпадает", "детали"
        )

        assert said and "«Обновить»" in said[-1][0]


class TestWhatIsWrongWithTheServer:
    """Сервер могли снести с машины мимо приложения — и это видно на карточке.

    Приложение не единственный, кто дотягивается до чужого VPS: службу
    сносят руками, машину отдают под другое, VPS не продлевают. Пока и
    выключенная машина, и снятый сервер писали «сервер не отвечает»,
    человек ждал того, чего уже нет.
    """

    def state(self, controller) -> tuple[str, bool]:
        row = controller.servers[0]
        return row["stateText"], row["stateBad"]

    def test_a_server_nobody_asked_yet_says_nothing(self, controller, settings):
        """Пустая карточка честнее, чем «не отвечает» у неспрошенного."""
        add(settings, "мой", "wss://example.com/ws", mine=True)

        assert self.state(controller) == ("", False)

    def test_a_removed_server_tells_what_to_do(self, controller, settings):
        """Ключевое требование: снятый сервер не зовут «не отвечающим».

        Ждать нечего — помогает установка заново, и сказать об этом
        должно приложение, а не человек догадаться сам.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.unreachable.emit(server_id, "", server_load.GONE)

        words, bad = self.state(controller)
        assert "нет" in words and "заново" in words
        assert bad is True

    def test_a_silent_machine_is_not_called_removed(self, controller, settings):
        """Обратная половина: выключенную машину ждут, и врать про неё нельзя."""
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.unreachable.emit(server_id, "", server_load.SILENT)

        words, bad = self.state(controller)
        assert words == "сервер не отвечает"
        assert bad is True

    def test_an_answer_replaces_the_verdict(self, controller, settings):
        """Сервер ожил — строка обязана вернуться к числам.

        Приговор, который некому снять, остаётся на экране навсегда:
        сервер работает, а карточка говорит, что его нет.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._load.unreachable.emit(server_id, "", server_load.GONE)

        controller._load.updated.emit(server_id, 3, 1)

        words, bad = self.state(controller)
        assert words == "сейчас на сервере: 3 · комнат 1"
        assert bad is False

    def test_the_numbers_are_ours_and_not_the_disk(self, controller, settings):
        """Ключевое требование: пишем место роликов, а не диск машины.

        Диск делят с системой, журналами и подкачкой: на машине со
        свободными 3,48 ГБ роликам достаётся 2,05, и полтора гигабайта
        разницы человек видел как «место есть» — до отказа при загрузке.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.updated.emit(server_id, 0, 0)
        controller._load.spaceKnown.emit(
            server_id, "", 2 * 1024**3, 2 * 1024**3, 2 * 1024**3, 0,
            False, 0, 0, [],
        )

        words, _bad = self.state(controller)
        assert "свободно 2,00 ГБ из 2,00 ГБ" in words
        assert "на комнату 2,00 ГБ" in words

    def test_no_room_is_ever_without_a_limit(self, controller, settings):
        """«Комната без ограничения» было неправдой: предел есть всегда.

        Его считает сервер — по свободному месту и числу комнат. Человек,
        прочитавший «без ограничения», готовит ролик на четыре гигабайта
        и получает отказ.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.updated.emit(server_id, 0, 0)
        controller._load.spaceKnown.emit(
            server_id, "", 2 * 1024**3, 2 * 1024**3, 1024**3, 0,
            False, 0, 0, [],
        )

        words, _bad = self.state(controller)
        assert "без ограничения" not in words
        assert "на комнату 1,00 ГБ" in words

    def test_a_limit_set_by_the_owner_is_named_too(self, controller, settings):
        """Задал предел сам — видит и его, и долю: числа разные."""
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.updated.emit(server_id, 0, 0)
        controller._load.spaceKnown.emit(
            server_id, "", 4 * 1024**3, 4 * 1024**3, 2 * 1024**3,
            800 * 1024**2,
            False, 0, 0, [],
        )

        words, _bad = self.state(controller)
        assert "на комнату 2,00 ГБ" in words
        assert "на ролик не больше 800 МБ" in words
        assert controller.servers[0]["roomLimitMb"] == 800

    def test_a_gone_server_forgets_its_numbers(self, controller, settings):
        """Место на снятом сервере — прошлогодний снег.

        Окно настроек показывает его как нынешнее, а менять там уже
        нечего: числа из прошлой жизни машины только вводят в заблуждение.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._load.spaceKnown.emit(
            server_id, "", 4 * 1024**3, 10 * 1024**3, 4 * 1024**3, 0,
            False, 0, 0, [],
        )

        controller._load.unreachable.emit(server_id, "", server_load.GONE)

        assert controller.servers[0]["freeText"] == ""
        assert controller.servers[0]["roomLimitMb"] == -1

    def test_a_version_mismatch_says_what_to_do(self, controller, settings):
        """Сервер чужой версии не присылает наших чисел — и это видно словами.

        Ноль вместо неприсланного дал бы «свободно 0 Б» на работающей
        машине, и человек искал бы место, а дело в версии.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller._load.unreachable.emit(server_id, "", server_load.MISMATCH)

        words, bad = self.state(controller)
        assert "«Обновить»" in words
        assert "старее" not in words and "новее" not in words, words
        assert bad is True

    def test_someone_elses_server_is_not_offered_a_button(self, controller, settings):
        """Ключевое требование: чужую машину переустановить нечем.

        Кнопка «Обновить» есть только у хозяина, и совет нажать её
        человеку без доступа к чужому VPS — тупик. Карточка и отказ
        комнаты об этом знали по-разному: карточка звала жать кнопку.
        """
        server_id = add(settings, "чужой", "wss://example.org/ws", mine=False)

        controller._load.unreachable.emit(server_id, "", server_load.MISMATCH)

        words, _bad = self.state(controller)
        assert "хозяин" in words.lower()
        assert "«Обновить»" not in words


class TestKnowingTheSpaceInTime:
    """Знание о месте не должно стареть: по нему решают, влезет ли ролик.

    За вечер место кончается: каждый ролик занимает своё. Числа
    четвертьчасовой давности — то же, что их отсутствие, только выглядят
    надёжно.
    """

    def numbers(self, controller, server_id: str) -> None:
        controller._load.updated.emit(server_id, 1, 1)
        controller._load.spaceKnown.emit(
            server_id, "", 2 * 1024**3, 4 * 1024**3, 2 * 1024**3, 0,
            False, 0, 0, [],
        )

    def test_the_bar_names_every_file_and_keeps_its_random_color(
        self, controller, settings
    ):
        from mediadl.ui.controllers.watch_controller import STORAGE_COLORS

        assert len(STORAGE_COLORS) == len(set(STORAGE_COLORS)) == 20
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._room._room_code = "ABC-123"
        controller._room._membership.phase = _MembershipPhase.JOINED
        controller._load.updated.emit(server_id, 1, 1)
        files = [
            {"id": "one", "title": "Серия 01", "bytes": 200,
             "mine": True, "uploading": False},
            {"id": "two", "title": "Серия 02", "bytes": 150,
             "mine": True, "uploading": True},
        ]
        controller._load.spaceKnown.emit(
            server_id, "ABC-123", 400, 2000, 1000, 0,
            True, 600, 400, files,
        )

        first = controller.serverStorage
        visible = first["items"][:2]
        colors = [item["color"] for item in visible]

        assert first["known"] is True
        assert first["totalText"] == "Всего 1000 Б"
        assert [item["title"] for item in visible] == ["Серия 01", "Серия 02"]
        assert len(set(colors)) == 2
        assert all(color in STORAGE_COLORS for color in colors)
        assert first["items"][-1]["title"] == "Прочие данные этой комнаты"
        assert controller.servers[0]["storage"] == first
        assert "свободно" in controller.servers[0]["stateText"]
        assert "на комнату" not in controller.servers[0]["stateText"]

        controller._load.spaceKnown.emit(
            server_id, "ABC-123", 400, 2000, 1000, 0,
            True, 600, 400, files,
        )
        assert [item["color"] for item in controller.serverStorage["items"][:2]] == colors

    def test_twenty_small_clips_use_the_whole_color_pool(
        self, controller, settings
    ):
        from mediadl.ui.controllers.watch_controller import STORAGE_COLORS

        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._room._room_code = "ABC-123"
        controller._room._membership.phase = _MembershipPhase.JOINED
        files = [
            {
                "id": f"{number:032x}",
                "title": f"Ролик {number + 1}",
                "bytes": 50,
                "mine": number < 2,
                "uploading": False,
            }
            for number in range(20)
        ]

        controller._load.spaceKnown.emit(
            server_id, "ABC-123", 0, 2000, 1000, 0,
            True, 1000, 0, files,
        )

        colors = [item["color"] for item in controller.serverStorage["items"]]
        assert len(colors) == 20
        assert set(colors) == set(STORAGE_COLORS)

    def test_a_late_answer_from_the_previous_room_is_discarded_and_retried(
        self, controller, settings, monkeypatch
    ):
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._room._room_code = "BBB-222"
        controller._room._membership.phase = _MembershipPhase.JOINED
        asked: list[tuple] = []
        monkeypatch.setattr(
            controller._load, "check", lambda *args: asked.append(args)
        )
        old_files = [{
            "id": "old", "title": "Ролик комнаты A", "bytes": 300,
            "mine": True, "uploading": False,
        }]

        controller._load.spaceKnown.emit(
            server_id, "AAA-111", 700, 2000, 1000, 0,
            True, 300, 700, old_files,
        )

        assert controller.serverStorage["known"] is False
        assert asked and asked[-1][-1] == "BBB-222"

    def test_available_room_space_never_exceeds_server_free_space(
        self, controller, settings
    ):
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        controller._room._room_code = "ABC-123"
        controller._room._membership.phase = _MembershipPhase.JOINED
        files = [{
            "id": "one", "title": "Наш ролик", "bytes": 200,
            "mine": True, "uploading": False,
        }]

        controller._load.spaceKnown.emit(
            server_id, "ABC-123", 100, 2000, 1000, 0,
            True, 200, 100, files,
        )

        storage = controller.serverStorage
        assert storage["freeText"] == "Доступно в комнате · 100 Б"
        assert any(
            item["title"] == "Временно недоступно на сервере"
            and item["bytes"] == 700
            for item in storage["items"]
        )

    def test_the_selected_foreign_server_is_polled_for_every_participant(
        self, controller, settings, monkeypatch
    ):
        server_id = add(settings, "сервер друга", "wss://example.org/ws", mine=False)
        asked: list[tuple[str, str]] = []
        monkeypatch.setattr(
            controller._load,
            "check",
            lambda item_id, _url, _pin, token="", _room="": asked.append(
                (item_id, token)
            ),
        )

        controller.refreshServerLoad()

        assert asked == [(server_id, "")]

    def test_a_sent_clip_makes_us_ask_again(self, controller, settings, monkeypatch):
        """Ролик уехал — место уменьшилось на его размер прямо сейчас.

        Ждать очередного опроса значит показывать прежнее число там, где
        по нему решают, добавлять ли следующий.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        asked: list[str] = []
        monkeypatch.setattr(
            controller._load, "check",
            lambda item_id, _url, _pin, _token="", _room="": asked.append(item_id),
        )

        controller._on_published("https://s/media/x.mp4", "Серия", False)

        assert asked == [server_id]


class TestLeavingTheListWithoutSsh:
    """Свой сервер убирается из списка и без доступа к машине.

    До сих пор расстаться со своим сервером можно было только сняв его по
    SSH. Но машины может не быть вовсе: VPS не продлили, отдали под
    другое, сервер снесли руками мимо приложения — и запись оставалась в
    списке навсегда, не указывая уже ни на что.
    """

    def test_my_server_can_be_dropped(self, controller, settings):
        """Ключевое требование: пароль от машины для этого не нужен."""
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller.forgetServer(server_id)

        assert controller.servers == []
        assert settings.watch.servers == []
        assert settings.watch.current_server == ""

    def test_the_words_do_not_promise_the_machine_was_touched(
        self, controller, settings
    ):
        """«Снят с VPS» здесь было бы неправдой: к машине не ходили.

        Человек, прочитавший «снят», второй раз к машине не вернётся — а
        служба там осталась и держит порт.
        """
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)

        controller.forgetServer(server_id)

        assert said, "человеку не сказали ничего"
        assert "остался работать" in said[-1][0]
        assert "снят с VPS" not in said[-1][0]

    def test_the_next_server_becomes_the_chosen_one(self, controller, settings):
        """Убрали выбранный — смотреть должно быть куда."""
        first = add(settings, "мой", "wss://example.com/ws", mine=True)
        add(settings, "друга", "ws://203.0.113.7:8443/ws")

        controller.forgetServer(first)

        assert settings.watch.current_server == "друга"


class TestWhyThereIsNoConnection:
    """Связи нет — приложение спрашивает почему, а не догадывается.

    Сокет знает одно: не дозвонился. «Проверьте подключение к интернету»
    после этого — догадка, и в половине случаев неверная: интернет целый,
    а сервера на машине уже нет. Спросить есть у кого — у самой машины.

    Один вопрос на один обрыв: сам отказ приходит один раз
    (`test_reconnect_backoff_grows_caps_and_notifies_once` в
    `test_room_client`), а повторный вопрос тому же серверу `ServerLoad`
    не задаёт, пока не ответил прежний.

    Почему проверки менялись. С Protocol 14 у `ServerLoad.check` два
    необязательных параметра — токен и код комнаты: с ними сервер отдаёт
    подробности своей комнаты, и ответ возвращается с кодом той комнаты,
    о которой спрашивали. Прежняя заглушка принимала три аргумента и
    падала `TypeError` на первом же опросе (выход из комнаты при закрытии
    зовёт `refreshServerLoad` с пятью) — то есть описывала договор,
    которого больше нет. Теперь заглушка повторяет подпись настоящего
    метода и сверяет её с ним, а проверки смотрят, с чем ушёл вопрос:
    адрес и отпечаток машины, токен и код комнаты.
    """

    # Код комнаты, которую клиент хранит после обрыва, чтобы вернуться в неё.
    ROOM = "ABC-123"

    def asked(
        self, controller, monkeypatch
    ) -> list[tuple[str, str, str, str, str]]:
        """Записывать вопросы машинам с той же подписью, что у `ServerLoad.check`."""
        seen: list[tuple[str, str, str, str, str]] = []

        def check(
            server_id: str,
            server_url: str,
            fingerprint: str,
            token: str = "",
            room_code: str = "",
        ) -> None:
            seen.append((server_id, server_url, fingerprint, token, room_code))

        real = list(inspect.signature(server_load.ServerLoad.check).parameters.values())
        fake = list(inspect.signature(check).parameters.values())
        assert [(p.name, p.kind, p.default) for p in fake] == [
            (p.name, p.kind, p.default) for p in real[1:]
        ], "заглушка разошлась с подписью настоящего ServerLoad.check"
        monkeypatch.setattr(controller._load, "check", check)
        return seen

    def lose_connection(self, controller) -> None:
        """Обрыв так, как его застаёт контроллер.

        Клиент уже отметил, что в комнате не состоит, и сбросил токен, но
        код комнаты держит — для возврата после переподключения
        (`RoomClient._on_disconnected`). Затем приходит отказ связи.
        """
        controller._room._room_code = self.ROOM
        controller._room._membership.phase = _MembershipPhase.RECOVERING
        controller._room._upload_token = ""
        controller._on_room_error(
            room_client.FAILED_NO_CONNECTION, "Не удалось связаться", "offline"
        )

    @staticmethod
    def answer(controller, question: tuple[str, str, str, str, str], verdict: str) -> None:
        """Приговор на заданный вопрос — с его id и кодом комнаты, как у `ServerLoad`."""
        server_id, _url, _pin, _token, room_code = question
        controller._load.unreachable.emit(server_id, room_code, verdict)

    def test_a_broken_connection_asks_the_machine(
        self, controller, settings, monkeypatch
    ):
        """Ключевое требование: вопрос уходит той машине, к которой шли.

        По её адресу и с её отпечатком — не первой машине списка. И без
        токена и кода комнаты: комнаты у клиента уже нет, а ответ на
        вопрос о прежней комнате контроллер отбросил бы как устаревший, и
        совет «поставьте заново» не появился бы никогда.
        """
        add(settings, "мой", "wss://example.com/ws", mine=True)
        chosen = ServerEntry(
            id="друга", name="друга", url="wss://example.org/ws",
            fingerprint=FINGERPRINT,
        )
        settings.watch.servers.append(chosen)
        settings.watch.current_server = chosen.id
        seen = self.asked(controller, monkeypatch)

        self.lose_connection(controller)

        assert seen == [(chosen.id, chosen.url, FINGERPRINT, "", "")]

    def test_a_room_refusal_asks_nobody(self, controller, settings, monkeypatch):
        """Отказ комнаты — не обрыв связи: сервер жив и только что ответил."""
        add(settings, "мой", "wss://example.com/ws", mine=True)
        seen = self.asked(controller, monkeypatch)

        controller._on_room_error(room_client.FAILED_ROOM, "Нет такой комнаты", "")

        assert seen == []

    def test_room_refusal_with_empty_details_has_readable_log_and_notice(
        self, controller, caplog,
    ):
        notices = []
        controller.notice.connect(lambda text, kind: notices.append((text, kind)))

        with caplog.at_level(logging.INFO, logger="mediadl.ui.controllers.watch_controller"):
            controller._on_room_error(room_client.FAILED_ROOM, "Нет такой комнаты", "")

        assert notices == [("Нет такой комнаты", "error")]
        assert "Комната отказала: Комната — Нет такой комнаты" in caplog.text

    def test_a_removed_server_changes_the_advice(
        self, controller, settings, monkeypatch
    ):
        """Ключевое требование: ответ машины отменяет совет «проверьте интернет».

        Ждать нечего: сервера там нет, и помогает установка заново.

        Приговор приходит ответом на тот самый вопрос — с id и кодом
        комнаты, с которыми он ушёл, как их возвращает настоящий
        `ServerLoad`. Прежде проверка присылала пустой код от себя и не
        увидела бы, что ответ на вопрос о брошенной комнате отброшен.
        """
        add(settings, "мой", "wss://example.com/ws", mine=True)
        seen = self.asked(controller, monkeypatch)
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        self.lose_connection(controller)
        assert seen, "машину так и не спросили"
        before = len(said)

        self.answer(controller, seen[-1], server_load.GONE)

        assert len(said) == before + 1, "ответ машины не дошёл до человека"
        assert "поставьте заново" in said[-1][0]
        assert said[-1][0][0].isupper(), "отдельным сообщением — с большой буквы"
        assert said[-1][1] == "error"

    def test_a_silent_machine_does_not_repeat_itself(
        self, controller, settings, monkeypatch
    ):
        """Про молчание сказано отказом связи — второй раз незачем."""
        add(settings, "мой", "wss://example.com/ws", mine=True)
        seen = self.asked(controller, monkeypatch)
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        self.lose_connection(controller)
        assert seen, "машину так и не спросили"
        before = len(said)

        self.answer(controller, seen[-1], server_load.SILENT)

        assert len(said) == before

    def test_a_verdict_nobody_asked_for_stays_silent(
        self, controller, settings, monkeypatch
    ):
        """Приговор от обычного опроса раз в четверть минуты — не повод кричать.

        Иначе открытый раздел «Сервера» сыпал бы уведомлениями сам по
        себе, без единого действия человека.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))

        controller._load.unreachable.emit(server_id, "", server_load.GONE)

        assert said == []

    def test_an_answer_closes_the_question(self, controller, settings, monkeypatch):
        """Машина ответила — объяснять нечего, и вопрос не висит до следующего раза.

        Иначе приговор со следующего опроса, через полчаса и без всякого
        обрыва, вылез бы уведомлением поверх работающего приложения.
        """
        server_id = add(settings, "мой", "wss://example.com/ws", mine=True)
        self.asked(controller, monkeypatch)
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        self.lose_connection(controller)
        controller._load.updated.emit(server_id, 1, 0)
        before = len(said)

        # Приговор очередного опроса: после обрыва он анонимный, без комнаты.
        controller._load.unreachable.emit(server_id, "", server_load.GONE)

        assert len(said) == before


class TestAWholeFolderInTheRoom:
    """Сезон добавляется одной кнопкой и в понятном порядке.

    Двенадцать нажатий «выбрать файл» — не то, ради чего заводят вечер с
    друзьями. Порядок при этом выбирается заранее: очередь общая, её
    видят все, и пересортировать её после добавления уже нельзя.
    """

    def season(self, tmp_path):
        for name in ("Серия 10.mkv", "Серия 2.mkv", "заметки.txt"):
            (tmp_path / name).write_bytes(b"x")
        return tmp_path.as_uri()

    def test_a_folder_goes_to_the_queue_in_order(
        self, controller, settings, tmp_path, monkeypatch, qtbot
    ):
        """Ключевое требование: «Серия 2» идёт перед «Серия 10».

        Порядок как в проводнике, а не как в байтовой сортировке: иначе
        сезон играет вразнобой и никто не понимает почему.
        """
        folder = self.season(tmp_path)
        taken: list = []
        # Как настоящая очередь: берёт папку и отвечает, сколько взяла.
        monkeypatch.setattr(controller._uploads, "add_folder",
                            lambda paths: taken.append(paths) or len(paths))
        monkeypatch.setattr(controller, "_in_room", lambda _action: True)

        controller.uploadFolder(folder)
        qtbot.waitUntil(lambda: controller._folder_jobs._active is None, timeout=5000)

        assert [path.name for path in taken[0]] == ["Серия 2.mkv", "Серия 10.mkv"]

    def test_a_folder_without_video_says_so(
        self, controller, settings, tmp_path, monkeypatch, qtbot
    ):
        (tmp_path / "заметки.txt").write_bytes(b"x")
        said: list[tuple[str, str]] = []
        controller.notice.connect(lambda text, kind: said.append((text, kind)))
        monkeypatch.setattr(controller, "_in_room", lambda _action: True)

        controller.uploadFolder(tmp_path.as_uri())
        qtbot.waitUntil(lambda: controller._folder_jobs._active is None, timeout=5000)

        assert said and said[-1][1] == "warning"

    def test_outside_a_room_nothing_happens(self, controller, tmp_path, monkeypatch):
        """Очередь живёт в комнате: без неё папку класть некуда."""
        folder = self.season(tmp_path)
        taken: list = []
        # Как настоящая очередь: берёт папку и отвечает, сколько взяла.
        monkeypatch.setattr(controller._uploads, "add_folder",
                            lambda paths: taken.append(paths) or len(paths))

        controller.uploadFolder(folder)

        assert taken == []

    def test_the_order_is_remembered(self, controller, settings):
        """Выбирают его один раз, а папок за вечер много."""
        controller.setFolderOrder("size")

        assert settings.watch.folder_order == "size"
        assert controller.folderOrder == "size"

    def test_nonsense_falls_back_to_the_name(self, controller, settings):
        """Значение приходит из разметки — значит, ему нельзя доверять."""
        controller.setFolderOrder("как попало")

        assert settings.watch.folder_order == "name"


class TestTakingBackYourOwn:
    """Передумал смотреть свой сезон — убирает его одним действием."""

    def test_it_asks_the_room_and_forgets_the_rest(
        self, controller, settings, monkeypatch
    ):
        """Ключевое требование: убирается и то, что комнате ещё не отдали.

        Остаток папки живёт у нас: комната о нём не знает и убрать его не
        может. Забыв про него, мы продолжили бы присылать серии по одной
        уже после отмены.
        """
        forgotten: list[bool] = []
        asked: list[bool] = []
        monkeypatch.setattr(
            controller._uploads, "forget_folder", lambda: forgotten.append(True)
        )
        monkeypatch.setattr(
            controller._room, "clear_my_queue", lambda: asked.append(True)
        )
        monkeypatch.setattr(controller, "_in_room", lambda _action: True)

        controller.clearMyQueue()

        assert forgotten == [True]
        assert asked == [True]

    def test_outside_a_room_nothing_happens(self, controller, monkeypatch):
        asked: list[bool] = []
        monkeypatch.setattr(
            controller._room, "clear_my_queue", lambda: asked.append(True)
        )

        controller.clearMyQueue()

        assert asked == []

    def test_the_button_knows_when_there_is_nothing_to_take_back(self, controller):
        """Кнопка без дела не горит: убирать нечего — значит, нечего."""
        assert controller.hasMyItems is False

        controller._queue = [{"id": "1", "mine": False}, {"id": "2", "mine": True}]

        assert controller.hasMyItems is True

    def test_current_personal_source_enables_button_and_source_change_refreshes_it(
        self, controller,
    ):
        owner = "a1b2c3d4"
        transport_ready(controller._room)
        joined_room(controller._room)
        controller._room._peer_id = owner
        controller._queue = []
        changes: list[bool] = []
        controller.queueChanged.connect(lambda: changes.append(controller.hasMyItems))
        assert controller.hasMyItems is False

        controller._room._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind=protocol.ITEM_PERSONAL,
            url="https://media.example.invalid/current.mp4", title="Свой ролик",
            revision=1, owner=owner,
        )))
        controller._on_session_source("https://media.example.invalid/current.mp4", "Свой ролик")
        assert controller.hasMyItems is True
        assert changes[-1] is True

        controller._room._on_message(protocol.encode(protocol.message(
            protocol.SOURCE, kind=protocol.ITEM_PERSONAL,
            url="https://media.example.invalid/other.mp4", title="Чужой ролик",
            revision=2, owner="e5f6a7b8",
        )))
        controller._on_session_source("https://media.example.invalid/other.mp4", "Чужой ролик")
        assert controller.hasMyItems is False
        assert changes[-1] is False

    def test_watch_page_button_uses_reactive_has_my_items(self):
        page = (ROOT / "src" / "mediadl" / "ui" / "qml" / "pages"
                / "WatchPage.qml").read_text(encoding="utf-8")
        button = page.split('text: "Убрать мои"', 1)[1].split("AppComboBox", 1)[0]

        assert "watchController.connected && watchController.hasMyItems" in button
        assert "watchController.clearMyQueue()" in button


class TestTheSameQuestionOnBothScreens:
    """Плеер и комната спрашивают про субтитры одинаково.

    Вопрос один и тот же: список роликов, у каждого свои дорожки. Делают
    с ответом разное — в плеере он решает показ, в комнате то, какая
    дорожка уедет на сервер, — но спрашивают одинаково и в одном месте.
    """

    def test_the_answer_lives_in_the_shared_layer(self, controller):
        """Ключевое требование: хранилище ответа одно на оба экрана.

        Два означали бы, что человек выбирает дорожку в плеере и снова
        слышит тот же вопрос в комнате.
        """
        from mediadl.ui.controllers.playback_controller import PlaybackController

        # Всё, чем окно дорожек говорит с контроллером, — там же.
        for name in ("chooseTracks", "refuseSubtitles", "cancelTracks", "keepTrackClip",
                     "trackLookText", "trackLookShare", "trackLookSlow",
                     "trackChoiceSettled"):
            assert hasattr(PlaybackController, name), name
        assert "_subtitles" in PlaybackController.__init__.__code__.co_names

    def test_the_room_carries_the_chosen_track(self, controller):
        """Комната берёт ответ по файлу — тот же, что показывает плеер."""
        chosen = Path("серия.mkv")
        controller._subtitles.remember(
            {str(chosen): track_choice.Answer(audio=1, subtitles=2)}
        )

        assert controller._uploads._subtitle_of(chosen) == 2
        assert controller._uploads._audio_of(chosen) == 1

    def test_a_clip_nobody_asked_about_carries_nothing(self, controller):
        assert controller._uploads._subtitle_of(Path("чужое.mkv")) is None
        assert controller._uploads._audio_of(Path("чужое.mkv")) is None

    def test_the_question_gates_the_action(self, controller, monkeypatch):
        """Ключевое требование: пока не ответили, ролик никуда не уходит.

        Раньше файл успевал начать играть до вопроса, а «отмена» ничего не
        отменяла.
        """
        done: list[list[Path]] = []
        controller._looker.tracks = {
            "серия.mkv": (subtitle_choice_track(),),
        }
        source = Path("серия.mkv")
        monkeypatch.setattr(Path, "is_file", lambda _self: True)

        # Дело получает то, что осталось после окна: в окне лишнее можно
        # убрать, и помнить свой прежний список делу нельзя.
        controller._ask_about_tracks([source], done.append)

        assert done == [], "дело сделали, не спросив"

        controller.chooseTracks([-1], [0])

        assert done == [[source]]

    def test_cancel_cancels_the_action(self, controller, monkeypatch):
        """«Отмена» — отмена действия, а не отказ от субтитров."""
        done: list[list[Path]] = []
        controller._looker.tracks = {"серия.mkv": (subtitle_choice_track(),)}
        monkeypatch.setattr(Path, "is_file", lambda _self: True)
        controller._ask_about_tracks([Path("серия.mkv")], done.append)

        controller.cancelTracks()

        assert done == [], "отменённое действие всё-таки сделали"


class TestNotifyingAboutTheTransfer:
    """Про перенос файла человека зовут туда, где он сейчас.

    Дословная просьба хозяина проекта: уведомления о загрузке на сервер и
    скачивании с сервера — системные, когда окно не активно или свёрнуто в
    трей, и обычные в приложении, когда окно перед глазами.

    Контроллер об окне ничего не знает и знать не должен: он говорит, что
    случилось, а куда это показать, решает разметка.
    """

    def told(self, controller) -> list[tuple[str, str, str]]:
        seen: list[tuple[str, str, str]] = []
        controller.transferNotice.connect(lambda *args: seen.append(args))
        return seen

    def test_a_sent_clip_is_announced(self, controller, monkeypatch):
        """Ключевое требование: свой ролик уехал — человеку сказали."""
        monkeypatch.setattr(controller, "refreshServerLoad", lambda: None)
        seen = self.told(controller)

        controller._on_published("https://s/x.mp4", "Серия 01", False)

        assert seen == [("Ролик на сервере", "«Серия 01» готов к показу", "success")]

    def test_a_failed_clip_is_announced_too(self, controller):
        """Комната ждёт этот ролик — молчать о срыве нельзя."""
        seen = self.told(controller)

        controller._on_upload_failed("Видео слишком длинное")

        assert seen == [("Ролик не готов", "Видео слишком длинное", "error")]

    def test_a_clip_ready_to_watch_is_announced(self, controller, monkeypatch):
        """Ключевое требование: чужой ролик готов к просмотру — тоже событие.

        Скачивание идёт минутами, и всё это время человек занят другим.
        Смотреть можно, как только на диске окно, — остальное докачается
        фоном, и сказать об этом нужно честно.
        """
        monkeypatch.setattr(controller, "_play_local", lambda _path: None)
        seen = self.told(controller)

        controller._on_copy_ready("C:/скачано.mp4", "Серия 02")

        assert seen and seen[-1][0] == "Ролик готов к просмотру"
        assert "Серия 02" in seen[-1][1]

    def test_the_controller_knows_nothing_about_the_window(self):
        """Решение «куда показать» живёт в разметке — там, где видно окно."""
        source = (
            ROOT / "src/mediadl/ui/controllers/watch_controller.py"
        ).read_text(encoding="utf-8")

        assert "showMessage" not in source
        assert "window.active" not in source
