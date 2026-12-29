"""Хвост журнала читается потоком, а не целиком."""

from __future__ import annotations

from mediadl.utils import logging as app_logging


def test_only_the_last_lines_come_back(tmp_path, monkeypatch):
    monkeypatch.setattr(app_logging.paths, "logs_dir", lambda: tmp_path)
    (tmp_path / app_logging.LOG_FILENAME).write_text(
        "\n".join(f"строка {number}" for number in range(1, 1001)) + "\n", encoding="utf-8"
    )

    tail = app_logging.read_log_tail(lines=3)

    assert tail == "строка 998\nстрока 999\nстрока 1000"


def test_the_whole_file_is_not_loaded_into_memory():
    """Ключевое требование: пять мегабайт журнала не читаются ради 500 строк."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / "src" / "mediadl" / "utils" / "logging.py")
    assert "read_text(" not in source.read_text(encoding="utf-8").split("def read_log_tail")[1]


def test_ssh_library_chatter_stays_out_of_the_journal(tmp_path, monkeypatch):
    """Ключевое требование: отладка paramiko не заливает журнал при установке сервера.

    Каждое подключение к VPS из окна «Сервера» писало в mda.log сотни строк
    обмена ключами и SFTP: одна установка давала больше строк, чем весь
    вечер в комнате, и строки самого приложения тонули в чужих.
    """
    import logging

    monkeypatch.setattr(app_logging.paths, "logs_dir", lambda: tmp_path)
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, list(root.handlers)
    ssh = logging.getLogger("paramiko")
    saved_ssh_level = ssh.level
    try:
        app_logging.setup_logging("DEBUG", to_console=False)

        transport = logging.getLogger("paramiko.transport")
        assert not transport.isEnabledFor(logging.DEBUG), "обмен ключами paramiko пишется в журнал"
        assert transport.isEnabledFor(logging.WARNING), "предупреждения paramiko потеряны"
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
        ssh.setLevel(saved_ssh_level)
