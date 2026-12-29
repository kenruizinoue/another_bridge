"""Coverage for the read-only session-browsing surface:

  * ``services.session_index`` — card metadata + renderable-turn parsing
    over a FIXTURE transcript tree (never the developer's real
    ``~/.claude/projects``).
  * ``GET /sessions``, ``/sessions/{id}``, ``/sessions/{id}/messages``.

Like the other router tests, we build a minimal app with only the
sessions router (skips the lifespan probe/reaper and the include-level
auth gate) and monkeypatch a tmp_path-backed ``SessionIndex`` in, so the
suite is deterministic and can't leak real history into assertions.

The fixture transcript deliberately exercises every filtering branch:
a normal user turn, an assistant turn that mixes thinking + text +
tool_use, a tool-only assistant step, a tool_result echo, and a
sidechain — only four of these should survive into the chat view.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import sessions as sessions_router
from services.session_index import SessionIndex

CWD = "/Users/dev/proj"


def _events() -> list[dict]:
    return [
        {"type": "mode", "sessionId": "sess-1"},  # non-message noise
        {
            "type": "user",
            "cwd": CWD,
            "timestamp": "2026-06-30T10:00:00Z",
            "uuid": "u1",
            "message": {"role": "user", "content": "peek AnotherAgent frontend"},
        },
        {"type": "ai-title", "aiTitle": "Peek AnotherAgent frontend"},
        {
            "type": "assistant",
            "timestamp": "2026-06-30T10:00:01Z",
            "uuid": "a1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "internal"},  # dropped
                    {"type": "text", "text": "Sure, looking now."},
                    {"type": "tool_use", "name": "Read"},  # counted as 1
                ],
            },
        },
        {
            "type": "assistant",
            "timestamp": "2026-06-30T10:00:02Z",
            "uuid": "a2",
            "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Grep"}]},
        },  # tool-only → role 'tool'
        {
            "type": "user",
            "uuid": "u2",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "x", "content": []}],
            },
        },  # tool_result echo → dropped
        {
            "type": "assistant",
            "timestamp": "2026-06-30T10:00:03Z",
            "uuid": "a3",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
        },
        {
            "type": "user",
            "isSidechain": True,
            "message": {"role": "user", "content": "subagent noise"},
        },  # sidechain → dropped
    ]


def _write_session(root: Path, encoded_cwd: str, session_id: str, events: list[dict]) -> Path:
    d = root / encoded_cwd
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{session_id}.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return p


@pytest.fixture
def index(tmp_path: Path) -> SessionIndex:
    _write_session(tmp_path, "-Users-dev-proj", "sess-1", _events())
    return SessionIndex(projects_dir=tmp_path)


@pytest.fixture
def client(index: SessionIndex, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(sessions_router, "session_index", index)
    app = FastAPI()
    app.include_router(sessions_router.router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _reset_resume_state():
    # In-flight + queue state are module globals; clear between tests so a
    # worker or marker can't leak into the next case.
    yield
    with sessions_router._running_guard:
        sessions_router._running_resumes.clear()
    with sessions_router._queue_guard:
        sessions_router._queues.clear()
        sessions_router._workers.clear()
    with sessions_router.live_runs._guard:
        sessions_router.live_runs._runs.clear()


# ── Cards ─────────────────────────────────────────────────────────────


class TestSessionCards:
    def test_list_returns_card_with_ai_title(self, client: TestClient) -> None:
        body = client.get("/sessions").json()
        assert body["total"] == 1
        card = body["sessions"][0]
        assert card["session_id"] == "sess-1"
        assert card["title"] == "Peek AnotherAgent frontend"
        assert card["project"] == "proj"  # basename of cwd
        assert card["cwd"] == CWD
        assert card["message_count"] > 0

    def test_search_filters_out_non_matches(self, client: TestClient) -> None:
        assert client.get("/sessions", params={"q": "anotheragent"}).json()["total"] == 1
        assert client.get("/sessions", params={"q": "no-such-topic"}).json()["total"] == 0

    def test_get_card_by_id(self, client: TestClient) -> None:
        resp = client.get("/sessions/sess-1")
        assert resp.status_code == 200
        assert resp.json()["title"] == "Peek AnotherAgent frontend"

    def test_get_card_unknown_id_404(self, client: TestClient) -> None:
        assert client.get("/sessions/nope").status_code == 404


# ── Messages (filtering + pagination) ─────────────────────────────────


class TestSessionMessages:
    def test_filters_to_four_renderable_turns(self, index: SessionIndex) -> None:
        # user(peek) + assistant(text+tool) + tool-only + assistant(Done)
        # thinking, tool_result echo and sidechain are all dropped.
        page = index.get_messages("sess-1")
        assert page["total"] == 4

    def test_latest_page_is_newest_first(self, client: TestClient) -> None:
        body = client.get("/sessions/sess-1/messages", params={"limit": 2}).json()
        assert body["total"] == 4
        assert body["has_more"] is True
        assert body["next_before"] == 2
        newest, second = body["messages"]
        assert newest["index"] == 3
        assert newest["role"] == "assistant"
        assert newest["text"] == "Done."
        assert second["index"] == 2
        assert second["role"] == "tool"  # tool-only step
        assert second["text"] is None
        assert second["tool_calls"] == 1

    def test_older_page_via_cursor_reaches_top(self, client: TestClient) -> None:
        body = client.get(
            "/sessions/sess-1/messages", params={"limit": 2, "before": 2}
        ).json()
        assert body["has_more"] is False
        assert body["next_before"] is None
        older, oldest = body["messages"]
        assert older["index"] == 1
        assert older["role"] == "assistant"
        assert older["text"] == "Sure, looking now."
        assert older["tool_calls"] == 1  # tool_use folded onto the text turn
        assert oldest["index"] == 0
        assert oldest["role"] == "user"
        assert oldest["text"].startswith("peek AnotherAgent")

    def test_messages_unknown_id_404(self, client: TestClient) -> None:
        assert client.get("/sessions/nope/messages").status_code == 404

    def test_tool_steps_carry_detail_labels(self, tmp_path: Path) -> None:
        # A tool-only assistant step should expose per-tool detail (name,
        # human label, diff stat) — the mobile analogue of the terminal's
        # "Update(x.py) +2 -1" line, not a bare count.
        events = [
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "go"}},
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "name": "Bash", "input": {"description": "list files"}},
                        {
                            "type": "tool_use",
                            "name": "Edit",
                            "input": {
                                "file_path": "/Users/dev/proj/config.py",
                                "old_string": "a\nb",
                                "new_string": "a\nb\nc",
                            },
                        },
                    ],
                },
            },
        ]
        _write_session(tmp_path, "-Users-dev-proj", "tools-1", events)
        idx = SessionIndex(projects_dir=tmp_path)
        page = idx.get_messages("tools-1")
        tool_turn = next(m for m in page["messages"] if m["role"] == "tool")
        assert tool_turn["tool_calls"] == 2
        labels = [t["label"] for t in tool_turn["tools"]]
        assert labels == ["Bash: list files", "Update(config.py)"]
        edit = tool_turn["tools"][1]
        assert edit["stat"] == "+3 -2"  # 3 new lines, 2 old lines

    def test_injected_notifications_filtered_but_mobile_kept(self, tmp_path: Path) -> None:
        # Background task-notifications / system-reminders arrive as user
        # turns and must be dropped — but they share promptSource "sdk"
        # with real mobile messages, so the filter is content-based. A
        # mobile turn (plain text, sdk source) MUST survive.
        events = [
            {"type": "user", "cwd": CWD, "uuid": "u1", "promptSource": "typed", "message": {"role": "user", "content": "real question"}},
            {"type": "user", "uuid": "n1", "promptSource": "system", "message": {"role": "user", "content": "<task-notification>\n<task-id>abc</task-id>\n</task-notification>"}},
            {"type": "user", "uuid": "s1", "promptSource": "system", "message": {"role": "user", "content": "<system-reminder>be nice</system-reminder>"}},
            {"type": "user", "uuid": "m1", "promptSource": "sdk", "message": {"role": "user", "content": "hello from mobile"}},
            {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
        ]
        _write_session(tmp_path, "-Users-dev-proj", "notif-1", events)
        idx = SessionIndex(projects_dir=tmp_path)
        user_texts = [m["text"] for m in idx.get_messages("notif-1")["messages"] if m["role"] == "user"]
        assert "real question" in user_texts
        assert "hello from mobile" in user_texts  # sdk-sourced mobile msg survives
        assert all("task-notification" not in t and "system-reminder" not in t for t in user_texts)

    def test_compaction_summary_is_not_a_turn(self, tmp_path: Path) -> None:
        # Claude Code's auto-compaction injects an isCompactSummary user
        # turn ("This session is being continued …"). It's internal
        # context, not a human message, so it must not render.
        events = [
            {"type": "user", "cwd": CWD, "uuid": "u1", "message": {"role": "user", "content": "real"}},
            {"type": "user", "uuid": "c1", "isCompactSummary": True, "message": {"role": "user", "content": "This session is being continued from a previous conversation…\nSummary:\n1. …"}},
            {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}},
        ]
        _write_session(tmp_path, "-Users-dev-proj", "compact-1", events)
        idx = SessionIndex(projects_dir=tmp_path)
        texts = [m["text"] for m in idx.get_messages("compact-1")["messages"] if m["role"] == "user"]
        assert texts == ["real"]
        assert idx.get_card("compact-1")["message_count"] == 2  # user + assistant, not the summary

    def test_a_compaction_leaves_a_line_in_the_chat(self, tmp_path: Path) -> None:
        def boundary(uuid: str, **meta) -> dict:
            return {"type": "system", "subtype": "compact_boundary", "uuid": uuid, "content": "Conversation compacted",
                    "timestamp": "2026-12-29T07:49:02.689Z", **({"compactMetadata": meta} if meta else {})}

        events = [
            {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "hi"}},
            boundary("c1", trigger="manual", preTokens=549877, postTokens=29143, durationMs=90315),
            boundary("c2", trigger="auto", preTokens=367727, postTokens=54709, durationMs=26),
            boundary("c3"),
        ]
        _write_session(tmp_path, "-Users-dev-proj", "compact-2", events)
        turns = SessionIndex(projects_dir=tmp_path).get_messages("compact-2")["messages"][::-1]
        assert [t["role"] for t in turns] == ["user", "tool", "tool", "tool"]
        assert [(t["tools"][0]["label"], t["tools"][0]["stat"]) for t in turns[1:]] == [
            ("Conversation compacted in 1m 30s", "550k to 29k tokens"),
            ("Conversation compacted", "368k to 55k tokens"),
            ("Conversation compacted", None),
        ]

    def test_ismeta_image_descriptors_are_not_turns(self, tmp_path: Path) -> None:
        # Pasted/read screenshots inject an isMeta user event whose text
        # is "[Image: … Multiply coordinates …]". It is metadata, not a
        # human turn, so it must appear in neither the chat nor the card
        # count (regression: these leaked in as bogus "you" turns).
        events = [
            {
                "type": "user",
                "cwd": CWD,
                "uuid": "u1",
                "promptSource": "typed",
                "message": {"role": "user", "content": "real question"},
            },
            {
                "type": "user",
                "isMeta": True,
                "uuid": "m1",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "[Image: original 1179x2556, Multiply coordinates…]"}
                    ],
                },
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "answer"}]},
            },
        ]
        _write_session(tmp_path, "-Users-dev-proj", "meta-1", events)
        idx = SessionIndex(projects_dir=tmp_path)

        page = idx.get_messages("meta-1")
        assert page["total"] == 2  # the typed turn + the assistant turn only
        assert all("Multiply coordinates" not in (m["text"] or "") for m in page["messages"])
        # and the card count excludes the meta event too
        card = idx.get_card("meta-1")
        assert card["message_count"] == 2


# ── Cache behaviour ───────────────────────────────────────────────────


class TestResume:
    def _mock_ok(self, monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
        from services.claude_runner import ClaudeResult

        def fake_run_blocking(args, cwd, timeout_seconds, job_id):
            assert "--resume" in args and "sess-1" in args  # continues the session
            assert cwd == CWD  # spawned in the session's original dir
            return ClaudeResult(
                returncode=0,
                stdout=json.dumps({"result": reply, "session_id": "sess-1"}),
                stderr="",
                timed_out=False,
                cancelled=False,
                duration_seconds=0.1,
            )

        monkeypatch.setattr(sessions_router.claude_runner, "run_blocking", fake_run_blocking)

    def test_resume_returns_reply(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        self._mock_ok(monkeypatch, "hi there")
        r = client.post("/sessions/sess-1/resume", json={"message": "hello"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "session_id": "sess-1", "reply": "hi there"}

    def test_resume_unknown_session_404(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._mock_ok(monkeypatch, "unused")
        assert client.post("/sessions/nope/resume", json={"message": "hi"}).status_code == 404

    def test_resume_empty_message_rejected(self, client: TestClient) -> None:
        # pydantic min_length rejects "" outright (422); no spawn happens.
        assert client.post("/sessions/sess-1/resume", json={"message": ""}).status_code == 422

    def test_latest_model_reads_session_model(self, tmp_path: Path) -> None:
        _write_session(
            tmp_path,
            "-Users-dev-proj",
            "modelled",
            [
                {"type": "user", "cwd": CWD, "uuid": "u1", "message": {"role": "user", "content": "hi"}},
                {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "model": "claude-sonnet-5", "content": [{"type": "text", "text": "yo"}]}},
            ],
        )
        idx = SessionIndex(projects_dir=tmp_path)
        assert idx.latest_model("modelled") == "claude-sonnet-5"

    def test_resume_falls_back_to_opus_when_no_model(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.claude_runner import ClaudeResult

        captured: dict = {}

        def capture(args, cwd, timeout_seconds, job_id):
            captured["args"] = args
            return ClaudeResult(
                returncode=0, stdout=json.dumps({"result": "ok"}), stderr="",
                timed_out=False, cancelled=False, duration_seconds=0.1,
            )

        monkeypatch.setattr(sessions_router.claude_runner, "run_blocking", capture)
        # fixture session sess-1 has no message.model → Opus 5.5 fallback
        r = client.post("/sessions/sess-1/resume", json={"message": "hi"})
        assert r.status_code == 200
        assert "claude-opus-5-6" in captured["args"]

    def test_resume_stream_emits_sse_events(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import contextlib

        # Fake claude stdout: two text deltas + an assistant msg with a
        # tool_use, so we can assert text/tool/done SSE frames.
        lines = [
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hel"}}}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "lo"}}}),
            json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash", "input": {"description": "list files"}}]}}),
            json.dumps({"type": "result"}),
        ]

        from tests import fake_turns

        calls: list = []
        fake_turns.install(monkeypatch, sessions_router, [f"{l}\n" for l in lines], calls=calls)

        with client.stream("POST", "/sessions/sess-1/resume/stream", json={"message": "hi"}) as r:
            assert r.status_code == 200
            assert "text/event-stream" in r.headers["content-type"]
            body = "".join(r.iter_text())

        assert "event: text" in body
        assert '"chunk": "Hel"' in body and '"chunk": "lo"' in body
        assert "event: tool" in body and "Bash: list files" in body
        assert "event: done" in body
        args = calls[0]["args"]
        assert "--include-partial-messages" in args and "--resume" in args
        assert "--replay-user-messages" in args
        assert calls[0]["proc"].stdin.texts()[0] == "hi"  # the message goes on stdin
        assert calls[0]["proc"].stdin.closed  # closed at the result, so claude exits

    def test_resume_stream_unknown_session_404(self, client: TestClient) -> None:
        assert client.post("/sessions/nope/resume/stream", json={"message": "hi"}).status_code == 404

    def test_resume_stream_with_image_uses_stdin(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import contextlib

        captured: dict = {}
        lines = [
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "red"}}}),
            json.dumps({"type": "result"}),
        ]

        from tests import fake_turns

        calls: list = []
        fake_turns.install(monkeypatch, sessions_router, [f"{l}\n" for l in lines], calls=calls)

        with client.stream(
            "POST",
            "/sessions/sess-1/resume/stream",
            json={"message": "color?", "images": [{"media_type": "image/png", "data": "QUJD"}]},
        ) as r:
            assert r.status_code == 200
            body = "".join(r.iter_text())

        # routed through the stdin path with a stream-json image message
        assert "--input-format" in calls[0]["args"] and "stream-json" in calls[0]["args"]
        first = calls[0]["proc"].stdin.lines[0]
        assert '"type": "image"' in first and '"QUJD"' in first
        assert "event: text" in body

    def test_resume_image_only_is_allowed(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A message with no text but an image must NOT be rejected as empty.
        import contextlib

        from tests import fake_turns

        fake_turns.install(monkeypatch, sessions_router, ['{"type":"result"}\n'])
        with client.stream(
            "POST",
            "/sessions/sess-1/resume/stream",
            json={"images": [{"media_type": "image/jpeg", "data": "QUJD"}]},
        ) as r:
            assert r.status_code == 200
            "".join(r.iter_text())

    def test_queue_drains_in_order(self, client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
        import contextlib
        import time as _t

        from tests import fake_turns

        ran: list[str] = []  # each turn's message, as written to its stdin
        fake_turns.install(monkeypatch, sessions_router, sink=ran)

        assert client.post("/sessions/sess-1/resume/queue", json={"message": "first"}).json()["queued"] >= 1
        assert client.post("/sessions/sess-1/resume/queue", json={"message": "second"}).json()["ok"] is True

        # queue is visible in status while it drains
        seen_queue = client.get("/sessions/sess-1/resume/status").json()
        assert "queued" in seen_queue

        for _ in range(60):  # wait up to 6s for the worker to finish both
            st = client.get("/sessions/sess-1/resume/status").json()
            if not st["running"] and st["queue_count"] == 0:
                break
            _t.sleep(0.1)

        assert ran == ["first", "second"]  # processed in FIFO order

    def test_queue_unknown_session_404(self, client: TestClient) -> None:
        assert client.post("/sessions/nope/resume/queue", json={"message": "hi"}).status_code == 404

    def test_resume_status_tracks_in_flight(self, client: TestClient) -> None:
        # The catch-up signal ("activeExecution"): false → true → false.
        assert client.get("/sessions/sess-1/resume/status").json() == {
            "running": False,
            "started_at": None,
            "queued": [],
            "queue_count": 0,
            "held": None,
            "held_by": [],
            "terminal": None,
            "opening_on_mac": False,
            "queue_items": [],
            "can_inject": False,
            "steers": [],
            "paused": False,
            "model": {"current": {"id": "claude-opus-5-6", "label": "Opus 5.6"}, "next": None},
            "synced": {"screen": None}, "question": None, "auto": {"on": False, "answers": []},
        }
        assert sessions_router._try_start_resume("sess-1") is True
        try:
            body = client.get("/sessions/sess-1/resume/status").json()
            assert body["running"] is True
            assert isinstance(body["started_at"], (int, float))
            # a second start is refused while one is in flight
            assert sessions_router._try_start_resume("sess-1") is False
        finally:
            sessions_router._end_resume("sess-1")
        assert client.get("/sessions/sess-1/resume/status").json()["running"] is False

    def test_resume_spawn_error_500(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from services.claude_runner import ClaudeResult

        def boom(args, cwd, timeout_seconds, job_id):
            return ClaudeResult(
                returncode=-1, stdout="", stderr="", timed_out=False,
                cancelled=False, duration_seconds=0.0, spawn_error="claude not found",
            )

        monkeypatch.setattr(sessions_router.claude_runner, "run_blocking", boom)
        assert client.post("/sessions/sess-1/resume", json={"message": "hi"}).status_code == 500


class TestCaching:
    def test_turns_reparse_only_when_file_changes(
        self, index: SessionIndex, tmp_path: Path
    ) -> None:
        # First read populates the mtime-keyed turn cache.
        assert index.get_messages("sess-1")["total"] == 4
        path = tmp_path / "-Users-dev-proj" / "sess-1.jsonl"
        key = str(path)
        assert key in index._turns_cache

        # Appending a turn changes mtime+size → cache invalidates → new
        # turn shows up (mirrors a live session growing).
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u3",
                        "message": {"role": "user", "content": "one more"},
                    }
                )
                + "\n"
            )
        assert index.get_messages("sess-1")["total"] == 5


# ── File attachments (the file-drop path) ─────────────────────────────


class TestFileAttachments:
    """Mobile-attached files are saved under ATTACHMENTS_DIR/<session>/
    and the message gains a footer pointing claude at the paths."""

    B64_HELLO = "aGVsbG8="  # base64("hello")

    @pytest.fixture(autouse=True)
    def _tmp_attachments_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.att_root = tmp_path / "attachments"
        monkeypatch.setattr(sessions_router, "ANOTHER_CODER_ATTACHMENTS_DIR", self.att_root)

    def _capture_blocking(self, monkeypatch: pytest.MonkeyPatch) -> dict:
        from services.claude_runner import ClaudeResult

        captured: dict = {}

        def capture(args, cwd, timeout_seconds, job_id):
            captured["args"] = args
            return ClaudeResult(
                returncode=0, stdout=json.dumps({"result": "ok"}), stderr="",
                timed_out=False, cancelled=False, duration_seconds=0.1,
            )

        monkeypatch.setattr(sessions_router.claude_runner, "run_blocking", capture)
        return captured

    def test_file_saved_and_message_gets_footer(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = self._capture_blocking(monkeypatch)
        r = client.post(
            "/sessions/sess-1/resume",
            json={"message": "summarize this", "files": [{"name": "report.pdf", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 200
        # decoded bytes landed under <root>/<session>/
        saved = list((self.att_root / "sess-1").iterdir())
        assert len(saved) == 1
        assert saved[0].name.endswith("-report.pdf")
        assert saved[0].read_bytes() == b"hello"
        # the prompt claude received references the saved path
        prompt = " ".join(str(a) for a in captured["args"])
        assert "summarize this" in prompt
        assert "Attached files saved on this Mac" in prompt
        assert str(saved[0]) in prompt

    def test_files_only_message_is_allowed(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured = self._capture_blocking(monkeypatch)
        r = client.post(
            "/sessions/sess-1/resume",
            json={"files": [{"name": "data.csv", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 200
        prompt = " ".join(str(a) for a in captured["args"])
        assert "Attached files saved on this Mac" in prompt

    def test_disallowed_extension_rejected(self, client: TestClient) -> None:
        r = client.post(
            "/sessions/sess-1/resume",
            json={"files": [{"name": "movie.mp4", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 422
        assert "unsupported file type" in r.json()["detail"]
        assert not self.att_root.exists() or not list(self.att_root.rglob("*.mp4"))

    def test_path_traversal_is_neutralized(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._capture_blocking(monkeypatch)
        r = client.post(
            "/sessions/sess-1/resume",
            json={"files": [{"name": "../../../../etc/evil.txt", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 200
        # the file lands INSIDE the session dir with the basename only
        saved = list((self.att_root / "sess-1").iterdir())
        assert len(saved) == 1
        assert saved[0].name.endswith("-evil.txt")
        assert saved[0].resolve().is_relative_to(self.att_root.resolve())

    def test_invalid_base64_rejected(self, client: TestClient) -> None:
        r = client.post(
            "/sessions/sess-1/resume",
            json={"files": [{"name": "notes.txt", "data": "not@base64!!"}]},
        )
        assert r.status_code == 422
        assert "invalid base64" in r.json()["detail"]

    def test_oversize_file_rejected(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sessions_router, "MAX_FILE_BYTES", 3)
        r = client.post(
            "/sessions/sess-1/resume",
            json={"files": [{"name": "big.txt", "data": self.B64_HELLO}]},  # 5 bytes > 3
        )
        assert r.status_code == 422
        assert "max" in r.json()["detail"]

    def test_queue_preview_marks_attachments(self) -> None:
        assert sessions_router._preview("look", [], [1]) == "look"
        assert sessions_router._preview("", [1, 2], []) == "📎 2 image(s)"
        assert sessions_router._preview("", [], [1]) == "📎 1 file(s)"
        assert sessions_router._preview("", [1], [1, 2]) == "📎 1 image(s), 2 file(s)"

    def test_stream_endpoint_saves_files_before_streaming(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a bad attachment on the STREAM endpoint is a clean HTTP 422,
        # not a mid-stream error event
        r = client.post(
            "/sessions/sess-1/resume/stream",
            json={"message": "x", "files": [{"name": "movie.mov", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 422

    def test_enqueue_with_file_carries_footer_into_the_turn(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time as _time

        from tests import fake_turns

        prompts: list[str] = []
        fake_turns.install(monkeypatch, sessions_router, sink=prompts)
        r = client.post(
            "/sessions/sess-1/resume/queue",
            json={"files": [{"name": "notes.md", "data": self.B64_HELLO}]},
        )
        assert r.status_code == 200
        for _ in range(50):  # wait for the drain worker
            if prompts:
                break
            _time.sleep(0.05)
        prompt = prompts[0]
        assert "Attached files saved on this Mac" in prompt
        assert "notes.md" in prompt
