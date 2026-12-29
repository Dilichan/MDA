"""Спросить yt-dlp и объяснить отказ — одна последовательность на загрузку и разбор."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.downloader import ytdlp_cli
from mediadl.downloader.exceptions import DownloadError, ErrorCode, classify

SOURCE = Path(__file__).resolve().parents[2] / "src" / "mediadl"


def test_a_refusal_comes_back_as_a_download_error():
    def call(_options):
        raise RuntimeError("ERROR: Sign in to confirm your age")

    with pytest.raises(DownloadError) as refused:
        ytdlp_cli.answer_or_explain(["--x"], call, cookies=None, url="https://example.test/v")

    assert refused.value.url == "https://example.test/v"


def test_an_answer_passes_through():
    assert ytdlp_cli.answer_or_explain([], lambda _o: {"ok": 1}, cookies=None, url="") == {"ok": 1}


def test_the_sequence_is_not_repeated_by_the_callers():
    """Ключевое требование: воркер и разбор ссылки не собирают её заново."""
    for rel in ("downloader/download_worker.py", "downloader/metadata_service.py"):
        source = (SOURCE / rel).read_text(encoding="utf-8")
        assert "refine_with_cookies(" not in source, rel
        assert "retry_without_cookies(" not in source, rel


# Настоящий stderr из журнала пользователя (30 августа): Яндекс.Музыка не
# ответила, yt-dlp упал сам, и последней строкой оказалась строка его
# упаковщика.
CRASHED_AFTER_TIMEOUT = (
    "WARNING: [yandexmusic:track] 134415668: Unable to download JSON metadata: "
    "(<HTTPSConnection(host='music.yandex.ru', port=443)>, "
    "'Connection to music.yandex.ru timed out. (connect timeout=30.0)')\n"
    "Traceback (most recent call last):\n"
    '  File "yt_dlp/extractor/common.py", line 1078, in _download_json\n'
    "TimeoutError\n"
    "[PYI-27720:ERROR] Failed to execute script '__main__' due to unhandled exception!\n"
)

# Предупреждениями yt-dlp сыплет по любому поводу, и вперёд причины их
# пускать нельзя: оба предупреждения ниже — его обычные слова.
CRASHED_WITHOUT_SPACE = (
    "WARNING: [youtube] Falling back on generic information extractor\n"
    "Traceback (most recent call last):\n"
    '  File "yt_dlp/downloader/common.py", line 455, in download\n'
    "OSError: [Errno 28] No space left on device\n"
    "[PYI-1234:ERROR] Failed to execute script '__main__' due to unhandled exception!\n"
)
CRASHED_WITHOUT_RIGHTS = (
    "WARNING: You have requested merging of multiple formats but ffmpeg is not installed\n"
    "Traceback (most recent call last):\n"
    "PermissionError: [Errno 13] Permission denied: 'D:/Видео/ролик.mp4'\n"
)


def test_the_reason_survives_a_crash_of_yt_dlp_itself():
    """Ключевое требование: человек читает причину, а не строку упаковщика.

    Категория была `unknown`, и вместо «Сервер слишком долго не отвечает»
    человек получал «Не удалось выполнить операцию».
    """
    done = ytdlp_cli.Finished(returncode=1, stdout="", stderr=CRASHED_AFTER_TIMEOUT)

    reason = ytdlp_cli.explain(done)

    assert ytdlp_cli.PACKER not in reason, reason
    assert classify(reason).code is ErrorCode.TIMEOUT


def test_a_warning_does_not_shade_the_real_cause():
    """Ключевое требование: предупреждение — не причина, даже если оно выше.

    Пропустив предупреждения вперёд трассировки, кончившееся место можно
    превратить в «непредвиденную ошибку», а папку без прав на запись — в
    совет переустановить FFmpeg. Уверенно неверный совет хуже молчания.
    """
    no_space = ytdlp_cli.Finished(returncode=1, stdout="", stderr=CRASHED_WITHOUT_SPACE)
    no_rights = ytdlp_cli.Finished(returncode=1, stdout="", stderr=CRASHED_WITHOUT_RIGHTS)

    assert classify(ytdlp_cli.explain(no_space)).code is ErrorCode.NO_SPACE
    assert classify(ytdlp_cli.explain(no_rights)).code is ErrorCode.NO_WRITE_ACCESS


def test_its_own_refusal_is_still_the_last_error_line():
    """Обычный отказ не должен потеряться среди предупреждений выше."""
    done = ytdlp_cli.Finished(
        returncode=1,
        stdout="",
        stderr=(
            "WARNING: [youtube] Falling back to generic extractor\n"
            "ERROR: [youtube] abc: Video unavailable\n"
        ),
    )

    assert ytdlp_cli.explain(done) == "ERROR: [youtube] abc: Video unavailable"
