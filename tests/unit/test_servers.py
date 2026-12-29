"""Серверы комнат: список, переключение и ссылка-приглашение.

Общего сервера у приложения нет: каждый разворачивает свой и зовёт друзей
ссылкой. Значит ссылка приходит из мессенджера — то есть от кого угодно, —
и разбирать её надо как чужой ввод.
"""

from __future__ import annotations

import pytest

from mediadl.watch.servers import (
    Server,
    clean_fingerprint,
    clean_server_url,
    invite,
    name_from_url,
    parse_invite,
    same_server,
)

FINGERPRINT = "sha256:" + "c3" * 32


class TestTheAddress:
    @pytest.mark.parametrize(
        "address",
        ["wss://дом.рф/ws", "ws://203.0.113.7:8443/ws", "wss://example.com:8443/ws"],
    )
    def test_websocket_addresses_pass(self, address):
        assert clean_server_url(address) == address

    @pytest.mark.parametrize(
        "address",
        [
            "file:///C:/Windows/System32",
            "https://example.com/ws",
            "javascript:alert(1)",
            "wss://",
            "",
            None,
            123,
            "wss://" + "a" * 400,
        ],
    )
    def test_everything_else_is_refused(self, address):
        """Ключевое требование: чужая строка не должна открывать файлы.

        Ссылку присылают в мессенджере, и `file://` в ней открыл бы файл на
        компьютере получателя.
        """
        assert clean_server_url(address) == ""

    def test_name_comes_from_the_host(self):
        assert name_from_url("wss://watch.example.com:8443/ws") == "watch.example.com"


class TestTheFingerprint:
    def test_a_proper_one_passes(self):
        assert clean_fingerprint(FINGERPRINT.upper()) == FINGERPRINT

    @pytest.mark.parametrize(
        "value", ["sha256:abc", "md5:" + "c3" * 16, "", None, "c3" * 32],
    )
    def test_anything_else_is_dropped(self, value):
        """Кривой отпечаток хуже отсутствующего: он выглядит защитой."""
        assert clean_fingerprint(value) == ""


class TestTheInvitation:
    def test_it_carries_the_address_and_the_fingerprint(self):
        link = invite(
            Server(url="wss://203.0.113.7:8443/ws", name="У Ани",
                   fingerprint=FINGERPRINT)
        )
        read = parse_invite(link)

        assert read is not None
        assert read.url == "wss://203.0.113.7:8443/ws"
        assert read.fingerprint == FINGERPRINT
        assert read.name == "У Ани"

    def test_the_room_code_never_travels_with_the_server(self):
        """Ключевое требование: сервер и комната — разные вещи.

        Сервер друг добавляет один раз и надолго, а комнату создают каждый
        вечер заново. Зашей код в ссылку — и завтра она будет звать в
        комнату, которой больше нет.
        """
        link = invite(Server(url="wss://example.com/ws", name="У Ани"))

        assert "room" not in link

    def test_a_bare_address_is_understood_too(self):
        """Человек присылает то, что у него под рукой."""
        read = parse_invite("  wss://example.com/ws  ")

        assert read is not None
        assert read.url == "wss://example.com/ws"
        assert read.fingerprint == "", "отпечатка в голом адресе нет"

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "привет, как дела",
            "mda://join?server=file:///etc/passwd",
            "mda://join",
            "http://example.com/",
            None,
        ],
    )
    def test_garbage_is_refused_and_not_guessed(self, text):
        assert parse_invite(text) is None

    def test_a_forged_fingerprint_does_not_survive(self):
        """Ключевое требование: подделка не превращается в доверие.

        Кривой отпечаток отбрасывается целиком — сервер останется без него
        и должен будет предъявить обычный сертификат.
        """
        read = parse_invite("mda://join?server=wss://example.com/ws&fp=sha256:нет")

        assert read is not None
        assert read.fingerprint == ""

    def test_the_same_server_is_recognised_by_address(self):
        assert same_server(
            Server(url="wss://example.com/ws/"), Server(url="WSS://Example.com/ws")
        )
        assert not same_server(
            Server(url="wss://example.com/ws"), Server(url="wss://другой.com/ws")
        )
