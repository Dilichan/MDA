"""Сверка сертификата у соединений Qt — по отпечатку из ссылки.

Одно место на сокет комнаты и на загрузку личного видео: пока каждый
извлекал сертификат сам, менять способ сверки пришлось бы дважды, а на
несовпадение они отвечали по-разному — комната отказывала, загрузчик
уходил в бесконечный повтор.
"""

from __future__ import annotations

from PySide6.QtNetwork import QSslConfiguration

from mediadl.watch import servers


def peer_trusted(configuration: QSslConfiguration, fingerprint: str) -> bool:
    """Тот ли сертификат предъявил сосед по TLS."""
    certificate = configuration.peerCertificate()
    # QByteArray в bytes: mypy знает про перегрузку с кодировкой, а Qt
    # отдаёт буфер — берём его через data(), у которой тип однозначен.
    der = bytes(certificate.toDer().data()) if certificate is not None else b""
    return servers.certificate_trusted(der, fingerprint)
