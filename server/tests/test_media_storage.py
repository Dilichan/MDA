"""Квота временных видео: адаптация к диску, замена и очистка."""

from __future__ import annotations

import os
from collections import namedtuple
from pathlib import Path

import pytest
from app import media_storage, protocol
from app.media_storage import MIB, MediaStorage, StorageError


def storage(tmp_path: Path, **options) -> MediaStorage:
    # max_file_bytes=0 снимает жёсткий потолок: большинство проверок здесь
    # про адаптацию к диску, и потолок только мешал бы им.
    defaults = {"min_free_reserve_bytes": 0, "free_reserve_bytes": 1, "max_file_bytes": 0}
    defaults.update(options)
    result = MediaStorage(
        tmp_path / "uploads",
        public_base="https://example.test/watch",
        **defaults,
    )
    result.prepare()
    return result


def test_limit_adapts_when_other_services_consume_disk(monkeypatch, tmp_path):
    state = {"free": 3 * 1024 * MIB}
    DiskUsage = namedtuple("DiskUsage", "total used free")

    def usage(_path):
        total = 10 * 1024 * MIB
        return DiskUsage(total, total - state["free"], state["free"])

    monkeypatch.setattr(media_storage.shutil, "disk_usage", usage)
    store = storage(tmp_path, free_reserve_bytes=1024 * MIB)

    roomy = store.upload_limit()
    state["free"] = 1400 * MIB
    tight = store.upload_limit()

    assert roomy == 2 * 1024 * MIB
    assert tight == 376 * MIB


def commit(store: MediaStorage, room: str, name: str, body: bytes) -> Path:
    reservation = store.reserve(room, name, len(body))
    reservation.part_path.write_bytes(body)
    path, _url = store.commit(reservation)
    return path


def occupy(store: MediaStorage, room: str, size: int, volume: dict[str, int]) -> Path:
    """Занять комнатой место, не записывая гигабайты на настоящий диск.

    Размер файла берётся из ``stat``, а не из чтения, поэтому дырявый файл
    для расчётов неотличим от настоящего. Свободное место у тома
    уменьшается тут же: настоящая запись отняла бы ровно столько.
    """
    room_dir = store.root / room
    room_dir.mkdir(parents=True, exist_ok=True)
    path = room_dir / "фильм.mp4"
    with path.open("wb") as file:
        file.truncate(size)
    volume["free"] = max(0, volume["free"] - size)
    return path


def test_next_video_lives_beside_the_one_being_watched(tmp_path):
    """Ключевое требование: у смотрящих не должно оборваться видео."""
    store = storage(tmp_path)
    first = commit(store, "ABC-123", "first.mp4", b"first")

    second = store.reserve("ABC-123", "second.webm", 6)
    second.part_path.write_bytes(b"second")
    second_path, url = store.commit(second)

    assert first.exists()
    assert second_path.read_bytes() == b"second"
    assert url.endswith("/ABC-123/" + second.media_id + "/second.webm")


def test_watched_video_is_released_by_name(tmp_path):
    store = storage(tmp_path)
    first = commit(store, "ABC-123", "first.mp4", b"first")
    second = commit(store, "ABC-123", "second.mp4", b"second")

    assert store.release_media("ABC-123", first.stem)

    assert not first.exists()
    assert second.exists()


def test_third_video_does_not_fit_into_a_room(tmp_path):
    """Комната держит текущий и следующий — больше место не позволяет."""
    store = storage(tmp_path)
    commit(store, "ABC-123", "first.mp4", b"first")
    commit(store, "ABC-123", "second.mp4", b"second")

    assert store.upload_limit("ABC-123") == 0
    with pytest.raises(StorageError) as refused:
        store.reserve("ABC-123", "third.mp4", 5)
    # Отказ называет причину: без кода приложение считало его провалом и
    # выбрасывало подготовленный ролик вместо ожидания.
    assert refused.value.code == protocol.ITEM_NO_SLOT


def test_two_clips_are_a_reason_of_their_own(tmp_path):
    """Ключевое требование: два ролика в комнате — не нехватка места.

    Места на диске при этом хоть отбавляй, и называть этот случай «нет
    места» значило показывать «ждёт места на сервере» рядом с десятью
    свободными гигабайтами.
    """
    store = storage(tmp_path)
    commit(store, "ABC-123", "first.mp4", b"first")
    assert store.no_slot("ABC-123") is False

    commit(store, "ABC-123", "second.mp4", b"second")

    assert store.no_slot("ABC-123") is True
    assert store.no_slot("XYZ-999") is False, "чужая комната тут ни при чём"
    assert store.space().free > 0, "проверка нечестна: места на диске нет"


def test_a_promised_place_is_not_taken(tmp_path):
    """Ближнему к показу уступят место — для него комната не полна."""
    store = storage(tmp_path)
    commit(store, "ABC-123", "first.mp4", b"first")
    commit(store, "ABC-123", "second.mp4", b"second")

    assert store.no_slot("ABC-123", place_promised=True) is False
    assert store.upload_limit("ABC-123", place_promised=True) > 0


def test_a_room_busy_with_another_upload_asks_to_retry(tmp_path):
    """Ключевое требование: комната, занятая чужой загрузкой, — повод повторить.

    Так бывает, когда хозяин переставил вперёд ещё не загруженный ролик,
    пока грузится другой. Без слова в отказе приложение считало его
    провалом: ролик выпадал из очереди, а подготовленный файл пропадал.
    """
    store = storage(tmp_path)
    store.reserve("ABC-123", "running.mp4", 10)

    with pytest.raises(StorageError) as refused:
        store.reserve("ABC-123", "moved.mp4", 10)

    assert refused.value.status == 409
    assert refused.value.code == protocol.UPLOAD_BUSY


def test_room_accepts_again_after_release(tmp_path):
    store = storage(tmp_path)
    first = commit(store, "ABC-123", "first.mp4", b"first")
    commit(store, "ABC-123", "second.mp4", b"second")

    store.release_media("ABC-123", first.stem)

    assert store.upload_limit("ABC-123") > 0
    assert store.reserve("ABC-123", "third.mp4", 5)


def test_hard_ceiling_limits_a_single_file(tmp_path):
    """Потолок считается от двух файлов на комнату — иначе они не влезут."""
    store = storage(tmp_path, max_file_bytes=media_storage.DEFAULT_MAX_FILE_BYTES)

    assert store.upload_limit() == media_storage.DEFAULT_MAX_FILE_BYTES


def test_partial_upload_counts_towards_usage(tmp_path):
    """Недокачанный кусок занимает диск — значит, участвует в квоте."""
    store = storage(tmp_path)
    reservation = store.reserve("ABC-123", "film.mp4", 100)
    reservation.part_path.write_bytes(b"x" * 100)

    assert store.usage_snapshot().total == 100


def test_storage_bar_counts_a_running_upload_as_one_whole_item(tmp_path):
    """Записанная часть и бронь — один цвет, а не два разных ролика."""
    store = storage(tmp_path)
    reservation = store.reserve("ABC-123", "film.mp4", 100)
    reservation.part_path.write_bytes(b"x" * 40)

    snapshot = store.usage_snapshot()

    assert snapshot.total == 40
    assert snapshot.outstanding == 60
    assert snapshot.outstanding_by_room == {"ABC-123": 60}
    assert len(snapshot.items) == 1
    assert snapshot.items[0].media_id == reservation.media_id
    assert snapshot.items[0].size == 100
    assert snapshot.items[0].partial is True
    assert snapshot.items[0].title == "film.mp4"


def fixed_disk(monkeypatch, total: int, free: int) -> dict[str, int]:
    """Заменить том предсказуемым: расчёты квоты проверяются точными числами.

    Возвращённый словарь позволяет отнять свободное место по ходу теста —
    так же, как его отнимает настоящая запись файла.
    """
    DiskUsage = namedtuple("DiskUsage", "total used free")
    volume = {"free": free}
    monkeypatch.setattr(
        media_storage.shutil,
        "disk_usage",
        lambda _path: DiskUsage(total, total - volume["free"], volume["free"]),
    )
    return volume


def test_running_upload_is_subtracted_from_free_space_only_once(monkeypatch, tmp_path):
    """Ключевое требование: идущая загрузка не вычитается дважды.

    Обход дерева уже считает байты, записанные в ``.part``. Если сверху
    прибавить весь заявленный размер той же брони, сервер отвечает второй
    комнате «недостаточно свободного места», когда место есть.
    """
    volume = fixed_disk(monkeypatch, total=10 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)
    idle = store.upload_limit()

    reservation = store.reserve("ABC-123", "film.mp4", 1000)
    reservation.part_path.write_bytes(b"x" * 600)
    volume["free"] -= 600

    assert store.upload_limit("XYZ-999") == idle - 1000


def test_place_taken_by_a_neighbour_room_is_a_wait(monkeypatch, tmp_path):
    """Ключевое требование: место, которое опередил сосед, — повод подождать.

    Ответ о месте сказал «влезет», а до приёма соседняя комната успела
    забронировать байты. Без слова в отказе приложение считало его
    провалом: ролик выпадал из очереди, а подготовленный файл пропадал.
    """
    # Полтора гигабайта на две комнаты: доли по гигабайту перекрываются,
    # и одна бронь съедает место другой.
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=1500 * MIB)
    store = storage(tmp_path)
    clip = 800 * MIB
    assert store.upload_limit("XYZ-999", rooms=2) >= clip, "проверка нечестна: не влезал и так"

    store.reserve("ABC-123", "neighbour.mp4", clip, rooms=2)
    with pytest.raises(StorageError) as refused:
        store.reserve("XYZ-999", "mine.mp4", clip, rooms=2)

    assert refused.value.status == 413
    assert refused.value.code == protocol.ITEM_NO_SPACE


def test_ceiling_is_a_size_the_server_would_really_accept(monkeypatch, tmp_path):
    """Ключевое требование: под потолок клиент пережимает ролик заранее.

    Том общий с чужими службами, и свободного места на нём бывает меньше
    квоты. Потолок выше фактического предела означал бы, что час сжатия
    пропал впустую: сервер откажет уже готовому файлу.
    """
    fixed_disk(monkeypatch, total=100 * 1024 * MIB, free=2048 * MIB)
    store = storage(tmp_path, free_reserve_bytes=1024 * MIB)

    ceiling = store.file_ceiling()

    # Свободного места остаётся гигабайт, и весь он достаётся ролику:
    # следующий поедет в остаток, а не отбирает половину заранее.
    assert ceiling == 1024 * MIB
    assert ceiling <= store.upload_limit()
    assert store.reserve("ABC-123", "film.mp4", ceiling)


def test_ceiling_ignores_what_the_storage_already_holds(monkeypatch, tmp_path):
    """Иначе пережимать было бы не подо что, пока комната занята.

    Своё уже занятое место вернётся, как только ролик досмотрят, — на
    размер, под который клиент готовит следующий, оно влиять не должно.
    """
    volume = fixed_disk(monkeypatch, total=100 * 1024 * MIB, free=2048 * MIB)
    store = storage(tmp_path, free_reserve_bytes=1024 * MIB)
    empty = store.file_ceiling()

    body = b"already watching"
    commit(store, "ABC-123", "first.mp4", body)
    volume["free"] -= len(body)

    assert store.file_ceiling() == empty


def test_abandoned_partial_upload_is_swept(tmp_path):
    store = storage(tmp_path)
    reservation = store.reserve("ABC-123", "film.mp4", 4)
    reservation.part_path.write_bytes(b"half")
    store.release(reservation)
    os.utime(reservation.part_path, (1, 1))

    store.cleanup_stale(now=1000, protected_rooms={"ABC-123"})

    assert not reservation.part_path.exists()


def test_restart_leaves_no_orphans(tmp_path):
    """После перезапуска комнат нет, а значит нет и владельцев у файлов."""
    store = storage(tmp_path)
    leftover = commit(store, "ABC-123", "old.mp4", b"old")

    storage(tmp_path)

    assert not leftover.exists()


def test_abort_removes_partial_file_and_releases_room(tmp_path):
    store = storage(tmp_path)
    reservation = store.reserve("ABC-123", "film.mp4", 4)
    reservation.part_path.write_bytes(b"half")

    store.abort(reservation)

    assert not reservation.part_path.exists()
    assert store.reserve("ABC-123", "again.mp4", 4)


def test_abort_releases_room_even_if_partial_cannot_be_deleted(monkeypatch, tmp_path):
    """Ошибка unlink не превращает комнату в навсегда занятую загрузкой."""
    store = storage(tmp_path)
    reservation = store.reserve("ABC-123", "film.mp4", 4)
    reservation.part_path.write_bytes(b"half")
    original_unlink = Path.unlink

    def fail_only_for_partial(path, *args, **kwargs):
        if path == reservation.part_path:
            raise PermissionError("locked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_only_for_partial)

    store.abort(reservation)

    assert reservation.part_path.exists()
    assert store.reserve("ABC-123", "again.mp4", 4)


def test_stale_room_is_removed_but_recent_room_survives(tmp_path):
    store = storage(tmp_path, max_age_seconds=60)
    old = store.reserve("OLD-123", "old.mp4", 3)
    old.part_path.write_bytes(b"old")
    old_path, _ = store.commit(old)
    recent = store.reserve("NEW-123", "new.mp4", 3)
    recent.part_path.write_bytes(b"new")
    recent_path, _ = store.commit(recent)
    os.utime(old_path, (1, 1))

    store.cleanup_stale(now=1000)

    assert not old_path.exists()
    assert recent_path.exists()


def test_active_room_is_protected_from_age_cleanup(tmp_path):
    store = storage(tmp_path, max_age_seconds=60)
    active = store.reserve("LIVE-12", "movie.mp4", 5)
    active.part_path.write_bytes(b"movie")
    active_path, _ = store.commit(active)
    os.utime(active_path, (1, 1))

    store.cleanup_stale(now=1000, protected_rooms={"LIVE-12"})

    assert active_path.exists()


@pytest.mark.parametrize("name", ["notes.txt", "movie.exe", "", "../bad.mp4.exe"])
def test_unsupported_or_empty_name_is_rejected(tmp_path, name):
    store = storage(tmp_path)
    with pytest.raises(StorageError):
        store.reserve("ABC-123", name, 10)


# ------------------------------------------------------- доля комнаты


def test_one_room_gets_everything(monkeypatch, tmp_path):
    """Комната одна — делить не с кем, и обрезать её незачем."""
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)

    place = store.space(rooms=1)

    assert place.room_share == place.capacity
    assert place.free == place.capacity


def test_two_rooms_split_it_in_half(monkeypatch, tmp_path):
    """Ключевое требование: место делится, а не достаётся успевшему первым.

    Пока доли не было, одна комната выбирала всё, а соседняя получала
    отказ и не понимала, за что: место на сервере «есть», а ей не дают.
    """
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)

    alone = store.space(rooms=1).room_share
    shared = store.space(rooms=2).room_share
    three = store.space(rooms=3).room_share

    assert shared == alone // 2
    assert three == alone // 3


def test_the_share_never_falls_below_a_gigabyte(monkeypatch, tmp_path):
    """Двести мегабайт — не размер для вечернего ролика.

    Комнате, которой досталась бы такая доля, честнее сказать «занято»:
    огрызок ролика съест место и не пригодится никому.
    """
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=4 * 1024 * MIB)
    store = storage(tmp_path)

    place = store.space(rooms=12)

    assert place.room_share == media_storage.MIN_ROOM_BYTES


def test_a_small_disk_gives_what_it_has(monkeypatch, tmp_path):
    """Пол в гигабайт — про деление, а не про отказ маленькой машине.

    На сервере со свободными пятьюстами мегабайтами комната получает эти
    пятьсот: короткий ролик влезет, и врать про гигабайт нельзя.
    """
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=500 * MIB)
    store = storage(tmp_path)

    place = store.space(rooms=4)

    assert place.room_share == place.capacity
    assert place.capacity < media_storage.MIN_ROOM_BYTES


def test_a_room_cannot_eat_more_than_its_share(monkeypatch, tmp_path):
    """Ключевое требование: занятое комнатой вычитается из её доли.

    Иначе первая комната загружает ролик за роликом и выбирает весь
    сервер, а доля остаётся числом на бумаге.
    """
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path, max_file_bytes=0)
    share = store.space(rooms=2).room_share

    occupy(store, "ABC-123", 512 * MIB, volume)

    assert store.upload_limit("ABC-123", rooms=2) == share - 512 * MIB
    assert store.upload_limit("XYZ-999", rooms=2) == share


def test_a_neighbour_is_not_evicted_and_may_use_the_real_remainder(monkeypatch, tmp_path):
    """Ключевое требование: чужой ролик не отбирается, остаток не прячется.

    Его досматривают, и место освободится само. Соседней комнате при этом
    можно честно отдать только физический остаток. Старое дополнительное
    ограничение в 80% отвечало нулём даже при оставшихся мегабайтах.
    """
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=2 * 1024 * MIB)
    store = storage(tmp_path)
    film = occupy(store, "ABC-123", 1900 * MIB, volume)

    left = store.upload_limit("XYZ-999", rooms=2)

    assert 0 < left <= volume["free"]
    assert film.exists(), "чужой ролик снесли ради соседа"


def test_a_neighbour_gets_what_is_left(monkeypatch, tmp_path):
    """Место осталось — сосед получает его, а не свою долю на бумаге.

    Доля считается от всего нашего места, а не от нынешнего остатка:
    пообещать соседу долю, когда её физически нет, значит отказать ему
    уже после часа пережатия.
    """
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=2 * 1024 * MIB)
    store = storage(tmp_path)
    occupy(store, "ABC-123", 1500 * MIB, volume)

    left = store.upload_limit("XYZ-999", rooms=2)

    assert 0 < left < store.space(rooms=2).room_share


def test_the_ceiling_follows_the_share(monkeypatch, tmp_path):
    """Пережимать под всё место сервера, когда комнат три, — впустую.

    Клиент готовит файл заранее и по потолку. Потолок, взятый не от доли,
    обещает размер, который сервер потом не примет.
    """
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)

    alone = store.file_ceiling(rooms=1)
    crowded = store.file_ceiling(rooms=3)

    assert alone == store.space(rooms=1).room_share
    assert crowded == store.space(rooms=3).room_share
    assert crowded < alone


def test_one_room_gives_the_clip_the_whole_share(monkeypatch, tmp_path):
    """Ключевое требование: сервер с одной комнатой не режет фильм пополам.

    Половину ролику давали затем, чтобы рядом всегда помещался следующий.
    Платили за это все и всегда — в том числе тот, у кого соседа нет и не
    будет.
    """
    fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)

    assert store.file_ceiling(rooms=1) == store.space(rooms=1).room_share


def test_a_clip_of_the_whole_share_leaves_nothing_for_the_next(monkeypatch, tmp_path):
    """Занял всё — следующий ждёт, пока этот досмотрят. Это очередь, не отказ."""
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)
    ceiling = store.file_ceiling(rooms=1)

    occupy(store, "ABC-123", ceiling, volume)

    assert store.upload_limit("ABC-123", rooms=1) == 0


def test_a_small_clip_lets_the_next_go_ahead(monkeypatch, tmp_path):
    """Ключевое требование: место осталось — следующий уезжает заранее.

    Ради этого и держится второй файл в комнате: переключение выходит
    мгновенным, потому что у всех он уже скачан.
    """
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)
    share = store.space(rooms=1).room_share

    occupy(store, "ABC-123", 512 * MIB, volume)

    assert store.upload_limit("ABC-123", rooms=1) == share - 512 * MIB


def test_the_next_clip_is_prepared_for_the_share_not_for_the_leftovers(
    monkeypatch, tmp_path
):
    """Ключевое требование: качество ролика важнее мгновенного перехода.

    Под остаток ролик не пережимают. Подождать полминуты, пока досмотрят
    предыдущий, дешевле, чем смотреть весь вечер кашу вместо фильма.
    Поэтому потолок подготовки — вся доля комнаты, а остаток решает
    только одно: уедет файл заранее или подождёт.
    """
    volume = fixed_disk(monkeypatch, total=20 * 1024 * MIB, free=10 * 1024 * MIB)
    store = storage(tmp_path)
    share = store.space(rooms=1).room_share

    occupy(store, "ABC-123", share - 512 * MIB, volume)

    assert store.upload_limit("ABC-123", rooms=1) == 512 * MIB
    assert store.file_ceiling(rooms=1) == share, "готовим под остаток, а не под долю"
