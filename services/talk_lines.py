"""The lines of a reply as Claude finishes them (ticket 57), from the
MessageDisplay hook (scripts/talk_lines.sh). The screen of a tab in the
background is up to a second old and takes a quarter of a second to read;
these are here at once. The hook writes one small file per batch, and only
while the file ``on`` exists, so nothing is kept when no phone waits."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

DIR = Path(os.environ.get("ANOTHER_BRIDGE_TALK_LINES") or Path.home() / ".another_coder" / "talk_lines")

_guard = threading.Lock()
_waiting: dict[str, list[dict]] = {}  # session -> batches not taken yet


def clear() -> None:
    """Nobody waits: the hook does nothing from now on."""
    with _guard:
        _waiting.clear()
        _off()


def _off() -> None:
    if DIR.is_dir():
        (DIR / "on").unlink(missing_ok=True)
        for old in [*DIR.glob("*.json"), *DIR.glob("*.part")]:
            old.unlink(missing_ok=True)


def start(session_id: str) -> None:
    with _guard:
        if not _waiting:
            DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            _off()
            (DIR / "on").touch(mode=0o600)
        _waiting.setdefault(session_id, [])


def stop(session_id: str) -> None:
    with _guard:
        _waiting.pop(session_id, None)
        if not _waiting:
            _off()


def take(session_id: str) -> list[dict]:
    """The new batches of this session, in order."""
    with _guard:
        for file in DIR.glob("*.json"):
            try:
                batch = json.loads(file.read_text())
            except (OSError, ValueError):
                batch = None
            file.unlink(missing_ok=True)
            if isinstance(batch, dict) and batch.get("session_id") in _waiting:
                _waiting[batch["session_id"]].append(batch)
        got = _waiting.get(session_id) or []
        if got:
            _waiting[session_id] = []
        return sorted(got, key=lambda b: int(b.get("index") or 0))
