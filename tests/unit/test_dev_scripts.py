"""Скрипты разработчика говорят правду о проекте.

setup.ps1 на каждом свежем клоне заканчивался трейсбеком: он импортировал
пакет yt_dlp, которого в зависимостях давно нет, и обещал, что FFmpeg
приложение скачает само, — а компоненты кладёт fetch_components.ps1.
"""

from __future__ import annotations

from pathlib import Path

SETUP = Path(__file__).resolve().parents[2] / "scripts" / "setup.ps1"


def test_setup_checks_the_environment_the_project_actually_has():
    """Ключевое требование: проверка окружения не ищет то, чего в проекте нет."""
    text = SETUP.read_text(encoding="utf-8-sig")

    assert "import PySide6, yt_dlp" not in text
    assert "скачает его при первом запуске" not in text
    assert "fetch_components.ps1" in text
    assert "if ($LASTEXITCODE -ne 0) { throw \"Проверка окружения не прошла\" }" in text


class TestComponentsAreListedOnce:
    """Файлы компонентов описаны в одном месте — packaging/components.json."""

    def test_the_manifest_names_where_each_component_lands(self):
        import json
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        manifest = json.loads((root / "packaging" / "components.json").read_text(encoding="utf-8"))

        destinations = {c["name"]: c["destination"] for c in manifest["components"]}
        # Там же, где их ищет utils/paths._candidate_binary_dirs в собранном виде.
        assert destinations == {"ffmpeg": "ffmpeg", "mpv": ".", "deno": "deno", "yt-dlp": "yt-dlp"}
        assert {f["target"] for c in manifest["components"] for f in c["files"]} == {
            "ffmpeg/ffmpeg.exe", "ffmpeg/ffprobe.exe", "mpv/libmpv-2.dll", "deno/deno.exe",
            "yt-dlp/yt-dlp.exe",
        }

    def test_build_spec_and_stands_do_not_repeat_the_list(self):
        """Ключевое требование: переименование в манифесте не оставляет сборку с прежним списком."""
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        build = (root / "scripts" / "build.ps1").read_text(encoding="utf-8")
        spec = (root / "packaging" / "mda.spec").read_text(encoding="utf-8")
        stands = (root / "checks" / "common.py").read_text(encoding="utf-8")

        for text, name in ((build, "build.ps1"), (spec, "mda.spec"), (stands, "checks/common.py")):
            assert "libmpv-2.dll" not in text, name
            assert "ffprobe.exe" not in text.replace('Path("ffprobe.exe")', ""), name
        assert "components.json" in build and "components.json" in spec
        assert 'paths.find_binary("ffmpeg")' in stands
