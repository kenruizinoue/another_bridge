"""Gzip for JSON responses only (ticket 36).

Chat pages and the session list are 9 to 16 KB of JSON and shrink to a
quarter with gzip, which matters on a phone connection. Starlette's own
GZipMiddleware would also compress files, including the ranged 206
responses that stream video, where a compressed body no longer matches
its Content-Range, and the live reply stream would wait for whole chunks.
So this middleware touches nothing but a complete ``application/json``
body of at least MINIMUM_BYTES, when the client accepts gzip. iOS asks
for gzip and unpacks it by itself, so the app needs no change.
"""

from __future__ import annotations

import gzip

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MINIMUM_BYTES = 1024
LEVEL = 6  # fast, and within a few percent of level 9 on this JSON


def _accepts_gzip(scope: Scope) -> bool:
    return "gzip" in Headers(scope=scope).get("accept-encoding", "").lower()


class JSONGzipMiddleware:
    def __init__(self, app: ASGIApp, minimum_bytes: int = MINIMUM_BYTES, level: int = LEVEL) -> None:
        self.app = app
        self.minimum_bytes = minimum_bytes
        self.level = level

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _accepts_gzip(scope):
            await self.app(scope, receive, send)
            return

        held: Message | None = None  # a JSON response's start, until its body is seen

        async def send_wrapper(message: Message) -> None:
            nonlocal held
            if message["type"] == "http.response.start":
                headers = Headers(raw=message["headers"])
                if headers.get("content-type", "").startswith("application/json") and "content-encoding" not in headers:
                    held = message
                    return
                await send(message)
                return
            if message["type"] != "http.response.body" or held is None:
                await send(message)
                return
            start, held = held, None
            body = message.get("body", b"")
            if message.get("more_body", False) or len(body) < self.minimum_bytes:
                # Streamed or small: send it on untouched.
                await send(start)
                await send(message)
                return
            packed = gzip.compress(body, compresslevel=self.level)
            headers = MutableHeaders(raw=list(start["headers"]))
            headers["Content-Encoding"] = "gzip"
            headers["Content-Length"] = str(len(packed))
            headers.add_vary_header("Accept-Encoding")
            await send({**start, "headers": headers.raw})
            await send({"type": "http.response.body", "body": packed, "more_body": False})

        await self.app(scope, receive, send_wrapper)
