"""Финальный критик 4: секреты в журнале — и в трассе исключения тоже.

Настоящие здесь `setup_logging` (обработчик файла `mda.log` с
`SecretFilter`), форматтер записи и сам файл журнала в каталоге данных.
"""

from __future__ import annotations

import logging

from mediadl.utils import logging as journal
from mediadl.utils import paths


def test_a_secret_in_an_exception_is_hidden_in_its_traceback_too():
    """CF4-4. Ключевое требование: секрет из текста исключения не попадает в `mda.log` ни в сообщении, ни в трассе.

    Что видит человек. Запуск не удался; приложение пишет в журнал
    «Не удалось подготовить приложение: …» с трассой (`app/main.py:128`,
    `log.critical(..., exc, exc_info=True)`) — так же устроены
    `log.exception` в API службы, на запуске и в проверке cookies. Человек
    отправляет `mda.log` в поддержку или прикладывает к открытому
    обращению. В строке сообщения cookie скрыт, а тремя строками ниже, в
    трассе того же исключения, — открытым текстом.

    Причина. `utils/logging.py:92-116` (`SecretFilter.filter`) маскирует
    только `getMessage()`: трассу из `record.exc_info` форматтер дописывает
    позже (`logging.Formatter.format` → `formatException`), уже после
    фильтра, и `sanitize` её не видит. Текст исключения в трассе — тот же
    `str(exc)`, что фильтр только что спрятал в сообщении.
    """
    secret = "SID=g.a000secret-value-1234567890"
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    for handler in saved_handlers:
        root.removeHandler(handler)
    try:
        log_path = journal.setup_logging("INFO", to_console=False)
        log = logging.getLogger("mediadl.app.main")
        try:
            raise RuntimeError(f"сервис отказал запросу с заголовком Cookie: {secret}")
        except RuntimeError as exc:
            log.critical("Не удалось подготовить приложение: %s", exc, exc_info=True)
        for handler in root.handlers:
            handler.flush()
        written = log_path.read_text(encoding="utf-8")
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)

    assert log_path.parent == paths.logs_dir()
    assert "Не удалось подготовить приложение" in written, f"запись не дошла до журнала: {written!r}"
    leaked = [line for line in written.splitlines() if secret in line]
    assert not leaked, (
        "cookie из текста исключения записан в mda.log открытым текстом — в трассе "
        f"под скрытым сообщением: {leaked}"
    )
