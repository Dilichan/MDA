"""Actual Main QML handlers retain the next conflict through reentrant close."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.isolated_child import run_isolated_child

ROOT = Path(__file__).resolve().parents[2]
REVISION = "5e2aba4b6d2769808eb793f96b1dca17716e57a9"
EVIDENCE = ROOT / "Windows/work/conflict-dialog-evidence"
CASES = ("choices_repeat", "escape", "cancel_settled", "remember", "single_control")


def qml_block(source: str, pattern: str) -> str:
    """Return one original object, counting braces outside strings/comments."""
    match = re.search(pattern, source)
    assert match is not None, pattern
    depth, state, escaped = 0, "code", False
    start = match.start()
    cursor = source.index("{", start)
    while cursor < len(source):
        char = source[cursor]
        pair = source[cursor:cursor + 2]
        if state == "line":
            if char == "\n":
                state = "code"
        elif state == "comment":
            if pair == "*/":
                state = "code"
                cursor += 1
        elif state in ("'", '"', "`"):
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == state:
                state = "code"
        elif pair == "//":
            state = "line"
            cursor += 1
        elif pair == "/*":
            state = "comment"
            cursor += 1
        elif char in ("'", '"', "`"):
            state = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:cursor + 1]
        cursor += 1
    raise AssertionError("unterminated QML object")


def main_blocks(root):
    source = (root / "src/mediadl/ui/qml/Main.qml").read_text(encoding="utf-8")
    return (qml_block(source, r"ConflictDialog\s*\{"),
            qml_block(source, r"Connections\s*\{\s*target:\s*queueController\b"))


def source_report(root):
    blocks = main_blocks(root)
    paths = ("src/mediadl/ui/qml/Main.qml", "src/mediadl/ui/qml/dialogs/ConflictDialog.qml",
             "src/mediadl/ui/controllers/queue_controller.py")
    return {"root": str(root), "cwd": str(Path.cwd()),
            "sha256": {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in paths},
            "originalMainBlockSha256": [hashlib.sha256(b.encode()).hexdigest() for b in blocks]}


@pytest.fixture(scope="module")
def conflict_sources(request, tmp_path_factory):
    revision = request.config.getoption("--ui-baseline-revision")
    if not revision:
        return ROOT
    assert revision == REVISION
    archive = EVIDENCE / "baseline-5e2aba4.tar"
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == archive.with_suffix(".sha256").read_text().strip()
    target = tmp_path_factory.mktemp("conflict-qml-immutable")
    with tarfile.open(archive) as saved:
        assert saved.pax_headers["comment"] == REVISION
        saved.extractall(target, filter="data")
    shutil.copyfile(__file__, target / "tests/unit" / Path(__file__).name)
    return target


@pytest.mark.parametrize("case", CASES)
def test_conflict_fifo_survives_real_main_qml_closing(
    case, conflict_sources, request, tmp_path, monkeypatch, settings,
):
    if os.environ.get("MDA_CONFLICT_QML_CHILD") != case:
        print("CONFLICT_PARENT_SOURCE", json.dumps(source_report(conflict_sources)), flush=True)
        run_isolated_child(
            conflict_sources / "tests/unit" / Path(__file__).name, request.node.name,
            tmp_path, timeout=35, env={**os.environ, "MDA_CONFLICT_QML_CHILD": case},
            pytest_args=("-c", str(conflict_sources / "pyproject.toml")), cwd=conflict_sources,
        )
        return
    import mediadl
    from mediadl.ui.controllers import queue_controller

    assert Path(mediadl.__file__).resolve() == ROOT / "src/mediadl/__init__.py"
    assert Path(queue_controller.__file__).resolve() == ROOT / "src/mediadl/ui/controllers/queue_controller.py"
    assert Path.cwd() == ROOT
    print("CONFLICT_CHILD_SOURCE", json.dumps(source_report(ROOT)), flush=True)
    lab = ConflictScene(tmp_path, monkeypatch, settings, case)
    try:
        lab.start()
        lab.journey()
    finally:
        lab.close()
        print("CONFLICT_RESULT", json.dumps(lab.report, ensure_ascii=True), flush=True)
    assert not lab.violations, "\n".join(lab.violations)


class ConflictScene:
    def __init__(self, root, monkeypatch, settings, case):
        self.root, self.patch, self.settings, self.case = root, monkeypatch, settings, case
        self.app = self.engine = self.window = self.dialog = None
        self.manager = self.controller = self.settings_ui = self.persistence = None
        self.violations, self.warnings, self.states, self.observed_answers = [], [], [], []
        self.report = {"case": case, "networkRequests": 0}
        self.components = []

    def wait(self, predicate, seconds=2):
        deadline = time.monotonic() + seconds
        while not predicate():
            if time.monotonic() >= deadline:
                return False
            self.app.processEvents()
            time.sleep(0.002)
        self.app.processEvents()
        return True

    def observe_transition(self):
        # Read actual Theme timings from the scene: the old exit callback
        # must not later close or implicitly answer the next visible question.
        deadline = time.monotonic() + self.window.property("transitionProbeMs") / 1000
        while time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.002)

    def check(self, condition, reason):
        if not condition:
            self.violations.append(reason)
        return bool(condition)

    def start(self):
        from PySide6.QtCore import Property, QObject, QTimer, QUrl, Signal
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtQml import QQmlComponent, QQmlEngine, qmlRegisterSingletonInstance
        from PySide6.QtQuick import QQuickWindow  # noqa: F401

        from mediadl.config.theme import load_pack
        from mediadl.services.cookies import CookieService
        from mediadl.services.settings_persistence import SettingsPersistence
        from mediadl.ui.controllers.queue_controller import QueueController
        from mediadl.ui.controllers.settings_controller import SettingsController
        from mediadl.utils import paths

        self.app = QGuiApplication.instance() or QGuiApplication([])
        assert isinstance(self.app, QGuiApplication)
        self.app.setQuitOnLastWindowClosed(False)
        self.file = self.root / "settings.json"
        self.patch.setattr(paths, "settings_path", lambda: self.file)
        self.settings.download.conflict_policy = "ask"
        self.persistence = SettingsPersistence(self.settings)
        self.persistence.request_save()
        assert self.wait(lambda: self.persistence.saved), "initial settings not durable"

        lab = self

        class AnswerBoundary(QObject):
            taskAdded = Signal(str)
            taskUpdated = Signal(str)
            taskRemoved = Signal(str)
            taskFinished = Signal(str)
            taskFailed = Signal(str, dict)
            queueChanged = Signal()
            duplicateFound = Signal(str, str, str)
            warningRaised = Signal(str, str)
            conflictRaised = Signal(str, str)
            conflictSettled = Signal(str)
            pausedChanged = Signal()
            restoreFinished = Signal(int)

            def __init__(self):
                super().__init__()
                self.tasks, self.answers, self.cancelled, self.settled = [], [], [], []
                self.waiting, self.closing = set(), False

            def ask(self, task_id):
                assert task_id not in self.waiting
                self.waiting.add(task_id)
                self.conflictRaised.emit(task_id, f"{task_id}.mp4")

            def answer_conflict(self, task_id, policy):
                if self.closing:
                    return
                lab.check(task_id in self.waiting, f"answer for an unowned question: {task_id!r}")
                lab.check(not any(task_id == task for task, _ in self.answers),
                          f"question answered twice: {task_id!r}")
                self.answers.append((task_id, policy))
                # Deliberately no settled ACK yet. It arrives independently,
                # after the real controller has synchronously shown the next.

            def cancel(self, task_id):
                self.cancelled.append(task_id)
                return task_id in self.waiting

            def release(self, task_id):
                self.waiting.remove(task_id)
                self.settled.append(task_id)
                self.conflictSettled.emit(task_id)

        self.manager = AnswerBoundary()
        self.controller = QueueController(self.manager, self.settings)
        self.settings_ui = SettingsController(
            self.settings, CookieService(self.settings), SimpleNamespace(ffmpeg_path=None),
            settings_store=self.persistence,
        )

        class ThemeSource(QObject):
            tokens = Property("QVariantMap", lambda _s: load_pack().tokens(), constant=True)

        self.theme = ThemeSource()
        qmlRegisterSingletonInstance(ThemeSource, "MdaTheme", 1, 0, "ThemeSource", self.theme)
        self.engine = QQmlEngine()
        self.engine.warnings.connect(lambda entries: self.warnings.extend(e.toString() for e in entries))
        self.engine.addImportPath(str(paths.qml_root()))
        self.engine.rootContext().setContextProperty("queueController", self.controller)
        self.engine.rootContext().setContextProperty("settingsController", self.settings_ui)
        dialog_block, queue_connections = main_blocks(ROOT)
        # Both complete blocks below are ORIGINAL Main.qml bytes. Only the
        # surrounding test window is synthetic; no production handler is copied
        # or rewritten into a test-owned implementation.
        scene = '''
            import QtQuick
            import QtQuick.Controls.Basic
            import themes
            import "dialogs"
            ApplicationWindow {
                width: 1000; height: 800; visible: true
                property int transitionProbeMs: Theme.animFast + Theme.animNormal + 100
        ''' + dialog_block + queue_connections + "\n}"
        component = QQmlComponent(self.engine)
        self.components.append(component)
        component.setData(scene.encode(), QUrl.fromLocalFile(str(paths.qml_root() / "conflict-owned-scene.qml")))
        self.window = component.create()
        assert self.window is not None, [e.toString() for e in component.errors()]
        QQmlEngine.setObjectOwnership(self.window, QQmlEngine.ObjectOwnership.CppOwnership)
        from tests.unit.test_server_buttons_qml import _find

        dialogs = _find(self.window, "ConflictDialog")
        assert len(dialogs) == 1
        self.dialog = dialogs[0]
        self.ticks = 0
        self.heartbeat = QTimer()
        self.heartbeat.setInterval(5)
        self.heartbeat.timeout.connect(self.tick)
        self.heartbeat.start()

    def tick(self):
        self.ticks += 1

    def current(self, task_id):
        ready = self.wait(lambda: self.dialog.property("taskId") == task_id
                          and self.dialog.property("opened"))
        before = list(self.manager.answers)
        self.observe_transition()
        state = {"expected": task_id, "actual": self.dialog.property("taskId"),
                 "visible": self.dialog.property("visible"), "opened": self.dialog.property("opened"),
                 "answers": list(self.manager.answers)}
        self.states.append(state)
        return self.check(ready and state["actual"] == task_id and state["visible"] and state["opened"],
                          f"next conflict {task_id} lost its identity or visibility across close: {state}") and self.check(
                              before == self.manager.answers, f"exit transition implicitly answered {task_id}")

    def answer(self, policy, *, remember=False, escape=False):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        from tests.unit.test_server_buttons_qml import _find, _press

        task_id = self.dialog.property("taskId")
        if escape:
            QTest.keyClick(self.window, Qt.Key.Key_Escape)
        else:
            checks = _find(self.dialog, "AppCheckBox")
            assert len(checks) == 1
            checks[0].setProperty("checked", remember)
            text = {"rename": "\u0421\u043e\u0445\u0440\u0430\u043d\u0438\u0442\u044c \u0441 \u043d\u043e\u0432\u044b\u043c \u0438\u043c\u0435\u043d\u0435\u043c",
                    "overwrite": "\u041f\u0435\u0440\u0435\u0437\u0430\u043f\u0438\u0441\u0430\u0442\u044c \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u0443\u044e\u0449\u0438\u0439 \u0444\u0430\u0439\u043b",
                    "skip": "\u041f\u0440\u043e\u043f\u0443\u0441\u0442\u0438\u0442\u044c \u0437\u0430\u0433\u0440\u0443\u0437\u043a\u0443"}[policy]
            buttons = _find(self.dialog, "AppButton", text)
            assert len(buttons) == 1
            _press(buttons[0])
        assert self.wait(lambda: any(task_id == task for task, _ in self.manager.answers)), "answer never reached manager"
        self.observed_answers.append((task_id, "rename" if escape else policy))

    def round(self, ids, actions, *, escape_first=False, remember_first=False, cancel_first=False):
        first, second, third = ids
        # Production QueueManager has two physical slots. Raise A/B first;
        # C becomes eligible only after A's held answer/settled boundary exits.
        self.manager.ask(first)
        self.manager.ask(second)
        if not self.current(first):
            return False
        if cancel_first:
            assert self.controller.cancel(first)
            self.check(self.manager.cancelled == [first], "cancellation targeted another question")
            self.manager.release(first)
        else:
            self.answer(actions[0], remember=remember_first, escape=escape_first)
        if not self.current(second):
            return False
        if not cancel_first:
            # A's real worker may only now publish its queued settled ACK.
            # It must not close or answer the already displayed B.
            self.manager.release(first)
            if not self.current(second):
                return False
        self.manager.ask(third)
        self.answer(actions[1])
        if not self.current(third):
            return False
        self.manager.release(second)
        if not self.current(third):
            return False
        self.answer(actions[2])
        self.manager.release(third)
        assert self.wait(lambda: not self.dialog.property("visible")), "final conflict did not close"
        self.observe_transition()
        return self.check(self.manager.answers == self.observed_answers,
                          f"wrong identity/policy/count: {self.manager.answers} != {self.observed_answers}")

    def journey(self):
        from mediadl.config.settings import AppSettings

        if self.case == "single_control":
            self.manager.ask("A")
            assert self.current("A")
            self.answer("rename")
            self.manager.release("A")
            assert self.wait(lambda: not self.dialog.property("visible"))
            self.observe_transition()
        else:
            actions = ("overwrite", "skip", "rename") if self.case == "remember" else ("rename", "overwrite", "skip")
            if not self.round(("A", "B", "C"), actions, escape_first=self.case == "escape",
                              remember_first=self.case == "remember", cancel_first=self.case == "cancel_settled"):
                return
            if self.case == "choices_repeat" and not self.round(("D", "E", "F"), ("skip", "rename", "overwrite")):
                return
        assert self.wait(lambda: self.persistence.saved), "remembered policy was not durable"
        expected_policy = "overwrite" if self.case == "remember" else "ask"
        self.check(self.settings.download.conflict_policy == expected_policy,
                   "remember choice leaked to a later question")
        self.check(AppSettings.load(self.file).download.conflict_policy == expected_policy,
                   "remember choice differs after physical settings reload")
        self.check(not self.manager.waiting, f"accepted questions still held: {self.manager.waiting}")
        self.check(self.manager.answers == self.observed_answers, "question received a duplicate or wrong answer")
        self.check(not self.warnings, "QML warnings: " + " | ".join(self.warnings))

    def close(self):
        # No native worker is launched: the manager command boundary owns only
        # pending answers/settled ACKs. Revoke it before closing failed scenes.
        if self.manager is not None:
            self.manager.closing = True
            self.manager.waiting.clear()
        if self.settings_ui is not None:
            self.settings_ui.shutdown()
        if self.persistence is not None:
            self.persistence.begin_shutdown()
            assert self.wait(lambda: self.persistence.drained, seconds=5), "settings file owner did not drain"
            assert self.persistence.saved
        if self.settings_ui is not None:
            # Cookie cleanup intentionally waits for the same file owner's
            # physical barrier, as Application's shutdown does.
            assert self.wait(lambda: self.settings_ui.drained, seconds=5), "settings UI owner did not drain"
        if hasattr(self, "heartbeat"):
            self.heartbeat.stop()
        if self.controller is not None:
            self.controller.deleteLater()
        if self.window is not None:
            self.window.close()
            self.window.deleteLater()
        if self.engine is not None:
            self.engine.deleteLater()
        if self.app is not None:
            from PySide6.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.app.processEvents()
        self.report.update(states=self.states, violations=self.violations, qmlWarnings=self.warnings,
                           answers=list(self.manager.answers) if self.manager else [],
                           expectedAnswers=self.observed_answers, heartbeatTicks=getattr(self, "ticks", 0),
                           cleanup={"settingsUiDrained": True, "settingsFileDrained": True, "heldAnswersRevoked": True})
