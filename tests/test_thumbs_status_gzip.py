"""Ticket 36: lighter files, one request per check, gzip for JSON.

Thumbnails are made by a stand-in for macOS's ``sips`` (CI runs on
Linux); one test runs the real ``sips`` when the Mac has it. Fixture
files live under tmp_path.
"""

from __future__ import annotations

import gzip
import json
import os
import time
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient

from auth import verify_phone_key
from routers import files as files_router
from routers import sessions as sessions_router
from services.compression import JSONGzipMiddleware
from services.file_roots import FileBrowser, parse_roots
from services.session_index import SessionIndex
from services.thumbnails import SMALL_IMAGE_BYTES, Thumbnails

PHONE = "p" * 40
H = {"X-Coder-Key": PHONE}
BIG = SMALL_IMAGE_BYTES + 1


def _fake_sips(tmp_path: Path, *, fail: bool = False) -> tuple[str, Path]:
    """A sips stand-in that writes a tiny "JPEG" to --out and logs each call."""
    calls = tmp_path / "sips_calls.txt"
    script = tmp_path / ("sips_fail" if fail else "sips")
    body = "exit 1\n" if fail else 'for a; do out="$a"; done\nprintf THUMB > "$out"\n'
    script.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n{body}')
    script.chmod(0o755)
    return str(script), calls


def _calls(calls: Path) -> int:
    return len(calls.read_text().splitlines()) if calls.exists() else 0


@pytest.fixture
def image(tmp_path: Path) -> Path:
    path = tmp_path / "files" / "cover.png"
    path.parent.mkdir()
    path.write_bytes(b"\x89PNG" + b"\x00" * BIG)
    return path


# ── Thumbnails ───────────────────────────────────────────────────────


def test_a_thumbnail_is_made_once_and_kept(tmp_path: Path, image: Path) -> None:
    sips, calls = _fake_sips(tmp_path)
    thumbs = Thumbnails(tmp_path / "thumbs", sips=sips)
    first = thumbs.get(image)
    assert first is not None and first.read_bytes() == b"THUMB"
    assert first.is_relative_to(tmp_path / "thumbs")
    assert thumbs.get(image) == first
    assert _calls(calls) == 1
    args = calls.read_text().split()
    assert args[:6] == ["-s", "format", "jpeg", "-s", "formatOptions", "70"]
    assert args[6:8] == ["-Z", "256"] and args[8] == str(image)


def test_an_edited_image_gets_a_new_thumbnail(tmp_path: Path, image: Path) -> None:
    sips, calls = _fake_sips(tmp_path)
    thumbs = Thumbnails(tmp_path / "thumbs", sips=sips)
    first = thumbs.get(image)
    image.write_bytes(b"\x89PNG" + b"\x01" * (BIG + 10))
    second = thumbs.get(image)
    assert second is not None and second != first
    assert _calls(calls) == 2


def test_a_small_image_is_served_as_it_is(tmp_path: Path) -> None:
    sips, calls = _fake_sips(tmp_path)
    small = tmp_path / "icon.png"
    small.write_bytes(b"\x89PNG" + b"\x00" * 100)
    assert Thumbnails(tmp_path / "thumbs", sips=sips).get(small) is None
    assert _calls(calls) == 0


def test_a_failed_sips_leaves_nothing_behind(tmp_path: Path, image: Path) -> None:
    sips, calls = _fake_sips(tmp_path, fail=True)
    thumbs = Thumbnails(tmp_path / "thumbs", sips=sips)
    assert thumbs.get(image) is None
    assert _calls(calls) == 1
    assert list((tmp_path / "thumbs").rglob("*.jpg")) == []


def test_a_missing_sips_or_file_gives_none(tmp_path: Path, image: Path) -> None:
    assert Thumbnails(tmp_path / "thumbs", sips=str(tmp_path / "nope")).get(image) is None
    assert Thumbnails(tmp_path / "thumbs").get(tmp_path / "gone.png") is None


def test_prune_drops_unused_thumbnails_and_stale_temp_files(tmp_path: Path, image: Path) -> None:
    sips, _ = _fake_sips(tmp_path)
    thumbs = Thumbnails(tmp_path / "thumbs", sips=sips)
    kept = thumbs.get(image)
    folder = kept.parent
    old = folder / "old.jpg"
    old.write_bytes(b"x")
    stale_tmp = folder / ".half.1.2.jpg"
    stale_tmp.write_bytes(b"x")
    fresh_tmp = folder / ".writing.1.2.jpg"
    fresh_tmp.write_bytes(b"x")
    long_ago = time.time() - 90 * 86400
    for p in (old, stale_tmp):
        os.utime(p, (long_ago, long_ago))
    assert thumbs.prune(days=60) == 2
    assert kept.exists() and fresh_tmp.exists()
    assert not old.exists() and not stale_tmp.exists()


def test_a_hit_keeps_a_thumbnail_through_prune(tmp_path: Path, image: Path) -> None:
    sips, _ = _fake_sips(tmp_path)
    thumbs = Thumbnails(tmp_path / "thumbs", sips=sips)
    made = thumbs.get(image)
    long_ago = time.time() - 90 * 86400
    os.utime(made, (long_ago, long_ago))
    thumbs.get(image)  # asked for again
    assert thumbs.prune(days=60) == 0


@pytest.mark.skipif(not Path("/usr/bin/sips").exists(), reason="macOS sips only")
def test_the_real_sips_makes_a_small_jpeg(tmp_path: Path) -> None:
    src = tmp_path / "big.bmp"
    w, h = 800, 600  # an uncompressed BMP, so it is well over SMALL_IMAGE_BYTES
    row = bytes([0, 128, 255]) * w
    pixels = row * h
    header = b"BM" + (54 + len(pixels)).to_bytes(4, "little") + b"\0\0\0\0" + (54).to_bytes(4, "little")
    info = (40).to_bytes(4, "little") + w.to_bytes(4, "little") + h.to_bytes(4, "little")
    info += (1).to_bytes(2, "little") + (24).to_bytes(2, "little") + b"\0" * 24
    src.write_bytes(header + info + pixels)
    out = Thumbnails(tmp_path / "thumbs").get(src)
    assert out is not None
    data = out.read_bytes()
    assert data[:2] == b"\xff\xd8"  # a JPEG
    assert len(data) < 20_000 < src.stat().st_size


# ── Files over HTTP ──────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    reel = home / "agent_outputs" / "reel"
    reel.mkdir(parents=True)
    (reel / "reel_cover.png").write_bytes(b"\x89PNG" + b"\x00" * BIG)
    (reel / "icon.png").write_bytes(b"\x89PNG" + b"\x00" * 100)
    (reel / "post.txt").write_text("caption\n")
    (reel / "clip.mp4").write_bytes(b"\x00" * 5000)
    return home


@pytest.fixture
def files_client(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("ANOTHER_BRIDGE_PHONE_KEY", PHONE)
    sips, _ = _fake_sips(tmp_path)
    app = FastAPI()
    app.state.file_browser = FileBrowser(parse_roots("outputs=~/agent_outputs", home=home), home=home)
    app.state.thumbnails = Thumbnails(tmp_path / "thumbs", sips=sips)
    app.include_router(files_router.router, dependencies=[Depends(verify_phone_key)])
    return TestClient(app)


def _get(client: TestClient, route: str, path: str, **extra) -> object:
    return client.get(route, params={"root": "outputs", "path": path, **extra}, headers=H)


def test_thumb_serves_a_small_jpeg_cached_for_good_with_a_version(files_client: TestClient) -> None:
    resp = _get(files_client, "/files/thumb", "reel/reel_cover.png", v="1764500000.5")
    assert resp.status_code == 200
    assert resp.content == b"THUMB"
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers["cache-control"] == files_router.CACHE_FOREVER
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_thumb_without_a_version_is_cached_briefly(files_client: TestClient) -> None:
    resp = _get(files_client, "/files/thumb", "reel/reel_cover.png")
    assert resp.headers["cache-control"] == files_router.CACHE_SHORT


def test_thumb_of_a_small_image_is_the_image(files_client: TestClient) -> None:
    resp = _get(files_client, "/files/thumb", "reel/icon.png")
    assert resp.status_code == 200
    assert resp.content.startswith(b"\x89PNG")
    assert resp.headers["content-type"] == "image/png"


def test_thumb_refuses_non_images_and_unshared_paths(files_client: TestClient) -> None:
    assert _get(files_client, "/files/thumb", "reel/post.txt").status_code == 404
    assert _get(files_client, "/files/thumb", "../elsewhere.png").status_code == 403
    assert _get(files_client, "/files/thumb", "reel/missing.png").status_code == 404
    assert files_client.get("/files/thumb", params={"root": "outputs", "path": "reel/reel_cover.png"}).status_code == 401


def test_thumb_falls_back_to_the_original_when_sips_fails(home: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANOTHER_BRIDGE_PHONE_KEY", PHONE)
    sips, _ = _fake_sips(tmp_path, fail=True)
    app = FastAPI()
    app.state.file_browser = FileBrowser(parse_roots("outputs=~/agent_outputs", home=home), home=home)
    app.state.thumbnails = Thumbnails(tmp_path / "thumbs", sips=sips)
    app.include_router(files_router.router, dependencies=[Depends(verify_phone_key)])
    resp = _get(TestClient(app), "/files/thumb", "reel/reel_cover.png")
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png"
    assert len(resp.content) == 4 + BIG


def test_raw_with_a_version_is_cached_for_good_and_still_ranges(files_client: TestClient) -> None:
    resp = _get(files_client, "/files/raw", "reel/post.txt", v="1")
    assert resp.headers["cache-control"] == files_router.CACHE_FOREVER
    assert _get(files_client, "/files/raw", "reel/post.txt").headers["cache-control"] == files_router.CACHE_SHORT
    ranged = files_client.get(
        "/files/raw", params={"root": "outputs", "path": "reel/clip.mp4", "v": "1"}, headers={**H, "Range": "bytes=0-9"}
    )
    assert ranged.status_code == 206 and len(ranged.content) == 10


def test_a_folder_lists_its_covers_modified_time(home: Path) -> None:
    browser = FileBrowser(parse_roots("outputs=~/agent_outputs", home=home), home=home)
    cover = home / "agent_outputs" / "reel" / "reel_cover.png"
    os.utime(cover, (1_764_000_000, 1_764_000_000))
    reel = browser.list_dir("outputs", "")["entries"][0]
    assert reel["preview"] == "reel/reel_cover.png"
    assert reel["preview_modified"] == 1_764_000_000
    (home / "agent_outputs" / "empty").mkdir()
    empty = {e["name"]: e for e in browser.list_dir("outputs", "")["entries"]}["empty"]
    assert empty["preview"] is None and empty["preview_modified"] is None


# ── One request per check ────────────────────────────────────────────


@pytest.fixture
def sessions_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    project = tmp_path / "projects" / "-Users-dev-proj"
    project.mkdir(parents=True)
    event = {"type": "user", "cwd": "/Users/dev/proj", "timestamp": "2026-11-30T10:00:00Z", "message": {"role": "user", "content": "hi"}}
    (project / "s1.jsonl").write_text(json.dumps(event) + "\n")
    monkeypatch.setattr(sessions_router, "session_index", SessionIndex(projects_dir=tmp_path / "projects"))
    app = FastAPI()
    app.include_router(sessions_router.router)
    return TestClient(app)


def test_with_status_adds_the_resume_status(sessions_client: TestClient) -> None:
    body = sessions_client.get("/sessions/s1/messages?after=0&with_status=true").json()
    alone = sessions_client.get("/sessions/s1/resume/status").json()
    assert body["messages"] == [] and body["after"] == 0
    assert body["status"] == alone
    assert body["status"]["running"] is False and body["status"]["queue_count"] == 0


def test_without_with_status_there_is_no_status(sessions_client: TestClient) -> None:
    assert "status" not in sessions_client.get("/sessions/s1/messages").json()


def test_with_status_reports_a_running_turn(sessions_client: TestClient, monkeypatch) -> None:
    monkeypatch.setitem(sessions_router._running_resumes, "s1", 1_764_500_000.0)
    status = sessions_client.get("/sessions/s1/messages?with_status=1").json()["status"]
    assert status["running"] is True and status["started_at"] == 1_764_500_000.0


def test_with_status_on_an_unknown_session_is_a_404(sessions_client: TestClient) -> None:
    assert sessions_client.get("/sessions/nope/messages?with_status=1").status_code == 404


# ── Gzip for JSON only ───────────────────────────────────────────────


@pytest.fixture
def gzip_client(tmp_path: Path) -> TestClient:
    big = {"text": "word " * 2000}
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"\x00" * 50_000)
    app = FastAPI()
    app.add_middleware(JSONGzipMiddleware)

    @app.get("/big")
    def big_json() -> dict:
        return big

    @app.get("/small")
    def small_json() -> dict:
        return {"ok": True}

    @app.get("/text")
    def text() -> PlainTextResponse:
        return PlainTextResponse("x" * 5000)

    @app.get("/stream")
    def stream() -> StreamingResponse:
        return StreamingResponse(iter([b"data: one\n\n", b"data: two\n\n"]), media_type="text/event-stream")

    @app.get("/json-stream")
    def json_stream() -> StreamingResponse:
        return StreamingResponse(iter([b'{"a":', b'"' + b"x" * 5000 + b'"}']), media_type="application/json")

    @app.get("/file")
    def file():
        from fastapi.responses import FileResponse

        return FileResponse(video, media_type="video/mp4")

    @app.get("/already")
    def already() -> JSONResponse:
        return JSONResponse({"t": "y" * 5000}, headers={"Content-Encoding": "identity"})

    return TestClient(app)


def test_big_json_is_gzipped(gzip_client: TestClient) -> None:
    resp = gzip_client.get("/big", headers={"Accept-Encoding": "gzip"})
    assert resp.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in resp.headers["vary"].lower()
    assert resp.json() == {"text": "word " * 2000}  # httpx unpacks it
    assert int(resp.headers["content-length"]) < 1000


def test_raw_gzip_bytes_are_valid(gzip_client: TestClient) -> None:
    with gzip_client.stream("GET", "/big", headers={"Accept-Encoding": "gzip"}) as resp:
        packed = b"".join(resp.iter_raw())
    assert json.loads(gzip.decompress(packed)) == {"text": "word " * 2000}


@pytest.mark.parametrize("route", ["/small", "/text", "/stream", "/json-stream", "/file", "/already"])
def test_everything_else_passes_untouched(gzip_client: TestClient, route: str) -> None:
    resp = gzip_client.get(route, headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") in (None, "identity")


def test_no_gzip_unless_asked(gzip_client: TestClient) -> None:
    resp = gzip_client.get("/big", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in resp.headers
    assert resp.json() == {"text": "word " * 2000}


def test_ranged_video_stays_exact(gzip_client: TestClient) -> None:
    resp = gzip_client.get("/file", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-99"})
    assert resp.status_code == 206 and len(resp.content) == 100
    assert "content-encoding" not in resp.headers


def test_the_bridge_app_has_the_middleware() -> None:
    import main

    assert any(m.cls is JSONGzipMiddleware for m in main.app.user_middleware)
