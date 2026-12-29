"""Automatic mode (ticket 42): answer what a Mac tab asks without Ken, so a
chat never stops. Off for every chat until Ken turns it on from the phone,
and off again after a bridge restart: it approves commands by itself.

``decide`` picks, from the question alone:

- a folder to trust: yes.
- a permission: a plain, one-time "Yes". Never "always allow", never a
  switch of permission mode. A command that could wipe Ken's files or a
  disk, or one too long to see whole, gets "No", and Claude is told to
  find a safer way, so the work goes on. That list is a net for the worst
  cases, not a promise that every approved command is harmless.
- Claude's own question: the choice marked "Recommended", else Claude is
  told to pick the best one itself, since it knows the whole chat.
- anything about money or signing in: left to Ken.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from services.tab_question import Question

DELEGATE = "You decide: pick the best option yourself and continue without asking."
SAFER = (
    "(Automatic mode) That command was refused because it could delete a lot of files or could not be "
    "checked. Don't retry it or work around the refusal. Find a safer, narrower way, or skip that step, "
    "and continue with the rest."
)

_MONEY = re.compile(
    r"\b(upgrade|extra usage|purchase|buy|billing|subscri\w+|credits?|payment|log ?in|sign ?in|api key)\b", re.I
)
_PERMISSION = re.compile(r"\bdo you want to\b|\bwould you like to proceed\b", re.I)

# Folders whose loss would hurt, whole or by their direct contents.
_HOME = r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+)"
_TOP = (
    r"(?:Desktop|Documents|Downloads|Library|Movies|Music|Pictures|Applications|kenruizinoue_projects|agent_outputs"
    r"|\.claude|\.ssh|\.config|\.another_coder|\.cache)"
)
_BIG_TARGET = re.compile(
    rf"^(?:/|/\*|/(?:Users|System|Library|Applications|Volumes|etc|usr|var|bin|opt|private)(?:/\*?)?"
    rf"|{_HOME}(?:/\*?|/\.\*)?|{_HOME}/{_TOP}(?:/\*?)?"
    rf"|{_HOME}/kenruizinoue_projects/[^/\s]+(?:/\*?|/\.git/?)?"
    rf"|\*|\.|\./|\./\*|\.\.|\.\./?\*?|\.git/?)$"
)
_DISASTERS = re.compile(
    r"\bsudo\b|\bmkfs|\bdiskutil\s+(?:erase|partition|apfs\s+delete|secureErase)|\bdd\b[^\n]*\bof=/dev/"
    r"|>\s*/dev/r?disk|\bgh\s+repo\s+delete\b|\bgcloud\s+projects\s+delete\b|\bfirebase\s+\S*:delete\b"
    r"|\bdrop\s+(?:database|schema)\b|\bfind\s+(?:~|/|\$HOME)/?\s[^\n]*-delete\b|:\(\)\s*\{",
    re.I,
)


@dataclass(frozen=True)
class Decision:
    choice: int
    text: str = ""  # typed into the choice
    then: str = ""  # sent to Claude afterwards


def dangerous(text: str) -> bool:
    """Could a command in this text wipe Ken's files or a disk? The screen
    wraps long lines, so it is read as shown and with the lines joined."""
    blocks = re.split(r"\n\s*\n", text)
    spaced = [b.replace("\n", " ") for b in blocks]
    # From every line on, since the words above a command may touch it.
    joined = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n")]
        joined += ["".join(lines[i:]) for i in range(len(lines))]
    for shown in (text, *spaced, *joined):
        if _DISASTERS.search(shown):
            return True
        for m in re.finditer(r"(?:^|[\s;&|(`'\"/])rm\s+([^;|&\n]*)", shown):
            targets = [t.strip("'\"`)") for t in m.group(1).split() if not t.startswith("-")]
            if any(_BIG_TARGET.match(t) for t in targets):
                return True
    return False


def _find(question: Question, *starts: str) -> Optional[int]:
    for start in starts:
        for i, option in enumerate(question.options):
            if option.label.lower().startswith(start.lower()):
                return i
    return None


def decide(question: Question) -> Optional[Decision]:
    """The answer, or None when it is Ken's to give."""
    options = question.options
    if not options:
        return None
    if question.trust:
        yes = _find(question, "Yes")
        return None if yes is None else Decision(yes)

    yes, no = _find(question, "Yes"), _find(question, "No")
    if yes is not None and no is not None and _PERMISSION.search(question.text):
        if question.cut or dangerous(question.text):
            return Decision(no, then=SAFER)
        plain = [i for i, o in enumerate(options) if re.fullmatch(r"yes\W*", o.label, re.I)]
        return Decision(plain[0] if plain else yes)

    if _MONEY.search("\n".join([question.text, *(o.label for o in options)])):
        return None
    submit = _find(question, "Submit answers")
    if submit is not None:
        return Decision(submit)
    button = next((i for i, o in enumerate(options) if o.label in ("Next", "Submit")), None)
    if button is not None and any(o.checked for o in options):
        return Decision(button)
    recommended = next(
        (i for i, o in enumerate(options) if "recommended" in f"{o.label} {o.detail}".lower()), None
    )
    if recommended is not None:
        return Decision(recommended)
    typed = next((i for i, o in enumerate(options) if o.typed), None)
    if typed is not None:
        return Decision(typed, text=DELEGATE)
    return Decision(question.cursor)  # Claude Code's own default
