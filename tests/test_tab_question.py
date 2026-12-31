"""Questions in a Mac tab, answered from the phone (ticket 41). The screens
are real ones, captured from Claude Code 2.1.358 on 2026-12-28."""

from __future__ import annotations

import pytest

from services import mac_terminal, synced_tab, tab_question
from services.tab_question import parse
from tests.test_sessions import _reset_resume_state, client, index  # noqa: F401  (fixtures)
from tests.test_synced_tab import RULE, TTY, FakeTab, tab  # noqa: F401  (fixtures)

DASHES = "╌" * 60
TRUST = f"""{RULE}
  Trust this folder?

  /Users/dev

  This is your home folder, so Yes lasts for this session only.

  Files here can run code without asking. Learn more

  ❯ No, exit
    Yes, I trust this folder

  enter to confirm · esc to cancel
"""
PERMISSION = f"""❯ clean up
⏺ Deleting the two files
  ⎿  $ rm -f a.txt
{RULE}
 Bash command
 Delete the files

{DASHES}
 1. echo not a choice
 rm -f a.txt b.txt
{DASHES}

 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and always allow access to /Users/dev/x
      from this project
   3. No

 tab to amend · esc to cancel
"""
PICK = f"""{RULE}
  Ask · Color

  Pick a color?

  ❯ 1. Red
       Warm
    2. Blue
       Cold
    3. Type something else

  ↑/↓ to navigate · enter to select · esc to cancel
"""
BOXES = f"""{RULE}
  Ask  Toppings ✔   Size   Submit

  Pick toppings?

    1. [✔] Cheese
           Yellow
    2. [ ] Ham
           Pink
    3. [ ] Type something else
  ❯    Next

  ↑/↓ to navigate · enter to confirm · esc to cancel
"""


def test_the_folder_question() -> None:
    q = parse(TRUST)
    assert q is not None and q.trust and not q.cut
    assert [o.label for o in q.options] == ["No, exit", "Yes, I trust this folder"] and q.cursor == 0
    assert "/Users/dev" in q.text and "❯" not in q.text


def test_a_permission_shows_the_whole_command_and_only_the_real_choices() -> None:
    q = parse(PERMISSION)
    assert q is not None and not q.trust
    assert "rm -f a.txt b.txt" in q.text and "1. echo not a choice" in q.text and "╌" not in q.text
    assert [o.label for o in q.options] == ["Yes", "Yes, and always allow access to /Users/dev/x", "No"]
    assert q.options[1].detail == "from this project"


def test_choices_with_details_and_a_typed_one() -> None:
    q = parse(PICK)
    assert q is not None and "Pick a color?" in q.text
    assert [(o.label, o.detail, o.typed, o.checked) for o in q.options] == [
        ("Red", "Warm", False, None), ("Blue", "Cold", False, None), ("Type something else", "", True, None),
    ]


def test_checkboxes_and_the_next_button() -> None:
    q = parse(BOXES)
    assert q is not None and q.cursor == 3
    assert [(o.label, o.checked) for o in q.options] == [
        ("Cheese", True), ("Ham", False), ("Type something else", False), ("Next", None),
    ]


def test_the_id_follows_the_question_and_boxes_not_the_cursor() -> None:
    q = parse(PICK)
    moved = parse(PICK.replace("❯ 1. Red", "  1. Red").replace("  2. Blue", "❯ 2. Blue"))
    assert q and moved and moved.cursor == 1 and moved.id == q.id
    ticked = parse(BOXES.replace("[ ] Ham", "[✔] Ham"))
    boxes = parse(BOXES)
    assert ticked and boxes and ticked.id != boxes.id


def test_a_question_taller_than_the_screen_says_so() -> None:
    q = parse(PERMISSION.split(DASHES)[1] + DASHES + PERMISSION.split(DASHES)[2])
    assert q is not None and q.cut


@pytest.mark.parametrize("screen", [
    "", "$ ls\nfile", f"reply\n{RULE}\n❯ Try \"fix it\"\n{RULE}\n  bypass permissions on",
    f"reply\n{RULE}\n❯ 1. Yes\n  2. No, esc to cancel\n{RULE}\n  bypass permissions on",
])
def test_the_input_box_is_not_a_question(screen: str) -> None:
    assert parse(screen) is None


# ── Answering ─────────────────────────────────────────────────────────


class MenuTab:
    """Claude Code's menu: arrows move, Enter picks, letters fill a typed choice."""

    def __init__(self, screen: str) -> None:
        q = parse(screen)
        assert q
        self.asked, self.at, self.words, self.picked = q, q.cursor, "", None
        self.stuck = False

    def show(self) -> str:
        if self.picked is not None:
            return f"{RULE}\n❯ \n{RULE}\n"
        out = [RULE, *(f"  {line}" for line in self.asked.text.split("\n")), ""]
        for i, o in enumerate(self.asked.options):
            label = self.words if o.typed and self.words else o.label
            out.append(f"  {'❯' if i == self.at else ' '} {i + 1}. {label}")
        return "\n".join([*out, "", "  enter to select · esc to cancel"])

    def type(self, tty: str, pieces: list[str], run=None) -> bool:
        assert tty == TTY
        for p in pieces:
            if p == "\r":
                self.picked = (self.at, self.words)
            elif p in ("\x1b[A", "\x1b[B"):
                self.at += 0 if self.stuck else (1 if p == "\x1b[B" else -1)
            else:
                assert "\x1b" not in p
                self.words += p
        return True


@pytest.fixture
def menu(tab: FakeTab, monkeypatch) -> MenuTab:  # noqa: F811
    m = MenuTab(PICK)
    tab.status = "waiting"
    tab.write_record()
    monkeypatch.setattr(mac_terminal, "read_screen", lambda tty, run=None: m.show())
    monkeypatch.setattr(mac_terminal, "type_pieces", m.type)
    return m


def _asked(client) -> dict:  # noqa: F811
    return client.get("/sessions/sess-1/resume/status").json()["question"]


def _answer(client, qid: str, choice: int, text: str = ""):  # noqa: F811
    return client.post("/sessions/sess-1/answer", json={"question_id": qid, "choice": choice, "text": text})


def test_a_tap_moves_there_and_presses_enter(client, menu: MenuTab) -> None:  # noqa: F811
    q = _asked(client)
    assert [o["label"] for o in q["options"]] == ["Red", "Blue", "Type something else"]
    assert _answer(client, q["id"], 1).status_code == 200
    assert menu.picked == (1, "")
    assert _asked(client)["options"] == []  # still "waiting", nothing readable


def test_a_typed_answer(client, menu: MenuTab) -> None:  # noqa: F811
    q = _asked(client)
    assert _answer(client, q["id"], 2).status_code == 422 and menu.picked is None
    assert _answer(client, q["id"], 2, "dark\x1b[A\nviolet").status_code == 200
    assert menu.picked == (2, "dark[A violet")


def test_an_old_tap_presses_nothing(client, menu: MenuTab) -> None:  # noqa: F811
    q = _asked(client)
    menu.asked = tab_question.Question(text="Delete everything?", options=menu.asked.options)
    assert _answer(client, q["id"], 0).status_code == 409
    assert menu.picked is None and menu.at == 0


def test_enter_is_not_pressed_when_the_cursor_did_not_get_there(client, menu: MenuTab) -> None:  # noqa: F811
    q = _asked(client)
    menu.stuck = True
    assert _answer(client, q["id"], 1).status_code == 422 and menu.picked is None


def test_a_choice_that_is_not_there(client, menu: MenuTab) -> None:  # noqa: F811
    assert _answer(client, _asked(client)["id"], 7).status_code == 422 and menu.picked is None


def test_a_working_tab_asks_nothing(client, tab: FakeTab, monkeypatch) -> None:  # noqa: F811
    # Busy: its screen is read for the compacting line (ticket 47), but words
    # that look like a question there are not one.
    monkeypatch.setattr(
        mac_terminal, "read_screen",
        lambda tty, run=None: TRUST if tab.status == "busy" else pytest.fail("no need to look"),
    )
    for status in ("busy", "idle"):
        tab.status = status
        tab.write_record()
        assert _asked(client) is None


def test_the_folder_question_of_a_tab_the_bridge_opened(client, tab: FakeTab, monkeypatch) -> None:  # noqa: F811
    tab.has_record, tab.starting = False, True
    tab.write_record()
    m = MenuTab(TRUST)
    monkeypatch.setattr(mac_terminal, "read_screen", lambda tty, run=None: TRUST if m.picked is None and m.at == 0 else (
        TRUST.replace("❯ No, exit", "  No, exit").replace("  Yes, I", "❯ Yes, I") if m.picked is None else "$ "))
    monkeypatch.setattr(mac_terminal, "type_pieces", m.type)
    assert _asked(client) is None  # a tab nobody opened from here
    synced_tab.note_opened("sess-1")
    q = _asked(client)
    assert q["kind"] == "trust"
    assert _answer(client, q["id"], 1).status_code == 200
    assert m.picked == (1, "")
    assert _asked(client) is None


def test_an_unknown_session(client) -> None:  # noqa: F811
    r = client.post("/sessions/nope/answer", json={"question_id": "x", "choice": 0})
    assert r.status_code == 404


# Claude Code 2.1.358, captured on 2026-12-30 (ticket 54).
COUNTDOWN = f"""⏺ Bash(for f in ${{(f)F}}; do echo "$f"; done)
  ⎿  Waiting…

{RULE}
 Bash command
 Run shell command

{DASHES}
 │ for f in ${{(f)F}}; do echo "$f at 10:30"; done
{DASHES}

 │ Claude Code can't be sure it read this command the way the shell will, so it can't rule out a dangerous
 │ removal. Read the command, and don't go ahead if you can't tell what it does.
 ⚠ Claude Code will automatically block this request in 1:59, to avoid holding up an unattended session


 Do you want to proceed?
 ❯ 1. Yes
   2. No

 tab to amend · ctrl+x r to report unwanted prompt · esc to cancel
"""


@pytest.mark.parametrize("clock", ["1:58", "0:07", "59s"])
def test_a_countdown_is_still_the_same_question(clock: str) -> None:
    first, later = parse(COUNTDOWN), parse(COUNTDOWN.replace("1:59", clock))
    assert [o.label for o in first.options] == ["Yes", "No"]
    assert clock in later.text  # the phone still shows it
    assert later.id == first.id


def test_a_time_inside_the_command_is_another_question() -> None:
    assert parse(COUNTDOWN).id != parse(COUNTDOWN.replace("10:30", "10:31")).id
    warned = COUNTDOWN.replace("│ for f", "│ ⚠ automatically block in 5:00; for f")
    assert parse(warned).id != parse(warned.replace("5:00", "4:00")).id


def test_yes_works_while_it_counts_down(tab: FakeTab) -> None:
    seen = parse(COUNTDOWN).id
    left = iter(range(58, 0, -1))
    pressed: list[str] = []

    def screen(_tty: str) -> str:
        return "❯ \n" if "\r" in pressed else COUNTDOWN.replace("1:59", f"0:{next(left):02d}")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(synced_tab, "_asking_tty", lambda _sid: TTY)
        mp.setattr(mac_terminal, "read_screen", screen)
        mp.setattr(mac_terminal, "type_pieces", lambda _tty, pieces: pressed.extend(pieces) or True)
        synced_tab.answer("sess-1", seen, 0)
    assert pressed == [synced_tab.ENTER]
