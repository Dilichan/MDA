"""Падение под Linux не пропадает молча: ``crash.log`` и перенос в журнал.

У Linux нет журнала «Приложение», куда Windows сама записывает падение.
Процесс, убитый обращением к чужой памяти, в свой журнал уже ничего не
пишет. Поэтому ``services/crash_reports.keep_fault_log`` включает
``faulthandler`` в отдельный ``crash.log`` рядом с журналом, а следующий
запуск переписывает записанное в обычный журнал — туда, куда человека
просят заглянуть.

Настоящее падение проверяется только в отдельном процессе: в процессе
проверок оно убило бы весь прогон. Модуль держит открытый файл в
глобальной ``_fault_file``; фикстура возвращает её и ``faulthandler`` в
прежнее состояние, иначе проверки зависели бы от порядка.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from mediadl.services import crash_reports

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src"

ON_WINDOWS = sys.platform == "win32"

not_on_windows = pytest.mark.skipif(
    ON_WINDOWS, reason="под Windows падения читаются из журнала событий, crash.log не пишется"
)

LOGGER = "mediadl.services.crash_reports"

# Так faulthandler описывает падение: заголовок, поток и его стопка.
CRASH_TEXT = """\
Fatal Python error: Segmentation fault

Thread 0x00007f3a2b7fe6c0 (most recent call first):
  File "/opt/mda/_internal/mediadl/watch/player_host.py", line 210 in _pump
  File "/usr/lib/python3.12/threading.py", line 1010 in run

Current thread 0x00007f3a3c1b9740 (most recent call first):
  File "/opt/mda/_internal/mediadl/app/application.py", line 401 in run
  File "/opt/mda/_internal/mediadl/app/main.py", line 99 in main
"""


@pytest.fixture
def fresh_process(monkeypatch: pytest.MonkeyPatch):
    """Модуль как в только что запущенном процессе; после — всё на место."""
    was_enabled = faulthandler.is_enabled()
    monkeypatch.setattr(crash_reports, "_fault_file", None)
    yield
    opened = crash_reports._fault_file
    faulthandler.disable()
    if opened is not None:
        opened.close()
    if was_enabled:
        faulthandler.enable(sys.__stderr__ or sys.stderr, all_threads=True)


@pytest.fixture
def as_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux там, где проверка идёт на Windows: ветка выбирается по ``sys.platform``."""
    monkeypatch.setattr(sys, "platform", "linux")


def _next_launch() -> None:
    """Процесс завершился, следующий запуск начинается с чистого модуля."""
    opened = crash_reports._fault_file
    faulthandler.disable()
    if opened is not None:
        opened.close()
    crash_reports._fault_file = None


def _carried(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == LOGGER]


def _child_env() -> dict[str, str]:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    # Своя запись падений у Python включается и переменной; тогда было бы
    # непонятно, чья запись в файле.
    env.pop("PYTHONFAULTHANDLER", None)
    return env


# ------------------------------------------------------------------ настоящее падение


@not_on_windows
def test_a_real_crash_lands_in_crash_log(tmp_path: Path):
    """Ключевое требование: настоящее падение записывается в ``crash.log``.

    Отдельный процесс включает запись и падает на обращении к нулевому
    адресу — так же, как падает процесс в чужой библиотеке. В файле
    обязаны быть заголовок faulthandler и стопка с местом падения.
    """
    logs = tmp_path / "logs"
    logs.mkdir()
    program = textwrap.dedent(
        """
        import faulthandler
        import sys
        from pathlib import Path

        from mediadl.services import crash_reports

        if not crash_reports.keep_fault_log(Path(sys.argv[1])):
            sys.exit(3)

        def deep_inside_the_player():
            faulthandler._sigsegv()

        deep_inside_the_player()
        """
    )

    done = subprocess.run(
        [sys.executable, "-c", program, str(logs)],
        env=_child_env(), capture_output=True, timeout=120, check=False,
    )

    assert done.returncode != 3, "keep_fault_log ответила «не включено» вне Windows"
    assert done.returncode != 0, "процесс не упал — проверять нечего"
    crash_log = logs / "crash.log"
    assert crash_log.is_file(), f"crash.log не появился; stderr: {done.stderr[-500:]!r}"
    text = crash_log.read_text(encoding="utf-8", errors="replace")
    assert "Fatal Python error" in text, f"в crash.log нет заголовка падения:\n{text}"
    assert "most recent call first" in text, f"в crash.log нет стопки:\n{text}"
    assert "deep_inside_the_player" in text, f"стопка не показывает место падения:\n{text}"


@not_on_windows
def test_crash_reaches_the_log_of_the_next_start(tmp_path: Path):
    """Ключевое требование: после падения следующий запуск показывает его в mda.log.

    Путь человека целиком: приложение запускается (``bootstrap``), падает,
    запускается снова. В обычном журнале второго запуска — запись о
    падении первого, а ``crash.log`` после переноса пуст: третий запуск
    не расскажет о том же падении ещё раз.
    """
    home = tmp_path / "дом"
    home.mkdir()
    env = _child_env()
    env.update(
        HOME=str(home),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
        XDG_RUNTIME_DIR=str(tmp_path / "run"),
        QT_QPA_PLATFORM="offscreen",
    )
    for name in ("MEDIADL_PORTABLE", "LOCALAPPDATA"):
        env.pop(name, None)
    crashing = textwrap.dedent(
        """
        import faulthandler
        from mediadl.app.bootstrap import bootstrap

        bootstrap()
        faulthandler._sigsegv()
        """
    )
    healthy = "from mediadl.app.bootstrap import bootstrap\nbootstrap()\n"

    first = subprocess.run([sys.executable, "-c", crashing], env=env,
                           capture_output=True, timeout=300, check=False)
    assert first.returncode != 0, f"первый запуск не упал: {first.stderr[-800:]!r}"
    logs = tmp_path / "data" / "MDA" / "logs"
    crash_log = logs / "crash.log"
    assert crash_log.is_file(), "bootstrap не включил запись падений в каталоге журналов"
    assert "Fatal Python error" in crash_log.read_text(errors="replace"), (
        "запись падений включена, а падение в неё не попало"
    )

    second = subprocess.run([sys.executable, "-c", healthy], env=env,
                            capture_output=True, timeout=300, check=False)
    assert second.returncode == 0, f"второй запуск упал: {second.stderr[-800:]!r}"

    journal = (logs / "mda.log").read_text(encoding="utf-8", errors="replace")
    after_restart = journal[journal.rindex("запускается"):]
    assert "Прошлый запуск упал" in after_restart, (
        f"второй запуск не рассказал о падении первого:\n{after_restart[:3000]}"
    )
    assert "Fatal Python error" in after_restart, "запись падения не перенесена"
    assert crash_log.read_text() == "", "crash.log не опустел после переноса"


# ------------------------------------------------------------------ перенос в журнал


@pytest.mark.usefixtures("fresh_process", "as_linux")
class TestCarryOver:
    """Следующий запуск переписывает ``crash.log`` в обычный журнал."""

    def test_crash_text_goes_to_the_journal_as_warnings(self, tmp_path, caplog):
        """Ключевое требование: каждая строка падения — в журнале, уровнем WARNING."""
        (tmp_path / "crash.log").write_text(CRASH_TEXT, encoding="utf-8")
        caplog.set_level(logging.DEBUG, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is True

        records = _carried(caplog)
        assert records, "о прошлом падении журнал промолчал"
        expected = [line.strip() for line in CRASH_TEXT.strip().splitlines() if line.strip()]
        carrying = [record for record in records
                    if any(line in record.getMessage() for line in expected)]
        assert all(record.levelno == logging.WARNING for record in carrying), (
            "строки падения записаны не уровнем WARNING: "
            f"{[(record.levelname, record.getMessage()) for record in carrying][:3]}"
        )
        journal = "\n".join(record.getMessage() for record in records)
        position = 0
        for line in expected:
            found = journal.find(line, position)
            assert found >= 0, f"строка падения не попала в журнал (или не по порядку): {line}"
            position = found + len(line)

    def test_crash_log_is_emptied_and_not_told_twice(self, tmp_path, caplog):
        """Ключевое требование: одно падение переносится один раз.

        После переноса ``crash.log`` пуст; следующий запуск без нового
        падения в журнал о падении не пишет ничего.
        """
        crash_log = tmp_path / "crash.log"
        crash_log.write_text(CRASH_TEXT, encoding="utf-8")
        caplog.set_level(logging.WARNING, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is True
        assert _carried(caplog), "первый перенос не состоялся — проверять нечего"
        assert crash_log.read_text(encoding="utf-8") == "", "crash.log не опустел"

        _next_launch()
        caplog.clear()
        assert crash_reports.keep_fault_log(tmp_path) is True

        assert not _carried(caplog), (
            "запуск без нового падения снова рассказал о старом: "
            f"{[record.getMessage() for record in _carried(caplog)][:3]}"
        )

    def test_long_crash_is_cut_with_a_count_of_the_rest(self, tmp_path, caplog):
        """Длинная стопка: не больше ``MAX_FAULT_LINES`` строк и приписка о прочих.

        Стопки всех потоков бывают в тысячи строк; журнал не должен
        утонуть в них. Начало важнее конца: там заголовок и текущий поток.
        """
        limit = crash_reports.MAX_FAULT_LINES
        extra = 37
        lines = [f"  File \"/opt/mda/модуль_{number}.py\", line {number} in f{number}"
                 for number in range(limit + extra)]
        (tmp_path / "crash.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        caplog.set_level(logging.WARNING, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is True

        messages = [record.getMessage() for record in _carried(caplog)]
        carried = [line for line in lines if any(message.endswith(line.strip())
                                                 for message in messages)]
        assert carried == lines[:limit], (
            f"перенесено строк падения: {len(carried)}, а должно ровно {limit} — первые"
        )
        assert any(str(extra) in message and "ещё" in message for message in messages), (
            f"нет приписки о {extra} оставшихся строках: {messages[-3:]}"
        )

    @pytest.mark.parametrize("content", [None, "", "\n  \n\t\n"],
                             ids=["нет файла", "пустой", "одни пробелы"])
    def test_nothing_to_carry_means_silence(self, tmp_path, caplog, content):
        """Не было падения — в журнале о падении ни слова, а запись включена."""
        if content is not None:
            (tmp_path / "crash.log").write_text(content, encoding="utf-8")
        caplog.set_level(logging.DEBUG, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is True

        warnings = [record for record in _carried(caplog) if record.levelno >= logging.WARNING]
        assert not warnings, [record.getMessage() for record in warnings]
        assert (tmp_path / "crash.log").is_file(), "запись падений не включилась"

    def test_second_call_in_the_same_process_changes_nothing(self, tmp_path, caplog):
        """Повторный вызов в том же процессе — ``False``, файл и запись не трогаются.

        Вызови его кто-то второй раз, он перенёс бы в журнал то, что пишет
        сам этот запуск, и обрезал бы файл, в который faulthandler уже
        смотрит.
        """
        crash_log = tmp_path / "crash.log"
        assert crash_reports.keep_fault_log(tmp_path) is True
        own = crash_reports._fault_file
        assert own is not None
        own.write("Fatal Python error: запись этого же запуска\n")
        own.flush()
        caplog.set_level(logging.DEBUG, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is False, (
            "повторный вызов в том же процессе снова включил запись падений"
        )

        assert not _carried(caplog), "повторный вызов перенёс в журнал запись этого же запуска"
        assert crash_reports._fault_file is own, "повторный вызов подменил файл записи"
        assert "запись этого же запуска" in crash_log.read_text(encoding="utf-8"), (
            "повторный вызов обрезал crash.log"
        )

    def test_unwritable_crash_log_is_not_an_exception(self, tmp_path, caplog):
        """Открыть ``crash.log`` не вышло — ``False`` и строка в журнал, запуск идёт дальше."""
        (tmp_path / "crash.log").mkdir()
        caplog.set_level(logging.DEBUG, logger=LOGGER)

        assert crash_reports.keep_fault_log(tmp_path) is False

        assert crash_reports._fault_file is None
        assert any(record.levelno == logging.WARNING for record in _carried(caplog)), (
            "отказ открыть журнал падений прошёл молча"
        )


@pytest.mark.usefixtures("fresh_process")
def test_windows_does_nothing(tmp_path: Path, monkeypatch, caplog):
    """Ключевое требование: под Windows ``keep_fault_log`` ничего не делает.

    Там падения читает журнал событий, а faulthandler принимал бы за
    падение каждое исключение C++, которое Qt и драйвер ловят у себя сами.
    """
    monkeypatch.setattr(sys, "platform", "win32")
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    assert crash_reports.keep_fault_log(tmp_path) is False, (
        "под Windows включилась запись падений через faulthandler"
    )

    assert not (tmp_path / "crash.log").exists(), "под Windows появился crash.log"
    assert crash_reports._fault_file is None


# ------------------------------------------------------------------ вызов при запуске


class _StopError(Exception):
    """Запуск остановлен проверкой: дальше идти незачем."""


def test_bootstrap_turns_it_on_in_the_logs_folder(monkeypatch):
    """Ключевое требование: запуск включает запись падений в каталоге журналов.

    ``bootstrap`` идёт настоящий до опроса журнала Windows; настройка
    журнала подменена тем же договором — она возвращает путь к файлу в
    ``paths.logs_dir()``, — чтобы не перенастраивать журнал всего прогона.
    Запись падений обязана включиться раньше, чем запуск займётся
    журналом Windows и уборкой: падение в них тоже должно попасть в файл.
    """
    from mediadl.app import bootstrap as bootstrap_module
    from mediadl.utils import paths

    log_file = paths.logs_dir() / "mda.log"
    calls: list[Path] = []

    def keep_fault_log(directory: Path) -> bool:
        calls.append(Path(directory))
        raise _StopError

    def too_far() -> None:
        raise AssertionError("запуск дошёл до журнала Windows, не включив запись падений")

    monkeypatch.setattr(bootstrap_module, "setup_logging", lambda **_options: log_file)
    monkeypatch.setattr(bootstrap_module.crash_reports, "keep_fault_log", keep_fault_log)
    monkeypatch.setattr(bootstrap_module.crash_reports, "report_previous_crashes_async",
                        too_far)
    monkeypatch.setattr(bootstrap_module.machine, "describe", list)

    with pytest.raises(_StopError):
        bootstrap_module.bootstrap()

    assert calls == [paths.logs_dir()], f"keep_fault_log позвали с {calls}"
