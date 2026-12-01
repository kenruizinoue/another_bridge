"""Ticket 35: the session index reads only what changed.

Covers the ``after`` catch-up page (and its endpoint), the cap on turn
lists kept in memory, subagent files staying out of the list, the
remembered session paths, the model lookup, concurrent readers and the
startup warm-up. Fixture transcripts live under tmp_path, never the real
``~/.claude/projects``.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import sessions as sessions_router
from services.session_index import SessionIndex

PROJECT = "-Users-dev-proj"


def _user(n: int, **extra) -> dict:
    return {
        "type": "user",
        "cwd": "/Users/dev/proj",
        "timestamp": f"2026-11-29T10:{n // 60:02d}:{n % 60:02d}Z",
        "uuid": f"u{n}",
        "message": {"role": "user", "content": f"message {n}"},
        **extra,
    }


def _assistant(n: int, model: str = "claude-opus-5-5") -> dict:
    return {
        "type": "assistant",
        "timestamp": f"2026-11-29T11:{n // 60:02d}:{n % 60:02d}Z",
        "uuid": f"a{n}",
        "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": f"reply {n}"}]},
    }


def _write(root: Path, session_id: str, events: list[dict], project: str = PROJECT) -> Path:
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{session_id}.jsonl"
    p.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in events), encoding="utf-8")
    return p


def _append(path: Path, *events: dict) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, separators=(",", ":")) + "\n")


def _texts(page: dict) -> list[str]:
    return [m["text"] for m in page["messages"]]


@pytest.fixture
def index(tmp_path: Path) -> SessionIndex:
    _write(tmp_path, "s1", [_user(i) for i in range(5)])  # turns 0..4
    return SessionIndex(projects_dir=tmp_path)


# ── after: only what is new ──────────────────────────────────────────


def test_after_returns_only_newer_turns_newest_first(index: SessionIndex) -> None:
    page = index.get_messages("s1", after=2)
    assert _texts(page) == ["message 4", "message 3"]
    assert page["after"] == 2
    assert page["total"] == 5


def test_after_the_newest_turn_returns_nothing(index: SessionIndex) -> None:
    page = index.get_messages("s1", after=4)
    assert page["messages"] == []
    assert page["after"] == 4
    assert index.get_messages("s1", after=99)["messages"] == []


def test_after_keeps_the_newest_when_more_than_the_limit(index: SessionIndex) -> None:
    page = index.get_messages("s1", after=0, limit=2)
    assert [m["index"] for m in page["messages"]] == [4, 3]
    assert page["has_more"] is True and page["next_before"] == 3


def test_a_page_without_after_has_no_after_field(index: SessionIndex) -> None:
    assert "after" not in index.get_messages("s1")


def test_lines_added_later_show_up_after_the_phones_newest(index: SessionIndex, tmp_path: Path) -> None:
    newest = index.get_messages("s1")["messages"][0]["index"]
    _append(tmp_path / PROJECT / "s1.jsonl", _assistant(5))
    page = index.get_messages("s1", after=newest)
    assert _texts(page) == ["reply 5"]
    assert page["messages"][0]["index"] == 5


# ── the endpoint ─────────────────────────────────────────────────────


@pytest.fixture
def client(index: SessionIndex, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(sessions_router, "session_index", index)
    app = FastAPI()
    app.include_router(sessions_router.router)
    return TestClient(app)


def test_the_endpoint_takes_after(client: TestClient) -> None:
    body = client.get("/sessions/s1/messages?after=3").json()
    assert [m["text"] for m in body["messages"]] == ["message 4"]
    assert body["after"] == 3


def test_before_and_after_together_is_a_422(client: TestClient) -> None:
    assert client.get("/sessions/s1/messages?after=1&before=3").status_code == 422


def test_a_negative_after_is_a_422(client: TestClient) -> None:
    assert client.get("/sessions/s1/messages?after=-1").status_code == 422


# ── memory, paths, models ────────────────────────────────────────────


def test_only_the_most_recent_turn_lists_are_kept(tmp_path: Path) -> None:
    for sid in ("a", "b", "c"):
        _write(tmp_path, sid, [_user(1)])
    index = SessionIndex(projects_dir=tmp_path, turns_cache_sessions=2)
    for sid in ("a", "b", "c"):
        index.get_messages(sid)
    kept = {Path(k).stem for k in index._turns_cache}
    assert kept == {"b", "c"}
    # An evicted chat still opens; it is just read again.
    assert _texts(index.get_messages("a")) == ["message 1"]


def test_subagent_files_are_not_sessions(tmp_path: Path) -> None:
    _write(tmp_path, "s1", [_user(1)])
    sub = tmp_path / PROJECT / "s1" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-x.jsonl").write_text(json.dumps(_user(2)) + "\n", encoding="utf-8")
    index = SessionIndex(projects_dir=tmp_path)
    cards, total = index.list_cards()
    assert [c["session_id"] for c in cards] == ["s1"] and total == 1
    assert index.get_card("agent-x") is None


def test_a_session_created_after_a_scan_is_found(index: SessionIndex, tmp_path: Path) -> None:
    index.list_cards()
    _write(tmp_path, "late", [_user(1)])
    assert index.get_card("late")["session_id"] == "late"


def test_a_deleted_session_is_gone_and_forgotten(index: SessionIndex, tmp_path: Path) -> None:
    index.get_messages("s1")
    (tmp_path / PROJECT / "s1.jsonl").unlink()
    assert index.get_card("s1") is None
    assert index.get_messages("s1") is None
    assert index.list_cards() == ([], 0)
    assert index._cards == {} and len(index._turns_cache) == 0


def test_the_model_follows_new_replies(tmp_path: Path) -> None:
    path = _write(tmp_path, "s1", [_user(1), _assistant(1, model="claude-opus-5-5")])
    index = SessionIndex(projects_dir=tmp_path)
    assert index.latest_model("s1") == "claude-opus-5-5"
    _append(path, _user(2), _assistant(2, model="claude-fable-5-2"))
    assert index.latest_model("s1") == "claude-fable-5-2"
    assert index.get_card("s1")["message_count"] == 4


def test_a_screenshot_reply_reads_like_any_other_line(tmp_path: Path) -> None:
    shot = {
        "type": "user",
        "timestamp": "2026-11-29T10:00:30Z",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
                {"type": "image", "source": {"type": "base64", "data": "A" * 200_000}}]}],
        },
        "toolUseResult": {"type": "image", "file": {"base64": "A" * 200_000}},
    }
    _write(tmp_path, "s1", [_user(1), shot, _assistant(1)])
    index = SessionIndex(projects_dir=tmp_path)
    assert _texts(index.get_messages("s1")) == ["reply 1", "message 1"]
    assert index.get_card("s1")["message_count"] == 3


def test_concurrent_readers_never_duplicate_turns(index: SessionIndex, tmp_path: Path) -> None:
    path = tmp_path / PROJECT / "s1.jsonl"
    errors: list[Exception] = []

    def read() -> None:
        try:
            for _ in range(30):
                index.get_messages("s1", limit=200)
                index.get_card("s1")
        except Exception as err:  # pragma: no cover - reported below
            errors.append(err)

    threads = [threading.Thread(target=read) for _ in range(4)]
    for t in threads:
        t.start()
    for n in range(5, 45):
        _append(path, _user(n))
    for t in threads:
        t.join()

    assert errors == []
    page = index.get_messages("s1", limit=200)
    assert [m["index"] for m in page["messages"]] == list(range(44, -1, -1))
    assert index.get_card("s1")["message_count"] == 45


def test_warm_reads_cards_and_the_newest_chats(tmp_path: Path) -> None:
    for sid in ("a", "b", "c"):
        _write(tmp_path, sid, [_user(1)])
    index = SessionIndex(projects_dir=tmp_path)
    index.warm(chats=2)
    assert len(index._cards) == 3
    assert len(index._turns_cache) == 2
