"""Captured stderr and private-channel contract for controlled Popen doubles.

Never real children: a double keeps a duplicate of the actual channel end it
got as ``stdin=`` (``hold_child_channel``), and in-process hosts get an actual
private channel whose application end is held here (``detached_host``).
"""
from __future__ import annotations

import itertools
import os
import sys
import threading
import time
import types
from functools import cached_property

import pytest

_PIPES = []
_IDENTITIES = itertools.count(90_000_000)
# Child ends of real private player channels held by controlled children,
# and parent ends of in-process hosts: closed by the autouse fixture below.
_CHANNELS: list[ChildChannel] = []
_HOSTS: list[list] = []
# Fixed at import: a test may patch the global sys.platform meanwhile, and a
# teardown fixture can outlive that test's monkeypatch undo.
_WINDOWS = sys.platform == "win32"


def _duplicate(descriptor: int) -> int:
    """A test-owned, non-inheritable copy of a channel end.

    The production parent closes its own copy of the child end right after
    spawn (Windows: a CRT descriptor, Linux: a socket fd); a controlled child
    keeps this copy exactly like a live child keeps its stdin.
    """
    if _WINDOWS:
        import _winapi
        import msvcrt

        current = _winapi.GetCurrentProcess()
        return int(_winapi.DuplicateHandle(current, msvcrt.get_osfhandle(descriptor), current,
                                           0, False, _winapi.DUPLICATE_SAME_ACCESS))
    return os.dup(descriptor)


def close_channel_descriptor(descriptor: int) -> None:
    if _WINDOWS:
        import _winapi

        _winapi.CloseHandle(descriptor)
    else:
        os.close(descriptor)


class ChildChannel:
    """The child end of the actual private channel a controlled child holds.

    While it is held, the parent sees a live, silent peer (as a real child
    before its first event loop turn). ``socket()`` hands the end to a real
    ``QLocalSocket`` which then speaks for the child; closing that socket or
    this holder is the child's end of stream.
    """

    def __init__(self, descriptor: int) -> None:
        self.descriptor: int | None = descriptor

    def take(self) -> int:
        descriptor, self.descriptor = self.descriptor, None
        if descriptor is None:
            raise AssertionError("controlled child channel was already taken")
        return descriptor

    def socket(self):
        from PySide6.QtNetwork import QLocalSocket

        peer = QLocalSocket()
        descriptor = self.take()
        if not peer.setSocketDescriptor(descriptor):
            close_channel_descriptor(descriptor)
            raise AssertionError("controlled child could not adopt its channel end")
        return peer

    def close(self) -> None:
        if self.descriptor is not None:
            descriptor, self.descriptor = self.descriptor, None
            close_channel_descriptor(descriptor)


def hold_child_channel(options: dict, standard: str = "stdin") -> ChildChannel | None:
    """Keep an inherited channel end (None for DEVNULL/PIPE or non-fd stdio)."""
    descriptor = options.get(standard)
    if type(descriptor) is not int or descriptor < 0:  # DEVNULL/PIPE are negative constants
        return None
    channel = ChildChannel(_duplicate(descriptor))
    _CHANNELS.append(channel)
    return channel


def adoptable_child_end(child: int) -> int:
    """Turn ``ChannelPair.child`` (a Popen stdin descriptor) into what an
    in-process host adopts, as ``take_child_channel`` does in the child."""
    try:
        return _duplicate(child)
    finally:
        os.close(child)


def application_channel() -> int:
    """Child-end descriptor of an actual private channel, for an in-process host.

    The application end is held idle by this module until the test ends (the
    application is there but says nothing). ``detached_host`` attaches the
    host's socket so teardown silences it before that end closes.
    """
    from mediadl.watch import player_channel

    pair = player_channel.create_pair()
    try:
        descriptor = _duplicate(pair.child)
    except BaseException:
        close_channel_descriptor(pair.parent)
        raise
    finally:
        os.close(pair.child)
    _HOSTS.append([None, pair.parent])
    return descriptor


def detached_host(token: str, host_type=None):
    """A real in-process ``PlayerHost`` on an actual private channel.

    The host's own automatic ``_on_connected`` (decoder and native window
    creation) is suppressed for this construction only, so the host is in
    the state the former unconnected port left it in. A test that wants the
    connection calls ``host._on_connected()`` itself.
    """
    if host_type is None:
        from mediadl.watch import player_host

        host_type = player_host.PlayerHost
    if hasattr(sys.modules[host_type.__module__], "CONNECT_TIMEOUT_MS"):
        return host_type(1, token)  # Immutable TCP baseline: port 1 never answers.
    descriptor = application_channel()
    own = vars(host_type).get("_on_connected")
    host_type._on_connected = lambda _host: None
    try:
        host = host_type(descriptor, token)
    except BaseException:
        close_channel_descriptor(descriptor)  # Refused before adoption.
        raise
    finally:
        if own is None:
            del host_type._on_connected
        else:
            host_type._on_connected = own
    _HOSTS[-1][0] = host._socket
    return host


def close_application_end(host) -> None:
    """The application side of ``detached_host`` goes away (parent exited)."""

    for entry in _HOSTS:
        if entry[0] is host._socket and entry[1] is not None:
            parent, entry[1] = entry[1], None
            close_channel_descriptor(parent)
            return
    raise AssertionError("host has no held application end")


def _close_hosts(first: int) -> None:
    import shiboken6

    for socket, parent in _HOSTS[first:]:
        # Silence the host before its application end closes: a standalone
        # host exits Qt on disconnect, the shared pytest application must not.
        if socket is not None and shiboken6.isValid(socket):
            socket.blockSignals(True)
            socket.abort()
        if parent is not None:
            close_channel_descriptor(parent)
    del _HOSTS[first:]


class OwnedProcesses:
    """Contract double of ``processes.popen_owned``/``retire_owned`` for one module.

    It mirrors the common owner: spawn registers the exact child; retirement
    never belongs on the Qt thread, refuses an unowned or released child,
    terminates a still-live tree once, confirms physical exit by the child's
    own ``poll()`` until its timeout, reaps through ``wait(0)`` and only then
    releases. A refusal (scripted ``OSError`` or the timeout) raises without
    releasing, so the same exact child stays owned for an explicit retry.
    ``gate`` holds the worker the way a slow physical exit would.
    """

    def __init__(self, spawn):
        self.spawn = spawn
        self.gui = threading.get_ident()
        self.owned: list = []
        self.released: list = []
        self.calls: list = []
        self.refusals: list[OSError] = []
        self.sources: list[tuple[str, ControlledByteSource]] = []
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.gate.set()

    def install(self, monkeypatch, module):
        """Scope the double to ``module.processes``; other owners stay real."""
        scoped = types.SimpleNamespace(**vars(module.processes))
        scoped.popen_owned = self.popen_owned
        scoped.retire_owned = self.retire_owned
        monkeypatch.setattr(module, "processes", scoped)
        if hasattr(module, "player_sources"):
            # These module tests already replace the player with a controlled
            # child and use symbolic filenames. Keep their source IO equally
            # controlled, while retaining the real asynchronous preparation,
            # broker IDs, command delivery and cancellation. Boundary/source
            # integration tests do not install this fake owner.
            sources = types.SimpleNamespace(**vars(module.player_sources))
            def selected_source(source):
                selected = ControlledByteSource()
                self.sources.append((source, selected))
                return selected

            sources.open_source = selected_source
            sources.open_sidecars = lambda _source, _stopped: []
            monkeypatch.setattr(module, "player_sources", sources)
        return self

    def popen_owned(self, *args, **kwargs):
        child = self.spawn(*args, **kwargs)
        # A live child holds the channel end it got as stdin; the production
        # parent closes its own copy right after spawn.
        if getattr(child, "channel", None) is None:
            channel = hold_child_channel(kwargs)
            if channel is not None:
                child.channel = channel
        if getattr(child, "media_channel", None) is None:
            channel = hold_child_channel(kwargs, "stdout")
            if channel is not None:
                child.media_channel = channel
        self.owned.append(child)
        return child

    def is_owned(self, process) -> bool:
        return any(item is process for item in self.owned)

    def retire_owned(self, process, *, timeout):
        self.calls.append((process, threading.get_ident()))
        self.entered.set()
        if threading.get_ident() == self.gui:
            raise OSError("Owned retirement was requested on the Qt thread")
        if not self.is_owned(process):
            raise OSError("Process is not owned or was already released")
        deadline = time.monotonic() + timeout
        if not self.gate.wait(10):
            raise OSError("Controlled retirement gate was never released")
        if self.refusals:
            raise self.refusals.pop(0)
        if process.poll() is None:
            process.kill()  # The owner's tree termination reaches a live root.
        while process.poll() is None:
            if time.monotonic() >= deadline:
                raise OSError("Owned process tree exit was not confirmed in time")
            time.sleep(0.002)
        process.wait(timeout=0)
        for standard in ("channel", "media_channel"):
            channel = getattr(process, standard, None)
            if channel is not None:
                channel.close()
        self.owned = [item for item in self.owned if item is not process]
        self.released.append(process)

    def qt_thread_calls(self) -> list:
        return [process for process, ident in self.calls if ident == self.gui]


class ControlledByteSource:
    """Synthetic selected media for a controlled child; no filesystem access."""

    size = 128

    def read(self, offset, length, stopped):
        if stopped():
            raise InterruptedError("controlled source cancelled")
        return b"x" * min(length, self.size - offset)

    def wake(self):
        pass

    def close(self):
        pass


class ControlledMediaChild:
    """Process contract for a manually connected proxy, without an OS child."""

    returncode = None
    args = ("controlled-media-child",)

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode or 0


_MEDIA_PROXIES: list = []


def equip_media(proxy, monkeypatch, *, authorise=True):
    """Give a manually connected control double the real async byte broker.

    Source IO alone is synthetic. Broker registration, the private pair,
    queued preparation and retirement remain production behaviour.
    """
    from PySide6.QtNetwork import QLocalSocket

    from mediadl.watch import player_channel, player_proxy
    from mediadl.watch.player_media import MediaBroker

    class ConnectedSocket(QLocalSocket):
        def state(self):
            return QLocalSocket.LocalSocketState.ConnectedState

        def write(self, data):
            return len(data)

        def flush(self):
            return True

        def waitForBytesWritten(self, _timeout):
            return True

    owner = OwnedProcesses(lambda *_a, **_kw: ControlledMediaChild()).install(monkeypatch, player_proxy)
    pair = player_channel.create_pair()
    child = owner.popen_owned(stdin=pair.child, stdout=pair.child)
    os.close(pair.child)
    proxy._process = child
    proxy._media = MediaBroker(player_channel.Duplex(pair.parent))
    if proxy._socket is None:
        proxy._socket = ConnectedSocket(proxy)
    if authorise:
        proxy._authorised = True
    _MEDIA_PROXIES.append(proxy)
    return owner


def wait_for_media_load(proxy, timeout: float = 5.0):
    """Wait for actual queued LOAD preparation, never invent its command ACK."""
    from PySide6.QtCore import QCoreApplication

    deadline = time.monotonic() + timeout
    while proxy._media_loading or not proxy._media_jobs.idle:
        if time.monotonic() >= deadline:
            raise AssertionError("controlled source preparation was not delivered")
        QCoreApplication.processEvents()
        time.sleep(0.001)


@pytest.fixture(autouse=True)
def captured_player_pipes():
    """Register fallback closure before a controlled child can allocate a pipe."""
    first = len(_PIPES)
    first_channel, first_host = len(_CHANNELS), len(_HOSTS)
    first_media = len(_MEDIA_PROXIES)
    try:
        yield
    finally:
        from PySide6.QtCore import QCoreApplication

        for proxy in _MEDIA_PROXIES[first_media:]:
            proxy.begin_shutdown()
        deadline = time.monotonic() + 5
        while any(not proxy.drained for proxy in _MEDIA_PROXIES[first_media:]):
            assert time.monotonic() < deadline, "manual media proxy did not physically drain"
            QCoreApplication.processEvents()
            time.sleep(0.001)
        del _MEDIA_PROXIES[first_media:]
        for stream in _PIPES[first:]:
            stream.close()
        del _PIPES[first:]
        _close_hosts(first_host)
        for channel in _CHANNELS[first_channel:]:
            channel.close()
        del _CHANNELS[first_channel:]


class CapturedPlayerPipe:
    """Empty actual pipe; poll/wait/kill remain the scenario's own contract.

    Allocation is lazy, after the fixture has registered its child. The
    production PlayerProcess closes it normally; the fixture covers a failed
    assertion or a double used without constructing its complete owner.
    """

    args = ("controlled-media-child",)

    @cached_property
    def pid(self):
        return next(_IDENTITIES)

    @cached_property
    def stderr(self):
        read, write = os.pipe()
        try:
            stream = os.fdopen(read, "rb", buffering=0)
        except BaseException:
            os.close(read)
            raise
        finally:
            os.close(write)
        _PIPES.append(stream)
        return stream
