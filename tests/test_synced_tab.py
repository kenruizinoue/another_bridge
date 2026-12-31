"""Synced mode (ticket 40): messages typed into the session's Mac tab.

``FakeTab`` plays iTerm2 plus Claude Code: it takes the typed pieces,
draws the input box, and writes the session record and the transcript the
way the real ones were seen to on 2026-12-28."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from routers import sessions as sessions_router
from services import mac_terminal, process_view, synced_tab, terminal_activity
from tests import fake_turns
from tests.test_sessions import CWD, _reset_resume_state, client, index  # noqa: F401  (fixtures)

RULE = "─" * 60
TTY = "/dev/ttys042"
PID = 4242
HINT = 'write a test for the parser'
TRUST = f"{RULE}\n Trust this folder?\n /Users/dev\n❯ No, exit\n  Yes, I trust this folder\n enter to confirm"


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


class FakeTab:
    def __init__(self, transcript: Path, sid: str = "sess-1") -> None:
        self.sid, self.transcript = sid, transcript
        self.box, self.hint, self.stash = "", "", ""
        self.status = "idle"
        self.started = time.time() - 3600
        self.has_record, self.starting = True, False
        self.menu: str | None = None  # shown instead of the box
        self.trust: str | None = None  # the trust question is on screen
        self.typed: list[str] = []
        self.sent: list[str] = []
        self.reloads = 0
        self.lose_enters = 0
        self.deaf = False
        self.commands: list[dict] = []
        self.opened = 0
        self.write_record()

    def write_record(self) -> None:
        folder = terminal_activity.watch.sessions_dir
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"{PID}.json"
        if not self.has_record:
            f.unlink(missing_ok=True)
            return
        f.write_text(json.dumps({
            "pid": PID, "sessionId": self.sid, "entrypoint": "cli", "status": self.status,
            "startedAt": self.started * 1000,
        }))

    def line(self, kind: str, text: str, entrypoint: str = "cli", at: float | None = None) -> None:
        with self.transcript.open("a") as fh:
            fh.write(json.dumps({
                "type": kind, "entrypoint": entrypoint, "timestamp": _iso(at or time.time()),
                "message": {"role": kind, "content": text},
            }) + "\n")

    def screen(self, tty: str, run=None) -> str | None:
        assert tty == TTY
        if self.trust:
            return TRUST
        if self.menu is not None:
            return f"{RULE}\n{self.menu}"
        return f"some reply\n{RULE}\n❯\xa0{self.box or self.hint}\n{RULE}\n  bypass permissions on" + (" · draft stashed" if self.stash else "")

    def type(self, tty: str, pieces: list[str], run=None, *, last_after: float = 0) -> bool:
        assert tty == TTY
        self.typed += pieces
        for p in pieces:
            if p == "\r":
                self.enter()
            elif p == "\x7f":
                self.box = self.box[:-1]
            elif p == "\x13":  # as Claude Code 2.1.358 does it
                self.box, self.stash = ("", self.box) if self.box else (self.stash, "")
            else:
                self.box += p
        return True

    def enter_trust(self) -> None:
        self.trust, self.starting = None, False
        self.has_record, self.started = True, time.time()
        self.write_record()

    def enter(self) -> None:
        assert not self.trust, "nothing may answer the trust question"
        if self.lose_enters:
            self.lose_enters -= 1
            return
        text, self.box = self.box.strip(), ""
        if self.deaf:
            return
        if text.startswith("/resume "):
            self.reloads += 1
            return
        self.sent.append(text)
        self.box, self.stash = self.stash, ""
        if text.startswith("/"):
            return
        if self.status == "busy":
            with self.transcript.open("a") as fh:
                fh.write(json.dumps({"type": "queue-operation", "operation": "enqueue", "content": text}) + "\n")
        else:
            self.line("user", text)


@pytest.fixture
def tab(index, monkeypatch):  # noqa: F811
    path = index.transcript_path("sess-1")
    # A tab that already holds everything in the transcript.
    t = FakeTab(path)
    t.line("user", "earlier, at the Mac", at=time.time() - 1800)
    monkeypatch.setattr(mac_terminal, "type_pieces", t.type)
    monkeypatch.setattr(mac_terminal, "read_screen", t.screen)
    monkeypatch.setattr(mac_terminal, "tty_of", lambda pid, run=None: TTY if pid == PID else None)
    monkeypatch.setattr(mac_terminal, "resume_processes", lambda sid, exclude_parent, run=None: [PID] if t.starting else [])
    monkeypatch.setattr(terminal_activity, "_pid_alive", lambda pid: pid == PID)
    monkeypatch.setattr(process_view, "read_ps", lambda: {})
    monkeypatch.setattr(process_view, "snapshot", lambda recs, rows, own: [{"commands": t.commands}])

    def open_tab(command, app, run=None):
        t.opened += 1
        t.open_command = command
        t.starting = True

    monkeypatch.setattr(mac_terminal, "open_tab", open_tab)
    monkeypatch.setattr(synced_tab, "_hands_off_seconds", lambda: 60.0)
    real_sleep = time.sleep
    monkeypatch.setattr(synced_tab.time, "sleep", lambda s: real_sleep(min(s, 0.005)))
    for name, value in (("CONFIRM_SECONDS", 0.15), ("SCREEN_SECONDS", 0.15), ("RELOAD_SECONDS", 0.3)):
        monkeypatch.setattr(synced_tab, name, value)
    return t


def _prepare(t: FakeTab, force: bool = False):
    t.write_record()
    return synced_tab.prepare("sess-1", t.transcript, lambda: mac_terminal.open_tab("cmd", "iterm"), force=force)


def _send(t: FakeTab, text: str, force: bool = False) -> bool:
    ready = _prepare(t, force)
    assert isinstance(ready, synced_tab.Ready), ready
    return synced_tab.type_message("sess-1", ready, text, t.transcript)


# ── What gets typed ───────────────────────────────────────────────────


class TestText:
    def test_lines_are_split_by_ctrl_j_and_long_ones_cut_small(self) -> None:
        text = "a" * 400 + "\n\nlast"
        pieces = synced_tab.pieces_of(text)
        assert "".join(pieces) == text
        assert max(map(len, pieces)) <= synced_tab.PIECE_CHARS
        assert pieces[-3:] == ["\n", "\n", "last"]

    def test_control_characters_never_reach_the_terminal(self) -> None:
        out = synced_tab.typeable("a\x1b[201~b\x03c\x7f\r\nd\te\x9b")
        assert out == "a[201~bc\nd    e"

    @pytest.mark.parametrize("text, typed", [
        ("!ls", " !ls"), ("?", " ?"), ("& go", " & go"), ("see @src/a", "see @src/a "), ("end\\", "end\\ "),
        ("/compact", "/compact"), ("plain", "plain"),
    ])
    def test_keys_with_a_meaning_are_disarmed(self, text: str, typed: str) -> None:
        assert synced_tab.typeable(text) == typed

    def test_leaving_commands(self) -> None:
        assert synced_tab.leaving_command("/clear") == "/clear"
        assert synced_tab.leaving_command("/Resume abc") == "/resume"
        assert synced_tab.leaving_command("/compact") is None
        assert synced_tab.leaving_command("say /clear") is None

    def test_prompt_box(self) -> None:
        assert synced_tab.prompt_box(f"x\n{RULE}\n❯\xa0\n{RULE}\n hint") == ""
        assert synced_tab.prompt_box(f"x\n{RULE}\n❯\xa0two\n  lines\n{RULE}\n") == "two\n  lines"
        assert synced_tab.prompt_box(f"{RULE}\n Ask\n ❯ 1. Red\n") is None
        assert synced_tab.prompt_box("kenruizinoue % ") is None


    def test_a_question_is_shown_without_the_chat_above_it(self) -> None:
        screen = f"⏺ old reply\n❯ ask me\n{RULE}\n  Red or blue?\n  ❯ 1. Red\n    2. Blue\n"
        assert synced_tab.question_part(screen) == "  Red or blue?\n  ❯ 1. Red\n    2. Blue"
        assert synced_tab.question_part("Resume from summary?\n  ❯ Yes") == "Resume from summary?\n  ❯ Yes"


# ── Getting the tab ready ─────────────────────────────────────────────


class TestPrepare:
    def test_an_idle_tab_gets_the_message_exactly(self, tab: FakeTab) -> None:
        text = 'line "one"\n\nsecond 日本語 😀 ' + "word " * 300 + "end"
        assert _send(tab, text)
        assert tab.sent == [text] and tab.reloads == 0

    def test_a_working_tab_holds_unless_forced(self, tab: FakeTab) -> None:
        tab.status = "busy"
        assert _prepare(tab) == "tab_busy"
        assert tab.typed == []
        assert _send(tab, "kiwi", force=True)
        assert tab.sent == ["kiwi"]

    def test_a_draft_is_set_aside_and_comes_back(self, tab: FakeTab) -> None:
        tab.box = "half written"
        assert _send(tab, "from the phone")
        assert tab.sent == ["from the phone"] and tab.box == "half written"
        tab.status = "busy"
        assert _send(tab, "one more", force=True)
        assert tab.sent[1:] == ["one more"] and tab.box == "half written"

    def test_nothing_is_sent_while_ken_types_there(self, tab: FakeTab, monkeypatch) -> None:
        monkeypatch.setattr(synced_tab, "_hands_off_seconds", lambda: 0.1)
        tab.box = "half"
        real = synced_tab._box
        monkeypatch.setattr(synced_tab, "_box", lambda tty: (real(tty) or "") + " more")
        assert _prepare(tab) == "draft"
        assert tab.typed == []
        monkeypatch.setattr(synced_tab, "_box", real)  # he stopped, but works elsewhere on the Mac
        assert _send(tab, "hi") and tab.box == "half"

    def test_a_second_draft_is_never_set_aside_over_the_first(self, tab: FakeTab) -> None:
        tab.box, tab.stash = "second", "first"
        assert _prepare(tab) == "draft"
        assert (tab.box, tab.stash) == ("second", "first")
        tab.box, tab.hint = "", HINT
        assert _send(tab, "hi") and tab.sent == ["hi"]

    def test_a_draft_holds_a_reload_and_is_probed_once(self, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        tab.box = "half written"
        assert _prepare(tab) == "draft"
        assert tab.box == "half written" and tab.typed == ["x", "\x7f"]
        assert _prepare(tab, force=True) == "draft"
        assert tab.typed == ["x", "\x7f"]

    def test_a_gray_hint_is_not_a_draft(self, tab: FakeTab) -> None:
        tab.hint = HINT
        assert _send(tab, "hello")
        assert tab.sent == ["hello"]

    def test_the_try_hint_needs_no_probe(self, tab: FakeTab) -> None:
        tab.hint = 'Try "fix typecheck errors"'
        assert isinstance(_prepare(tab), synced_tab.Ready)
        assert tab.typed == []

    def test_a_question_holds_and_shows_the_screen(self, tab: FakeTab) -> None:
        tab.status, tab.menu = "waiting", "red or blue?\n❯ 1. Red"
        assert _prepare(tab) == "question"
        assert "red or blue?" in synced_tab.screen_of("sess-1")
        tab.status, tab.menu = "idle", None
        assert isinstance(_prepare(tab), synced_tab.Ready)
        assert synced_tab.screen_of("sess-1") is None

    def test_a_tab_outside_iterm(self, tab: FakeTab, monkeypatch) -> None:
        monkeypatch.setattr(mac_terminal, "read_screen", lambda tty: None)
        assert _prepare(tab) == "no_tab"

    def test_phone_turns_reload_the_tab_once(self, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        assert _send(tab, "next")
        assert tab.reloads == 1 and tab.sent == ["next"]
        assert _send(tab, "again")
        assert tab.reloads == 1

    def test_a_tab_opened_after_the_phone_turns_is_not_reloaded(self, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        tab.started = time.time() - 30
        assert _send(tab, "next")
        assert tab.reloads == 0

    def test_a_reload_waits_for_a_background_job(self, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        tab.commands = [{"pid": 1}]
        assert _prepare(tab) == "background"
        assert tab.reloads == 0
        assert _prepare(tab, force=True) == "background"  # "now" is not "stop the job"
        ready = synced_tab.prepare("sess-1", tab.transcript, lambda: None, over_background=True)
        assert isinstance(ready, synced_tab.Ready) and tab.reloads == 1

    def test_a_stale_working_tab_waits_even_when_forced(self, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        tab.status = "busy"
        assert _prepare(tab, force=True) == "tab_busy"

    def test_no_tab_opens_one_then_asks_for_trust(self, tab: FakeTab) -> None:
        tab.has_record = False
        assert _prepare(tab) == "opening"
        tab.trust = "no"
        assert _prepare(tab) == "trust"
        assert "Trust this folder?" in synced_tab.screen_of("sess-1")
        assert tab.opened == 1 and tab.typed == []  # never answered by itself
        tab.enter_trust()  # Ken, at the Mac
        assert isinstance(_prepare(tab), synced_tab.Ready)
        assert tab.opened == 1

    def test_a_tab_that_never_starts_is_not_opened_again(self, tab: FakeTab, monkeypatch) -> None:
        tab.has_record = False
        assert _prepare(tab) == "opening"
        tab.starting = False
        monkeypatch.setattr(synced_tab, "OPEN_SECONDS", 0)
        assert _prepare(tab) == "no_tab"
        assert tab.opened == 1


class TestTyping:
    def test_a_lost_enter_is_pressed_again(self, tab: FakeTab) -> None:
        tab.lose_enters = 1
        assert _send(tab, "hello")
        assert tab.sent == ["hello"]

    def test_a_message_that_never_shows_up_is_reported(self, tab: FakeTab) -> None:
        tab.deaf = True
        assert not _send(tab, "hello")

    def test_a_slash_command_counts_once_it_left_the_box(self, tab: FakeTab, monkeypatch) -> None:
        monkeypatch.setattr(synced_tab, "CONFIRM_SECONDS", 4)
        assert _send(tab, "/compact")
        assert tab.sent == ["/compact"]


# ── AppleScript ───────────────────────────────────────────────────────


class TestScripts:
    def _run(self, out: str, code: int = 0):
        calls = []

        def run(args, **kw):
            calls.append((args, kw))
            return subprocess.CompletedProcess(args, code, out, "boom")

        return run, calls

    @pytest.fixture(autouse=True)
    def _real_osascript(self, monkeypatch):
        def osascript(script, args, timeout, run):
            assert run is not subprocess.run
            r = run(["osascript", "-", *args], input=script, timeout=timeout)
            if r.returncode:
                raise mac_terminal.OpenError(r.stderr)
            return r.stdout

        monkeypatch.setattr(mac_terminal, "_osascript", osascript)

    def test_text_is_passed_as_arguments_never_as_script(self) -> None:
        run, calls = self._run("sent\n")
        assert mac_terminal.type_pieces(TTY, ['"; do shell script "x"', "\r"], run, last_after=0.3)
        args, kw = calls[0]
        assert args[2:] == [TTY, "", "", "", "300", '"; do shell script "x"', "\r"]
        assert "do shell script" not in kw["input"]

    def test_the_place_of_a_tab_is_asked_first_next_time(self) -> None:
        run, calls = self._run("sent 12 3 ABC-1\n")
        assert mac_terminal.type_pieces(TTY, ["a"], run)
        assert mac_terminal.read_screen(TTY, self._run("screen 12 4 ABC-1\nline 1\n")[0]) == "line 1\n"
        mac_terminal.type_pieces(TTY, ["a"], run)
        assert calls[1][0][2:6] == [TTY, "12", "4", "ABC-1"]
        assert not mac_terminal.type_pieces(TTY, ["a"], self._run("missing\n")[0])
        assert TTY not in mac_terminal._places

    def test_missing_gone_and_bad_tty(self) -> None:
        assert not mac_terminal.type_pieces(TTY, ["a"], self._run("missing\n")[0])
        with pytest.raises(mac_terminal.OpenError):
            mac_terminal.type_pieces(TTY, ["a"], self._run("gone\n")[0])
        with pytest.raises(mac_terminal.OpenError):
            mac_terminal.type_pieces("/dev/../x", ["a"], self._run("sent\n")[0])

    def test_read_screen(self) -> None:
        assert mac_terminal.read_screen(TTY, self._run("screen\nline 1\nline 2\n")[0]) == "line 1\nline 2\n"
        assert mac_terminal.read_screen(TTY, self._run("missing\n")[0]) is None


# ── Through the API ───────────────────────────────────────────────────


def _wait(cond, timeout: float = 4.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def api(client, tab, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(sessions_router, "SYNCED_POLL_SECONDS", 0.03)
    monkeypatch.setattr(sessions_router, "ANOTHER_CODER_ATTACHMENTS_DIR", tmp_path / "att")
    yield client
    with sessions_router._queue_guard:
        sessions_router._queues.clear()
        sessions_router._paused.clear()
    assert _wait(lambda: "sess-1" not in sessions_router._workers)


def _status(api) -> dict:
    return api.get("/sessions/sess-1/resume/status").json()


def _queue(api, message: str, **extra):
    return api.post("/sessions/sess-1/resume/queue", json={"message": message, "synced": True, **extra})


class TestApi:
    def test_a_synced_message_is_typed_and_starts_no_phone_turn(self, api, tab: FakeTab) -> None:
        assert _queue(api, "hello tab").status_code == 200
        assert _wait(lambda: tab.sent == ["hello tab"])
        assert _wait(lambda: _status(api)["queue_count"] == 0)
        assert _status(api)["running"] is False

    def test_it_waits_for_the_tab_and_send_now_types_it(self, api, tab: FakeTab) -> None:
        tab.status = "busy"
        tab.write_record()
        item = _queue(api, "wait for it").json()["id"]
        assert _wait(lambda: _status(api)["held"] == "tab_busy")
        assert _status(api)["queue_items"][0]["synced"] is True
        assert api.post(f"/sessions/sess-1/resume/queue/{item}/send-now", json={}).json()["status"] == "starting"
        assert _wait(lambda: tab.sent == ["wait for it"])

    def test_send_now_on_a_background_hold_reloads(self, api, tab: FakeTab) -> None:
        tab.line("user", "from the phone", entrypoint="sdk-cli", at=time.time() - 60)
        tab.commands = [{"pid": 1}]
        item = _queue(api, "go").json()["id"]
        assert _wait(lambda: _status(api)["held"] == "background")
        api.post(f"/sessions/sess-1/resume/queue/{item}/send-now", json={})
        assert _wait(lambda: tab.sent == ["go"]) and tab.reloads == 1

    def test_a_question_shows_its_screen(self, api, tab: FakeTab) -> None:
        tab.status, tab.menu = "waiting", "red or blue?"
        tab.write_record()
        _queue(api, "hi")
        assert _wait(lambda: _status(api)["held"] == "question")
        body = _status(api)
        assert "red or blue?" in body["synced"]["screen"]
        assert body["terminal"]["waiting"] is True

    def test_an_unconfirmed_message_is_kept_and_not_typed_twice(self, api, tab: FakeTab) -> None:
        tab.deaf = True
        item = _queue(api, "lost").json()["id"]
        assert _wait(lambda: _status(api)["held"] == "unconfirmed")
        typed = len(tab.typed)
        time.sleep(0.2)
        assert len(tab.typed) == typed
        tab.deaf = False
        api.post(f"/sessions/sess-1/resume/queue/{item}/send-now", json={})
        assert _wait(lambda: tab.sent == ["lost"])

    def test_switching_to_phone_sends_waiting_messages_as_phone_turns(self, api, tab: FakeTab, monkeypatch) -> None:
        tab.box, tab.stash = "Ken is typing", "an older draft"
        seen = {}

        def spawn(session_id, cwd, message, images, job_id, spoken=False, connectors=True):
            seen.update(message=message, connectors=connectors)
            raise RuntimeError("enough")

        monkeypatch.setattr(sessions_router, "_spawn_streaming", spawn)
        _queue(api, "hi")
        assert _wait(lambda: _status(api)["held"] == "draft")
        r = api.post("/sessions/sess-1/resume/queue/mode", json={"synced": False, "connectors": False})
        assert r.json()["changed"] == 1
        assert _wait(lambda: seen == {"message": "hi", "connectors": False})
        assert tab.sent == []

    def test_photos_go_as_files(self, api, tab: FakeTab, tmp_path) -> None:
        _queue(api, "look", images=[{"media_type": "image/png", "data": "QUJD"}])
        assert _wait(lambda: tab.sent)
        path = Path(tab.sent[0].rsplit("- ", 1)[1])
        assert path.suffix == ".png" and path.read_bytes() == b"ABC"

    def test_commands_that_leave_the_chat_are_refused(self, api, tab: FakeTab) -> None:
        assert _queue(api, "/clear").status_code == 422
        assert _status(api)["queue_count"] == 0

    def test_a_message_being_typed_cant_be_deleted_or_edited(self, api, tab: FakeTab) -> None:
        with sessions_router._queue_guard:
            sessions_router._queues["sess-1"] = [
                {"id": "a", "message": "m", "text": "m", "images": [], "preview": "m", "synced": True, "typing": True}
            ]
        assert api.delete("/sessions/sess-1/resume/queue/a").status_code == 409
        assert api.patch("/sessions/sess-1/resume/queue/a", json={"message": "z"}).status_code == 409
        assert api.post("/sessions/sess-1/resume/queue/a/send-now", json={}).status_code == 409

    def test_a_missing_tab_is_opened_in_the_sessions_folder(self, api, tab: FakeTab) -> None:
        tab.has_record = False
        tab.write_record()
        _queue(api, "hi")
        assert _wait(lambda: tab.opened == 1)
        assert "--resume sess-1" in tab.open_command and CWD in tab.open_command


class TestConnectors:
    def test_off_loads_no_servers_and_tells_claude(self) -> None:
        flags = sessions_router._resume_flags("s", connectors=False)
        assert "--strict-mcp-config" in flags and "--mcp-config" not in flags
        assert "Connectors" in sessions_router._streamed_message("hi", connectors=False)

    def test_on_is_as_before(self) -> None:
        flags = sessions_router._resume_flags("s")
        assert "--strict-mcp-config" not in flags
        note = sessions_router._streamed_message("hi")
        assert sessions_router.PHONE_TURN_NOTE in note and "Connectors" not in note


# ── Compacting (ticket 47) ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("above", "expected"),
    [
        ("· Compacting conversation… (14s · ↓ 904 tokens)\n  ⎿  Tip: Continue in Desktop with /desktop", "14s"),
        ("✻ Compacting conversation… (1m 4s · ↓ 3k tokens)", "1m 4s"),
        ("✽ Compacting conversation…", ""),
        ("✻ Orbiting… (20s · ↓ 1.9k tokens)", None),
        ("⏺ Compacting conversation… (14s) is what it shows", None),
        ("· Compacting conversation… (14s)\n" + "a reply\n" * 9, None),
    ],
)
def test_compacting_is_read_right_above_the_box(above: str, expected) -> None:
    assert synced_tab.compacting_part(f"⏺ old\n\n{above}\n\n{RULE}\n❯ \n{RULE}\n  esc") == expected


def test_the_status_tells_the_phone_and_reads_the_screen_once(client, tab: FakeTab, monkeypatch) -> None:  # noqa: F811
    synced_tab._compacting.clear()
    reads = []
    screen = f"· Compacting conversation… (14s · ↓ 904 tokens)\n\n{RULE}\n❯ \n{RULE}"
    monkeypatch.setattr(mac_terminal, "read_screen", lambda tty: reads.append(tty) or screen)
    tab.status = "busy"
    tab.write_record()
    for _ in range(2):
        assert client.get("/sessions/sess-1/resume/status").json()["terminal"]["compacting"] == "14s"
    assert len(reads) == 1
    tab.status = "idle"
    tab.write_record()
    assert "compacting" not in client.get("/sessions/sess-1/resume/status").json()["terminal"]
    synced_tab._compacting.clear()
