"""Тесты реестра комнат.

Проверяется поведение, которое пользователь замечает сразу: не пускает
лишних, не теряет комнату при обрыве связи, передаёт права при уходе хозяина.
"""

from __future__ import annotations

import random
import time

import pytest
from app import protocol, rooms
from app.rooms import (
    DISCONNECT_GRACE_SECONDS,
    EMPTY_ROOM_TTL,
    Peer,
    Room,
    RoomError,
    RoomRegistry,
)


class TestCreateAndJoin:
    def test_creator_becomes_host(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)

        assert room.is_host(host.id)
        assert room.member_ids == [host.id]
        assert protocol.normalize_room_code(room.code) == room.code

    def test_repeated_create_replaces_the_previous_room(self, registry, make_peer):
        """Один peer не может исчерпать MAX_ROOMS повторными кликами."""
        host = make_peer("Аня")
        registry.add_peer(host)

        latest = None
        for _ in range(1000):
            latest = registry.create(host)

        assert registry.room_count == 1
        assert registry.rooms() == [latest]
        assert latest is not None and latest.member_ids == [host.id]

    def test_retried_create_with_same_request_id_returns_the_same_room(
        self, registry, make_peer
    ):
        """Потерянный ROOM не превращает повтор после reconnect в новую комнату."""
        host = make_peer("Аня")
        registry.add_peer(host)

        first = registry.create(host, request_id="a1" * 16)
        retried = registry.create(host, request_id="a1" * 16)
        deliberate_new = registry.create(host, request_id="b2" * 16)

        assert retried is first
        assert deliberate_new is not first
        assert registry.rooms() == [deliberate_new]

    def test_replacing_own_room_works_at_global_limit(self, monkeypatch, registry, make_peer):
        monkeypatch.setattr(rooms, "MAX_ROOMS", 1)
        host = make_peer("Аня")
        registry.add_peer(host)
        first = registry.create(host)

        second = registry.create(host)

        assert second is not first
        assert registry.rooms() == [second]

    def test_failed_code_allocation_keeps_previous_room(self, monkeypatch, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        first = registry.create(host)

        def fail_code():
            raise RoomError(protocol.ERR_RATE_LIMIT, "нет свободного кода")

        monkeypatch.setattr(registry, "_unique_code", fail_code)

        with pytest.raises(RoomError):
            registry.create(host)

        assert registry.room_of(host) is first
        assert first.member_ids == [host.id]
        assert registry.rooms() == [first]

    def test_guest_joins_by_code(self, registry, make_peer):
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)

        room = registry.create(host)
        joined = registry.join(room.code, guest)

        assert joined is room
        assert guest.id in room.member_ids
        assert not room.is_host(guest.id)

    def test_code_is_forgiving(self, registry, make_peer):
        """Код диктуют голосом — регистр и дефис не должны мешать войти."""
        host, guest = make_peer(), make_peer()
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)

        typed = room.code.replace("-", "").lower()
        assert registry.join(typed, guest) is room

    def test_unknown_code_is_refused(self, registry, make_peer):
        guest = make_peer()
        registry.add_peer(guest)
        with pytest.raises(RoomError) as info:
            registry.join("ACD-34F", guest)
        assert info.value.code == protocol.ERR_NO_ROOM

    def test_broken_code_is_refused(self, registry, make_peer):
        guest = make_peer()
        registry.add_peer(guest)
        with pytest.raises(RoomError) as info:
            registry.join("не код", guest)
        assert info.value.code == protocol.ERR_NO_ROOM

    def test_joining_twice_is_harmless(self, registry, make_peer):
        host, guest = make_peer(), make_peer()
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)

        registry.join(room.code, guest)
        registry.join(room.code, guest)

        assert room.member_ids.count(guest.id) == 1

    def test_room_is_limited(self, registry, make_peer):
        """Ключевое требование: в комнате не больше пяти человек.

        Хозяин раздаёт всем сам, и его канал делится на всех — предел
        существует не ради красоты.
        """
        host = make_peer()
        registry.add_peer(host)
        room = registry.create(host)

        for _ in range(protocol.MAX_ROOM_MEMBERS - 1):
            guest = make_peer()
            registry.add_peer(guest)
            registry.join(room.code, guest)

        extra = make_peer()
        registry.add_peer(extra)
        with pytest.raises(RoomError) as info:
            registry.join(room.code, extra)
        assert info.value.code == protocol.ERR_ROOM_FULL

    def test_joining_another_room_leaves_the_first(self, registry, make_peer):
        first_host, second_host, guest = make_peer(), make_peer(), make_peer()
        for peer in (first_host, second_host, guest):
            registry.add_peer(peer)

        first = registry.create(first_host)
        second = registry.create(second_host)

        registry.join(first.code, guest)
        registry.join(second.code, guest)

        assert guest.id not in first.member_ids
        assert guest.id in second.member_ids


class TestLeaving:
    def test_host_leaving_promotes_the_next(self, registry, make_peer):
        """Ключевое требование: уход хозяина не разрушает просмотр."""
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)

        room = registry.create(host)
        registry.join(room.code, guest)
        registry.leave(host)

        assert room.host_id == guest.id
        assert room.is_host(guest.id)

    def test_guest_leaving_keeps_host(self, registry, make_peer):
        host, guest = make_peer(), make_peer()
        registry.add_peer(host)
        registry.add_peer(guest)

        room = registry.create(host)
        registry.join(room.code, guest)
        registry.leave(guest)

        assert room.host_id == host.id
        assert room.member_ids == [host.id]

    def test_empty_room_survives_a_disconnect(self, registry, make_peer):
        """Обрыв связи не должен стоить кода комнаты: хозяин вернётся туда же."""
        host = make_peer()
        registry.add_peer(host)
        room = registry.create(host)
        code = room.code

        registry.disconnect(host.id)

        returning = make_peer()
        registry.add_peer(returning)
        assert registry.join(code, returning) is room

    def test_first_guest_in_empty_preserved_room_becomes_host(self, registry, make_peer):
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)
        registry.leave(host)

        registry.join(room.code, guest)

        assert room.member_ids == [guest.id]
        assert room.host_id == guest.id

    def test_empty_room_is_removed_after_timeout(self, registry, make_peer):
        host = make_peer()
        registry.add_peer(host)
        room = registry.create(host)
        registry.disconnect(host.id)

        room.emptied_at = time.monotonic() - EMPTY_ROOM_TTL - 1
        assert registry.drop_expired() == [room.code]
        assert registry.room_count == 0

    def test_leaving_without_room_is_harmless(self, registry, make_peer):
        peer = make_peer()
        registry.add_peer(peer)
        assert registry.leave(peer) is None

    def test_disconnect_of_unknown_peer_is_harmless(self, registry):
        assert registry.disconnect("нет такого") is None


class TestReconnectGrace:
    def test_detach_keeps_identity_role_and_queue_until_resume(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)
        item = room.add_item(host.id, protocol.ITEM_PERSONAL, "Своё")
        token = host.resume_token

        registry.detach(host.id, now=100.0)
        replacement = make_peer("Новый транспорт")
        registry.add_peer(replacement)
        resumed = registry.resume(token, replacement.id, now=101.0)

        assert resumed is host
        assert resumed.disconnected_at is None
        assert resumed.resume_token != token
        assert room.host_id == host.id
        assert room.member_ids == [host.id]
        assert room.queue == [item]
        assert registry.peer(replacement.id) is None

        registry.detach(host.id, now=110.0)
        replay = make_peer("Повтор старого пропуска")
        registry.add_peer(replay)
        assert registry.resume(token, replay.id, now=111.0) is None
        assert registry.resume(resumed.resume_token, replay.id, now=111.0) is host

    def test_resume_rejects_token_at_grace_boundary(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        registry.create(host)
        registry.detach(host.id, now=100.0)
        replacement = make_peer("Опоздавший транспорт")
        registry.add_peer(replacement)

        resumed = registry.resume(
            host.resume_token,
            replacement.id,
            now=100.0 + DISCONNECT_GRACE_SECONDS,
        )

        assert resumed is None
        assert registry.peer(host.id) is host
        assert registry.peer(replacement.id) is replacement

    def test_duplicate_detach_does_not_extend_grace(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        registry.create(host)

        registry.detach(host.id, now=100.0)
        registry.detach(host.id, now=110.0)

        assert host.disconnected_at == 100.0

    def test_live_token_hands_the_same_peer_to_a_new_transport(self, registry, make_peer):
        host, replacement = make_peer("Аня"), make_peer("Новый транспорт")
        registry.add_peer(host)
        registry.add_peer(replacement)
        registry.create(host)
        old_token = host.resume_token
        assert registry.can_resume(old_token)
        assert not registry.can_resume("чужой пропуск")

        assert registry.resume(old_token, replacement.id) is host
        assert registry.peer(host.id) is host
        assert registry.peer(replacement.id) is None
        assert host.resume_token != old_token

        replay = make_peer("Повтор")
        registry.add_peer(replay)
        assert registry.resume(old_token, replay.id) is None

    def test_expired_token_cannot_bypass_reconnect_admission(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        registry.create(host)
        registry.detach(host.id, now=100.0)

        assert registry.can_resume(
            host.resume_token,
            now=100.0 + DISCONNECT_GRACE_SECONDS - 0.001,
        )
        assert not registry.can_resume(
            host.resume_token,
            now=100.0 + DISCONNECT_GRACE_SECONDS,
        )

    def test_expired_detach_promotes_guest_and_removes_resume_token(self, registry, make_peer):
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)
        registry.join(room.code, guest)
        token = host.resume_token
        registry.detach(host.id, now=100.0)

        departures = registry.drop_disconnected(
            now=100.0 + DISCONNECT_GRACE_SECONDS,
        )

        assert departures == [(host, room)]
        assert room.member_ids == [guest.id]
        assert room.host_id == guest.id
        assert registry.peer(host.id) is None
        replacement = make_peer("Поздно вернувшийся")
        registry.add_peer(replacement)
        assert registry.resume(token, replacement.id) is None


class TestPermissions:
    def test_only_host_passes_the_host_check(self, registry, make_peer):
        host, guest = make_peer(), make_peer()
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)
        registry.join(room.code, guest)

        assert registry.require_host(host) is room
        with pytest.raises(RoomError) as info:
            registry.require_host(guest)
        assert info.value.code == protocol.ERR_NOT_HOST

    def test_outsider_has_no_room(self, registry, make_peer):
        stranger = make_peer()
        registry.add_peer(stranger)
        with pytest.raises(RoomError) as info:
            registry.require_room(stranger)
        assert info.value.code == protocol.ERR_NOT_IN_ROOM


class TestPayload:
    def test_room_payload_lists_members_and_marks_host(self, registry, make_peer):
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)
        registry.join(room.code, guest)

        payload = room.payload({peer.id: peer for peer in registry.peers_of(room)})

        assert payload["code"] == room.code
        assert payload["host"] == host.id
        assert [member["name"] for member in payload["members"]] == ["Аня", "Боря"]
        assert [member["host"] for member in payload["members"]] == [True, False]

    def test_new_room_has_no_source(self, registry, make_peer):
        host = make_peer()
        registry.add_peer(host)
        room = registry.create(host)

        assert room.source.empty
        assert room.playback.paused


class TestQueue:
    def peopled(self, registry, make_peer, count: int = 2):
        peers = [make_peer(name) for name in ("Аня", "Боря", "Вера")[:count]]
        for peer in peers:
            registry.add_peer(peer)
        room = registry.create(peers[0])
        for peer in peers[1:]:
            registry.join(room.code, peer)
        return room, peers

    def test_link_is_playable_at_once(self, registry, make_peer):
        room, (host, _guest) = self.peopled(registry, make_peer)

        item = room.add_item(host.id, protocol.ITEM_LINK, "Ролик", "https://host/a")

        assert item.ready
        assert room.next_ready() is item

    def test_personal_video_waits_for_its_file(self, registry, make_peer):
        """Пока файл не загружен, включать нечего — иначе плеер откроет пустоту."""
        room, (host, _guest) = self.peopled(registry, make_peer)

        item = room.add_item(host.id, protocol.ITEM_PERSONAL, "Своё")

        assert not item.ready
        assert room.next_ready() is None

    def test_queue_is_shared_between_participants(self, registry, make_peer):
        room, (host, guest) = self.peopled(registry, make_peer)

        room.add_item(host.id, protocol.ITEM_LINK, "Анин", "https://host/a")
        room.add_item(guest.id, protocol.ITEM_LINK, "Борин", "https://host/b")

        assert [item.owner_id for item in room.queue] == [host.id, guest.id]

    def test_queue_revision_is_monotonic_for_every_mutation(self, registry, make_peer):
        room, (host, _guest) = self.peopled(registry, make_peer)
        assert room.queue_revision == 0

        first = room.add_item(host.id, protocol.ITEM_LINK, "A", "https://host/a")
        assert room.queue_revision == 1
        second = room.add_item(host.id, protocol.ITEM_LINK, "B", "https://host/b")
        assert room.queue_revision == 2
        room.move_item(second.id, 0)
        assert room.queue_revision == 3
        room.remove_item(first.id, host.id)
        assert room.queue_revision == 4
        room.start_source(second)
        assert room.queue_revision == 5

    def test_request_id_makes_queue_add_idempotent(self, registry, make_peer):
        room, (host, _guest) = self.peopled(registry, make_peer)
        request_id = "a" * 32

        first = room.add_item(
            host.id,
            protocol.ITEM_PERSONAL,
            "Фильм",
            request_id=request_id,
        )
        repeated = room.add_item(
            host.id,
            protocol.ITEM_PERSONAL,
            "Фильм",
            request_id=request_id,
        )

        assert repeated is first
        assert room.queue == [first]
        assert room.queue_revision == 1
        assert room.queue_payload({host.id: host}, for_peer=host.id)[0]["request_id"] == request_id
        assert "request_id" not in room.queue_payload({host.id: host}, for_peer="other")[0]

    def test_one_participant_cannot_fill_the_whole_queue(self, registry, make_peer):
        room, (host, _guest) = self.peopled(registry, make_peer)
        for index in range(protocol.MAX_QUEUE_PER_PEER):
            room.add_item(host.id, protocol.ITEM_LINK, str(index), "https://host/a")

        with pytest.raises(RoomError) as info:
            room.add_item(host.id, protocol.ITEM_LINK, "лишний", "https://host/a")

        assert info.value.code == protocol.ERR_QUEUE_FULL

    def test_guest_cannot_remove_someone_elses_item(self, registry, make_peer):
        room, (host, guest) = self.peopled(registry, make_peer)
        item = room.add_item(host.id, protocol.ITEM_LINK, "Анин", "https://host/a")

        with pytest.raises(RoomError) as info:
            room.remove_item(item.id, guest.id)

        assert info.value.code == protocol.ERR_NOT_OWNER

    def test_host_may_remove_any_item(self, registry, make_peer):
        room, (host, guest) = self.peopled(registry, make_peer)
        item = room.add_item(guest.id, protocol.ITEM_LINK, "Борин", "https://host/b")

        room.remove_item(item.id, host.id)

        assert room.queue == []

    def test_leaving_takes_away_own_items_only(self, registry, make_peer):
        room, (host, guest) = self.peopled(registry, make_peer)
        room.add_item(host.id, protocol.ITEM_LINK, "Анин", "https://host/a")
        room.add_item(guest.id, protocol.ITEM_LINK, "Борин", "https://host/b")

        gone = room.drop_items_of(guest.id)

        assert [item.title for item in gone] == ["Борин"]
        assert [item.title for item in room.queue] == ["Анин"]

    def test_starting_a_video_takes_it_out_of_the_queue(self, registry, make_peer):
        room, (host, _guest) = self.peopled(registry, make_peer)
        item = room.add_item(host.id, protocol.ITEM_LINK, "Ролик", "https://host/a")

        room.start_source(item)

        assert room.queue == []
        assert room.source.url == "https://host/a"
        assert room.source.revision == 1


class TestHandover:
    def test_previous_file_waits_for_the_last_participant(self, registry, make_peer):
        """Ключевое требование: у отставшего не должно оборваться видео."""
        host, guest = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(guest)
        room = registry.create(host)
        registry.join(room.code, guest)

        room.set_source(protocol.ITEM_PERSONAL, "https://host/a", "Первое", "aaa")
        room.set_source(protocol.ITEM_PERSONAL, "https://host/b", "Второе", "bbb")
        host.revision = room.source.revision

        assert room.handover_done([host, guest]) == []

        guest.revision = room.source.revision
        assert room.handover_done([host, guest]) == ["aaa"]

    def test_stuck_participant_does_not_hold_the_disk_forever(self, registry, make_peer):
        host, stuck = make_peer("Аня"), make_peer("Боря")
        registry.add_peer(host)
        registry.add_peer(stuck)
        room = registry.create(host)
        registry.join(room.code, stuck)

        room.set_source(protocol.ITEM_PERSONAL, "https://host/a", "Первое", "aaa")
        room.set_source(protocol.ITEM_PERSONAL, "https://host/b", "Второе", "bbb")
        host.revision = room.source.revision

        late = room.retiring_since + rooms.HANDOVER_TIMEOUT + 1
        assert room.handover_done([host, stuck], now=late) == ["aaa"]

    def test_nothing_to_release_when_source_never_changed(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)

        room.set_source(protocol.ITEM_PERSONAL, "https://host/a", "Первое", "aaa")

        assert room.handover_done([host]) == []

    def test_file_that_could_not_be_deleted_returns_to_the_queue(self, registry, make_peer):
        """Ключевое требование: осиротевший файл не съедает место комнаты навсегда.

        Уборка обходит комнаты, в которых есть участники, поэтому файл,
        списанный из учёта, но оставшийся на диске (диск ушёл в режим
        только для чтения), не подобрал бы уже никто.
        """
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)

        room.set_source(protocol.ITEM_PERSONAL, "https://host/a", "Первое", "aaa")
        room.set_source(protocol.ITEM_PERSONAL, "https://host/b", "Второе", "bbb")
        host.revision = room.source.revision
        assert room.handover_done([host]) == ["aaa"]

        room.retire_again("aaa")

        assert room.handover_done([host]) == ["aaa"]


class TestCodeUniqueness:
    def test_codes_do_not_repeat(self, make_peer):
        registry = RoomRegistry()
        codes = set()
        for _ in range(200):
            host = make_peer()
            registry.add_peer(host)
            codes.add(registry.create(host).code)
        assert len(codes) == 200


class TestWelcomingNewcomers:
    """Пришедший позже — не гость на чужом празднике, а участник просмотра.

    Комната ждёт всех, кто качает. Новичок не качал ничего, и пока правило
    не распространялось на него, случалось одно из двух: он смотрел фильм
    с середины либо оставался с прежним «готов», выданным до выхода, — и
    комната запускалась, не дождавшись его.
    """

    def prepared(self, registry, make_peer):
        """Комната с роликом и идущим просмотром."""
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)
        room.set_source(protocol.SOURCE_URL, "https://example.com/v.mp4", "Ролик")
        room.playback.position = 100.0
        room.playback.paused = False
        room.playback.at_ms = 1_000_000
        return room

    def test_newcomer_stops_the_show(self, registry, make_peer):
        """Ключевое требование: ради новичка просмотр встаёт.

        Иначе он досматривает остаток, а начала не увидит вовсе.
        """
        room = self.prepared(registry, make_peer)
        guest = make_peer("Боря")
        registry.add_peer(guest)
        registry.join(room.code, guest)

        assert room.welcome(guest, 1_005_000) is True
        assert room.playback.paused is True

    def test_the_show_does_not_rewind(self, registry, make_peer):
        """Ключевое требование: пауза встаёт там, где смотрели.

        Опорная точка осталась от момента запуска. Выставить одну паузу
        значило бы вернуть всех к ней назад — тем дальше, чем дольше
        смотрели.
        """
        room = self.prepared(registry, make_peer)
        guest = make_peer("Боря")

        room.welcome(guest, 1_005_000)

        assert room.playback.position == pytest.approx(105.0)
        assert room.playback.at_ms == 1_005_000

    def test_a_paused_room_is_left_alone(self, registry, make_peer):
        room = self.prepared(registry, make_peer)
        room.playback.paused = True
        guest = make_peer("Боря")

        assert room.welcome(guest, 1_005_000) is False
        assert room.playback.position == pytest.approx(100.0)

    def test_a_room_without_a_clip_has_nothing_to_stop(self, registry, make_peer):
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)
        guest = make_peer("Боря")

        assert room.welcome(guest, 1_000) is False

    def test_the_returning_one_is_not_ready_anymore(self, registry, make_peer):
        """Ключевое требование: вышедший готовым копию с собой не уносит.

        Он вышел, приложение отпустило файл, комната сменила ролик — а
        доклад «готов» остался бы от прошлой жизни, и просмотр начался бы,
        пока он качает.
        """
        room = self.prepared(registry, make_peer)
        guest = make_peer("Боря")
        guest.download_state = protocol.DOWNLOAD_READY
        guest.download_share = 1.0
        guest.revision = 7

        room.welcome(guest, 1_005_000)

        assert guest.download_state == protocol.DOWNLOAD_IDLE
        assert guest.download_share == -1.0
        assert guest.revision == 0


class TestPlaceForTheNextClip:
    """Место на сервере достаётся тому, кто ближе к показу.

    Комната держит два файла. Пока место доставалось успевшему первым,
    ролик из начала очереди ждал за спиной у последнего — и дождаться не
    мог: тот освобождается, лишь когда до него дойдёт черёд. Хозяин при
    этом не мог ни включить первый, ни объяснить себе, почему.
    """

    def filled(self, registry, make_peer):
        """Комната с очередью из трёх личных роликов."""
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)
        for number in range(3):
            room.add_item(host.id, protocol.ITEM_PERSONAL, f"Ролик {number + 1}")
        return room

    def test_the_first_unloaded_one_goes_first(self, registry, make_peer):
        """Ключевое требование: место занимает ближайший к показу.

        У Ани папка, у Бори один ролик. Пока место доставалось успевшему
        первым, Борин ролик уезжал поперёд Аниной второй серии, а потом
        уступал ей место и загружался заново — гигабайт туда, гигабайт
        обратно.
        """
        room = self.filled(registry, make_peer)

        assert room.waits_its_turn(room.queue[0]) is False
        assert room.waits_its_turn(room.queue[1]) is True
        assert room.waits_its_turn(room.queue[2]) is True

    def test_a_loaded_one_ahead_does_not_hold_the_line(self, registry, make_peer):
        """Стоящий впереди уже загрузился — значит, очередь дошла до нас."""
        room = self.filled(registry, make_peer)
        room.queue[0].media_id = "a" * 32

        assert room.waits_its_turn(room.queue[1]) is False
        assert room.waits_its_turn(room.queue[2]) is True

    def test_a_link_ahead_does_not_hold_the_line(self, registry, make_peer):
        """Ключевое требование: ссылка места на сервере не занимает.

        Файл ей не нужен вовсе, и пустой media_id у неё — норма. Пока
        ссылки считались незагруженными, личный ролик за десятком ссылок
        не уезжал никогда: живая проверка комнаты вставала именно здесь.
        """
        host = make_peer("Аня")
        registry.add_peer(host)
        room = registry.create(host)
        for number in range(3):
            room.add_item(host.id, protocol.ITEM_LINK, f"Ссылка {number}")
        room.add_item(host.id, protocol.ITEM_PERSONAL, "Моё видео")

        assert room.waits_its_turn(room.queue[-1]) is False

    def test_a_failed_one_ahead_does_not_hold_the_line(self, registry, make_peer):
        """Сорвавшийся ролик места не займёт уже никогда — ждать его нечего."""
        room = self.filled(registry, make_peer)
        room.queue[0].state = protocol.ITEM_FAILED

        assert room.waits_its_turn(room.queue[1]) is False

    def test_a_stranger_item_waits_for_nobody(self, registry, make_peer):
        """Ролика в очереди нет — и правило про очередь к нему не относится."""
        room = self.filled(registry, make_peer)
        outsider = rooms.QueueItem(id="ffff", kind=protocol.ITEM_PERSONAL, owner_id="x")

        assert room.waits_its_turn(outsider) is False

    def test_the_far_one_yields_to_the_near_one(self, registry, make_peer):
        """Ключевое требование: уступает самый дальний из загруженных."""
        room = self.filled(registry, make_peer)
        room.queue[1].media_id = "b" * 32
        room.queue[2].media_id = "c" * 32

        assert room.yields_place_to(room.queue[0]) is room.queue[2]

    def test_the_near_one_never_yields_to_the_far_one(self, registry, make_peer):
        """Ключевое требование: место идёт вперёд и никогда назад.

        Иначе двое участников отбирали бы место друг у друга по кругу,
        перезаливая гигабайты и не досмотрев ни одного ролика.
        """
        room = self.filled(registry, make_peer)
        room.queue[0].media_id = "a" * 32

        assert room.yields_place_to(room.queue[2]) is None

    def test_nobody_yields_when_there_is_nothing_uploaded(self, registry, make_peer):
        room = self.filled(registry, make_peer)

        assert room.yields_place_to(room.queue[0]) is None

    def test_the_playing_clip_cannot_yield(self, registry, make_peer):
        """Играющий ролик в очереди не стоит, а значит и уступить не может."""
        room = self.filled(registry, make_peer)
        playing = room.queue[0]
        playing.media_id = "a" * 32
        room.start_source(playing)

        assert room.source.media_id == "a" * 32
        assert room.yields_place_to(room.queue[0]) is None

    def test_a_stranger_item_asks_for_nothing(self, registry, make_peer):
        room = self.filled(registry, make_peer)
        outsider = rooms.QueueItem(id="ffff", kind=protocol.ITEM_PERSONAL, owner_id="x")

        assert room.yields_place_to(outsider) is None

    def test_the_one_who_yielded_waits_for_its_turn_again(self, registry, make_peer):
        """Ключевое требование: уступивший не ломается, а встаёт в очередь.

        Его файла на сервере больше нет, но ролик на месте: владелец
        загрузит его заново, когда очередь дойдёт до него. Ждёт он черёда,
        а не места: место забрал ролик впереди.
        """
        room = self.filled(registry, make_peer)
        victim = room.queue[2]
        victim.media_id = "c" * 32
        victim.url = "https://example.com/media"
        victim.size = 1024
        victim.state = protocol.ITEM_READY
        victim.progress = 1.0
        was = room.queue_revision

        assert room.take_place_from(victim) == "c" * 32
        assert victim.state == protocol.ITEM_WAITS_TURN
        assert victim.media_id == ""
        assert victim.url == ""
        assert victim.size == 0
        assert victim.progress == 0.0
        assert victim in room.queue
        assert room.queue_revision > was


class TestRegistryStress:
    def test_random_room_churn_preserves_all_invariants(self, registry, make_peer):
        """Тысяча переходов имитирует клики и переподключения нескольких людей."""
        generator = random.Random(20260812)
        peers = [make_peer(f"Гость {index}") for index in range(12)]
        for peer in peers:
            registry.add_peer(peer)

        for _ in range(1000):
            peer = generator.choice(peers)
            action = generator.choice(("create", "join", "leave"))
            try:
                if action == "create":
                    registry.create(peer)
                elif action == "join" and registry.rooms():
                    registry.join(generator.choice(registry.rooms()).code, peer)
                else:
                    registry.leave(peer)
            except RoomError as error:
                assert error.code == protocol.ERR_ROOM_FULL

            memberships: dict[str, int] = {candidate.id: 0 for candidate in peers}
            for room in registry.rooms():
                assert len(room.member_ids) <= protocol.MAX_ROOM_MEMBERS
                assert len(room.member_ids) == len(set(room.member_ids))
                if room.member_ids:
                    assert room.host_id in room.member_ids
                for peer_id in room.member_ids:
                    memberships[peer_id] += 1
            assert all(count <= 1 for count in memberships.values())


class TestClearingTheSource:
    """Хозяин убирает то, что смотрели: экран пустеет у всех.

    Ролик, включённый по ссылке, в очереди не лежит — убрать его было
    нечем, и комната оставалась с ним до конца вечера.
    """

    def test_the_source_becomes_empty(self):
        room = Room(code="ABC-123", host_id="хозяин")
        room.set_source(protocol.SOURCE_URL, "https://example.com/ролик", "Ролик")

        room.clear_source()

        assert room.source.url == ""
        assert room.source.title == ""

    def test_the_file_of_the_previous_clip_goes_to_be_deleted(self):
        """Место на сервере освобождается сразу, а не ждёт конца комнаты."""
        room = Room(code="ABC-123", host_id="хозяин")
        room.set_source(protocol.SOURCE_URL, "https://s/media/1.mp4", "Фильм", "медиа-1")

        room.clear_source()

        assert "медиа-1" in room.retiring

    def test_every_clearing_is_a_new_revision(self):
        """Ревизия отделяет доклады о прежнем ролике от нынешних."""
        room = Room(code="ABC-123", host_id="хозяин")
        room.set_source(protocol.SOURCE_URL, "https://example.com/ролик", "Ролик")
        before = room.source.revision

        room.clear_source()

        assert room.source.revision > before


class TestOneRulePerDecision:
    """То, что решается один раз, — в комнате, а не в обработчиках."""

    def make(self):
        host, guest = Peer(id="host"), Peer(id="guest")
        room = Room(code="ABCD", host_id="host", creator_ip="127.0.0.1",
                    member_ids=["host", "guest"])
        return room, host, guest

    def test_can_control_is_the_hosts_right_or_the_grant(self):
        """Ключевое требование: показ права и проверка команды — одна формула."""
        room, host, guest = self.make()

        assert room.can_control(host)
        assert not room.can_control(guest)
        guest.can_control = True
        assert room.can_control(guest)
        assert room.peer_state(guest, set())["canControl"] is True

    def test_the_peer_frame_has_one_shape(self):
        room, _host, guest = self.make()

        assert set(room.peer_state(guest, set())) == {
            "id", "name", "host", "position", "paused", "download", "downloadShare",
            "downloadBytes", "downloadTotal", "downloadSpeed", "bufferIntent",
            "canControl", "canStartAnyway", "awaited",
        }

    def with_clip(self):
        room, host, guest = self.make()
        room.source.url = "https://host/media/ABCD/1/film.mp4"
        host.download_state = protocol.DOWNLOAD_READY
        host.buffer_intent = room.playback.intent
        guest.download_state = protocol.DOWNLOAD_RUNNING
        return room, host, guest

    def test_the_barrier_names_whom_it_waits_for(self):
        """Ключевое требование: кого ждать, решает барьер, а приложения показывают.

        Приложение считало ожидание само и расходилось с сервером: после
        перемотки сервер снова ждал Борю, а хозяин его не видел.
        """
        room, host, guest = self.with_clip()
        room.playback.pending = True

        assert room.awaited([host, guest]) == {guest.id}
        assert room.peer_state(guest, room.awaited([host, guest]))["awaited"] is True
        assert room.peer_state(host, room.awaited([host, guest]))["awaited"] is False

    def test_the_skipped_one_is_not_awaited_until_the_next_seek(self):
        room, host, guest = self.with_clip()
        room.playback.pending = True
        room.buffer_skipped.add(guest.id)
        assert room.awaited([host, guest]) == set()

        room.begin_seek(600.0, 1000)

        assert guest.id in room.awaited([host, guest])

    def test_a_standing_room_waits_for_whom_a_start_would_wait(self):
        """Стоящая комната без барьера ждёт того, ради кого «играть» его откроет."""
        room, host, guest = self.with_clip()
        room.playback.paused = True

        assert room.awaited([host, guest]) == {guest.id}
        assert room.start_must_wait([host, guest])

    def test_a_failed_download_is_not_awaited(self):
        """Ключевое требование: один отказ не вешает комнату навсегда."""
        room, host, guest = self.with_clip()
        room.playback.pending = True
        guest.download_state = protocol.DOWNLOAD_FAILED

        assert room.awaited([host, guest]) == set()

    def test_a_playing_room_waits_for_nobody(self):
        """Идущий просмотр никого не ждёт: иначе ожидание гасило бы «Паузу»."""
        room, host, guest = self.with_clip()
        room.playback.paused = False

        assert room.awaited([host, guest]) == set()

    def test_an_empty_room_waits_for_nobody(self):
        room, host, guest = self.make()
        room.playback.pending = True
        guest.download_state = protocol.DOWNLOAD_RUNNING

        assert room.awaited([host, guest]) == set()

    def test_reset_download_starts_from_scratch(self):
        _room, _host, guest = self.make()
        guest.download_state = protocol.DOWNLOAD_READY
        guest.download_share = 1.0

        guest.reset_download()

        assert guest.download_state == protocol.DOWNLOAD_IDLE
        assert guest.download_share == -1.0

    def test_restart_playback_is_paused_at_zero(self):
        room, _host, _guest = self.make()
        room.playback.position = 42.0
        room.playback.paused = False

        room.restart_playback(1234)

        assert (room.playback.position, room.playback.paused, room.playback.at_ms) == (0.0, True, 1234)

    def test_an_unnamed_peer_is_a_guest(self):
        assert protocol.clean_peer_name("") == protocol.DEFAULT_NAME
        assert protocol.clean_peer_name("  Аня ") == "Аня"
        assert Peer(id="x").name == protocol.DEFAULT_NAME
