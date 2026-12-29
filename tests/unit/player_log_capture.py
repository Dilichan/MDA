"""One real child pipe relayed to the real parent file handler in a unit lab."""
from __future__ import annotations

import logging
import os
import sys
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

from mediadl.utils import logging as app_logging
from mediadl.utils import processes
from mediadl.watch import player_host
from mediadl.watch.player_diagnostics import PlayerLogReader


@contextmanager
def captured_child_log(directory, monkeypatch, *, ceiling=4096, backups=2):
    root = logging.getLogger()
    before, level, hook = list(root.handlers), root.level, sys.excepthook
    noisy = {name: logging.getLogger(name).level
             for name in ("urllib3", "requests", "PIL", "asyncio", "paramiko")}

    def restore_root():
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()
        for handler in before:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(level)
        sys.excepthook = hook
        for name, saved in noisy.items():
            logging.getLogger(name).setLevel(saved)

    # Root/pipe cleanup is configured before production setup or allocation.
    with ExitStack() as stack:
        stack.callback(restore_root)
        for handler in before:
            root.removeHandler(handler)
        monkeypatch.setattr(app_logging.paths, "logs_dir", lambda: directory)
        app_logging.setup_logging("DEBUG", ceiling, backups, to_console=False, archive=False)
        read_fd, write_fd = os.pipe()
        stack.callback(os.close, write_fd)
        stream = os.fdopen(read_fd, "rb", buffering=0)
        stack.callback(stream.close)
        with monkeypatch.context() as child_endpoint:
            child_endpoint.setattr(processes, "stderr_pipe_descriptor", lambda: os.dup(write_fd))
            producer = player_host.setup_player_logging()
        stack.callback(producer.close)
        root.removeHandler(producer)
        root.setLevel(logging.DEBUG)
        # Same-process lab represents distinct logging roots. Only producer
        # sees these records; only collector sees the parent's file handler.
        logger = logging.getLogger("test.captured_player_child")
        handlers, child_level, propagate = list(logger.handlers), logger.level, logger.propagate

        def restore_child():
            logger.handlers[:] = handlers
            logger.setLevel(child_level)
            logger.propagate = propagate

        stack.callback(restore_child)
        logger.handlers[:] = [producer]
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        collector = PlayerLogReader(stream, 89123)
        stack.callback(collector.close)

        def drain():
            for _ in range(32):
                collector.drain()
                producer.flush()
                if not producer._pending and not producer._dropped:
                    collector.drain()
                    return
            raise AssertionError("controlled child pipe failed to drain")

        yield SimpleNamespace(logger=logger, drain=drain)
        drain()
        assert not list(directory.glob("player.log*")), "child retained its own file writer"
