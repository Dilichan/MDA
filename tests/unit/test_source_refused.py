"""Отказ видеохостинга на дорожках: понятный текст и повтор своими силами.

Из живого вечернего сеанса: восемь попыток скачать ролик для просмотра,
пять закончились «HTTP Error 403», и почти каждая следующая проходила.
Пользователь при этом читал «Сервер отказал в доступе к этой записи» и
решал, что сломался сервер комнат, — хотя «Плеер» с ним вообще не
разговаривает.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.downloader.exceptions import ErrorCode, classify


class TestWhatTheUserReads:
    def test_refusal_on_tracks_is_not_an_unavailable_post(self):
        """Страница разобралась, форматы перечислены — ролик на месте."""
        error = classify(RuntimeError("ERROR: unable to download video data: "
                                      "HTTP Error 403: Forbidden"))

        assert error.code is ErrorCode.SOURCE_REFUSED

    def test_plain_403_still_means_the_post_is_closed(self):
        """Отказ на самой странице — это по-прежнему закрытая публикация."""
        error = classify(RuntimeError("HTTP Error 403: Forbidden"))

        assert error.code is ErrorCode.POST_UNAVAILABLE

    @pytest.mark.parametrize("code", [ErrorCode.SOURCE_REFUSED, ErrorCode.POST_UNAVAILABLE])
    def test_message_never_blames_our_server(self, code):
        """Ключевое требование: «Плеер» не общается с сервером комнат.

        Слово «сервер» без уточнения пользователь читает как наш сервер и
        идёт чинить то, что не ломалось.
        """
        text = f"{classify(RuntimeError('unable to download video data 403')).user_message} "
        info = classify(RuntimeError("HTTP Error 403")).user_message

        for message in (text, info):
            lowered = message.lower()
            assert "сервер отказал" not in lowered, message

    def test_refusal_tells_what_to_do(self):
        """Без подсказки пользователю остаётся только развести руками."""
        from mediadl.downloader.exceptions import _CATALOG

        hint = _CATALOG[ErrorCode.SOURCE_REFUSED].hint.lower()

        assert "повтор" in hint


class TestRetrying:
    def test_every_attempt_asks_for_something_else(self):
        """Ключевое требование: повтор не просит то, в чём уже отказали.

        Из журнала: три попытки подряд, все три «Downloading 1 format(s):
        299+140», все три отбиты 403. Тридцать секунд ожидания и тот же
        результат — отказ приходит на конкретную дорожку.
        """
        from mediadl.watch.local_copy import format_ladder

        ladder = format_ladder()

        assert len(ladder) >= 3
        assert len(set(ladder)) == len(ladder)

    def test_ladder_steps_down_by_height(self):
        """Ступени идут по высоте кадра: 1080 → 720 → 480 → готовый файл."""
        from mediadl.watch.local_copy import format_ladder

        ladder = format_ladder()

        assert "height<=1080" in ladder[0]
        assert "height<=720" in ladder[1]
        assert "height<=480" in ladder[2]
        assert ladder[-1].startswith("best["), "последняя ступень — готовый файл одним куском"
        assert "+bestaudio" not in ladder[-1]

    def test_the_step_is_not_the_frame_rate(self):
        """Ключевое требование: ступень не понижает частоту кадров.

        Замер на живой ссылке (`python -m checks.formats`): у ролика,
        снятого в 60 кадрах, дорожек 1080p30 и 720p30 не существует вовсе.
        Попытка «то же разрешение, но 30 кадров» падала сразу до 480p —
        вдвое ниже, чем нужно, и следующая ступень повторяла её же.
        """
        from mediadl.watch.local_copy import format_ladder

        assert all("fps<=" not in rung for rung in format_ladder())

    def test_the_ready_file_is_a_file_and_not_a_stream(self):
        """HLS той же высоты — фрагменты вместо файла и тот же отказ."""
        from mediadl.watch.local_copy import format_ladder

        assert "protocol^=https" in format_ladder()[-1]

    def test_every_rung_is_different(self):
        """Повторять отказ тем же самым бессмысленно."""
        from mediadl.watch.local_copy import format_ladder

        ladder = format_ladder()

        assert len(set(ladder)) == len(ladder)
        assert "height<=720" in ladder[1]

    def test_pause_between_attempts_is_interruptible(self):
        """Пауза ждёт на событии отмены, а не на sleep.

        Иначе смена ролика на полпути ждала бы конца паузы, а пользователь —
        вместе с ней.
        """
        import inspect

        from mediadl.watch import local_copy

        source = inspect.getsource(local_copy._FetchTask._attempt)

        assert "self._cancelled.wait(_RETRY_PAUSE_SEC)" in source
        assert "time.sleep" not in source


class TestWhatYtdlpActuallyGets:
    """Ступени проверяются на настоящей задаче: подменён только yt-dlp."""

    @pytest.mark.parametrize("cookies_enabled", [True, False], ids=["local-cookies", "room-no-cookies"])
    def test_refusal_moves_to_the_next_rung_and_leaves_nothing_behind(
        self, tmp_path, settings, monkeypatch, cookies_enabled,
    ):
        """Ключевое требование: 403 → другой формат, а на диске пусто.

        Недокачанный кусок весит сотни мегабайт. Оставшись после отказа,
        он копился бы у каждой неудачной попытки — а показывать его всё
        равно нечем.
        """
        import threading

        from PySide6.QtCore import QCoreApplication

        from mediadl.services.cookies import CookieService
        from mediadl.watch import local_copy

        QCoreApplication.instance() or QCoreApplication([])
        monkeypatch.setattr(local_copy, "_RETRY_PAUSE_SEC", 0.0)
        asked: list[str] = []

        def refusing(arguments, **_rest):
            """yt-dlp, которой видеосервис отказал.

            Заглушка повторяет договор целиком: отказ приходит кодом
            возврата и объяснением в stderr, а недокачанный кусок уже лежит
            на диске — настоящая yt-dlp к этому моменту его накачала.
            """
            command = list(arguments)
            asked.append(command[command.index("-f") + 1])
            folder = Path(command[command.index("-o") + 1]).parent
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "Ролик.f299.mp4.part").write_bytes(b"0" * 4096)
            return local_copy.ytdlp_cli.Finished(
                1, "", "ERROR: unable to download video data: HTTP Error 403: Forbidden"
            )

        monkeypatch.setattr(local_copy.ytdlp_cli, "run_download", refusing)

        target = tmp_path / "копия"
        signals = local_copy._FetchSignals()
        complaints: list[str] = []
        signals.failed.connect(complaints.append)
        task = local_copy._FetchTask(
            "https://example.com/видео",
            target,
            settings,
            CookieService(settings) if cookies_enabled else None,
            signals,
            threading.Event(),
        )

        task.run()

        # The egress boundary wraps the selector in a protocol predicate.
        # The original format ladder must still be tried in exactly this order.
        tried_ladder = [
            selector.split(")[protocol~=", 1)[0].removeprefix("(")
            if selector.startswith("(") and ")[protocol~=" in selector else selector
            for selector in asked
        ]
        assert tried_ladder == list(local_copy.format_ladder())
        assert len(complaints) == 1
        if cookies_enabled:
            assert "cookies" in complaints[0].lower(), complaints[0]
        else:
            assert "cookies" not in complaints[0].lower(), complaints[0]
            assert "«Загрузках»" in complaints[0] and "как файл" in complaints[0], complaints[0]
        assert not target.exists(), "после отказа на диске остались куски"


class TestAutoplaySetting:
    def test_enabled_by_default(self):
        """Плейлист без автоперехода ведёт себя как список файлов."""
        from mediadl.config.settings import AppSettings

        assert AppSettings().watch.autoplay_next is True

    def test_both_modes_read_the_same_setting(self):
        """Одна настройка на «Плеер» и комнату — пользователь ждёт именно этого."""
        import inspect

        from mediadl.ui.controllers.player_controller import PlayerController
        from mediadl.ui.controllers.watch_controller import WatchController

        player = inspect.getsource(PlayerController._on_playback_finished)
        room = inspect.getsource(WatchController._on_playback_finished)

        assert "autoplay_next" in player
        assert "autoplay_next" in room
