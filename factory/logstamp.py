"""Every line a long-running process writes starts with when it was written.

The board runs as a service for days, and its log is its stdout and stderr (setup/install-board-service.sh).
Its loops (keepalive, watch, the machine monitor, the cleaner) print short lines without a time, which cannot be
matched to runs or events afterwards. Instead of a time in every print, the board's stdout and stderr are wrapped
once at its start: each line gets an ISO 8601 time in UTC in front, tracebacks of threads included.
"""
from __future__ import annotations

import sys
import threading

from . import events


class Stamped:
    """A text stream that puts `clock()` and a space in front of every line written to `stream`."""

    def __init__(self, stream, clock=events.now):
        self.stream, self.clock = stream, clock
        self._fresh = True   # the next character starts a line
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        if not text:
            return 0
        with self._lock:   # print() writes the text and its line end separately: keep the state consistent
            out, parts = [], text.split("\n")
            for i, part in enumerate(parts):
                last = i == len(parts) - 1
                if last and not part:
                    break   # the text ended with a line end: the next write starts a line
                if self._fresh:
                    out.append(f"{self.clock()} ")
                out.append(part if last else part + "\n")
                self._fresh = not last
            self.stream.write("".join(out))
        return len(text)

    def writelines(self, lines) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        self.stream.flush()

    def __getattr__(self, name):   # encoding, fileno, isatty, buffer: those of the stream underneath
        if name == "stream":   # not set yet (a copy in the making): no endless lookup
            raise AttributeError(name)
        return getattr(self.stream, name)


def install() -> None:
    """Stamp everything this process prints from now on. Once is enough: a second call changes nothing."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and not isinstance(stream, Stamped):
            setattr(sys, name, Stamped(stream))
