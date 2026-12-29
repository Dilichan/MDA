"""Разговор с yt-dlp по её публичному договору.

Раньше приложение звало yt-dlp как библиотеку и держалось за внутренности:
`yt_dlp.cookies.extract_cookies_from_browser`, `ydl.cookiejar`, три десятка
ключей опций. Ни одно из этих имён никому не обещано, и меняются они
молча: приложение не падает, а перестаёт понимать видеосервисы.

Здесь проверяется то, что заменило эти привязки: сборка аргументов, разбор
хода работы и правило «чужого ключа от человека в командной строке нет».
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mediadl.downloader import ytdlp_cli


class TestProgressTravelsAsLines:
    """Ход загрузки приходит строками, и разбирать их надо по метке.

    yt-dlp пишет в тот же поток и своё — «[download] Destination: ...».
    Угадывание по виду строки сломалось бы от любой правки её вида.
    """

    def test_a_marked_line_is_understood(self):
        line = ytdlp_cli.PROGRESS_MARK + " downloading 1024 4096 NA 512.5 6 0 0"

        step = ytdlp_cli.parse_progress(line)

        assert step is not None
        assert step.status == "downloading"
        assert step.downloaded == 1024
        assert step.total == 4096
        assert step.speed == pytest.approx(512.5)
        assert step.share == pytest.approx(0.25)

    def test_someone_elses_line_is_not_an_error(self):
        assert ytdlp_cli.parse_progress("[download] Destination: файл.mp4") is None

    def test_unknown_numbers_do_not_break_the_line(self):
        """Ключевое требование: `NA` — обычная жизнь загрузки, а не отказ.

        До первого байта размер неизвестен, скорость в начале тоже.
        Падение на этом означало бы отказ каждой загрузки на первой же
        строке.
        """
        line = ytdlp_cli.PROGRESS_MARK + " downloading 1024 NA NA NA NA NA NA"

        step = ytdlp_cli.parse_progress(line)

        assert step is not None
        assert step.downloaded == 1024
        assert step.total == 0
        assert step.share == 0.0

    def test_an_estimated_size_is_used_when_the_exact_one_is_missing(self):
        """Ключевое требование: полоса движется и у потокового видео.

        Точный размер известен не всегда: у HLS его считают приблизительно,
        у прямой ссылки он приходит заголовком. Спрашивай мы одно поле —
        полоса стояла бы на нуле в половине загрузок.
        """
        line = ytdlp_cli.PROGRESS_MARK + " downloading 512 NA 2048 100 4 3 40"

        step = ytdlp_cli.parse_progress(line)

        assert step is not None
        assert step.total == 2048
        assert step.share == pytest.approx(0.25)
        # Куски приходят тем же докладом: у HLS размера нет вовсе, и
        # человеку показывают их вместо застывшего нуля.
        assert (step.fragment, step.fragments) == (3, 40)

    def test_the_template_asks_for_what_the_parser_reads(self):
        """Шаблон и разбор — две половины одного договора.

        Разъехавшись, они дают полосу, которая не движется: строки идут,
        а разбор их не узнаёт.
        """
        template = ytdlp_cli.progress_template()

        assert template.startswith(ytdlp_cli.PROGRESS_MARK)
        for name in ytdlp_cli.PROGRESS_FIELDS:
            assert f"%(progress.{name})s" in template


class TestTheUserCannotSmuggleACommand:
    """«Свои аргументы yt-dlp» — не командная строка, а список известных ключей.

    Пропусти мы всё подряд — и `--exec` запустит на машине человека чужую
    программу. Строку настроек могут принести и не он сам: файл настроек
    лежит на диске, его переносят и им делятся.
    """

    def test_known_keys_pass_through(self):
        picked = ytdlp_cli.extra_arguments("--sleep-interval 2 --referer https://ok.example")

        assert picked == [
            "--sleep-interval", "2", "--referer", "https://ok.example",
        ]

    def test_a_command_key_is_dropped(self):
        """Ключевое требование: запуск чужой программы не проходит."""
        picked = ytdlp_cli.extra_arguments('--exec "cmd /c del /q C:\\*"')

        assert picked == []

    def test_a_key_that_rewrites_paths_is_dropped(self):
        assert ytdlp_cli.extra_arguments("--paths C:\\чужое") == []
        assert ytdlp_cli.extra_arguments("--output C:\\чужое\\%(title)s") == []

    def test_broken_quoting_is_not_a_crash(self):
        assert ytdlp_cli.extra_arguments('--referer "не закрыта') == []

    def test_nothing_asked_nothing_added(self):
        assert ytdlp_cli.extra_arguments("   ") == []


class TestTheArgumentsSayWhatTheSettingsSay:
    def test_the_limit_reaches_the_command_line(self, settings):
        settings.download.speed_limit_kib = 512

        arguments = ytdlp_cli.base_arguments(settings)

        assert "--limit-rate" in arguments
        assert arguments[arguments.index("--limit-rate") + 1] == "512K"

    def test_without_a_limit_the_key_is_absent(self, settings):
        settings.download.speed_limit_kib = 0

        assert "--limit-rate" not in ytdlp_cli.base_arguments(settings)

    def test_the_config_on_disk_is_ignored(self, settings):
        """Ключевое требование: чужой конфиг yt-dlp нас не касается.

        У yt-dlp есть свои файлы настроек — общесистемный и в профиле. Не
        откажись мы от них, поведение приложения зависело бы от файла, о
        котором оно ничего не знает, а человек искал бы причину у нас.
        """
        assert "--ignore-config" in ytdlp_cli.base_arguments(settings)

    def test_the_javascript_runtime_is_named(self, settings, monkeypatch):
        """Без движка YouTube отдаёт не все форматы и предупреждает об этом."""
        monkeypatch.setattr(
            ytdlp_cli.components, "deno_path", lambda: Path("C:/движок/deno.exe")
        )

        arguments = ytdlp_cli.base_arguments(settings)

        assert "--js-runtimes" in arguments
        assert arguments[arguments.index("--js-runtimes") + 1].startswith("deno:")


class TestCookiesStepAsideWhenUnreadable:
    """Открытый Chrome не отдаёт свою базу — это не повод бросать работу.

    Так у двоих из трёх участников вечера ссылка не разбиралась вовсе,
    хотя cookies нужны меньшинству ссылок.
    """

    def test_the_browser_key_is_dropped_on_retry(self):
        arguments = ["--cookies-from-browser", "chrome", "--dump-single-json", "url"]

        assert ytdlp_cli.arguments_without_cookies(arguments) == ["--dump-single-json", "url"]

    def test_the_cookie_file_is_dropped_too(self):
        arguments = ["--cookies", "C:/куки.txt", "--no-download"]

        assert ytdlp_cli.arguments_without_cookies(arguments) == ["--no-download"]


class TestAQuestionThatHangs:
    """Вопрос к yt-dlp, на который нет ответа, не держит задачу вечно."""

    def test_silent_run_ends_with_a_timeout_and_the_process_is_gone(self, monkeypatch):
        """Замолчавший запуск снимается по сроку, а не остаётся висеть в памяти."""
        import sys
        import time

        from mediadl.downloader.exceptions import DownloadError, ErrorCode

        monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path(sys.executable))
        started: list[object] = []
        real_owned = ytdlp_cli.processes.popen_owned

        def remember(*args, **kwargs):
            process = real_owned(*args, **kwargs)
            started.append(process)
            return process

        monkeypatch.setattr(ytdlp_cli.processes, "popen_owned", remember)
        began = time.monotonic()

        with pytest.raises(DownloadError) as refused:
            ytdlp_cli.run(["-c", "import time; time.sleep(60)"], timeout=1)

        assert refused.value.code == ErrorCode.TIMEOUT
        assert time.monotonic() - began < 15
        assert started and started[0].poll() is not None, "замолчавший yt-dlp остался жить"

    def test_cancel_stops_a_question_at_once(self, monkeypatch):
        """Отмена снимает вопрос сразу, не дожидаясь срока в десять минут."""
        import sys
        import time

        from mediadl.downloader.exceptions import DownloadError, ErrorCode

        monkeypatch.setattr(ytdlp_cli, "binary", lambda: Path(sys.executable))
        began = time.monotonic()

        with pytest.raises(DownloadError) as refused:
            ytdlp_cli.run(
                ["-c", "import time; time.sleep(60)"],
                cancelled=lambda: time.monotonic() - began > 0.5,
            )

        assert refused.value.code == ErrorCode.CANCELLED
        assert time.monotonic() - began < 15

