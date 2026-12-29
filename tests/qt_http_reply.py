"""Small native Qt response for tests that replace the HTTP transport."""

from __future__ import annotations

from PySide6.QtCore import QIODevice
from PySide6.QtNetwork import QNetworkReply, QNetworkRequest


class BufferedReply(QNetworkReply):
    """Honor QObject ownership, readyRead and destructive bounded reads."""

    def __init__(
        self, status=200, error=QNetworkReply.NetworkError.NoError, payload=b"",
    ) -> None:
        super().__init__()
        self._payload = bytearray(payload)
        if status is not None:
            self.setAttribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute, status)
        if error != QNetworkReply.NetworkError.NoError:
            self.setError(error, "synthetic transport error")
        self.setRawHeader(b"Content-Length", str(len(payload)).encode("ascii"))
        self.open(QIODevice.OpenModeFlag.ReadOnly | QIODevice.OpenModeFlag.Unbuffered)

    def readData(self, maximum):
        result = bytes(self._payload[:maximum])
        del self._payload[:maximum]
        return result

    def bytesAvailable(self):
        return len(self._payload) + super().bytesAvailable()

    def abort(self):
        self.setError(QNetworkReply.NetworkError.OperationCanceledError, "synthetic cancellation")
        self.setFinished(True)
        self.finished.emit()
