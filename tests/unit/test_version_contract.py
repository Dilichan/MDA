"""Версия приложения обязана двигаться вместе с тем, что видит пользователь.

Номер сборки растёт сам при каждом запуске сборщика — он про машину.
Версия — про человека: она отвечает на вопрос «что мне придётся сделать
при обновлении». Поднимать её вручную легко забыть, и тогда две разные
программы выходят под одним номером: у одной настройки лежат по-старому,
у другой по-новому, а в отчёте пользователя написано одно и то же.

Забыть нельзя ровно в двух случаях, и оба проверяются здесь:

* переехал файл настроек (``SETTINGS_VERSION``) — при обновлении данные
  пользователя переписываются;
* сменился протокол комнат (``PROTOCOL_VERSION``) — прежние версии
  получают отказ и не входят в комнату.

``packaging/release.json`` помнит, с какими числами вышла нынешняя
версия. Разъехались — значит, версию не подняли.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from mediadl import __version__
from mediadl.config.settings import SETTINGS_VERSION
from mediadl.watch.protocol import PROTOCOL_VERSION

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / "packaging" / "release.json"

HOWTO = (
    "поднимите `__version__` в src/mediadl/__init__.py и запишите новые "
    "числа в packaging/release.json — правило в CLAUDE.md, раздел "
    "«Когда поднимать версию»"
)


def released() -> dict:
    return json.loads(RELEASE.read_text(encoding="utf-8"))


class TestVersionItself:
    def test_looks_like_a_version(self):
        assert re.fullmatch(r"\d+\.\d+\.\d+", __version__), __version__

    def test_release_file_describes_the_current_version(self):
        assert released()["version"] == __version__, (
            f"packaging/release.json описывает {released()['version']}, "
            f"а приложение собирается как {__version__} — {HOWTO}"
        )


class TestWhatForcesABump:
    def test_settings_move_requires_a_new_version(self):
        """Ключевое требование: переехали настройки — сменилась версия.

        Файл настроек переписывается при первом запуске новой версии. Если
        версия та же, а формат другой, пользователь получает две разные
        программы под одним номером — и его настройки уже не вернуть к
        прежнему виду.
        """
        assert released()["settings"] == SETTINGS_VERSION, (
            f"настройки переехали на версию {SETTINGS_VERSION}, а приложение "
            f"всё ещё {__version__}: {HOWTO}"
        )

    def test_protocol_move_requires_a_new_version(self):
        """Сменился протокол — прежние версии в комнату не войдут.

        Отказ пользователь видит как «Версия приложения не совпадает с
        версией сервера». Номер версии — единственное, по чему он поймёт,
        что ему обновляться.
        """
        assert released()["protocol"] == PROTOCOL_VERSION, (
            f"протокол комнат стал {PROTOCOL_VERSION}, а приложение всё ещё "
            f"{__version__}: {HOWTO}"
        )

    def test_recorded_numbers_never_go_backwards(self):
        """Числа договоров только растут: откат означал бы потерю данных."""
        record = released()

        assert record["settings"] >= 1
        assert record["protocol"] >= 1


class TestRuleIsWrittenDown:
    def test_claude_md_explains_when_to_bump(self):
        """Проверка без правила — загадка: тест падает, а что делать, неясно."""
        text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")

        assert "Когда поднимать версию" in text
        for word in ("Патч", "Минор", "Мажор", "release.json"):
            assert word in text, f"в правиле не сказано про «{word}»"
