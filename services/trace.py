"""One timeline of what the phone and the bridge did (ticket 52), to find out
afterwards why something was slow or went wrong.

The app sends its events to POST /trace in small batches. The bridge adds its
own: every request, every line it logs, and each step of a message on its way
into the Mac tab. All go to one file a day, ``<trace dir>/2026-12-30.jsonl``.
``scripts/trace_view.py`` prints them.

The files hold what Ken said, so they stay on the Mac, only his user can read
them, and they are deleted after ANOTHER_BRIDGE_TRACE_DAYS. Keys and request
bodies are never written. Tracing never breaks or delays what it watches:
every failure is swallowed.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from config import ANOTHER_BRIDGE_TRACE_DAYS, ANOTHER_BRIDGE_TRACE_DIR

MAX_TEXT = 600
MAX_DAY_BYTES = 100 * 1024 * 1024
_SECRET = ("key", "token", "secret", "password", "authorization")

folder: Path = ANOTHER_BRIDGE_TRACE_DIR
days: int = ANOTHER_BRIDGE_TRACE_DAYS
_guard = threading.Lock()
_cleaned = ""


def _plain(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, dict) and depth < 3:
        return {
            str(k)[:60]: "(hidden)" if any(w in str(k).lower() for w in _SECRET) else _plain(v, depth + 1)
            for k, v in list(value.items())[:40]
        }
    if isinstance(value, (list, tuple)) and depth < 3:
        return [_plain(v, depth + 1) for v in value[:40]]
    text = str(value)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"


def _write(lines: list[dict]) -> None:
    global _cleaned
    if days <= 0 or not lines:
        return
    try:
        day = datetime.now().strftime("%Y-%m-%d")
        body = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines).encode()
        with _guard:
            if _cleaned != day:
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                _clean(day)
                _cleaned = day
            fd = os.open(folder / f"{day}.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                if os.fstat(fd).st_size < MAX_DAY_BYTES:
                    os.write(fd, body)
            finally:
                os.close(fd)
    except (OSError, ValueError, TypeError):
        pass


def _clean(today: str) -> None:
    oldest = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    for f in folder.glob("????-??-??.jsonl"):
        if f.stem < oldest:
            f.unlink(missing_ok=True)


def event(name: str, session_id: str = "", **data: Any) -> None:
    """Something the bridge did, now."""
    _write([{"t": round(time.time(), 3), "from": "bridge", "e": name, "s": session_id, **_plain(data)}])


def from_phone(run: str, app: str, sent_at: float, events: list[dict]) -> int:
    """A batch from the app. ``skew``: how far the phone's clock is behind
    this Mac's, with the trip here in it."""
    skew = round(time.time() - sent_at, 3)
    _write([
        {**_plain(e), "t": e["t"], "from": "phone", "e": str(e["e"])[:60], "run": run, "app": app, "skew": skew}
        for e in events
        if isinstance(e.get("t"), (int, float)) and e.get("e")
    ])
    return len(events)


def log_tap(_logger: Any, method: str, data: dict) -> dict:
    """A structlog step: what is logged is in the timeline too."""
    rest = {k: v for k, v in data.items() if k not in ("event", "session_id", "level", "timestamp", "t", "e", "s", "from")}
    if method in ("warning", "error", "critical"):
        rest["level"] = method
    event(str(data.get("event") or "log"), str(data.get("session_id") or ""), **{f"{k}": v for k, v in rest.items() if k != "name"})
    return data


class TraceMiddleware:
    """Every request with its status and time. Never the body or headers."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or path in ("/trace", "/health"):
            await self.app(scope, receive, send)
            return
        began = time.monotonic()
        status = 0

        async def noted(message: dict) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, noted)
        finally:
            parts = path.split("/")
            event(
                "http", parts[2] if len(parts) > 2 and parts[1] == "sessions" else "",
                method=scope.get("method"), path=path, status=status, ms=round((time.monotonic() - began) * 1000),
            )
