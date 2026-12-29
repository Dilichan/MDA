"""Общий локальный HTTP-сервер с пределом обработчиков и срока простоя.

Ожидание строки запроса и заголовков ограничено. После разбора запроса
срок снимается: потоковый ответ может ждать плеер на паузе без ложного EOF.
"""

from __future__ import annotations

import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from mediadl.utils.network import close_socket

IDLE_TIMEOUT_SEC = 30.0


class BoundedHTTPServer(ThreadingHTTPServer):
    """Отклонять лишнее соединение до создания обслуживающего потока."""

    daemon_threads = True
    block_on_close = False
    max_connections = 32

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        self._slots = threading.BoundedSemaphore(self.max_connections)
        self._requests_lock = threading.Lock()
        self._requests: set[socket.socket] = set()
        self._handler_threads: set[threading.Thread] = set()
        self._stopping = False
        self._server_closed = False
        super().__init__(address, handler)

    @property
    def stopping(self) -> bool:
        return self._stopping

    @property
    def drained(self) -> bool:
        """Include the physical return after the request's final socket close."""
        with self._requests_lock:
            self._handler_threads = {
                worker for worker in self._handler_threads
                if worker.ident is None or worker.is_alive()
            }
            return (self._stopping and self._server_closed
                    and not self._requests and not self._handler_threads)

    def _close_requests(self) -> None:
        with self._requests_lock:
            self._stopping = True
            requests = tuple(self._requests)
        # A makefile reader/writer can retain the descriptor after close().
        # Interrupt actual I/O, including a client that stopped reading Range.
        for request in requests:
            close_socket(request)

    def shutdown(self) -> None:
        self._close_requests()
        super().shutdown()

    def begin_shutdown(self) -> None:
        """Seal request admission and interrupt sockets without joining serve_forever."""
        self._close_requests()

    def server_close(self) -> None:
        self._close_requests()
        super().server_close()
        self._server_closed = True

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._requests_lock:
            self._handler_threads = {
                worker for worker in self._handler_threads
                if worker.ident is None or worker.is_alive()
            }
            admitted = not self._stopping and self._slots.acquire(blocking=False)
            if admitted:
                self._requests.add(request)
        if not admitted:
            self.shutdown_request(request)
            return
        worker = None
        try:
            # ThreadingMixIn omits daemon workers from its join registry.
            # Keep these same bounded request workers until is_alive is false.
            worker = threading.Thread(
                target=self.process_request_thread, args=(request, client_address),
                daemon=self.daemon_threads,
            )
            with self._requests_lock:
                self._handler_threads.add(worker)
            worker.start()
        except BaseException:
            with self._requests_lock:
                if worker is not None:
                    self._handler_threads.discard(worker)
            self._finished_request(request)
            raise

    def _finished_request(self, request: socket.socket) -> None:
        with self._requests_lock:
            if request not in self._requests:
                return
            self._requests.remove(request)
            self._slots.release()
        close_socket(request)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._finished_request(request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Closing our accepted sockets deliberately interrupts handlers.
        if self.stopping and isinstance(sys.exc_info()[1], OSError):
            return
        super().handle_error(request, client_address)


class IdleLimitedHandler(BaseHTTPRequestHandler):
    """Срок ожидания очередного запроса без срока на запись ответа."""

    def handle_one_request(self) -> None:
        self.connection.settimeout(IDLE_TIMEOUT_SEC)
        super().handle_one_request()

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        self.connection.settimeout(None)
        return parsed
