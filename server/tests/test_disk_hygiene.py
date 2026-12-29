"""Мусор на диске сервера: его быть не должно.

Сервер живёт на общем VPS с девятью гигабайтами под всё. Забытый файл там
дороже, чем у пользователя: место кончится не у одного человека, а у всех
комнат сразу, и починить это можно только руками через SSH.

Отдельные сценарии проверяются в ``test_end_to_end``. Здесь — сводное
свойство: **после того как все ушли, хранилище пусто.** Не «почти», а
ровно ноль байт.
"""

from __future__ import annotations

import pytest
from app.media_storage import PART_SUFFIX, MediaStorage


def occupied(storage: MediaStorage) -> int:
    """Сколько занято на диске, включая недокачанные куски."""
    return storage.usage_snapshot().total


def files(storage: MediaStorage) -> list[str]:
    return [str(path.relative_to(storage.root)) for path in storage.root.rglob("*")
            if path.is_file()]


@pytest.fixture
def storage(tmp_path) -> MediaStorage:
    # Каталог заводит служба при старте, поэтому в тесте он тоже должен быть:
    # без него не считается ни свободное место, ни занятое.
    root = tmp_path / "uploads"
    root.mkdir(parents=True)
    return MediaStorage(root=root, public_base="https://example.com/watch")


class TestOneUpload:
    def test_committed_file_is_accounted_and_then_released(self, storage):
        """Штатный круг: приняли, отдали, комната перешла дальше."""
        reservation = storage.reserve("ABC-123", "ролик.mp4", 4096)
        reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
        reservation.part_path.write_bytes(b"x" * 4096)
        storage.commit(reservation, public_base="https://example.com/watch")

        assert occupied(storage) == 4096

        assert storage.release_media("ABC-123", reservation.media_id)
        assert occupied(storage) == 0, files(storage)

    def test_aborted_upload_leaves_nothing(self, storage):
        """Связь оборвалась на середине: кусок обязан исчезнуть.

        Иначе каждая неудачная попытка отъедала бы место, а комната —
        живая, и уборка её обходит.
        """
        reservation = storage.reserve("ABC-123", "оборвётся.mp4", 8192)
        reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
        reservation.part_path.write_bytes(b"x" * 3000)

        storage.abort(reservation)

        assert occupied(storage) == 0, files(storage)
        assert not any(name.endswith(PART_SUFFIX) for name in files(storage))

    def test_aborting_frees_the_room_for_a_retry(self, storage):
        """После обрыва пользователь жмёт «повторить» — место должно быть."""
        first = storage.reserve("ABC-123", "первая.mp4", 4096)
        storage.abort(first)

        second = storage.reserve("ABC-123", "вторая.mp4", 4096)

        assert second.media_id != first.media_id
        storage.abort(second)


class TestTheRoomGoesAway:
    def test_closing_a_room_takes_its_files(self, storage):
        """Комната закрылась — унесла с собой всё, что для неё приняли."""
        for name in ("первый.mp4", "второй.mp4"):
            reservation = storage.reserve("ABC-123", name, 4096)
            reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
            reservation.part_path.write_bytes(b"x" * 4096)
            storage.commit(reservation, public_base="https://example.com/watch")

        assert occupied(storage) == 8192

        storage.remove_rooms(["ABC-123"])

        assert occupied(storage) == 0, files(storage)

    def test_busy_room_is_not_swept_from_under_an_upload(self, storage):
        """Ключевое требование: уборка не забирает то, что прямо сейчас пишут."""
        reservation = storage.reserve("ABC-123", "идёт.mp4", 4096)
        reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
        reservation.part_path.write_bytes(b"x" * 1000)

        storage.remove_rooms(["ABC-123"])

        assert reservation.part_path.exists(), "уборка забрала идущую загрузку"
        storage.abort(reservation)

    def test_forgotten_part_expires_even_in_a_live_room(self, storage):
        """Кусок от процесса, который уже не вернётся, держит место навсегда.

        Комната жива, уборка её обходит — поэтому у брошенных кусков свой
        срок, короче комнатного.
        """
        import app.media_storage as module

        room = storage.root / "ABC-123"
        room.mkdir(parents=True)
        orphan = room / f"брошенный{PART_SUFFIX}"
        orphan.write_bytes(b"x" * 4096)
        import os
        import time
        old = time.time() - module.PART_MAX_AGE_SECONDS - 60
        os.utime(orphan, (old, old))

        storage.cleanup_stale(protected_rooms={"ABC-123"})

        assert not orphan.exists()
        assert occupied(storage) == 0


class TestAnEveningInTheRoom:
    def test_five_clips_in_a_row_leave_nothing(self, storage):
        """Сводный сценарий: комната посмотрела пять роликов и разошлась.

        Ради этого всё и затевалось: за вечер через хранилище проходит
        несколько гигабайт, и остаться после него не должно ни байта.
        """
        assert occupied(storage) == 0

        for number in range(5):
            reservation = storage.reserve("ABC-123", f"ролик-{number}.mp4", 65536)
            reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
            reservation.part_path.write_bytes(b"x" * 65536)
            storage.commit(reservation, public_base="https://example.com/watch")
            # Досмотрели — место освобождается под следующий.
            assert storage.release_media("ABC-123", reservation.media_id)

        assert occupied(storage) == 0, files(storage)

        storage.remove_rooms(["ABC-123"])
        assert not files(storage)

    def test_quota_returns_to_full_after_the_evening(self, storage):
        """Предел загрузки обязан вернуться к исходному.

        Если место «утекает» в учёте, а не на диске, сервер начнёт
        отказывать в приёме при пустом хранилище.
        """
        before = storage.upload_limit("ABC-123")

        reservation = storage.reserve("ABC-123", "ролик.mp4", 65536)
        reservation.part_path.parent.mkdir(parents=True, exist_ok=True)
        reservation.part_path.write_bytes(b"x" * 65536)
        storage.commit(reservation, public_base="https://example.com/watch")
        storage.release_media("ABC-123", reservation.media_id)

        assert storage.upload_limit("ABC-123") == before

    def test_reservation_is_not_counted_after_it_is_dropped(self, storage):
        """Брошенная бронь не должна вечно занимать место в расчёте.

        Смотрим на снимок, а не на `upload_limit`: тот упирается в потолок
        одного файла (800 МиБ), и на его фоне бронь в 64 КБ незаметна. А вот
        утечка в учёте копилась бы броня за бронью, пока сервер не начал бы
        отказывать в приёме при пустом диске.
        """
        assert storage.usage_snapshot().outstanding == 0

        reservation = storage.reserve("ABC-123", "бросим.mp4", 65536)
        assert storage.usage_snapshot().outstanding == 65536

        storage.abort(reservation)

        assert storage.usage_snapshot().outstanding == 0
        assert occupied(storage) == 0


class TestTheQuotaFollowsFreeSpace:
    """Место считается от свободного, а не от размера тома.

    На VPS том делят с системой, журналами и файлом подкачки — у тех, кто
    расширяет им оперативную память, там десятки гигабайт. Четверть тома,
    которого на самом деле нет, оборачивается «место есть» ровно до
    момента записи.
    """

    def storage(self, tmp_path, **rest):
        from app.media_storage import MediaStorage

        return MediaStorage(tmp_path, public_base="https://s", **rest)

    def test_a_full_disk_leaves_nothing(self, tmp_path):
        store = self.storage(tmp_path)

        assert store._quota(free_bytes=0, own_bytes=0) == 0

    def test_free_space_is_not_cut_by_a_second_old_percentage(self, tmp_path):
        """Резерв вычитается один раз в ``space``, старых «ещё 20%» нет.

        На большом VPS прежний множитель 0,8 отрезал десятки гигабайт уже
        после отдельного системного резерва. Это и есть путь человека:
        место на диске есть, а карточка сервера обещает заметно меньше.
        """
        store = self.storage(tmp_path)

        assert store._quota(free_bytes=100 * 1024 ** 3) == 100 * 1024 ** 3

    def test_a_small_volume_keeps_fifteen_percent(self, tmp_path):
        """На небольшом диске процент меньше 5 ГиБ и остаётся процентом."""
        store = self.storage(tmp_path)
        gib = 1024 ** 3

        assert store._free_reserve(20 * gib) == 3 * gib

    def test_a_large_volume_never_loses_more_than_five_gibibytes(self, tmp_path):
        """Пятнадцать процентов большого тома не должны съедать его ёмкость."""
        store = self.storage(tmp_path)
        gib = 1024 ** 3

        assert store._free_reserve(100 * gib) == 5 * gib

    def test_an_operator_reserve_is_an_exact_override_even_above_the_cap(
        self, tmp_path
    ):
        """Явная настройка администратора сильнее автоматических 5 ГиБ."""
        gib = 1024 ** 3
        store = self.storage(tmp_path, free_reserve_bytes=9 * gib)

        assert store._free_reserve(100 * gib) == 9 * gib

    def test_what_we_already_took_is_ours(self, tmp_path):
        """Иначе первый же ролик делал бы второй невозможным."""
        store = self.storage(tmp_path)
        gigabyte = 1024 ** 3

        with_own = store._quota(free_bytes=10 * gigabyte, own_bytes=2 * gigabyte)
        without = store._quota(free_bytes=10 * gigabyte, own_bytes=0)

        assert with_own > without

    def test_an_absolute_ceiling_still_wins(self, tmp_path):
        store = self.storage(tmp_path, total_quota_bytes=5 * 1024 ** 3)

        assert store._quota(free_bytes=100 * 1024 ** 3) == 5 * 1024 ** 3


class TestTheRoomSizeIsTheOwnersChoice:
    def test_zero_means_no_ceiling_of_our_own(self, tmp_path):
        """Ноль — «без ограничения»: дальше решает только свободное место."""
        from app.media_storage import MediaStorage

        store = MediaStorage(tmp_path, public_base="https://s", max_file_bytes=0)

        assert store.max_file_bytes == 0
        assert store.file_ceiling() > 0

    def test_a_chosen_size_limits_the_file(self, tmp_path):
        from app.media_storage import MediaStorage

        store = MediaStorage(
            tmp_path, public_base="https://s", max_file_bytes=2048 * 1024 * 1024
        )

        assert store.file_ceiling() <= 2048 * 1024 * 1024

    def test_a_size_below_a_gigabyte_is_refused_by_the_script(self):
        """Ключевое требование: триста мегабайт — не размер для ролика.

        Под такой потолок серия пережимается до каши. Отказ честный: число
        не поднимают молча, иначе человек задал бы 700, получил 1024 и
        увидел на карточке 700.
        """
        from pathlib import Path

        from app.media_storage import MIN_ROOM_BYTES

        deploy = Path(__file__).resolve().parents[1] / "deploy"
        for name in ("configure.sh", "install.sh"):
            script = (deploy / name).read_text(encoding="utf-8")
            # Порог приходит аргументом от приложения; умолчание для запуска руками
            # равно серверному минимуму.
            assert '-lt "$MIN_ROOM_MB" ]]' in script, name
            assert f":-{MIN_ROOM_BYTES // (1024 * 1024)}}}" in script, name
            assert "не меньше" in script, name

    def test_the_storage_itself_takes_any_ceiling(self, tmp_path):
        """Ключевое требование: порог — про настройку, а не про устройство.

        Проверка поведения при нехватке места поднимает сервер с восемью
        мегабайтами и не ждёт, пока настоящий диск заполнится. Порог
        внутри хранилища молча делал бы такой сервер гигабайтным, и
        проверка шла бы мимо.
        """
        from app.media_storage import MediaStorage

        store = MediaStorage(
            tmp_path, public_base="https://s", max_file_bytes=8 * 1024 * 1024
        )

        assert store.max_file_bytes == 8 * 1024 * 1024

    def test_the_default_is_a_gigabyte(self):
        """Восемьсот мегабайт были размером серии позавчера."""
        from app.media_storage import DEFAULT_MAX_FILE_BYTES, MIN_ROOM_BYTES

        assert DEFAULT_MAX_FILE_BYTES == MIN_ROOM_BYTES
