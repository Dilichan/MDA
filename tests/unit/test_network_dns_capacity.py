"""Numeric destinations stay usable while both real resolver slots are busy."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from mediadl.utils import network


@pytest.mark.parametrize("literal", ["127.0.0.1", "::1"])
def test_numeric_destination_does_not_wait_for_saturated_dns_pool(literal, monkeypatch):
    original = socket.getaddrinfo
    release, stopped = threading.Event(), threading.Event()
    condition = threading.Condition()
    lookups, workers, callers, errors = [], [], [], []

    def held_lookup(host, port, family, *args, **kwargs):
        # Numeric getaddrinfo (for example AI_NUMERICHOST) is a valid fast
        # implementation too: it performs no DNS and needs no pool capacity.
        if host in {"127.0.0.1", "::1"}:
            return original(host, port, family, *args, **kwargs)
        with condition:
            lookups.append(host)
            workers.append(threading.current_thread())
            condition.notify_all()
        if host.startswith("held-"):
            assert release.wait(5), "owned DNS barrier was not released"
        return original("127.0.0.1", port, socket.AF_INET, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", held_lookup)

    def hold(host):
        try:
            network.resolve_tcp(host, 4321, deadline=time.monotonic() + 4, stopped=stopped.is_set)
        except TimeoutError:
            # Cleanup may cancel the caller while its owned lookup finishes.
            pass
        except BaseException as error:
            errors.append(error)

    answer, failure = [], None
    try:
        for index in range(2):
            caller = threading.Thread(target=hold, args=(f"held-{index}.example.invalid",), daemon=True)
            callers.append(caller)
            caller.start()
        with condition:
            assert condition.wait_for(lambda: len(lookups) == 2, timeout=2)
        # A third hostname must still wait for capacity without starting a third
        # native getaddrinfo. Literal addresses need none of those workers.
        with pytest.raises(TimeoutError):
            network.resolve_tcp("third.example.invalid", 4321,
                                deadline=time.monotonic() + 0.15, stopped=lambda: False)
        assert len(lookups) == 2
        try:
            answer = network.resolve_tcp(literal, 4321,
                                         deadline=time.monotonic() + 0.15, stopped=lambda: False)
        except TimeoutError as error:
            failure = error
        assert len(lookups) == 2, "a numeric address started another DNS lookup"
        with pytest.raises(TimeoutError):
            network.resolve_tcp(literal, 4321, deadline=time.monotonic() - 1, stopped=lambda: False)
        with pytest.raises(TimeoutError):
            network.resolve_tcp(literal, 4321, deadline=time.monotonic() + 1, stopped=lambda: True)
    finally:
        # Slots belong to real lookups until their actual exit. Never replace
        # the semaphore or release it from a test to manufacture capacity.
        stopped.set()
        release.set()
        for caller in callers:
            caller.join(2)
        for worker in workers:
            worker.join(2)
        assert not any(caller.is_alive() for caller in callers)
        assert not any(worker.is_alive() for worker in workers)
        assert not errors
    assert network.resolve_tcp("after-release.example.invalid", 4321,
                               deadline=time.monotonic() + 1, stopped=lambda: False)
    for worker in workers:
        worker.join(2)
    assert not any(worker.is_alive() for worker in workers)
    assert len(lookups) == 3, "real completed DNS workers did not return their capacity"
    assert failure is None, "a numeric destination waited for occupied DNS slots"
    assert answer and all(row[4][0] == literal and row[4][1] == 4321 for row in answer)
