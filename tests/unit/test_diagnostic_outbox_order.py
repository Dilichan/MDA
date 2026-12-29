"""Очередь DEBUG-пакетов держит порядок появления и на грубых часах файловой системы.

Что видит человек на Steam Deck: за короткое время накопилось несколько
отчётов — сон, обрыв сети, ручная кнопка DEBUG. Отправляться они должны в
порядке появления, а при переполнении очереди удаляться самые старые, а не
случайный свежий.

Порядок очереди — время изменения файла пакета (`DiagnosticOutbox.pending`,
`_trim`). Linux ставит его по грубому таймеру ядра: пакеты, записанные
подряд, получали одну отметку, и порядок становился порядком каталога. Тот же
исход, если часы системы отошли назад (поправка NTP): новый пакет оказывался
«старше» прежних. Здесь удача таймера не нужна: отметки прежних пакетов
выставлены заранее не раньше нового, а точность файловой системы в 2 с (как
у FAT) изображена подменой `os.utime` по её договору.
"""

from __future__ import annotations

import os
import time

from mediadl.services import diagnostics

SECOND = 1_000_000_000


def _destination() -> diagnostics.Destination:
    return diagnostics.Destination(
        server_id="A",
        url="wss://a.example/watch/ws",
        fingerprint="sha256:" + "A" * 64,
        token="token-A",
        consent=True,
        connected=True,
        in_room=True,
    )


def _stamp(outbox: diagnostics.DiagnosticOutbox, report_id: str, ns: int) -> None:
    os.utime(outbox.root / f"{report_id}.json", ns=(ns, ns))


def _order(outbox: diagnostics.DiagnosticOutbox) -> list[str]:
    return [payload["id"] for _path, payload in outbox.pending(_destination())]


def test_new_packet_goes_last_even_when_older_ones_are_not_older_by_the_clock(tmp_path):
    """Отметки прежних пакетов равны и не раньше нового — новый всё равно последний."""
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    first = outbox.enqueue(destination, "сон")
    second = outbox.enqueue(destination, "обрыв сети")
    # Обе отметки одинаковые и на час вперёд: так их видит новый пакет и при
    # грубом таймере, и после поправки часов назад.
    later = time.time_ns() + 3600 * SECOND
    _stamp(outbox, first, later)
    _stamp(outbox, second, later)

    third = outbox.enqueue(destination, "кнопка DEBUG")

    order = _order(outbox)
    assert order[-1] == third, f"новый пакет не последний в очереди: {order}"
    assert set(order[:2]) == {first, second}


def test_overflow_evicts_the_oldest_not_the_fresh_packet(tmp_path, monkeypatch):
    """При переполнении удаляется самый старый, а не только что записанный."""
    monkeypatch.setattr(diagnostics, "MAX_PENDING_REPORTS", 3)
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    ids = [outbox.enqueue(destination, f"отчёт {number}") for number in range(3)]
    # Порядок появления сохранён, но все отметки впереди часов.
    base = time.time_ns() + 3600 * SECOND
    for number, report_id in enumerate(ids):
        _stamp(outbox, report_id, base + number * SECOND)

    fresh = outbox.enqueue(destination, "свежий")

    assert (outbox.root / f"{fresh}.json").exists(), "вытеснен только что записанный пакет"
    assert not (outbox.root / f"{ids[0]}.json").exists(), "старейший пакет остался"
    assert _order(outbox) == [ids[1], ids[2], fresh]


def test_coarse_file_system_gets_a_step_it_can_store(tmp_path, monkeypatch):
    """Точность 2 с: отметка «на миллисекунду новее» не сохраняется, шаг растёт."""
    real_utime = os.utime

    def coarse_utime(path, times=None, *, ns=None, **kwargs):
        # Договор FAT: время изменения хранится с шагом 2 с, младшее отбрасывается.
        if ns is not None:
            ns = tuple(value // (2 * SECOND) * (2 * SECOND) for value in ns)
            return real_utime(path, ns=ns, **kwargs)
        return real_utime(path, times, **kwargs)

    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    first = outbox.enqueue(destination, "сон")
    newest = (time.time_ns() // (2 * SECOND) + 1800) * (2 * SECOND)
    _stamp(outbox, first, newest)
    monkeypatch.setattr(os, "utime", coarse_utime)

    second = outbox.enqueue(destination, "обрыв сети")

    stored = (outbox.root / f"{second}.json").stat().st_mtime_ns
    assert stored > newest, "новый пакет не новее прежнего на файловой системе с шагом 2 с"
    assert stored - newest <= 4 * SECOND, "отметка ушла вперёд дальше, чем нужно"
    assert _order(outbox) == [first, second]


def test_packet_keeps_its_own_time_when_the_clock_is_ahead_of_the_queue(tmp_path, monkeypatch):
    """Обычный случай: часы впереди прежних отметок — время нового пакета не трогают.

    Иначе отметки уходили бы в будущее с каждым пакетом без нужды.
    """
    outbox = diagnostics.DiagnosticOutbox(tmp_path / "pending")
    destination = _destination()
    first = outbox.enqueue(destination, "сон")
    _stamp(outbox, first, time.time_ns() - 600 * SECOND)
    moved: list[object] = []
    real_utime = os.utime

    def recording_utime(path, *args, **kwargs):
        moved.append(path)
        return real_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", recording_utime)

    before = time.time_ns()
    second = outbox.enqueue(destination, "обрыв сети")
    after = time.time_ns()

    assert moved == [], f"время нового пакета сдвинуто без нужды: {moved}"
    stored = (outbox.root / f"{second}.json").stat().st_mtime_ns
    assert before - 5 * SECOND <= stored <= after + 5 * SECOND
    assert _order(outbox) == [first, second]
