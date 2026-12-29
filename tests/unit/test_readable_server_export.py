"""Real remote-report output becomes readable TXT plus complete sanitized ZIP."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

from mediadl.services import vps_install
from tests.unit.test_vps_server_logs import PASSWORD, _exporter, _Ssh

_SECRET = "export-private-token"
_PRIVATE_URL = f"https://example.invalid/private/media?token={_SECRET}"
_JOURNAL = "SERVER_JOURNAL_MARKER\nservice is running\n"
_EARLY_MTIME = 1_792_063_200.0
_LATE_MTIME = _EARLY_MTIME + 600


def _report(identifier, *, platform, version, build, session, event):
    return {
        "id": identifier, "protocol": 20, "app_version": version, "build": build,
        "platform": platform, "error": f"ошибка {identifier}",
        "traceback": "Traceback (most recent call last):\n  File \"модуль.py\", line 7\nValueError: пример\n",
        "log_tail": (
            f"MDA-SNAPSHOT v1 utc=2026-10-15T12:00:00+00:00 session={session} tz=+03:00\n"
            f"{event}_BEGIN\nРолик открыт\n{event}_END literal \\n fragment\n"
            f"password={PASSWORD}\n{_PRIVATE_URL}\n"
        ),
        "actions": ["watch.play", "watch.pause"],
    }


def _remote_output(tmp_path, reports, *, broken=None, prelude=""):
    directory = tmp_path / "remote-reports"
    directory.mkdir()
    for identifier, payload, mtime in reports:
        file = directory / f"{identifier}.json"
        file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.utime(file, (mtime, mtime))
    if broken is not None:
        file = directory / "m-broken.json"
        file.write_text(broken, encoding="utf-8")
        os.utime(file, (_EARLY_MTIME + 300, _EARLY_MTIME + 300))
    script = vps_install.SERVER_REPORT_SCRIPT.replace(
        "Path('/var/lib/watchsync/diagnostics')", f"Path({str(directory.as_posix())!r})",
    )
    result = subprocess.run(
        [sys.executable, "-c", prelude + script], capture_output=True, timeout=10, check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    assert result.returncode == 0, "one malformed report aborted the complete server export"
    return result.stdout


def _sample_reports():
    early = _report("z-early", platform="linux", version="1.28.1", build="124",
                    session="a" * 12, event="EARLY_EVENT")
    late = _report("a-late", platform="win32", version="1.29.0", build="125",
                   session="b" * 12, event="LATE_EVENT")
    return [("a-late", late, _LATE_MTIME), ("z-early", early, _EARLY_MTIME)]


def _assert_safe(text):
    assert PASSWORD not in text
    assert _SECRET not in text
    assert "/private/media" not in text


def _export(tmp_path, output):
    destination = tmp_path / "export" / "watchsync.txt"
    journal = (_JOURNAL + f"password={PASSWORD}\n{_PRIVATE_URL}\n").encode()
    result = _exporter(tmp_path).run(PASSWORD, destination, client=_Ssh(journal, reports=output))
    assert result == destination
    return destination, destination.with_suffix(".zip")


def test_text_has_a_device_version_overview_and_real_lines_sorted_by_received_time(tmp_path):
    output = _remote_output(tmp_path, _sample_reports())

    destination, archive = _export(tmp_path, output)

    text = destination.read_text(encoding="utf-8")
    overview = text[:text.index("SERVER_JOURNAL_MARKER")]
    for value in ("linux", "win32", "1.28.1", "1.29.0", "124", "125", "z-early", "a-late"):
        assert value in overview, f"the initial overview does not identify {value}"
    assert "EARLY_EVENT_BEGIN\nРолик открыт\nEARLY_EVENT_END" in text
    assert "Traceback (most recent call last):\n  File \"модуль.py\", line 7\nValueError: пример" in text
    assert r"literal \n fragment" in text, "literal backslash text was mistaken for a newline"
    assert text.index("EARLY_EVENT_BEGIN") < text.index("LATE_EVENT_BEGIN")
    assert "@@ MDA REPORT z-early @@" in text and "@@ MDA REPORT a-late @@" in text
    assert archive.is_file()
    _assert_safe(text)


def test_zip_preserves_complete_clean_json_journal_and_metadata_without_logging_bodies(tmp_path, caplog):
    reports = _sample_reports()
    output = _remote_output(tmp_path, reports)
    with caplog.at_level(logging.DEBUG):
        destination, archive = _export(tmp_path, output)

    with zipfile.ZipFile(archive) as zipped:
        assert set(zipped.namelist()) == {
            "overview.txt", "server.log", "reports/z-early.json", "reports/a-late.json", "report-index.json",
        }
        assert "SERVER_JOURNAL_MARKER" in zipped.read("server.log").decode()
        assert "linux" in zipped.read("overview.txt").decode("utf-8")
        for identifier, original, _mtime in reports:
            raw = zipped.read(f"reports/{identifier}.json").decode("utf-8")
            preserved = json.loads(raw)
            assert set(preserved) == set(original)
            for field in ("id", "protocol", "app_version", "build", "platform", "error", "traceback", "actions"):
                assert preserved[field] == original[field]
            assert original["log_tail"].splitlines()[0] in preserved["log_tail"]
            assert r"literal \n fragment" in preserved["log_tail"]
            _assert_safe(raw)
        index = json.loads(zipped.read("report-index.json"))
        assert [entry["id"] for entry in index["reports"]] == ["z-early", "a-late"]
        assert [entry["mtime"] for entry in index["reports"]] == [_EARLY_MTIME, _LATE_MTIME]
        for entry in index["reports"]:
            assert entry["parse_error"] is None
            assert entry["metadata"]["platform"] in {"linux", "win32"}
            assert entry["metadata"]["session"] in {"a" * 12, "b" * 12}
        for name in zipped.namelist():
            assert not Path(name).is_absolute() and ".." not in Path(name).parts
            _assert_safe(zipped.read(name).decode("utf-8"))
    _assert_safe(destination.read_text(encoding="utf-8"))
    assert "EARLY_EVENT_BEGIN" not in caplog.text
    assert "LATE_EVENT_BEGIN" not in caplog.text


@pytest.mark.parametrize("broken_template", [
    '{{"error":"незавершённый password={password} {url}',
    '["незавершённый", "password={password}", "{url}"]',
])
def test_broken_json_between_valid_reports_is_marked_and_kept_without_losing_valid_data(
    tmp_path, broken_template,
):
    output = _remote_output(
        tmp_path, _sample_reports(),
        broken=broken_template.format(password=PASSWORD, url=_PRIVATE_URL),
    )

    destination, archive = _export(tmp_path, output)

    text = destination.read_text(encoding="utf-8")
    assert "EARLY_EVENT_BEGIN" in text and "LATE_EVENT_BEGIN" in text
    assert "m-broken" in text
    assert any(word in text.lower() for word in ("поврежд", "разобрат", "некоррект", "jsondecodeerror"))
    with zipfile.ZipFile(archive) as zipped:
        assert "reports/m-broken.txt" in zipped.namelist()
        raw = zipped.read("reports/m-broken.txt").decode("utf-8")
        assert "незавершённый" in raw
        _assert_safe(raw)
        index = json.loads(zipped.read("report-index.json"))["reports"]
        assert [entry["id"] for entry in index] == ["z-early", "m-broken", "a-late"]
        assert index[1]["parse_error"]
        assert index[0]["parse_error"] is None and index[2]["parse_error"] is None
    _assert_safe(text)


def test_repeated_transport_report_does_not_duplicate_text_or_zip_member(tmp_path):
    output = _remote_output(tmp_path, _sample_reports())

    destination, archive = _export(tmp_path, output + output)

    text = destination.read_text(encoding="utf-8")
    assert text.count("EARLY_EVENT_BEGIN") == 1
    assert text.count("LATE_EVENT_BEGIN") == 1
    with zipfile.ZipFile(archive) as zipped:
        assert zipped.namelist().count("reports/z-early.json") == 1
        assert len(json.loads(zipped.read("report-index.json"))["reports"]) == 2


def _previous_pair(tmp_path):
    destination = tmp_path / "export" / "watchsync.txt"
    destination.parent.mkdir()
    destination.write_bytes(b"previous complete human readable log")
    archive = destination.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("previous.txt", "previous complete archive")
    return destination, archive, destination.read_bytes(), archive.read_bytes()


def _assert_old_pair(destination, archive, old_text, old_archive):
    assert destination.read_bytes() == old_text
    assert archive.read_bytes() == old_archive
    assert set(destination.parent.iterdir()) == {destination, archive}


def test_archive_prepare_failure_leaves_both_previous_files_unchanged(tmp_path, monkeypatch):
    output = _remote_output(tmp_path, _sample_reports())
    destination, archive, old_text, old_archive = _previous_pair(tmp_path)
    original_init = zipfile.ZipFile.__init__

    def fail_writing_zip(self, file, mode="r", *args, **kwargs):
        if mode in {"w", "x", "a"}:
            self.fp = None
            raise OSError("controlled archive prepare failure")
        original_init(self, file, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "__init__", fail_writing_zip)
    with pytest.raises((OSError, vps_install.InstallError)):
        _exporter(tmp_path).run(PASSWORD, destination, client=_Ssh(_JOURNAL.encode(), reports=output))

    _assert_old_pair(destination, archive, old_text, old_archive)


def test_second_publish_failure_rolls_back_the_first_file_and_cleans_staging(tmp_path, monkeypatch):
    output = _remote_output(tmp_path, _sample_reports())
    destination, archive, old_text, old_archive = _previous_pair(tmp_path)
    original_replace = os.replace
    published = []

    def fail_second_publish(source, target, *args, **kwargs):
        if Path(target) in {destination, archive}:
            published.append(Path(target))
            if len(published) == 2:
                raise OSError("controlled second file replacement failure")
        return original_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", fail_second_publish)
    with pytest.raises((OSError, vps_install.InstallError)):
        _exporter(tmp_path).run(PASSWORD, destination, client=_Ssh(_JOURNAL.encode(), reports=output))

    assert len(published) >= 2
    _assert_old_pair(destination, archive, old_text, old_archive)


def test_remote_failure_does_not_replace_either_existing_export_file(tmp_path):
    destination, archive, old_text, old_archive = _previous_pair(tmp_path)

    with pytest.raises(vps_install.InstallError):
        _exporter(tmp_path).run(
            PASSWORD, destination,
            client=_Ssh(_JOURNAL.encode(), reports=b"partial remote report", report_status=1),
        )

    _assert_old_pair(destination, archive, old_text, old_archive)


def test_remote_file_vanishing_between_file_check_and_stat_keeps_other_reports(tmp_path):
    reports = _sample_reports()
    reports.append(("gone", reports[0][1], _EARLY_MTIME + 100))
    prelude = textwrap.dedent("""\
        from pathlib import Path
        _original_stat = Path.stat
        _vanish_stat_calls = 0
        def _rotating_stat(self, *args, **kwargs):
            global _vanish_stat_calls
            if self.name == 'gone.json' and kwargs.get('follow_symlinks', True):
                _vanish_stat_calls += 1
                if _vanish_stat_calls == 2:
                    (self.parent / 'vanished-checkpoint').write_text('vanished', encoding='utf-8')
                    self.unlink()
                    raise FileNotFoundError('controlled report rotation')
            return _original_stat(self, *args, **kwargs)
        Path.stat = _rotating_stat
    """)

    output = _remote_output(tmp_path, reports, prelude=prelude)
    destination, archive = _export(tmp_path, output)

    assert (tmp_path / "remote-reports" / "vanished-checkpoint").read_text() == "vanished"
    assert "EARLY_EVENT_BEGIN" in destination.read_text(encoding="utf-8")
    with zipfile.ZipFile(archive) as zipped:
        entries = json.loads(zipped.read("report-index.json"))["reports"]
        assert [entry["id"] for entry in entries] == ["z-early", "a-late"]


def test_failed_rollback_retains_both_previous_files_for_explicit_recovery(tmp_path, monkeypatch):
    output = _remote_output(tmp_path, _sample_reports())
    destination, archive, old_text, old_archive = _previous_pair(tmp_path)
    original_replace = os.replace
    published = []

    def publication_and_rollback_fail(source, target, *args, **kwargs):
        if Path(target) in {destination, archive}:
            published.append(Path(target))
            if len(published) >= 2:
                raise OSError("controlled publication and recovery failure")
        return original_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", publication_and_rollback_fail)
    with pytest.raises(vps_install.InstallError) as failure:
        _exporter(tmp_path).run(PASSWORD, destination, client=_Ssh(_JOURNAL.encode(), reports=output))

    from mediadl.services.diagnostic_export import ExportRecoveryError

    assert isinstance(failure.value.__cause__, ExportRecoveryError)
    assert "восстанов" in str(failure.value).lower()
    recovery_roots = [path for path in destination.parent.iterdir() if path.is_dir()]
    assert len(recovery_roots) == 1
    assert str(recovery_roots[0]) in str(failure.value)
    backups = [path.read_bytes() for path in recovery_roots[0].rglob("*") if path.is_file()]
    assert old_text in backups and old_archive in backups
    assert destination.read_bytes() == old_text
    assert archive.read_bytes() != old_archive
    assert len(published) == 3


def test_debug_snapshot_overview_deduplicates_actual_errors_and_keeps_both_full_reports(tmp_path):
    error = "2026-10-15 12:00:00 | ERROR | player | SHARED_FAILURE renderer stopped"
    reports = []
    for identifier, mtime, cpu, rss in (
        ("z-first-debug", _EARLY_MTIME, 125.0, 3 * 1024 * 1024),
        ("a-next-debug", _LATE_MTIME, 150.0, 4 * 1024 * 1024),
    ):
        payload = _report(identifier, platform="linux", version="1.29.0", build="125",
                          session="c" * 12, event="unused")
        payload["error"] = "debug-snapshot"
        resource = json.dumps({"processes": [{"name": "ffmpeg", "cpu_percent": cpu, "rss_bytes": rss}]})
        payload["log_tail"] = (
            payload["log_tail"].splitlines()[0] + "\n[mda.log]\n" + error
            + "\n2026-10-15 12:00:30 | DEBUG | resource_sample " + resource + "\n"
        )
        reports.append((identifier, payload, mtime))
    output = _remote_output(tmp_path, reports)

    destination, archive = _export(tmp_path, output)

    overview = destination.read_text(encoding="utf-8").split("Оглавление", 1)[0]
    assert overview.count("SHARED_FAILURE renderer stopped") == 1
    issue = next(line for line in overview.splitlines() if "SHARED_FAILURE" in line)
    assert "z-first-debug" in issue or "a-next-debug" in issue
    assert "ffmpeg" in overview and "150" in overview and "4.00" in overview
    with zipfile.ZipFile(archive) as zipped:
        for identifier, original, _mtime in reports:
            preserved = json.loads(zipped.read(f"reports/{identifier}.json"))
            assert preserved == original
            assert error in preserved["log_tail"]
