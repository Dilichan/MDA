"""Wait only for the collector owned by one diagnostic test scenario."""

from __future__ import annotations

import io


class DiagnosticResponse:
    """Small standard-library HTTP response used at the urllib opener boundary."""

    def __init__(self, status, body):
        self.status = status
        self.headers = {"Content-Length": str(len(body))}
        self._body = io.BytesIO(body)
        self.closed = False

    def read1(self, limit):
        return self._body.read1(limit)

    def close(self):
        self.closed = True
        self._body.close()


def collection_finished(reporter):
    worker = reporter._snapshot_worker
    if worker is not None:
        worker.join(3)
        assert not worker.is_alive(), "diagnostic collector outlived its bounded test step"
