"""The spoken part of an answer, early and once (ticket 44)."""

from __future__ import annotations

import json
import time

import pytest

from services import mac_terminal, synced_tab, talk_watch
from services.talk_watch import Talk, speeches
from tests.test_sessions import _reset_resume_state, client, index  # noqa: F401  (fixtures)
from tests.test_synced_tab import FakeTab, tab  # noqa: F401  (fixtures)

MIC = "\U0001f3a4"
RULE = "─" * 40


def _user(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _queued(text: str) -> dict:
    return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text}}


def _reply(text: str) -> dict:
    return {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


END = {"type": "system", "subtype": "turn_duration"}


def _talk(*said: str) -> Talk:
    return Talk(said=[talk_watch.flat(s) for s in said])


def _got(talk: Talk) -> list[tuple[str, int]]:
    return [(e["text"] or f"reply:{e['reply']}", e["upto"]) for e in talk.events]


# ── Reading ───────────────────────────────────────────────────────────


def test_a_paragraph_on_the_screen_is_joined_and_known_to_be_complete() -> None:
    screen = f"❯ why {MIC}\n\n⏺ SPEECH: It burns fuel and\n  pushes a piston.\n\n  How it works\n\n{RULE}\n❯ \n{RULE}"
    assert speeches(screen) == [("It burns fuel and pushes a piston.", True)]


@pytest.mark.parametrize("after", ["", "\n✻ Cooking… (3s · esc to interrupt)\n", f"\n{RULE}\n❯ \n{RULE}"])
def test_only_the_spinner_or_the_box_below_is_not_complete(after: str) -> None:
    assert speeches(f"⏺ SPEECH: It burns\n{after}") == [("It burns", False)]


def test_an_older_answer_above_his_message_does_not_count() -> None:
    old = "❯ engines\n\n⏺ SPEECH: A\n\n  Interrupted\n\n❯ a color\n\n"
    box = f"{RULE}\n❯ \n{RULE}"
    assert speeches(talk_watch.latest_part(old + box)) == []
    assert speeches(talk_watch.latest_part(old + "⏺ SPEECH: Teal.\n\n  More\n" + box)) == [("Teal.", True)]
    waiting = "❯ engines\n\n⏺ SPEECH: It burns.\n\n  More\n\n❯ and boats\n" + box
    assert speeches(talk_watch.latest_part(waiting, 1)) == [("It burns.", True)]
    assert speeches(talk_watch.latest_part("⏺ SPEECH: It burns.\n\n  More\n" + box)) == [("It burns.", True)]


def test_code_and_mentions_are_not_speech() -> None:
    assert speeches("```\nSPEECH: no\n```\nthe word SPEECH: no") == []


# ── Once each, and for which message ─────────────────────────────────


def test_early_words_are_not_said_again_from_the_transcript() -> None:
    t = _talk(f"why {MIC}")
    t.on_line(_user(f"why {MIC}"))
    t.on_screen("It burns fuel.")
    assert _got(t) == [("It burns fuel.", 1)] and t.waiting
    t.on_line(_reply("SPEECH: It burns **fuel**.\n\nMore"))
    t.on_line(END)
    assert _got(t) == [("It burns fuel.", 1)] and not t.waiting


def test_words_read_a_moment_too_soon_get_their_end() -> None:
    t = _talk("why")
    t.on_line(_user("why"))
    t.on_screen("It burns fuel in small amounts inside sealed cylinders, all day.")
    t.on_line(_reply("SPEECH: It burns fuel in small amounts inside sealed cylinders, all day. Then it turns."))
    assert _got(t)[-1] == ("Then it turns.", 1)


def test_a_message_taken_into_the_turn_gets_one_answer_for_both() -> None:
    t = _talk("fix it", "and test it")
    t.on_line(_user("fix it"))
    t.on_line(_queued("and test it"))
    t.on_line(_reply("SPEECH: Fixed and tested."))
    t.on_line(END)
    assert _got(t) == [("Fixed and tested.", 2)] and not t.waiting


def test_a_message_answered_in_the_next_turn_gets_its_own() -> None:
    t = _talk("fix it", "and test it")
    t.on_line(_user("fix it"))
    t.on_line(_reply("SPEECH: Fixed."))
    t.on_line(END)
    assert _got(t) == [("Fixed.", 1)] and t.waiting
    t.on_line(_user("and test it"))
    t.on_line(_reply("SPEECH: Tested."))
    assert _got(t)[-1] == ("Tested.", 2) and not t.waiting


def test_the_same_words_twice_are_two_messages() -> None:
    t = _talk("go on", "go on")
    t.on_line(_user("go on"))
    assert t.delivered == 1
    t.on_line(_queued("go on"))
    assert t.delivered == 2


def test_no_spoken_part_gives_the_reply_at_the_end() -> None:
    t = _talk("hi")
    t.on_line(_user("hi"))
    t.on_line(_reply("Hello there."))
    assert not t.events
    t.on_line(END)
    assert _got(t) == [("reply:Hello there.", 1)]


def test_the_answer_before_and_agents_do_not_count() -> None:
    t = _talk("next")
    t.on_line(_reply("SPEECH: Old answer."))
    t.on_screen("Old answer.")
    t.on_line({**_reply("SPEECH: An agent."), "isSidechain": True})
    assert not t.events


def test_a_stopped_turn_says_nothing_more_and_the_next_one_does() -> None:
    t = _talk("explain engines", "something else")
    t.on_line(_user("explain engines"))
    t.stopped()
    t.on_screen("A car engine burns fuel.")
    t.on_line(_reply("SPEECH: A car engine burns t"))
    t.on_line(_user("[Request interrupted by user]"))
    assert not t.events and t.waiting  # the second one still waits
    t.on_line(_user("something else"))
    t.on_line(_reply("SPEECH: Sure."))
    assert _got(t) == [("Sure.", 2)] and not t.waiting


def test_an_update_is_said_once_and_the_answer_is_still_waited_for() -> None:
    t = _talk("one", "build it")
    t.on_line(_user("one"))
    t.on_line(_reply("SPEECH: One."))
    t.on_line(_user("build it"))
    t.on_update("I'll build it now.")  # from the screen
    t.on_line(_reply("SPEECH UPDATE: I'll build it now.\n\nReading the code."))
    t.on_line(_reply("SPEECH UPDATE: Found the cause."))
    assert _got(t)[1:] == [("I'll build it now.", 1), ("Found the cause.", 1)] and t.waiting
    t.on_line(_reply("SPEECH: Done."))
    assert _got(t)[-1] == ("Done.", 2) and not t.waiting


def test_an_update_never_stands_in_for_the_answer() -> None:
    t = _talk("hi")
    t.on_line(_user("hi"))
    t.on_line(_reply("All good."))
    t.on_line(_reply("SPEECH UPDATE: Checking\nit now."))
    t.on_line(END)
    assert _got(t) == [("Checking it now.", 0), ("reply:All good.", 1)]


def test_updates_come_off_the_screen_in_order() -> None:
    t = _talk("go")
    t.on_line(_user("go"))
    screen = "❯ go\n\n⏺ SPEECH UPDATE: Starting.\n\n⏺ Bash(ls)\n\n⏺ SPEECH: Done.\n\n  More\n"
    assert talk_watch.spoken(screen) == [("Starting.", True, True), ("Done.", True, False)]
    assert speeches(screen) == [("Done.", True)]


def test_the_first_sentence_goes_out_while_the_rest_is_written() -> None:
    t = _talk("why")
    t.on_line(_user("why"))
    for grown in ("It burns", "It burns fuel in small", "It burns fuel in cylinders.", "It burns fuel in cylinders. That"):
        t.on_part(grown)
    t.on_part("It burns fuel in cylinders. That moves the car. And")  # once only
    assert _got(t) == [("It burns fuel in cylinders.", 0)] and t.waiting
    t.on_screen("It burns fuel in cylinders. That moves the car.")
    t.on_line(_reply("SPEECH: It burns fuel in cylinders. That moves the car.\n\nMore"))
    t.on_line(END)
    assert _got(t)[1:] == [("That moves the car.", 1)]


def test_a_begun_answer_can_end_in_the_transcript_or_be_all_there_is() -> None:
    t = _talk("a", "b")
    t.on_line(_user("a"))
    t.on_part("One two three *four*. And")
    t.on_line(_reply("SPEECH: One two three four. And five."))
    t.on_line(_user("b"))
    t.on_part("Six seven eight nine. T")
    t.on_line(_reply("SPEECH: Six seven eight nine."))
    assert _got(t)[1:] == [("And five.", 1), ("Six seven eight nine.", 1), ("reply:", 2)]


def test_an_update_begun_early_is_not_said_twice() -> None:
    t = _talk("go")
    t.on_line(_user("go"))
    t.on_part("Looking at it now. Then")
    t.on_line(_reply("SPEECH UPDATE: Looking at it now. Then I build."))
    assert _got(t) == [("Looking at it now.", 0), ("Then I build.", 0)]


@pytest.mark.parametrize("text, head", [
    ("Yes. It works now. And", "Yes. It works now."), ("It took 3.5 seconds in all", ""), ("It is all done now.", ""),
])
def test_only_a_surely_finished_sentence_counts(text: str, head: str) -> None:
    assert talk_watch.first_sentence(text) == head


# ── The whole way ─────────────────────────────────────────────────────


@pytest.fixture
def live(tab: FakeTab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(talk_watch, "POLL_SECONDS", 0.02)
    tab.answer = ""
    real = tab.screen
    monkeypatch.setattr(mac_terminal, "read_screen", lambda tty, run=None: tab.answer or real(tty))
    return tab


def _say(client, text: str, **over) -> dict:  # noqa: F811
    r = client.post("/sessions/sess-1/resume/queue", json={"message": text, "synced": True, **over})
    assert r.status_code == 200
    return r.json()


def _until(f, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.02)
    return False


def test_a_voice_message_is_answered_from_the_screen(client, live: FakeTab) -> None:  # noqa: F811
    first = _say(client, f"why {MIC}")
    assert first["talk"] == {"number": 1, "after": 0}
    assert _until(lambda: live.sent)
    live.status = "busy"
    live.write_record()
    live.answer = "⏺ SPEECH: It burns fuel.\n\n  How it works"
    got = client.get("/sessions/sess-1/talk?after=0&wait=5").json()
    assert got["known"] and got["events"] == [{"id": 1, "text": "It burns fuel.", "upto": 1, "reply": ""}]
    with live.transcript.open("a") as fh:
        fh.write(json.dumps(_reply("SPEECH: It burns fuel.\n\nHow it works")) + "\n" + json.dumps(END) + "\n")
    assert _until(lambda: "sess-1" not in talk_watch._workers)
    assert client.get("/sessions/sess-1/talk?after=1&wait=0").json() == {"known": True, "events": []}
    live.answer, live.status = "", "idle"
    live.write_record()
    assert _say(client, f"and then {MIC}")["talk"] == {"number": 2, "after": 1}


def test_typed_messages_are_not_watched_and_nothing_known_says_so(client, live: FakeTab) -> None:  # noqa: F811
    assert _say(client, "typed")["talk"] is None
    assert client.get("/sessions/sess-1/talk?wait=0").json() == {"known": False, "events": []}


def test_a_message_taken_back_ends_the_wait(monkeypatch) -> None:
    monkeypatch.setattr(talk_watch.threading, "Thread", lambda **k: type("T", (), {"start": lambda self: None})())
    talk_watch.said("s", f"one {MIC}", lambda: None)
    talk_watch.taken_back("s", synced_tab.typeable(f"one {MIC}"))
    assert talk_watch.events("s", 0, 0) == [{"id": 1, "text": "", "upto": 1, "reply": ""}]
    talk_watch._workers.clear()


def test_an_update_reaches_the_phone_before_the_answer(client, live: FakeTab) -> None:  # noqa: F811
    _say(client, f"build it {MIC}")
    assert _until(lambda: live.sent)
    live.status = "busy"
    live.write_record()
    live.answer = "⏺ SPEECH UPDATE: Starting now.\n\n⏺ Bash(make)"
    got = client.get("/sessions/sess-1/talk?after=0&wait=5").json()["events"]
    assert got == [{"id": 1, "text": "Starting now.", "upto": 0, "reply": ""}]
    live.answer += "\n\n⏺ SPEECH: It works.\n\n  Details"
    got = client.get("/sessions/sess-1/talk?after=1&wait=5").json()["events"]
    assert got == [{"id": 2, "text": "It works.", "upto": 1, "reply": ""}]
