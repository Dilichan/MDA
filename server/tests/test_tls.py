"""Сервер держит TLS сам, когда снаружи его снять некому.

Домашний VPS без домена — обычный случай: чужого nginx на нём нет, а
сертификат Let's Encrypt выписывать не на что. Отвечать при этом открытым
текстом нельзя: по сети пошли бы и команды комнаты, и чужие личные видео.
Поэтому установщик выписывает свой сертификат, а приложение сверяет его
отпечаток.

Здесь проверяется решение «включать ли TLS» — самая тихая часть этой
затеи. Сертификат и рукопожатие проверяются вживую, на настоящей машине
(`server/deploy/install.sh --standalone`).
"""

from __future__ import annotations

import ssl

import pytest
from app.main import tls_context


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    monkeypatch.delenv("WATCHSYNC_TLS_CERT", raising=False)
    monkeypatch.delenv("WATCHSYNC_TLS_KEY", raising=False)


class TestWhenTlsIsOff:
    def test_nothing_configured_means_someone_else_holds_tls(self):
        """За чужим nginx сервер слушает localhost и шифрует не сам."""
        assert tls_context() is None

    def test_empty_values_count_as_unset(self, monkeypatch):
        """Установщик подставляет пустые строки, когда режим не тот."""
        monkeypatch.setenv("WATCHSYNC_TLS_CERT", "")
        monkeypatch.setenv("WATCHSYNC_TLS_KEY", "  ")

        assert tls_context() is None


class TestHalfConfigured:
    """Половина настройки — ошибка, а не разрешённый случай."""

    @pytest.mark.parametrize(
        "present, missing",
        [("WATCHSYNC_TLS_CERT", "WATCHSYNC_TLS_KEY"),
         ("WATCHSYNC_TLS_KEY", "WATCHSYNC_TLS_CERT")],
    )
    def test_one_half_is_refused_loudly(self, monkeypatch, present, missing):
        """Ключевое требование: сервер не поднимется без шифрования молча.

        Тихо начав отвечать открытым текстом там, где просили TLS, он
        отдал бы всю комнату в сеть как есть — и никто бы не заметил.
        """
        monkeypatch.setenv(present, "/etc/watchsync/что-то.pem")

        with pytest.raises(RuntimeError) as failure:
            tls_context()

        assert missing in str(failure.value)


class TestConfigured:
    def test_a_missing_certificate_stops_the_server(self, monkeypatch, tmp_path):
        """Путь есть, файла нет — падаем на старте, а не отвечаем без TLS."""
        monkeypatch.setenv("WATCHSYNC_TLS_CERT", str(tmp_path / "cert.pem"))
        monkeypatch.setenv("WATCHSYNC_TLS_KEY", str(tmp_path / "key.pem"))

        with pytest.raises(OSError):
            tls_context()

    def test_a_real_pair_becomes_a_server_context(self, monkeypatch, certificate):
        cert, key = certificate
        monkeypatch.setenv("WATCHSYNC_TLS_CERT", str(cert))
        monkeypatch.setenv("WATCHSYNC_TLS_KEY", str(key))

        context = tls_context()

        assert isinstance(context, ssl.SSLContext)
        assert context.verify_mode == ssl.CERT_NONE, (
            "сервер не спрашивает сертификат у участников: у них его нет"
        )
