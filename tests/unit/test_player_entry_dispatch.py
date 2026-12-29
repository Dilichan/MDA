"""Player self-exec dispatch precedes GUI imports and writable bootstrap work.

The actual entry file runs in a fresh Python pytest child. Only the host is
faked in the self-exec journey; forbidden imports fail before their code runs.
No QGuiApplication, libmpv, network or user's profile is created.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib.abc
import importlib.util
import json
import os
import runpy
import sys
from ctypes import wintypes
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

ROOT = next(parent for parent in Path(__file__).resolve().parents
            if (parent / "pyproject.toml").is_file() and (parent / "src/mediadl/app/main.py").is_file())
HOST_FLAG = "--player-host"
FORBIDDEN = (
    "mediadl.app.application", "mediadl.app.bootstrap", "mediadl.app.hardening",
    "mediadl.app.single_instance", "mediadl.services.crash_reports", "mediadl.services.installer",
)


def _entry() -> Path:
    return Path(os.environ.get("MDA_PLAYER_ENTRY_SOURCE", str(ROOT / "src/mediadl/app/main.py"))).resolve()


def _isolated(request, tmp_path, marker: str) -> bool:
    if os.environ.get("MDA_ENTRY_DISPATCH_CHILD") == marker:
        return False
    from tests.unit.isolated_child import run_isolated_child

    run_isolated_child(
        __file__, request.node.name, tmp_path, timeout=30,
        env={**os.environ, "MDA_ENTRY_DISPATCH_CHILD": marker},
        pytest_args=("-c", str(ROOT / "pyproject.toml")), cwd=ROOT,
    )
    return True


def _host(monkeypatch, events: list[tuple], result: int) -> None:
    module = ModuleType("mediadl.watch.player_host")

    def main(arguments):
        events.append(("host", list(arguments)))
        return result

    module.main = main
    monkeypatch.setitem(sys.modules, module.__name__, module)


class _ImportBoundary(importlib.abc.MetaPathFinder):
    def __init__(self, events):
        self.events = events

    def find_spec(self, fullname, path=None, target=None):
        del path, target
        if any(fullname == name or fullname.startswith(name + ".") for name in FORBIDDEN):
            self.events.append(("forbidden_import", fullname))
            raise AssertionError("player self-exec imported application bootstrap before host: " + fullname)
        return None


def _receipt(case: str, events: list[tuple]) -> None:
    print("ENTRY_DISPATCH_RECEIPT " + json.dumps({
        "case": case, "entry": str(_entry()),
        "sha256": hashlib.sha256(_entry().read_bytes()).hexdigest(), "events": events,
    }), flush=True)


@pytest.mark.parametrize("returncode", (0, 47))
def test_actual_self_exec_dispatches_before_application_imports(returncode, request, tmp_path, monkeypatch):
    case = "self-exec-" + str(returncode)
    if _isolated(request, tmp_path, case):
        return
    events = []
    assert not any(name in sys.modules for name in FORBIDDEN), "child unexpectedly pre-imported GUI bootstrap"
    _host(monkeypatch, events, returncode)
    guard = _ImportBoundary(events)
    monkeypatch.setattr(sys, "meta_path", [guard, *sys.meta_path])
    monkeypatch.setattr(sys, "argv", [str(_entry()), HOST_FLAG, "stdio", "test-entry-token"])
    try:
        with pytest.raises(SystemExit) as outcome:
            runpy.run_path(str(_entry()), run_name="__main__")
        assert outcome.value.code == returncode
        assert events == [("host", ["stdio", "test-entry-token"])]
    finally:
        _receipt(case, events)


def _bootstrap_stubs(monkeypatch, events: list[tuple]):
    """Normal import keeps its exports, while any bootstrap execution is fatal."""
    def blocked(name):
        def call(*_args, **_kwargs):
            events.append(("bootstrap", name))
            raise AssertionError("player main executed application bootstrap before host: " + name)
        return call

    def module(name, **members):
        value = ModuleType(name)
        value.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, value)
        return value

    application = object()
    bootstrap = blocked("bootstrap")
    single_instance = object()
    pyside = module("PySide6")
    pyside.__path__ = []
    module("PySide6.QtCore", QCoreApplication=object(), QTimer=object())
    module("mediadl.app.application", Application=application)
    module("mediadl.app.bootstrap", bootstrap=bootstrap)
    module("mediadl.app.hardening", block_foreign_injections=blocked("block_foreign_injections"))
    module("mediadl.app.single_instance", SingleInstance=single_instance)
    module("mediadl.services.crash_reports", start_fault_log=blocked("start_fault_log"))
    module("mediadl.services.installer", REMOVE_DECKY_PLUGIN="--remove-decky-plugin")
    module("mediadl.utils.paths", system_ca_bundle=blocked("system_ca_bundle"))
    module("mediadl.utils.logging", install_excepthook=blocked("install_excepthook"))
    return application, bootstrap, single_instance


def _import_normal_entry(monkeypatch, events):
    expected = _bootstrap_stubs(monkeypatch, events)
    specification = importlib.util.spec_from_file_location("mda_player_entry_contract", _entry())
    assert specification is not None and specification.loader is not None
    entry = importlib.util.module_from_spec(specification)
    monkeypatch.setitem(sys.modules, specification.name, entry)
    specification.loader.exec_module(entry)
    assert (entry.Application, entry.bootstrap, entry.SingleInstance) == expected
    assert events == [], "ordinary module import dispatched a host or executed bootstrap"
    return entry


@pytest.mark.parametrize("returncode", (0, 47))
@pytest.mark.parametrize("explicit", (False, True))
def test_programmatic_player_dispatch_precedes_bootstrap(returncode, explicit, request, tmp_path, monkeypatch):
    case = "programmatic-" + str(returncode) + "-" + str(explicit)
    if _isolated(request, tmp_path, case):
        return
    events = []
    _host(monkeypatch, events, returncode)
    # Merely importing the ordinary module must not dispatch, even if argv
    # contains the player flag. Later main(argv) must respect explicit argv.
    monkeypatch.setattr(sys, "argv", ["ambient", HOST_FLAG, "stdio", "ambient-token"])
    entry = _import_normal_entry(monkeypatch, events)
    arguments = ["explicit", HOST_FLAG, "stdio", "explicit-token"]
    expected = ["stdio", "explicit-token" if explicit else "ambient-token"]
    try:
        assert (entry.main(arguments) if explicit else entry.main()) == returncode
        assert events == [("host", expected)]
    finally:
        _receipt(case, events)


def test_ordinary_entry_still_exports_and_runs_normal_bootstrap(request, tmp_path, monkeypatch):
    case = "ordinary-import"
    if _isolated(request, tmp_path, case):
        return
    events = []
    _host(monkeypatch, events, 47)
    monkeypatch.setattr(sys, "argv", ["ambient", HOST_FLAG, "stdio", "ambient-token"])
    entry = _import_normal_entry(monkeypatch, events)
    try:
        with pytest.raises(AssertionError, match="bootstrap before host: install_excepthook"):
            entry.main(["ordinary-app", "--not-player-host"])
        assert events == [("bootstrap", "install_excepthook")]
    finally:
        _receipt(case, events)


def _fake_policy(monkeypatch, hardening, events, *, succeeds):
    """Observe the exact self-mitigation request without loading kernel32."""
    class Policy:
        def __call__(self, policy, value, size):
            bits = ctypes.cast(value, ctypes.POINTER(wintypes.DWORD)).contents.value
            events.append(("mitigation", policy, bits, size))
            return succeeds

    kernel = SimpleNamespace(SetProcessMitigationPolicy=Policy())

    def win_dll(name, **kwargs):
        assert name == "kernel32"
        assert kwargs == {"use_last_error": True}
        return kernel

    monkeypatch.setattr(hardening.sys, "platform", "win32")
    monkeypatch.setattr(hardening.ctypes, "WinDLL", win_dll, raising=False)
    monkeypatch.setattr(hardening.ctypes, "get_last_error", lambda: 5, raising=False)


@pytest.mark.parametrize("succeeds", (False, True))
def test_readonly_host_mitigation_never_scans_or_opens_fps_files(succeeds, request, tmp_path, monkeypatch):
    case = "readonly-mitigation-" + str(succeeds)
    if _isolated(request, tmp_path, case):
        return
    from mediadl.app import hardening

    events = []
    blacklist = tmp_path / "FPSMonitor" / "blacklist.txt"
    blacklist.parent.mkdir()
    original = b"foreign-owner.exe\r\n"
    blacklist.write_bytes(original)

    def path():
        events.append(("fps_path",))
        return blacklist

    def scan():
        events.append(("fps_scan",))
        raise AssertionError("read-only player must not inspect other processes")

    monkeypatch.setattr(hardening, "_fps_monitor_blacklist_path", path)
    monkeypatch.setattr(hardening, "_fps_monitor_running", scan)
    _fake_policy(monkeypatch, hardening, events, succeeds=succeeds)

    assert hardening.block_foreign_injections(update_fps_monitor=False) is succeeds
    assert blacklist.read_bytes() == original
    assert events == [("mitigation", 6, 1, ctypes.sizeof(wintypes.DWORD))]
    assert hardening.report() == ("установлен" if succeeds else "не установлен, ошибка 5")


def test_default_mitigation_still_prepares_fps_exclusion(request, tmp_path, monkeypatch):
    case = "default-mitigation"
    if _isolated(request, tmp_path, case):
        return
    from mediadl.app import hardening

    events = []
    blacklist = tmp_path / "FPSMonitor" / "blacklist.txt"
    blacklist.parent.mkdir()
    blacklist.write_bytes(b"foreign-owner.exe\r\n")
    monkeypatch.setattr(hardening, "_fps_monitor_blacklist_path", lambda: blacklist)

    def scan():
        events.append(("fps_scan",))
        return False

    monkeypatch.setattr(hardening, "_fps_monitor_running", scan)
    _fake_policy(monkeypatch, hardening, events, succeeds=True)

    assert hardening.block_foreign_injections() is True
    assert blacklist.read_bytes() == b"foreign-owner.exe\r\nmda.exe\r\n"
    assert events == [("fps_scan",), ("mitigation", 6, 1, ctypes.sizeof(wintypes.DWORD))]


def test_actual_host_applies_readonly_mitigation_before_any_gui(request, tmp_path, monkeypatch):
    case = "host-wiring"
    if _isolated(request, tmp_path, case):
        return
    from mediadl.app import hardening
    from mediadl.watch import player_host

    events = []
    media = object()

    def block(**kwargs):
        events.append(("protection", kwargs))
        return True

    def shutdown():
        events.append(("shutdown",))

    class Application:
        def __init__(self, arguments):
            events.append(("gui", list(arguments)))
            assert ("protection", {"update_fps_monitor": False}) in events[:-1], (
                "actual player host created GUI without its read-only self-mitigation"
            )
            self.aboutToQuit = SimpleNamespace(connect=lambda callback: events.append(("connected", callback)))

        def setQuitOnLastWindowClosed(self, enabled):
            assert enabled is False

        def exec(self):
            return 23

    def host(channel, token, **kwargs):
        assert (channel, token, kwargs) == (
            371, "host-wiring-token", {"media_client": media, "library_path": None},
        )
        events.append(("host",))
        return SimpleNamespace(shutdown=shutdown)

    monkeypatch.setattr(hardening, "block_foreign_injections", block)
    monkeypatch.setattr(hardening, "log_report", lambda _logger: events.append(("report",)))
    monkeypatch.setattr(player_host, "_guard_linux_parent", lambda: True)
    monkeypatch.setattr(player_host, "QGuiApplication", Application)
    monkeypatch.setattr(player_host, "PlayerHost", host)

    assert player_host._run_player(371, "host-wiring-token", media) == 23
    assert [event for event in events if event[0] == "protection"] == [
        ("protection", {"update_fps_monitor": False}),
    ]
    assert ("connected", shutdown) in events
