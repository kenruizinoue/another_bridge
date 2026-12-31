"""Ticket 57: the lines of a reply from the MessageDisplay hook."""

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from services import talk_lines, talk_watch
from tests.test_synced_tab import FakeTab, client, index, tab  # noqa: F401
from tests.test_talk_watch import MIC, _got, _say, _talk, _until, _user, live  # noqa: F401

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _batch(delta: str, index: int = 0, final: bool = False, session: str = "sess-1", message: str = "m1") -> dict:
    return {"session_id": session, "message_id": message, "index": index, "final": final, "delta": delta}


def _hook(batch: dict) -> None:
    done = subprocess.run(
        [str(SCRIPTS / "talk_lines.sh")], input=json.dumps(batch), text=True, capture_output=True, timeout=5,
        env={**os.environ, "ANOTHER_BRIDGE_TALK_LINES": str(talk_lines.DIR)},
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")


def test_the_hook_writes_only_while_somebody_waits() -> None:
    _hook(_batch("private"))
    assert not talk_lines.DIR.exists()
    talk_lines.start("sess-1")
    _hook(_batch("two\n", 1))
    _hook(_batch("one\n", 0))
    _hook(_batch("of another chat\n", session="other"))
    assert [b["delta"] for b in talk_lines.take("sess-1")] == ["one\n", "two\n"]
    assert talk_lines.take("sess-1") == [] and not list(talk_lines.DIR.glob("*.json"))
    assert talk_lines.DIR.stat().st_mode & 0o077 == 0
    _hook(_batch("late\n", 2))
    talk_lines.stop("sess-1")
    _hook(_batch("after\n", 3))
    assert list(talk_lines.DIR.iterdir()) == []


def test_two_chats_wait_and_each_gets_its_own() -> None:
    talk_lines.start("a")
    talk_lines.start("b")
    _hook(_batch("for b\n", session="b"))
    assert talk_lines.take("a") == []
    talk_lines.stop("a")
    assert [b["delta"] for b in talk_lines.take("b")] == ["for b\n"]
    talk_lines.stop("b")


def _feed(t: talk_watch.Talk, *deltas: str, message: str = "m1", final: bool = False) -> None:
    for i, delta in enumerate(deltas):
        t.on_batch(_batch(delta, i, final and i == len(deltas) - 1, message=message))
        t.on_lines()


def test_the_first_line_goes_out_alone_and_the_rest_when_the_paragraph_ends() -> None:
    t = _talk("why")
    t.on_line(_user("why"))
    _feed(t, "SPEECH: Got it.\n")
    assert _got(t) == [("Got it.", 0)]
    _feed(t, "The kettle whistles and then it stops.\n", "\n", "More\n")
    assert _got(t) == [("Got it.", 0), ("The kettle whistles and then it stops.", 1)]


def test_updates_and_a_message_that_is_only_speech() -> None:
    t = _talk("go")
    t.on_line(_user("go"))
    _feed(t, "SPEECH UPDATE: Let me check.\n", "I look at the log.\n\n", message="m1")
    _feed(t, "SPEECH: It's done.", message="m2", final=True)
    assert _got(t) == [("Let me check.", 0), ("I look at the log.", 0), ("It's done.", 1)]


def test_from_the_hook_to_the_phone_without_the_screen(client, live: FakeTab, monkeypatch) -> None:  # noqa: F811
    _say(client, f"why {MIC}")
    assert _until(lambda: live.sent)
    _hook(_batch("SPEECH: Yes, exactly.\n"))
    got = client.get("/sessions/sess-1/talk?after=0&wait=5").json()["events"]
    assert [(e["text"], e["upto"]) for e in got] == [("Yes, exactly.", 0)]
    monkeypatch.setattr(talk_watch, "_look", lambda *a: pytest.fail("the screen was read"))
    live.status = "busy"
    live.write_record()
    _hook(_batch("It burns fuel.\n\n", 1))
    got = client.get("/sessions/sess-1/talk?after=1&wait=5").json()["events"]
    assert [(e["text"], e["upto"]) for e in got] == [("It burns fuel.", 1)]


def test_the_installer_keeps_everything_else() -> None:
    spec = importlib.util.spec_from_file_location("install_talk_hook", SCRIPTS / "install_talk_hook.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    mine = {"model": "x", "hooks": {"Stop": [1], "MessageDisplay": [{"hooks": [{"command": "other"}]}]}}
    added = tool.changed(mine)
    assert added["model"] == "x" and added["hooks"]["Stop"] == [1]
    assert len(added["hooks"]["MessageDisplay"]) == 2
    assert tool.changed(added) == added
    assert tool.changed(added, remove=True) == mine
    assert tool.changed({}, remove=True) == {"hooks": {}}
