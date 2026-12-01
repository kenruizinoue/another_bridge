"""Read-only file browsing for the phone's Files view.

``GET /files/roots`` lists the shared roots by name, ``GET /files/list``
lists one folder, ``GET /files/raw`` serves one file (with Range support,
so videos stream), ``GET /files/thumb`` serves a small copy of an image
(ticket 36), and ``GET /files/locate`` maps a path seen in a chat to a
root. All rules live in ``services/file_roots.py``; this router only
validates, calls it and translates its errors.

Caching (ticket 36): the phone adds ``v``, the file's modification time
from the listing, to raw and thumb URLs. A new version of the file gets a
new URL, so a response for a ``v`` URL may be kept for CACHE_FOREVER
seconds without asking again. Without ``v`` the old 5 minutes apply.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from config import (
    ANOTHER_BRIDGE_RATE_LIMIT_FILES,
    ANOTHER_BRIDGE_RATE_LIMIT_FILES_RAW,
    ANOTHER_BRIDGE_THUMBS_DIR,
)
from services.file_roots import FileBrowser, NotAllowed, NotFound
from services.rate_limiter import limiter
from services.thumbnails import Thumbnails

router = APIRouter()

_PATH_MAX = 4096
CACHE_SHORT = "private, max-age=300"
CACHE_FOREVER = "private, max-age=31536000, immutable"
_VERSION = Query(default=None, max_length=32, description="the file's modified time; makes the response cacheable")


def _browser(request: Request) -> FileBrowser:
    return getattr(request.app.state, "file_browser", None) or FileBrowser([])


def _thumbs(request: Request) -> Thumbnails:
    thumbs = getattr(request.app.state, "thumbnails", None)
    if thumbs is None:
        thumbs = request.app.state.thumbnails = Thumbnails(ANOTHER_BRIDGE_THUMBS_DIR)
    return thumbs


def _file(path, media_type: str, filename: str, version: str | None) -> FileResponse:
    return FileResponse(
        path,
        media_type=media_type,
        filename=filename,
        content_disposition_type="inline",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": CACHE_FOREVER if version else CACHE_SHORT,
        },
    )


def _error(exc: Exception) -> JSONResponse:
    if isinstance(exc, NotAllowed):
        return JSONResponse({"detail": "that path is not shared", "code": "not_shared"}, status_code=403)
    return JSONResponse({"detail": "not found", "code": "not_found"}, status_code=404)


@router.get("/files/roots")
@limiter.limit(ANOTHER_BRIDGE_RATE_LIMIT_FILES)
def list_roots(request: Request) -> dict:
    return {"roots": _browser(request).roots()}


@router.get("/files/list")
@limiter.limit(ANOTHER_BRIDGE_RATE_LIMIT_FILES)
def list_folder(
    request: Request,
    root: str = Query(min_length=1, max_length=64),
    path: str = Query(default="", max_length=_PATH_MAX),
):
    try:
        return _browser(request).list_dir(root, path)
    except (NotAllowed, NotFound) as exc:
        return _error(exc)


@router.get("/files/raw")
@limiter.limit(ANOTHER_BRIDGE_RATE_LIMIT_FILES_RAW)
def raw_file(
    request: Request,
    root: str = Query(min_length=1, max_length=64),
    path: str = Query(min_length=1, max_length=_PATH_MAX),
    v: str | None = _VERSION,
):
    try:
        real, media_type = _browser(request).resolve_file(root, path)
    except (NotAllowed, NotFound) as exc:
        return _error(exc)
    return _file(real, media_type, real.name, v)


@router.get("/files/thumb")
@limiter.limit(ANOTHER_BRIDGE_RATE_LIMIT_FILES_RAW)
def thumb_file(
    request: Request,
    root: str = Query(min_length=1, max_length=64),
    path: str = Query(min_length=1, max_length=_PATH_MAX),
    v: str | None = _VERSION,
):
    """A small JPEG of an image, for the file list. A small image, or one
    that can't be shrunk, comes back as it is. 404 for a file that is not
    an image."""
    try:
        browser = _browser(request)
        real, media_type = browser.resolve_file(root, path)
    except (NotAllowed, NotFound) as exc:
        return _error(exc)
    if not media_type.startswith("image/"):
        return _error(NotFound(path))
    small = _thumbs(request).get(real)
    if small is None:
        return _file(real, media_type, real.name, v)
    return _file(small, "image/jpeg", f"{real.stem}_thumb.jpg", v)


@router.get("/files/locate")
@limiter.limit(ANOTHER_BRIDGE_RATE_LIMIT_FILES)
def locate(request: Request, path: str = Query(min_length=1, max_length=_PATH_MAX)):
    try:
        return _browser(request).locate(path)
    except (NotAllowed, NotFound) as exc:
        return _error(exc)
