"""После обновления компонентов подготовка перечитывает, чем работает.

Порядок запуска: подготовка → обновление компонентов → интерфейс. Версию
yt-dlp подготовка спрашивала один раз, до обновления: «О программе» до
перезапуска показывало прежнюю, а оборванная копия в bin/ давала ложное
«yt-dlp не найдена — переустановите», хотя её тут же убирали.
"""

from __future__ import annotations

from pathlib import Path

from mediadl.app import bootstrap as module

APPLICATION = Path(__file__).resolve().parents[2] / "src" / "mediadl" / "app" / "application.py"


def make_result(settings, version: str, warnings: list[str]) -> module.BootstrapResult:
    return module.BootstrapResult(
        settings=settings, database=object(), log_path=Path("mda.log"),
        ffmpeg_path=None, ffprobe_path=None, ytdlp_version=version, warnings=warnings,
    )


def test_a_found_ytdlp_lifts_the_false_warning(settings, monkeypatch):
    """Ключевое требование: совет «переустановите» снимается, когда yt-dlp есть."""
    monkeypatch.setattr(module.paths, "find_binary", lambda *_a, **_k: None)
    monkeypatch.setattr(module.ytdlp_cli, "version", lambda **_kwargs: "2026.09.01")
    result = make_result(settings, "", [module.NO_YTDLP_WARNING])

    result.refresh_tools()

    assert result.ytdlp_version == "2026.09.01"
    assert module.NO_YTDLP_WARNING not in result.warnings


def test_a_vanished_ytdlp_is_named(settings, monkeypatch):
    monkeypatch.setattr(module.paths, "find_binary", lambda *_a, **_k: None)
    monkeypatch.setattr(module.ytdlp_cli, "version", lambda **_kwargs: "")
    result = make_result(settings, "2026.08.19", [])

    result.refresh_tools()

    assert result.ytdlp_version == ""
    assert result.warnings == [module.NO_YTDLP_WARNING]


def test_the_application_refreshes_after_updating():
    """Обновление компонентов заканчивается перечитыванием — при любом исходе."""
    source = APPLICATION.read_text(encoding="utf-8")
    start = source.index("def _ask_and_install")
    body = source[start:source.index("def _start_background_component_updates")]

    assert "finally:" in body
    assert "refresh_tools(cancelled=stop.is_set)" in body
