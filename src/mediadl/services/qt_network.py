"""Qt HTTP/1 transport policy shared by QML images and personal uploads.

Qt 6.9.3 is affected by CVE-2026-95620/CVE-2026-96432. Disabling HTTP/2
is the publisher's mitigation; HTTP/1 keeps the same TLS and pin checks.
"""

from __future__ import annotations

from PySide6.QtCore import QIODevice, QObject
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtQml import QQmlEngine, QQmlNetworkAccessManagerFactory


class Http1NetworkAccessManager(QNetworkAccessManager):
    """Apply before Qt negotiates the connection, including redirected requests."""

    def createRequest(
        self, operation: QNetworkAccessManager.Operation, request: QNetworkRequest,
        outgoing_data: QIODevice | None = None,
    ) -> QNetworkReply:
        protected = QNetworkRequest(request)
        protected.setAttribute(QNetworkRequest.Attribute.Http2AllowedAttribute, False)
        return super().createRequest(operation, protected, outgoing_data)


class _Http1Factory(QQmlNetworkAccessManagerFactory):
    def create(self, parent: QObject) -> QNetworkAccessManager:
        return Http1NetworkAccessManager(parent)


# QQmlEngine does not own its factory. A stateless process-lifetime factory
# remains valid for every engine's network thread until their teardown.
_FACTORY = _Http1Factory()


def configure_qml_engine(engine: QQmlEngine) -> None:
    """Install before any QML load, so image requests use the same policy."""
    engine.setNetworkAccessManagerFactory(_FACTORY)
