"""Incremental reading of Claude Code's append-only transcripts (ticket 35).

A transcript only grows at its end, so a reader that remembers where it
stopped reads only the new lines on the next request. Before ticket 35 the
bridge read the whole file again every time it changed: 4.5 s for the 2.6 GB
Gaming session on each phone poll during a live turn, plus 4.3 s more for
the model lookup on every send, holding Python's lock the whole time so
other requests waited too.

Screenshots make up most of a big transcript: base64 image data inside tool
results, stored twice per screenshot (``"data"`` in the message for the
model and ``"base64"`` in ``toolUseResult.file``), 96% of the Gaming
session on 2026-11-29. No view needs those bytes, so long base64 values
are cut out of a line before it is decoded.

A reader starts over from the top when the file is replaced, shrinks, or
the bytes just before its stopping point change. A torn last line (Claude
still writing it) is left for the next read.

A ``Fold`` turns events into whatever a view needs (a card, the turn list).
``TrackedTranscript`` keeps one fold current with one file; callers hold its
``lock`` while refreshing and reading the fold, since requests run on a
thread pool.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Generic, Optional, Protocol, TypeVar

# Only lines at least this long are searched for base64 values. Ordinary
# lines are a few KB; a screenshot line is hundreds of KB or more.
BIG_LINE_BYTES = 64 * 1024
# Values at most this long are kept as they are.
KEEP_VALUE_BYTES = 256
# Bytes kept from just before the stopping point, to notice a rewrite.
TAIL_BYTES = 64
# Read size. Python's readline on multi-MB lines was 3x slower than this.
CHUNK_BYTES = 8 * 1024 * 1024

# Keys whose long string values are base64 payloads.
_BASE64_KEYS = (b'"data":"', b'"base64":"')


def _strip_key(line: bytes, key: bytes) -> bytes:
    parts: list[bytes] = []
    copied = 0  # line[:copied] is already in parts
    search = 0
    while True:
        i = line.find(key, search)
        if i < 0:
            break
        start = i + len(key)
        end = line.find(b'"', start)
        if end < 0:
            break
        if end - start > KEEP_VALUE_BYTES:
            parts.append(line[copied:start])
            copied = end  # drop the value, keep its closing quote
        search = end
    if not parts:
        return line
    parts.append(line[copied:])
    return b"".join(parts)


def strip_base64(line: bytes) -> bytes:
    """``line`` with every long ``"data":"..."`` and ``"base64":"..."``
    value emptied.

    Only lines of BIG_LINE_BYTES or more are touched. Base64 has no quote
    or backslash, so cutting at the next quote keeps the line valid JSON.
    Claude Code writes compact JSON, so a key is always exactly
    ``"data":"``; inside a JSON string the same text is escaped
    (``\\"data\\":\\"``) and never matches. A long value that is not
    base64 and holds an escaped quote would be cut wrong; the line then
    fails to decode and ``parse_line`` decodes the untouched line instead."""
    if len(line) < BIG_LINE_BYTES:
        return line
    for key in _BASE64_KEYS:
        line = _strip_key(line, key)
    return line


def complete_lines(fh, chunk_bytes: int = CHUNK_BYTES):
    """Yield each whole line (newline included) from the file's current
    position, in big reads. A last line with no newline is not yielded."""
    buf = b""
    scan = 0  # where to look for the next newline in buf
    while True:
        chunk = fh.read(chunk_bytes)
        if not chunk:
            return
        buf = buf + chunk if buf else chunk
        start = 0
        while True:
            nl = buf.find(b"\n", max(start, scan))
            if nl < 0:
                break
            yield buf[start : nl + 1]
            start = nl + 1
        buf = buf[start:]
        scan = len(buf)


def parse_line(raw: bytes) -> Optional[dict]:
    """One transcript line as an event dict, None for blank or bad lines.
    Falls back to the untouched line if the slimmed one fails to decode."""
    if raw.isspace() or not raw:
        return None
    slim = strip_base64(raw)
    try:
        event = json.loads(slim)
    except (ValueError, TypeError):
        if slim is raw:
            return None
        try:
            event = json.loads(raw)
        except (ValueError, TypeError):
            return None
    return event if isinstance(event, dict) else None


class Fold(Protocol):
    def reset(self) -> None:
        """Forget everything (the reader is starting from the top)."""

    def feed(self, event: dict) -> None:
        """Take the next event, oldest first."""


F = TypeVar("F", bound=Fold)


class TrackedTranscript(Generic[F]):
    """One fold kept current with one transcript file."""

    def __init__(self, fold: F) -> None:
        self.fold = fold
        self.lock = threading.Lock()
        self._offset = 0  # bytes consumed: always just after a newline
        self._tail = b""  # the TAIL_BYTES before _offset
        self._stamp: Optional[tuple[int, int, int]] = None  # inode, size, mtime_ns

    def refresh(self, path: Path) -> Optional[os.stat_result]:
        """Feed the fold every complete line added since the last call.
        Returns the file's stat, or None when it can't be read (the fold is
        then empty). Call with ``lock`` held."""
        try:
            st = path.stat()
        except OSError:
            self._forget()
            return None
        stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
        if stamp == self._stamp:
            return st
        try:
            with path.open("rb") as fh:
                if self._must_restart(fh, st):
                    self._forget()
                fh.seek(self._offset)
                pos = self._offset
                for raw in complete_lines(fh):
                    # A torn last line (no newline yet) is not yielded; it
                    # is read once it is whole.
                    pos += len(raw)
                    event = parse_line(raw)
                    if event is not None:
                        self.fold.feed(event)
                if pos != self._offset:
                    keep = min(TAIL_BYTES, pos)
                    fh.seek(pos - keep)
                    self._tail = fh.read(keep)
                    self._offset = pos
        except OSError:
            self._forget()
            return None
        except Exception:
            # A half-fed fold must never be read again as if it were whole.
            self._forget()
            raise
        self._stamp = stamp
        return st

    def _must_restart(self, fh, st: os.stat_result) -> bool:
        if self._stamp is None:
            return self._offset != 0
        if st.st_ino != self._stamp[0] or st.st_size < self._offset:
            return True
        if self._tail:
            fh.seek(self._offset - len(self._tail))
            return fh.read(len(self._tail)) != self._tail
        return False

    def _forget(self) -> None:
        self.fold.reset()
        self._offset = 0
        self._tail = b""
        self._stamp = None
