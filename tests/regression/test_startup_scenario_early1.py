"""Round 1 critic checks for startup and settings data safety."""

from __future__ import annotations

import json

from mediadl.config.settings import SETTINGS_VERSION, AppSettings


def test_older_app_does_not_erase_settings_written_by_a_newer_version(tmp_path):
    """Key requirement: a downgrade must not destroy newer user settings.

    A person briefly runs an older portable build and closes it.  Normal
    shutdown calls ``save``; ``settings.py:423-480`` unconditionally replaces
    the future version with the current schema, so fields unknown to this
    build disappear even though the file was valid.
    """
    path = tmp_path / "settings.json"
    future_version = SETTINGS_VERSION + 1
    path.write_text(
        json.dumps(
            {
                "version": future_version,
                "general": {
                    "theme": "dark",
                    "future_accessibility_mode": "high-contrast",
                },
                "future_sync": {"enabled": True, "account": "saved-account"},
            }
        ),
        encoding="utf-8",
    )

    loaded = AppSettings.load(path)
    loaded.save(path)  # what ApplicationBootstrap.shutdown does on an ordinary exit

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["version"] == future_version
    assert saved["general"]["future_accessibility_mode"] == "high-contrast"
    assert saved["future_sync"] == {"enabled": True, "account": "saved-account"}
