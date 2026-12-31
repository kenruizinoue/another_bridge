"""A question on a Mac tab's screen, read so the phone can answer it
(ticket 41): "Trust this folder?", a permission prompt (an rm, say), or
Claude's own questions with choices, checkboxes and a typed answer.

Claude Code draws them all the same way, under the last full-width rule:
the question, the choices with ``❯`` on the current one, and a line of key
hints. Captured from Claude Code 2.1.358 on 2026-12-28. Anything that
doesn't fit gives no choices, and the phone shows the text alone.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Optional

TRUST_QUESTION = "Trust this folder?"

_RULE = "─" * 20
_DASHES = re.compile(r"^\s*╌+\s*$")
_FOOTER = re.compile(r"\besc to (cancel|exit|go back)\b|\benter to (confirm|select|submit)\b", re.I)
_CURSOR = re.compile(r"^\s*❯\s")
_NUMBERED = re.compile(r"^(?P<lead>\s*(?:❯\s*)?)(?P<n>\d{1,2})\.\s+(?:\[(?P<box>[^\]])\]\s+)?(?P<label>\S.*)$")
# Claude Code's own warning, under the command, counts down to a No. Only its
# clock is left out of the id: a time inside a command still counts.
_COUNTDOWN = re.compile(r"(?m)^(\s*⚠ .*\bautomatically (?:block|deny|allow|approve)\b.* in )[\dhms: ]*\d[hms]?(?=[,.\s]|$)")
_BUTTONS = frozenset({"Next", "Submit"})
_TYPED = "Type something"


@dataclass(frozen=True)
class Option:
    label: str
    detail: str = ""
    checked: Optional[bool] = None  # None: not a checkbox
    typed: bool = False  # takes an answer in Ken's own words


@dataclass(frozen=True)
class Question:
    text: str
    options: tuple[Option, ...] = field(default=())
    cursor: int = 0
    cut: bool = False  # its beginning is above the visible screen

    @property
    def id(self) -> str:
        """Changes when the question or a checkbox does, not the cursor or
        the countdown (ticket 54)."""
        parts = [_COUNTDOWN.sub(r"\1", self.text), *(f"{o.label}|{o.detail}|{o.checked}" for o in self.options)]
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    @property
    def trust(self) -> bool:
        return TRUST_QUESTION in self.text

    def as_dict(self) -> dict:
        return {
            "id": self.id, "kind": "trust" if self.trust else "question", "text": self.text, "cut": self.cut,
            "options": [
                {"label": o.label, "detail": o.detail, "checked": o.checked, "typed": o.typed} for o in self.options
            ],
        }


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _label_column(line: str) -> int:
    """Where the words start, the ``❯`` not counted."""
    bare = line.replace("❯", " ", 1) if _CURSOR.match(line) else line
    return _indent(bare)


def _numbered(lines: list[str]) -> list[tuple[int, re.Match]]:
    """The last run 1, 2, 3... (a command above can hold numbered lines)."""
    found = [(i, m) for i, line in enumerate(lines) if (m := _NUMBERED.match(line))]
    run: list[tuple[int, re.Match]] = []
    for i, m in reversed(found):
        if run and int(m["n"]) != int(run[0][1]["n"]) - 1:
            break
        run.insert(0, (i, m))
        if m["n"] == "1":
            return run
    return []


def parse(screen: str) -> Optional[Question]:
    """The question the screen ends in, or None."""
    lines = [line.rstrip().replace("\xa0", " ") for line in screen.split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    rules = [i for i, line in enumerate(lines) if line.startswith(_RULE)]
    region = lines[rules[-1] + 1 :] if rules else lines
    footers = [i for i, line in enumerate(region) if _FOOTER.search(line)]
    if not footers or len(region) - footers[-1] > 3:
        return None  # not a question, or one that scrolled by
    region = region[: footers[-1]]
    cursors = [i for i, line in enumerate(region) if _CURSOR.match(line)]
    if not cursors:
        return None
    at = cursors[-1]

    options: list[Option] = []
    rows: list[int] = []
    numbered = _numbered(region)
    if numbered and (numbered[0][0] <= at):
        first = numbered[0][0]
        ends = [i for i, _ in numbered[1:]] + [len(region)]
        for (i, m), end in zip(numbered, ends):
            detail: list[str] = []
            buttons: list[tuple[int, str]] = []
            for k in range(i + 1, end):
                words = region[k].replace("❯", " ", 1).strip()
                if end == len(region) and words in _BUTTONS:
                    buttons.append((k, words))
                elif words:
                    detail.append(words)
            box = m["box"]
            options.append(Option(
                label=m["label"].strip(), detail=" ".join(detail),
                checked=None if box is None else box != " ", typed=m["label"].startswith(_TYPED),
            ))
            rows.append(i)
            for k, words in buttons:
                options.append(Option(label=words))
                rows.append(k)
    else:
        # No numbers: the lines around the cursor whose words line up.
        column = _label_column(region[at])
        first = last = at
        while first > 0 and region[first - 1] and _label_column(region[first - 1]) == column:
            first -= 1
        while last + 1 < len(region) and region[last + 1] and _label_column(region[last + 1]) == column:
            last += 1
        rows = list(range(first, last + 1))
        options = [Option(label=region[i].replace("❯", " ", 1).strip()) for i in rows]
        if len(options) < 2:
            return None
    if at not in rows:
        return None
    # The dashed lines around a command become blank ones, so the command
    # stays apart from the words next to it.
    asked = ["" if _DASHES.match(line) else line for line in region[:first]]
    text = "\n".join(line[1:] if line.startswith(" ") else line for line in asked)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return Question(text=text.strip(), options=tuple(options), cursor=rows.index(at), cut=not rules)
