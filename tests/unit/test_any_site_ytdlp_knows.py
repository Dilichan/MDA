"""Работает всё, что умеет yt-dlp, а не список сайтов из нашей головы.

yt-dlp понимает больше тысячи источников и добавляет новые каждую неделю.
Заведи приложение свой список — и ссылка на сайт, который yt-dlp прекрасно
знает, отвергалась бы нами. Человек при этом решил бы, что не работает
yt-dlp, и ждал бы её обновления, которое ничего не изменит.

Имя платформы в приложении есть, но оно только подпись: «YouTube», «VK»,
«Неизвестный источник». Ни одно решение по нему не принимается — и эта
проверка следит, чтобы так и осталось.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from mediadl.utils.url_parser import (
    is_supported_scheme,
    parse,
)

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src" / "mediadl"

# Сайты, которых нет в нашем справочнике имён. Каждый из них yt-dlp знает.
#
# Российских сервисов здесь нет намеренно: они не работают и без нас, а
# ссылка в проверке читается как обещание, что работают.
STRANGERS = (
    "https://www.twitch.tv/videos/123456789",
    "https://soundcloud.com/artist/track",
    "https://www.bilibili.com/video/BV1xx411c7mD",
    "https://coub.com/view/abcdef",
    "https://некий-сайт.example/watch/42",
)


class TestAStrangeSiteIsNotRejected:
    @pytest.mark.parametrize("url", STRANGERS)
    def test_the_link_is_parsed_and_kept(self, url: str):
        """Ключевое требование: незнакомый домен доходит до yt-dlp.

        Разбор обязан вернуть ссылку целой: решать, умеет ли он этот сайт,
        будет сам yt-dlp — он один это и знает.
        """
        parsed = parse(url)

        assert parsed.url.startswith("http")
        assert parsed.domain, "домен потерялся"
        assert is_supported_scheme(url)

    def test_an_unknown_platform_is_only_a_label(self):
        """Незнакомый источник называется словами, но не отвергается."""
        parsed = parse("https://некий-сайт.example/watch/42")

        assert parsed.platform == "Неизвестный источник"
        assert parsed.is_known_platform is False
        assert parsed.normalized.startswith("https://")


class TestOnlyDangerousSchemesAreRefused:
    """Единственный отбор — схема ссылки, и он про безопасность.

    `file:` дал бы yt-dlp читать диск, `javascript:` — исполнять чужой код.
    К списку сайтов это отношения не имеет.
    """

    @pytest.mark.parametrize("url", [
        "file:///C:/Windows/System32/config/SAM",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
    ])
    def test_a_dangerous_scheme_is_refused(self, url: str):
        assert not is_supported_scheme(url)

    @pytest.mark.parametrize("url", ["http://сайт.example/a", "https://сайт.example/a"])
    def test_the_web_is_allowed(self, url: str):
        assert is_supported_scheme(url)


class TestNobodyGatesOnTheLabel:
    def test_the_platform_name_decides_nothing(self):
        """Ключевое требование: по имени платформы не принимают решений.

        Появись `if not parsed.is_known_platform: raise` — приложение
        завело бы свой список источников, о котором никто не просил.
        """
        users = []
        for path in sorted(SOURCE.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "is_known_platform":
                    users.append(str(path.relative_to(ROOT)))

        assert users == [], f"по имени платформы что-то решают: {users}"

    def test_the_label_lookup_says_so_itself(self):
        """У справочника имён написано, что он не ограничивает список."""
        source = (SOURCE / "utils" / "url_parser.py").read_text(encoding="utf-8")
        start = source.index("def detect_platform")

        assert "Не ограничивает список источников" in source[start:start + 400]
