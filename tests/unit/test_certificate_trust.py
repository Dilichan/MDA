"""Доверие к своему серверу — только по отпечатку.

Сервер на голом VPS предъявляет самоподписанный сертификат: чужим корневым
центрам он неизвестен, и обычная проверка его отвергает. Принять его можно
единственным честным способом — сверив отпечаток, который приехал в
ссылке-приглашении.

Соблазн здесь один и очень дешёвый: позвать `ignoreSslErrors` без разбора.
Тогда приложение примет **любой** сертификат — то есть отдаст комнату и
чужое личное видео первому, кто встанет посередине. Эти тесты стоят
против него.
"""

from __future__ import annotations

import hashlib
import inspect
import re
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QByteArray

from mediadl.watch import personal_video, qt_pinning, room_analytics, room_client
from mediadl.watch.servers import (
    certificate_fingerprint,
    certificate_trusted,
    same_host,
)

CERTIFICATE = b"server certificate in DER".ljust(64, b"\x00")
OTHER = b"somebody elses certificate".ljust(64, b"\xff")


class TestTheFingerprintItself:
    def test_it_matches_what_the_installer_prints(self):
        """Установщик печатает sha256 от того же DER — иначе не сойдётся."""
        expected = "sha256:" + hashlib.sha256(CERTIFICATE).hexdigest()

        assert certificate_fingerprint(CERTIFICATE) == expected

    def test_the_right_certificate_is_trusted(self):
        assert certificate_trusted(CERTIFICATE, certificate_fingerprint(CERTIFICATE))

    def test_someone_elses_certificate_is_not(self):
        """Ключевое требование: подмена сервера обязана провалиться."""
        assert not certificate_trusted(OTHER, certificate_fingerprint(CERTIFICATE))

    @pytest.mark.parametrize("expected", ["", "  ", "sha256:мусор", None])
    def test_without_a_fingerprint_nothing_is_trusted(self, expected):
        """Пусто — это «проверять нечем», а не «доверяем всему»."""
        assert not certificate_trusted(CERTIFICATE, expected)

    def test_an_empty_certificate_is_not_trusted(self):
        assert not certificate_trusted(b"", certificate_fingerprint(CERTIFICATE))


class TestWhereTheCertificateIsNeeded:
    @pytest.mark.parametrize(
        "first, second, expected",
        [
            ("https://203.0.113.7:8443/media/x", "wss://203.0.113.7:8443/ws", True),
            ("https://203.0.113.7:8443/media/x", "wss://203.0.113.7:9000/ws", False),
            ("https://youtu.be/abc", "wss://203.0.113.7:8443/ws", False),
            ("не ссылка", "wss://203.0.113.7:8443/ws", False),
        ],
    )
    def test_only_our_own_server_gets_the_certificate(self, first, second, expected):
        """Сертификат сервера не должен подменять корни для YouTube.

        `ca_certfile` в yt-dlp заменяет весь набор доверенных центров: дай
        его на чужую ссылку — и обычные загрузки перестанут работать.
        """
        assert same_host(first, second) is expected


class TestTheTemptation:
    """Проверки по исходнику: тут ошибка стоит слишком дорого."""

    @staticmethod
    def code_of(method) -> str:
        """Тело без строки документации: в ней тот же соблазн описан словами."""
        source = inspect.getsource(method)
        without = re.sub(r'"""[\s\S]*?"""', "", source, count=1)
        return without

    def test_the_room_never_ignores_errors_blindly(self):
        code = self.code_of(room_client.RoomClient._on_ssl_errors)

        assert "qt_pinning.peer_trusted" in code
        assert code.index("peer_trusted") < code.index("ignoreSslErrors"), (
            "сертификат принимается раньше проверки отпечатка"
        )

    def test_the_helper_itself_checks_the_fingerprint(self):
        code = self.code_of(qt_pinning.peer_trusted)

        assert "certificate_trusted" in code

    def test_the_upload_never_ignores_errors_blindly(self):
        code = self.code_of(personal_video.PersonalVideoPublisher._on_ssl_errors)

        assert "qt_pinning.peer_trusted" in code
        assert code.index("peer_trusted") < code.index("ignoreSslErrors")

    def test_nobody_else_touches_ssl_errors(self):
        """Only the three independently pinned transports may bypass CA errors."""
        from pathlib import Path

        root = Path(room_client.__file__).resolve().parents[1]
        guilty = [
            path.name
            for path in root.rglob("*.py")
            if "ignoreSslErrors" in path.read_text(encoding="utf-8")
        ]

        assert sorted(guilty) == ["personal_video.py", "room_analytics.py", "room_client.py"]

    @pytest.mark.parametrize("current", [True, False], ids=["current", "stale"])
    @pytest.mark.parametrize("pin", ["matching", "wrong", "missing"])
    def test_analytics_only_ignores_ssl_errors_for_its_current_exact_pin(self, current, pin):
        ignored, aborted = [], []
        errors = [object()]
        configuration = SimpleNamespace(peerCertificate=lambda: SimpleNamespace(
            toDer=lambda: QByteArray(CERTIFICATE),
        ))
        reply = SimpleNamespace(sslConfiguration=lambda: configuration, ignoreSslErrors=ignored.append,
                                abort=lambda: aborted.append(True))
        fingerprint = {"matching": certificate_fingerprint(CERTIFICATE),
                       "wrong": certificate_fingerprint(OTHER), "missing": ""}[pin]
        owner = SimpleNamespace(_reply=reply if current else object(), _fingerprint=fingerprint,
                                _generation=1, _failure="")

        # Exercise the real helper and SHA-256 comparison, not an always-true
        # trust stub. Neither a valid CA nor a stale reply can replace the pin.
        room_analytics.RoomAnalytics._ssl_errors(owner, reply, errors)

        assert ignored == ([errors] if current and pin == "matching" else [])
        room_analytics.RoomAnalytics._encrypted(owner, reply, 1)
        assert aborted == ([True] if current and pin == "wrong" else [])
        assert owner._failure == ("certificate_mismatch" if current and pin == "wrong" else "")


class TestAValidCaCertificateStillHasToMatchThePin:
    def test_room_rejects_it_before_hello(self, monkeypatch):
        client = room_client.RoomClient()
        client._fingerprint = "sha256:" + "11" * 32
        client._want_connection = True
        sent: list[dict] = []
        client._send = sent.append
        monkeypatch.setattr(qt_pinning, "peer_trusted", lambda *_args: False)

        client._on_connected()

        assert sent == []
        assert client._want_connection is False

    def test_room_sends_hello_after_the_pin_matches(self, monkeypatch):
        client = room_client.RoomClient()
        client._fingerprint = "sha256:" + "11" * 32
        client._want_connection = True
        sent: list[dict] = []
        client._send = sent.append
        monkeypatch.setattr(qt_pinning, "peer_trusted", lambda *_args: True)

        try:
            client._on_connected()

            assert sent and sent[0]["t"] == room_client.protocol.HELLO
        finally:
            client.close()

    def test_upload_aborts_a_ca_valid_but_wrong_peer(self, monkeypatch):
        class Reply:
            aborted = False

            @staticmethod
            def sslConfiguration():
                return object()

            def abort(self) -> None:
                self.aborted = True

        publisher = personal_video.PersonalVideoPublisher(None, None)
        publisher.trust("sha256:" + "22" * 32)
        monkeypatch.setattr(qt_pinning, "peer_trusted", lambda *_args: False)
        reply = Reply()
        publisher._reply = reply  # current native transport identity, not a stale reply

        publisher._on_encrypted(reply)  # type: ignore[arg-type]

        assert reply.aborted is True
        assert publisher._certificate_rejected is True
