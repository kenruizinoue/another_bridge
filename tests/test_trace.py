"""The timeline of phone and bridge events (ticket 52)."""

from __future__ import annotations

import json
import stat
import time
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import trace as trace_router
from scripts import trace_view
from services import trace


def _lines() -> list[dict]:
    return [json.loads(raw) for f in sorted(trace.folder.glob("*.jsonl")) for raw in f.read_text().splitlines()]


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(trace_router.router)

    @app.get("/sessions/{sid}/messages")
    def messages(sid: str) -> dict:
        return {}

    app.add_middleware(trace.TraceMiddleware)
    return TestClient(app)


def _batch(events: list[dict], late: float = 0.0) -> dict:
    return {"run": "r1", "app": "1.35.0", "sent_at": time.time() - late, "events": events}


def test_phone_and_bridge_events_share_one_private_file(client: TestClient) -> None:
    assert client.post("/trace", json=_batch([{"t": time.time(), "e": "talk.send", "s": "abc", "text": "hi"}])).json() == {"kept": 1}
    client.get("/sessions/abc/messages?after=3")
    phone, http = _lines()
    assert (phone["from"], phone["e"], phone["text"], phone["app"]) == ("phone", "talk.send", "hi", "1.35.0")
    assert (http["from"], http["s"], http["status"], http["path"]) == ("bridge", "abc", 200, "/sessions/abc/messages")
    f = next(trace.folder.glob("*.jsonl"))
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_secrets_are_hidden_and_long_text_is_cut() -> None:
    trace.event("x", api_key="abc123", nested={"Token": "zzz"}, text="a" * 5000)
    raw = next(trace.folder.glob("*.jsonl")).read_text()
    assert "abc123" not in raw and "zzz" not in raw and len(raw) < 1000


def test_old_days_go_and_zero_days_is_off(monkeypatch) -> None:
    old, other = trace.folder / "2020-01-01.jsonl", trace.folder / "notes.txt"
    old.write_text("{}\n")
    other.write_text("mine")
    trace.event("now")
    assert not old.exists() and other.exists() and len(_lines()) == 1
    monkeypatch.setattr(trace, "days", 0)
    trace.event("off")
    assert len(_lines()) == 1


def test_a_trace_that_cannot_be_written_breaks_nothing(monkeypatch, tmp_path) -> None:
    blocked = tmp_path / "file"
    blocked.write_text("")
    monkeypatch.setattr(trace, "folder", blocked / "trace")
    trace.event("x", odd=object())
    assert trace.log_tap(None, "error", {"event": "a.b", "name": "n", "reason": "r"}) == {"event": "a.b", "name": "n", "reason": "r"}


def test_what_is_logged_is_in_the_timeline() -> None:
    trace.log_tap(None, "warning", {"event": "synced.unconfirmed", "session_id": "abc", "chars": 5})
    (line,) = _lines()
    assert (line["e"], line["s"], line["chars"], line["level"]) == ("synced.unconfirmed", "abc", 5, "warning")


def test_the_viewer_sets_the_clocks_and_times_a_spoken_message(capsys) -> None:
    now = time.time() - 60
    phone = now - 100  # its clock is 100 s behind
    trace._write([
        {"t": phone + 1, "from": "phone", "e": "talk.words", "s": "abc", "run": "r", "skew": 100.0},
        {"t": phone + 3.5, "from": "phone", "e": "talk.send", "s": "abc", "text": "hello", "run": "r", "skew": 100.4},
        {"t": now + 3.7, "from": "bridge", "e": "queue.add", "s": "abc"},
        {"t": now + 4.5, "from": "bridge", "e": "synced.typing", "s": "abc"},
        {"t": now + 9, "from": "bridge", "e": "talk.answer", "s": "abc"},
        {"t": phone + 9.8, "from": "phone", "e": "speech.sound", "s": "abc", "run": "r", "skew": 100.0},
        {"t": now + 10, "from": "bridge", "e": "http", "method": "GET", "path": "/sessions/abc/messages", "status": 200, "ms": 9},
    ])
    assert trace_view.main(["--dir", str(trace.folder), "--turns"]) == 0
    out = capsys.readouterr().out
    assert "hello" in out
    assert "sent 2.5s  bridge 2.7s  typing 3.5s  answer 8.0s  voice 8.8s" in out
    trace_view.main(["--dir", str(trace.folder), "--session", "ab"])
    out = capsys.readouterr().out
    assert "http" not in out and out.index("talk.send") < out.index("queue.add") < out.index("speech.sound")
    trace_view.main(["--dir", str(trace.folder), "--all", "--grep", "messages"])
    assert capsys.readouterr().out.count("\n") == 1


def test_days_are_read_by_date(tmp_path) -> None:
    today = datetime.now().strftime("%Y-%m-%d")
    (tmp_path / f"{today}.jsonl").write_text(json.dumps({"t": time.time() - 1, "from": "bridge", "e": "a"}) + "\nbroken\n")
    assert [e["e"] for e in trace_view.read(tmp_path, time.time() - 60, time.time())] == ["a"]
