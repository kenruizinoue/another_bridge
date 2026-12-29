"""Talking to a running phone turn and handling queued messages
(ticket 26): send into the turn, Stop, and Send now, Delete (with Undo)
and Edit for queued messages."""

from __future__ import annotations

import json
import time

import pytest

from routers import sessions as sessions_router
from services import turn_input
from services.turn_input import TurnInput
from tests import fake_turns
from tests.test_sessions import _reset_resume_state, client, index  # noqa: F401  (fixtures)


def _wait(cond, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _echo(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}})


RESULT = json.dumps({"type": "result", "subtype": "success", "result": "ok"})
# What claude prints for a background agent (Claude Code 2.1.330, ticket 34).
TASK_STARTED = json.dumps(
    {"type": "system", "subtype": "task_started", "task_id": "a1", "task_type": "local_agent", "is_backgrounded": True}
)
TASK_DONE = json.dumps({"type": "system", "subtype": "task_notification", "task_id": "a1", "status": "completed"})


@pytest.fixture(autouse=True)
def _clean_ticket_26_state():
    yield
    with sessions_router._queue_guard:
        sessions_router._paused.clear()
        sessions_router._trash.clear()
    with turn_input._guard:
        turn_input._inputs.clear()


# ── TurnInput ─────────────────────────────────────────────────────────


class TestTurnInput:
    def test_first_message_is_a_stream_json_user_line_with_images(self) -> None:
        stdin = fake_turns.FakeStdin()
        TurnInput(stdin).send_first("look", [{"media_type": "image/png", "data": "QUJD"}])
        line = json.loads(stdin.lines[0])
        assert line["type"] == "user"
        assert line["message"]["content"][0] == {"type": "text", "text": "look"}
        assert line["message"]["content"][1]["source"] == {"type": "base64", "media_type": "image/png", "data": "QUJD"}

    def test_a_steer_is_written_and_tracked_until_claude_echoes_it(self) -> None:
        stdin = fake_turns.FakeStdin()
        inp = TurnInput(stdin)
        inp.send_first("first", [])
        entry = inp.steer("also skip android")
        assert entry is not None and entry["state"] == "sent"
        assert fake_turns.message_text(stdin.lines[1]) == "also skip android"
        assert inp.mark_read("first") is None  # the first message's echo
        read = inp.mark_read("also skip android")
        assert read is not None and read["id"] == entry["id"] and read["state"] == "read"
        assert inp.steers() == [{"id": entry["id"], "text": "also skip android", "state": "read"}]

    def test_nothing_is_written_after_close(self) -> None:
        stdin = fake_turns.FakeStdin()
        inp = TurnInput(stdin)
        inp.close()
        assert stdin.closed and not inp.open
        assert inp.steer("late") is None
        assert not inp.interrupt()

    def test_interrupt_is_a_control_request(self) -> None:
        stdin = fake_turns.FakeStdin()
        assert TurnInput(stdin).interrupt()
        line = json.loads(stdin.lines[0])
        assert line["type"] == "control_request" and line["request"] == {"subtype": "interrupt"}

    def test_a_broken_pipe_closes_the_input(self) -> None:
        class Broken:
            def write(self, _):
                raise BrokenPipeError

            def flush(self):
                pass

            def close(self):
                pass

        inp = TurnInput(Broken())
        assert inp.steer("x") is None
        assert not inp.open

    def test_replayed_text_ignores_tool_results(self) -> None:
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}}
        assert turn_input.replayed_text(tool) is None
        assert turn_input.replayed_text(json.loads(_echo("hi"))) == "hi"
        assert turn_input.replayed_text({"type": "assistant"}) is None


# ── Routes ────────────────────────────────────────────────────────────


@pytest.fixture
def procs(monkeypatch) -> list:
    out: list = []
    fake_turns.install_controlled(monkeypatch, sessions_router, out)
    return out


def _start_turn(client, procs, message: str = "build the reel"):  # noqa: F811
    """A queued text turn runs on the worker thread and stays running."""
    client.post("/sessions/sess-1/resume/queue", json={"message": message})
    assert _wait(lambda: procs and procs[-1].stdin.lines)
    return procs[-1]


def _status(client):  # noqa: F811
    return client.get("/sessions/sess-1/resume/status").json()


class TestInject:
    def test_a_message_goes_into_the_running_turn(self, client, procs) -> None:  # noqa: F811
        proc = _start_turn(client, procs)
        assert _status(client)["can_inject"] is True
        r = client.post("/sessions/sess-1/resume/inject", json={"message": "also skip android"})
        assert r.status_code == 200 and r.json()["status"] == "sent_mid_turn"
        assert proc.stdin.texts() == ["build the reel", "also skip android"]
        steer_id = r.json()["id"]
        assert _status(client)["steers"] == [{"id": steer_id, "text": "also skip android", "state": "sent"}]

        proc.emit(_echo("also skip android"))  # claude read it
        assert _wait(lambda: _status(client)["steers"][0]["state"] == "read")
        run = sessions_router.live_runs.get("sess-1")
        assert ("steer", {"id": steer_id, "state": "read"}) in run.events
        proc.emit(RESULT)
        proc.end()

    def test_the_result_closes_the_input_so_late_messages_queue(self, client, procs) -> None:  # noqa: F811
        proc = _start_turn(client, procs)
        proc.emit(RESULT)
        assert _wait(lambda: proc.stdin.closed)
        r = client.post("/sessions/sess-1/resume/inject", json={"message": "too late"})
        assert r.status_code == 409
        proc.end()

    def test_nothing_running_is_a_409(self, client) -> None:  # noqa: F811
        assert client.post("/sessions/sess-1/resume/inject", json={"message": "hi"}).status_code == 409

    def test_unknown_session_404(self, client) -> None:  # noqa: F811
        assert client.post("/sessions/nope/resume/inject", json={"message": "hi"}).status_code == 404


class TestStop:
    def test_stop_interrupts_and_pauses_the_queue(self, client, procs) -> None:  # noqa: F811
        proc = _start_turn(client, procs)
        client.post("/sessions/sess-1/resume/queue", json={"message": "deploy when done"})
        r = client.post("/sessions/sess-1/resume/stop").json()
        assert r["stopped"] is True and r["paused"] is True
        assert '"interrupt"' in proc.stdin.lines[-1]
        proc.emit(json.dumps({"type": "result", "subtype": "error_during_execution"}))
        proc.end()
        assert _wait(lambda: not _status(client)["running"])
        time.sleep(0.3)
        st = _status(client)
        assert st["paused"] is True and st["queue_count"] == 1 and len(procs) == 1  # waits

        client.post("/sessions/sess-1/resume/queue/run")
        assert _wait(lambda: len(procs) == 2)
        assert procs[1].stdin.wait_first() and procs[1].stdin.texts() == ["deploy when done"]
        procs[1].end()

    def test_stop_with_nothing_running(self, client) -> None:  # noqa: F811
        assert client.post("/sessions/sess-1/resume/stop").json()["stopped"] is False


class TestQueuedMessages:
    def _hold(self, monkeypatch) -> None:
        # The session works in a terminal tab, so queued messages wait.
        class Busy:
            active = True

            def as_dict(self):
                return {"open": True, "busy": True, "active": True, "agents": 0}

        monkeypatch.setattr(sessions_router, "_terminal", lambda session_id: Busy())

    def test_queued_items_have_ids(self, client, monkeypatch) -> None:  # noqa: F811
        self._hold(monkeypatch)
        r = client.post("/sessions/sess-1/resume/queue", json={"message": "one"}).json()
        items = _status(client)["queue_items"]
        assert items == [{"id": r["id"], "preview": "one", "text": "one", "synced": False, "typing": False}]

    def test_delete_and_undo(self, client, monkeypatch) -> None:  # noqa: F811
        self._hold(monkeypatch)
        a = client.post("/sessions/sess-1/resume/queue", json={"message": "one"}).json()["id"]
        client.post("/sessions/sess-1/resume/queue", json={"message": "two"})
        r = client.delete(f"/sessions/sess-1/resume/queue/{a}")
        assert r.status_code == 200 and r.json()["position"] == 0
        assert [i["text"] for i in _status(client)["queue_items"]] == ["two"]
        assert client.post(f"/sessions/sess-1/resume/queue/{a}/restore").status_code == 200
        assert [i["text"] for i in _status(client)["queue_items"]] == ["one", "two"]
        assert client.delete("/sessions/sess-1/resume/queue/nope").status_code == 404

    def test_edit_keeps_the_files(self, client, monkeypatch) -> None:  # noqa: F811
        self._hold(monkeypatch)
        b64 = "aGVsbG8="
        a = client.post(
            "/sessions/sess-1/resume/queue", json={"message": "read this", "files": [{"name": "n.md", "data": b64}]}
        ).json()["id"]
        assert client.patch(f"/sessions/sess-1/resume/queue/{a}", json={"message": "summarize it"}).status_code == 200
        item = sessions_router._queues["sess-1"][0]
        assert item["text"] == "summarize it" and item["preview"] == "summarize it"
        assert item["message"].startswith("summarize it") and "n.md" in item["message"]
        assert client.patch(f"/sessions/sess-1/resume/queue/{a}", json={"message": " "}).status_code == 422

    def test_send_now_goes_into_the_running_turn(self, client, procs) -> None:  # noqa: F811
        proc = _start_turn(client, procs)
        a = client.post("/sessions/sess-1/resume/queue", json={"message": "and deploy"}).json()["id"]
        r = client.post(f"/sessions/sess-1/resume/queue/{a}/send-now").json()
        assert r["status"] == "sent_mid_turn"
        assert proc.stdin.texts()[-1] == "and deploy"
        st = _status(client)
        assert st["queue_count"] == 0 and st["steers"][0]["id"] == a
        proc.end()

    def test_send_now_past_a_terminal_hold_starts_it(self, client, procs, monkeypatch) -> None:  # noqa: F811
        self._hold(monkeypatch)
        client.post("/sessions/sess-1/resume/queue", json={"message": "first"})
        b = client.post("/sessions/sess-1/resume/queue", json={"message": "urgent"}).json()["id"]
        time.sleep(0.2)
        assert procs == []  # held by the terminal
        r = client.post(f"/sessions/sess-1/resume/queue/{b}/send-now").json()
        assert r["status"] == "starting"
        assert _wait(lambda: procs and procs[0].stdin.lines)
        assert procs[0].stdin.texts() == ["urgent"]  # jumped the line
        procs[0].end()

    def test_send_all_now_sends_every_message_in_order(self, client, procs) -> None:  # noqa: F811
        proc = _start_turn(client, procs)
        client.post("/sessions/sess-1/resume/queue", json={"message": "one"})
        client.post("/sessions/sess-1/resume/queue", json={"message": "two"})
        r = client.post("/sessions/sess-1/resume/queue/send-all-now").json()
        assert [s["status"] for s in r["sent"]] == ["sent_mid_turn", "sent_mid_turn"]
        assert proc.stdin.texts()[-2:] == ["one", "two"]
        assert _status(client)["queue_count"] == 0
        proc.end()

    def test_send_now_on_a_missing_message_is_a_404(self, client) -> None:  # noqa: F811
        assert client.post("/sessions/sess-1/resume/queue/nope/send-now").status_code == 404


# ── A finished turn kept alive by something in the background (ticket 27) ─


class TestLingering:
    def test_lingering_only_after_the_reply_and_quiet(self) -> None:
        inp = TurnInput(fake_turns.FakeStdin())
        inp.saw_line(False, now=100.0)
        assert not inp.lingering(60, now=1000.0)  # no result yet: still working
        inp.saw_line(True, now=200.0)
        assert not inp.lingering(60, now=230.0)
        assert inp.lingering(60, now=261.0)
        inp.saw_line(False, now=262.0)  # a background notice started a new turn
        assert not inp.lingering(60, now=900.0)

    def test_a_running_agent_is_never_lingering(self) -> None:
        inp = TurnInput(fake_turns.FakeStdin())
        inp.saw_task(json.loads(TASK_STARTED))
        inp.saw_line(True, now=200.0)
        assert inp.agents_running() == 1
        assert not inp.lingering(60, now=5000.0)
        inp.saw_task(json.loads(TASK_DONE))
        assert inp.agents_running() == 0
        assert inp.lingering(60, now=5000.0)

    def test_a_background_shell_is_not_an_agent(self) -> None:
        inp = TurnInput(fake_turns.FakeStdin())
        inp.saw_task({"type": "system", "subtype": "task_started", "task_id": "b1", "task_type": "local_bash"})
        inp.saw_line(True, now=200.0)
        assert inp.agents_running() == 0
        assert inp.lingering(60, now=300.0)  # the router checks what the shell is

    def test_a_task_updated_to_done_ends_it(self) -> None:
        inp = TurnInput(fake_turns.FakeStdin())
        inp.saw_task(json.loads(TASK_STARTED))
        inp.saw_task({"type": "system", "subtype": "task_updated", "task_id": "a1", "patch": {"description": "x"}})
        assert inp.agents_running() == 1
        inp.saw_task({"type": "system", "subtype": "task_updated", "task_id": "a1", "patch": {"status": "killed"}})
        assert inp.agents_running() == 0

    def test_overdue_counts_from_the_last_reply(self) -> None:
        inp = TurnInput(fake_turns.FakeStdin())
        assert not inp.overdue(100, now=10_000.0)  # no reply yet: never overdue
        inp.saw_line(True, now=200.0)
        inp.saw_line(False, now=250.0)  # still printing (an agent's progress)
        assert not inp.overdue(100, now=299.0)
        assert inp.overdue(100, now=300.0)
        inp.saw_line(True, now=400.0)  # a follow-up reply starts the count again
        assert not inp.overdue(100, now=450.0)

    def _alive_procs(self, monkeypatch, procs: list, cancelled: list, pid: int | None = None) -> None:
        class AliveProc(fake_turns.ControlledProc):
            def __init__(self) -> None:
                super().__init__()
                self.killed = False
                if pid is not None:
                    self.pid = pid

            def poll(self):
                return 0 if self.killed else None

        import contextlib

        @contextlib.contextmanager
        def fake_open(args, cwd, job_id, env=None):
            proc = AliveProc()
            procs.append(proc)
            yield proc

        def fake_cancel(job_id):
            cancelled.append(job_id)
            procs[-1].killed = True
            procs[-1].end()
            return True

        monkeypatch.setattr(sessions_router.claude_runner, "streaming_subprocess_open", fake_open)
        monkeypatch.setattr(sessions_router.job_manager, "cancel", fake_cancel)

    def test_a_process_left_alive_after_its_reply_is_ended(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled)
        monkeypatch.setattr(sessions_router, "ANOTHER_BRIDGE_LINGER_SECONDS", 0.2)
        monkeypatch.setattr(sessions_router, "LINGER_POLL_SECONDS", 0.02)
        client.post("/sessions/sess-1/resume/queue", json={"message": "run the preview"})
        client.post("/sessions/sess-1/resume/queue", json={"message": "next one"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(RESULT)  # replied, but a dev server keeps it alive
        assert _wait(lambda: cancelled, timeout=3)
        assert _wait(lambda: len(procs) == 2)  # the queue moved on
        assert _wait(lambda: procs[1].stdin.texts() == ["next one"])
        procs[1].killed = True
        procs[1].end()

    def test_a_working_turn_is_never_ended(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled)
        monkeypatch.setattr(sessions_router, "ANOTHER_BRIDGE_LINGER_SECONDS", 0.2)
        monkeypatch.setattr(sessions_router, "LINGER_POLL_SECONDS", 0.02)
        client.post("/sessions/sess-1/resume/queue", json={"message": "long build"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        time.sleep(0.5)  # quiet, but no result yet
        assert cancelled == []
        procs[0].killed = True
        procs[0].end()

    def test_stop_ends_a_process_whose_reply_is_done(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled)
        client.post("/sessions/sess-1/resume/queue", json={"message": "run the preview"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(RESULT)
        assert _wait(lambda: procs[0].stdin.closed)
        r = client.post("/sessions/sess-1/resume/stop").json()
        assert r["stopped"] is True and len(cancelled) == 1
        assert _wait(lambda: not _status(client)["running"])

    def test_a_quiet_background_agent_keeps_the_turn(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled)
        monkeypatch.setattr(sessions_router, "ANOTHER_BRIDGE_LINGER_SECONDS", 0.2)
        monkeypatch.setattr(sessions_router, "LINGER_POLL_SECONDS", 0.02)
        client.post("/sessions/sess-1/resume/queue", json={"message": "make the reel"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(TASK_STARTED)  # the reel builder agent
        procs[0].emit(RESULT)  # "the builder is working, I'll report"
        time.sleep(0.6)  # quiet for 3 linger periods
        assert cancelled == []
        procs[0].emit(TASK_DONE)
        procs[0].emit(RESULT)  # the follow-up reply
        assert _wait(lambda: cancelled, timeout=3)  # nothing left: ended as before

    def _background(self, monkeypatch, *, listening: bool) -> list:
        """The turn's process has a pid and left one background group."""
        monkeypatch.setattr(sessions_router, "ANOTHER_BRIDGE_LINGER_SECONDS", 0.2)
        monkeypatch.setattr(sessions_router, "LINGER_POLL_SECONDS", 0.02)
        monkeypatch.setattr(sessions_router, "BACKGROUND_POLL_SECONDS", 0.02)
        ended: list = []
        monkeypatch.setattr(sessions_router.claude_runner, "descendant_groups", lambda pid: [4242])
        monkeypatch.setattr(sessions_router.claude_runner, "groups_listening", lambda groups: listening)
        monkeypatch.setattr(sessions_router.claude_runner, "end_groups", lambda groups: ended.append(groups))
        return ended

    def test_a_background_command_that_is_not_a_server_keeps_the_turn(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled, pid=4000)
        ended = self._background(monkeypatch, listening=False)
        client.post("/sessions/sess-1/resume/queue", json={"message": "render it"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(RESULT)  # a render runs in the background
        time.sleep(0.6)
        assert cancelled == [] and ended == []
        procs[0].killed = True
        procs[0].end()

    def test_a_server_left_in_the_background_is_still_ended(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled, pid=4000)
        ended = self._background(monkeypatch, listening=True)
        client.post("/sessions/sess-1/resume/queue", json={"message": "run the preview"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(RESULT)
        assert _wait(lambda: cancelled, timeout=3)
        assert ended == [[4242]]

    def test_a_job_beside_a_server_keeps_the_turn(self, client, monkeypatch) -> None:  # noqa: F811
        # A reel render runs beside its vite server (ticket 37): the server
        # alone used to end the turn 2 minutes into a quiet render.
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled, pid=4000)
        ended = self._background(monkeypatch, listening=False)
        monkeypatch.setattr(sessions_router.claude_runner, "descendant_groups", lambda pid: [4242, 4343])
        monkeypatch.setattr(sessions_router.claude_runner, "groups_listening", lambda groups: 4242 in groups)  # any listener in the list
        client.post("/sessions/sess-1/resume/queue", json={"message": "render it"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(RESULT)
        time.sleep(0.6)
        assert cancelled == [] and ended == []
        procs[0].killed = True
        procs[0].end()

    def test_background_work_past_the_limit_is_ended(self, client, monkeypatch) -> None:  # noqa: F811
        procs: list = []
        cancelled: list = []
        self._alive_procs(monkeypatch, procs, cancelled, pid=4000)
        ended = self._background(monkeypatch, listening=False)
        monkeypatch.setattr(sessions_router, "ANOTHER_BRIDGE_BACKGROUND_WAIT_SECONDS", 0)
        monkeypatch.setattr(sessions_router, "OVERDUE_GRACE_SECONDS", 0.3)
        client.post("/sessions/sess-1/resume/queue", json={"message": "make the reel"})
        assert _wait(lambda: procs and procs[0].stdin.lines)
        procs[0].emit(TASK_STARTED)
        procs[0].emit(RESULT)
        assert _wait(lambda: cancelled, timeout=3)  # the agent ran too long
        assert ended == [[4242]]

    def test_the_phone_note_warns_about_servers(self) -> None:
        assert "shopify theme dev" in sessions_router.PHONE_TURN_NOTE
        assert "localhost" in sessions_router.PHONE_TURN_NOTE


def test_only_servers_needs_every_group_to_listen() -> None:
    from services import claude_runner

    def fake(groups, run=None):
        return 10 in groups  # like lsof: any listener in the list; 10 is a server, 20 a render

    real = claude_runner.groups_listening
    claude_runner.groups_listening = fake
    try:
        assert claude_runner.only_servers([10]) is True
        assert claude_runner.only_servers([10, 20]) is False
        assert claude_runner.only_servers([20]) is False
        assert claude_runner.only_servers([]) is False
    finally:
        claude_runner.groups_listening = real


def test_groups_listening_tells_a_server_from_a_job() -> None:
    import subprocess

    from services.claude_runner import groups_listening

    def answer(code: int, out: str):
        def run(args, **_kw):
            assert args[:5] == ["lsof", "-nP", "-a", "-g", "10,20"]
            return subprocess.CompletedProcess(args, code, stdout=out, stderr="")

        return run

    assert groups_listening([10, 20], run=answer(0, "12345\n")) is True  # a server
    assert groups_listening([10, 20], run=answer(1, "")) is False  # a render, a build
    assert groups_listening([10, 20], run=answer(2, "")) is True  # lsof failed: end as before
    assert groups_listening([]) is False

    def broken(args, **_kw):
        raise OSError("no lsof")

    assert groups_listening([10, 20], run=broken) is True


def test_descendant_groups_finds_background_shells_in_their_own_groups() -> None:
    from services.claude_runner import descendant_groups

    ps = """
     1     0     1
  4698     1  4698
 10297  4698 10297
 10305 10297 10297
 11000  4698  4698
 12000 11000 12000
 99999     1 99999
garbage
"""
    assert sorted(descendant_groups(4698, ps)) == [10297, 12000]
    assert descendant_groups(99999, ps) == []
