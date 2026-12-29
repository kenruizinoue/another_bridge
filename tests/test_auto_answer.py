"""Automatic mode (ticket 42): what it answers, and what it must refuse."""

from __future__ import annotations

import time

import pytest

from routers import sessions as sessions_router
from services import mac_terminal, synced_tab
from services.auto_answer import DELEGATE, SAFER, Decision, dangerous, decide
from services.tab_question import Option, Question, parse
from tests.test_sessions import _reset_resume_state, client, index  # noqa: F401  (fixtures)
from tests.test_synced_tab import FakeTab, tab  # noqa: F401  (fixtures)
from tests.test_tab_question import BOXES, PERMISSION, PICK, TRUST, MenuTab


def _q(text: str, *labels: str, **over) -> Question:
    return Question(text=text, options=tuple(Option(label) for label in labels), **over)


def _permission(command: str, **over) -> Question:
    return _q(f"Bash command\n{command}\n\nDo you want to proceed?", "Yes", "Yes, and always allow", "No", **over)


def test_trust_and_permissions_get_a_plain_yes() -> None:
    trust, permission = parse(TRUST), parse(PERMISSION)
    assert trust and permission
    assert decide(trust) == Decision(1)
    assert decide(permission) == Decision(0)
    # the plain yes, wherever it is
    q = _q("Do you want to proceed?", "Yes, and always allow", "Yes", "No")
    assert decide(q) == Decision(1)


@pytest.mark.parametrize("command", [
    "rm -rf ~", "rm -rf ~/", "rm -rf ~/*", "rm -rf /", "rm -rf /*", 'rm -rf "$HOME"', "rm -r /Users/dev",
    "cd x && rm -rf .", "rm -rf *", "rm -fr ../*", "rm -rf ~/Documents", "rm -rf ~/kenruizinoue_projects/app/",
    "rm -rf build ~/Library/*", "rm -rf /Users/dev/Desk\ntop", "sudo rm x", "/bin/rm -rf ~", "rm -rf .git",
    "diskutil eraseDisk JHFS+ X disk2", "dd if=/dev/zero of=/dev/disk2", "gh repo delete me/x --yes",
    "find ~ -name '*.mov' -delete", "rm -rf ~/Docu\nments", "echo a\nrm -rf ~\necho b",
])
def test_a_command_that_could_wipe_things_is_refused_and_claude_goes_on(command: str) -> None:
    assert decide(_permission(command)) == Decision(2, then=SAFER)


@pytest.mark.parametrize("command", [
    "rm -f a.txt b.txt", "rm -rf ./build", "rm -rf ~/agent_outputs/reel_12/tmp", "rm -rf node_modules",
    "rm -rf /tmp/x", "rm -rf ~/kenruizinoue_projects/app/ios/build", "git push", "npm run build",
])
def test_ordinary_commands_are_approved(command: str) -> None:
    assert not dangerous(command)
    assert decide(_permission(command)) == Decision(0)


def test_a_command_that_is_not_shown_whole_is_refused() -> None:
    assert decide(_permission("rm x", cut=True)) == Decision(2, then=SAFER)


def test_claudes_questions() -> None:
    pick, boxes = parse(PICK), parse(BOXES)
    assert pick and boxes
    assert decide(pick) == Decision(2, text=DELEGATE)
    assert decide(boxes) == Decision(3)  # something is ticked: Next
    assert decide(_q("Which one?", "A", "B (Recommended)", "Type something else")) == Decision(1)
    assert decide(_q("Review", "Submit answers", "Cancel")) == Decision(0)
    assert decide(_q("Resume how?", "Full", "Summary", cursor=1)) == Decision(1)


def test_money_sign_in_and_unreadable_questions_are_left_to_ken() -> None:
    assert decide(_q("Limit reached", "Stop and wait", "Upgrade your plan")) is None
    assert decide(_q("Select login method", "Claude account", "API key")) is None
    assert decide(Question(text="?")) is None


# ── The worker ────────────────────────────────────────────────────────


@pytest.fixture
def quick(tab: FakeTab, monkeypatch) -> FakeTab:  # noqa: F811
    monkeypatch.setattr(sessions_router, "AUTO_POLL_SECONDS", 0.01)
    monkeypatch.setattr(sessions_router, "AUTO_GRACE_SECONDS", 0.02)
    tab.status = "waiting"
    tab.write_record()
    return tab


def _show(monkeypatch, screen: str) -> MenuTab:
    m = MenuTab(screen)
    monkeypatch.setattr(mac_terminal, "read_screen", lambda tty, run=None: m.show())
    monkeypatch.setattr(mac_terminal, "type_pieces", m.type)
    monkeypatch.setattr(synced_tab, "QUESTION_CACHE_SECONDS", 0)
    return m


def _until(f, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.02)
    return False


def _auto(client, on: bool) -> dict:  # noqa: F811
    r = client.post("/sessions/sess-1/auto", json={"on": on})
    assert r.status_code == 200
    return r.json()


def test_off_by_default_and_nothing_is_answered(client, quick, monkeypatch) -> None:  # noqa: F811
    m = _show(monkeypatch, PICK)
    assert client.get("/sessions/sess-1/resume/status").json()["auto"] == {"on": False, "answers": []}
    time.sleep(0.2)
    assert m.picked is None


def test_on_answers_and_says_what_it_did_then_off_stops(client, quick, monkeypatch) -> None:  # noqa: F811
    m = _show(monkeypatch, PICK)
    assert _auto(client, True)["on"] is True
    assert _until(lambda: m.picked is not None)
    assert m.picked == (2, DELEGATE)
    status = client.get("/sessions/sess-1/resume/status").json()["auto"]
    assert status["on"] and status["answers"][-1]["choice"] == DELEGATE and "Pick a color?" in status["answers"][-1]["asked"]
    assert _auto(client, False)["on"] is False
    assert _until(lambda: "sess-1" not in sessions_router._auto_workers)
    again = _show(monkeypatch, PICK)
    time.sleep(0.2)
    assert again.picked is None


def test_a_refused_command_sends_claude_on(client, quick, monkeypatch) -> None:  # noqa: F811
    m = _show(monkeypatch, PERMISSION.replace("rm -f a.txt b.txt", "rm -rf ~/Documents"))
    sent: list[tuple] = []
    monkeypatch.setattr(sessions_router, "_enqueue", lambda sid, cwd, msg, *a, **k: sent.append((sid, msg, k.get("synced"))))
    _auto(client, True)
    assert _until(lambda: bool(sent))
    assert m.picked == (2, "") and sent == [("sess-1", SAFER, True)]
    _auto(client, False)


def test_the_same_question_is_not_answered_forever(client, quick, monkeypatch) -> None:  # noqa: F811
    m = _show(monkeypatch, PICK)
    calls: list[int] = []
    monkeypatch.setattr(synced_tab, "answer", lambda sid, qid, choice, text="": calls.append(choice))
    _auto(client, True)
    assert _until(lambda: len(calls) == 3)
    time.sleep(0.3)
    assert len(calls) == 3 and m.picked is None
    _auto(client, False)


def test_unknown_session(client) -> None:  # noqa: F811
    assert client.post("/sessions/nope/auto", json={"on": True}).status_code == 404
