"""Durable rename intents for the existing publication transaction owner."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from mediadl.services import cleanup
from mediadl.utils import paths, state_file

log = logging.getLogger(__name__)
MAX_JOURNAL_BYTES = 4 * 1024 * 1024
MAX_JOURNAL_MOVES = 10000

Identity = tuple[int, int, int, int]
Move = tuple[Path, Path, Identity]


def journal_root() -> Path:
    return paths.app_data_dir() / "recovery" / "publication"


class PublicationJournal:
    """Write intent before rename; commit before destructive backup cleanup."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (journal_root() / f"{cleanup.own_name()}.json")
        self.moves: list[Move] = []
        self.committed = False
        self.disposable: set[Identity] = set()

    def before_move(self, source: Path, target: Path, identity: Identity) -> None:
        if len(self.moves) >= MAX_JOURNAL_MOVES:
            raise OSError("Publication recovery journal is full")
        self.moves.append((source.absolute(), target.absolute(), identity))
        self._save()

    def commit(self, disposable: set[Identity]) -> None:
        self.disposable = disposable
        self.committed = True
        try:
            self._save()
        except BaseException:
            self.committed = False
            raise

    def _save(self) -> None:
        if not self.moves:
            return
        data = json.dumps({
            "version": 1, "committed": self.committed,
            "disposable": [list(identity) for identity in sorted(self.disposable)],
            "moves": [[str(source), str(target), list(identity)]
                      for source, target, identity in self.moves],
        }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(data) > MAX_JOURNAL_BYTES:
            raise OSError("Publication recovery journal is too large")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_suffix(".tmp")
        try:
            with temporary.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            state_file.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)

    def finish(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            log.warning("Журнал завершённой публикации будет убран при следующем запуске")

    @classmethod
    def read(cls, path: Path) -> PublicationJournal:
        if path.is_symlink() or path.stat().st_size > MAX_JOURNAL_BYTES:
            raise ValueError("Invalid publication journal")
        value = json.loads(path.read_bytes())
        if (not isinstance(value, dict) or value.get("version") != 1
                or type(value.get("committed")) is not bool):
            raise ValueError("Invalid publication journal version")
        moves = value.get("moves")
        if not isinstance(moves, list) or len(moves) > MAX_JOURNAL_MOVES:
            raise ValueError("Invalid publication moves")
        journal = cls(path)
        journal.committed = value["committed"]
        disposable = value.get("disposable", [])
        if not isinstance(disposable, list) or len(disposable) > MAX_JOURNAL_MOVES:
            raise ValueError("Invalid disposable identities")
        for identity in disposable:
            if (not isinstance(identity, list) or len(identity) != 4
                    or any(type(number) is not int for number in identity)):
                raise ValueError("Invalid disposable identity")
            journal.disposable.add((identity[0], identity[1], identity[2], identity[3]))
        for move in moves:
            if not isinstance(move, list) or len(move) != 3:
                raise ValueError("Invalid publication move")
            source, target, identity = move
            if (not isinstance(source, str) or not isinstance(target, str)
                    or not Path(source).is_absolute() or not Path(target).is_absolute()
                    or not isinstance(identity, list) or len(identity) != 4
                    or any(type(number) is not int for number in identity)):
                raise ValueError("Invalid publication move identity")
            journal.moves.append((Path(source), Path(target),
                                  (identity[0], identity[1], identity[2], identity[3])))
        return journal
