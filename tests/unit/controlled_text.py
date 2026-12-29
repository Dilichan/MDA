"""Lazy TextIO-shaped pipe for controlled producers in tool-owner tests."""
from __future__ import annotations


class IteratedText:
    def __init__(self, pieces):
        self._pieces = iter(pieces)
        self._pending = ""
        self._eof = False

    def readline(self, size=-1):
        if size == 0:
            return ""
        answer = []
        remaining = size
        while remaining != 0:
            if not self._pending:
                if self._eof:
                    break
                try:
                    self._pending = next(self._pieces)
                except StopIteration:
                    self._eof = True
                    break
                if not self._pending:
                    continue
            newline = self._pending.find("\n")
            length = newline + 1 if newline >= 0 else len(self._pending)
            if remaining > 0:
                length = min(length, remaining)
            piece, self._pending = self._pending[:length], self._pending[length:]
            answer.append(piece)
            if remaining > 0:
                remaining -= len(piece)
            if piece.endswith("\n"):
                break
        return "".join(answer)

    def __iter__(self):
        return self

    def __next__(self):
        line = self.readline()
        if not line:
            raise StopIteration
        return line
