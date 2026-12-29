"""Talk mode in a Mac tab (ticket 44): the spoken part of an answer, as soon
as Claude has written it.

Claude Code writes a message to the transcript only when it is complete, but
draws it on the screen as it comes. The spoken paragraph is the first of the
final message, so it is on the screen seconds before the rest is done. A
thread per session reads both while an answer is awaited: the screen for the
early words, the transcript for what is certain.

Ken can add messages while Claude works. Claude takes them into the running
turn (one answer for all) or answers them in the next turn, and the
transcript says which: each event tells how many of his messages Claude had
when it wrote it (``upto``), so the phone knows when it has the last answer.

Checked against Claude Code 2.1.358 on 2026-12-28.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import structlog

from services import mac_terminal, terminal_activity

log = structlog.get_logger()

VOICE_MARK = "\U0001f3a4"  # ends every voice message (see scripts/terminal_catch_up.py)
POLL_SECONDS = 0.5
SETTLE_SECONDS = 1.2  # an unfinished-looking paragraph that stays the same is done
IDLE_SECONDS = 4.0  # an idle tab this long without an end mark: stopped with Esc
WATCHED_SECONDS = 40.0  # the screen is read only while a phone asks
LIFE_SECONDS = 8 * 60 * 60
KEEP_EVENTS = 50
REPLY_CHARS = 6000
INTERRUPTED = "[Request interrupted by user"

_START = re.compile(r"^\s*(?:[⏺●]\s*)?SPEECH( UPDATE)?:\s*(.*)$")
_SPINNER = re.compile(r"^\s*[^\w\s]\s.*(?:…|\.\.\.)")
_CHROME = re.compile(r"^\s*(?:─{10,}|❯|⎿)")


def flat(text: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", text).split())


def _key(text: str) -> str:
    """To tell the same words apart from others, however they are wrapped."""
    return re.sub(r"\W+", "", text).lower()[:60]


def spoken(text: str) -> list[tuple[str, bool, bool]]:
    """The spoken paragraphs in a message or on a screen, each with whether
    it is surely complete (something follows it), and whether it is only an
    update while Claude works (ticket 46), not the answer."""
    lines = text.replace("\xa0", " ").split("\n")
    out: list[tuple[str, bool, bool]] = []
    i, fence = 0, False
    while i < len(lines):
        if lines[i].strip().startswith("```"):
            fence = not fence
        m = None if fence else _START.match(lines[i])
        i += 1
        if not m:
            continue
        words = [m.group(2)]
        while i < len(lines) and lines[i].strip() and not _CHROME.match(lines[i]):
            words.append(lines[i])
            i += 1
        rest = next((line for line in lines[i:] if line.strip()), "")
        done = bool(rest) and not _CHROME.match(rest) and not _SPINNER.match(rest)
        said = flat(" ".join(words))
        if said:
            out.append((said, done, bool(m.group(1))))
    return out


def speeches(text: str) -> list[tuple[str, bool]]:
    """The answers alone, without the updates."""
    return [(said, done) for said, done, update in spoken(text) if not update]


def _without_updates(text: str) -> str:
    return re.sub(r"(?m)^SPEECH UPDATE:.*(?:\n.+)*\n*", "", text)


def latest_part(screen: str, pending: int = 0) -> str:
    """The screen below Ken's last message that Claude has. An answer above
    it is an older one, maybe cut off. ``pending`` messages still wait, and
    are shown below the running answer."""
    lines = screen.replace("\xa0", " ").split("\n")
    rules = [i for i, line in enumerate(lines) if line.startswith("─" * 20)]
    end = rules[-2] if len(rules) >= 2 else len(lines)
    prompts = [i for i, line in enumerate(lines[:end]) if line.startswith("❯")]
    if len(prompts) <= pending:
        return screen  # scrolled away: everything here is newer
    return "\n".join(lines[prompts[-1 - pending] + 1 :])


def _text(event: dict) -> str:
    content = (event.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


@dataclass
class Talk:
    """What was said and answered in one session. Pure, so it is testable."""

    said: list[str] = field(default_factory=list)  # Ken's messages, in order
    delivered: int = 0  # how many of them Claude has
    answered: int = 0  # how many of them have an answer
    events: list[dict] = field(default_factory=list)
    count: int = 0
    known: set[str] = field(default_factory=set)
    early: str = ""  # said from the screen, not yet seen in the transcript
    last_reply: str = ""
    cut: bool = False  # Ken stopped the turn; its half sentence is still to be written
    offset: int = 0

    def push(self, text: str, upto: int, reply: str = "") -> None:
        self.count += 1
        self.events.append({"id": self.count, "text": text, "upto": upto, "reply": reply[:REPLY_CHARS]})
        del self.events[:-KEEP_EVENTS]
        self.answered = max(self.answered, upto)

    def on_screen(self, text: str) -> None:
        if self.cut or self.delivered <= self.answered or _key(text) in self.known:
            return
        self.known.add(_key(text))
        self.early = text
        self.push(text, self.delivered)

    def on_update(self, text: str) -> None:
        """Claude says what it is doing. Said at once, and the answer is
        still to come: ``upto`` stays, so the phone keeps waiting."""
        if self.cut or self.delivered <= self.answered or _key(text) in self.known:
            return
        self.known.add(_key(text))
        self.push(text, self.answered)

    def on_line(self, event: dict) -> None:
        if event.get("isSidechain") or event.get("isMeta"):
            return
        kind = event.get("type")
        if kind == "user":
            if self.cut and _text(event).startswith(INTERRUPTED):
                self.cut = False
                return
            self._deliver(_text(event))
        elif kind == "attachment":
            attachment = event.get("attachment") or {}
            if attachment.get("type") == "queued_command":
                prompt = attachment.get("prompt")
                self._deliver(prompt if isinstance(prompt, str) else _text({"message": {"content": prompt}}))
        elif kind == "assistant":
            if self.cut:
                return
            text = _text(event)
            if _without_updates(text).strip():
                self.last_reply = _without_updates(text)
            for said, _, update in spoken(text):
                (self.on_update if update else self._on_written)(said)
        elif kind == "system" and event.get("subtype") == "turn_duration":
            self.ended()

    def _on_written(self, said: str) -> None:
        if self.early and (_key(said) == _key(self.early) or said.startswith(self.early)):
            self.known.add(_key(said))
            rest = said[len(self.early):].strip() if said.startswith(self.early) else ""
            self.early = ""
            if rest:  # the screen was read a moment too soon
                self.push(rest, self.answered)
            return
        if _key(said) in self.known or self.delivered == 0:
            return
        self.known.add(_key(said))
        self.push(said, self.delivered)

    def ended(self) -> None:
        """The turn is over: what has no spoken answer gets the reply."""
        if self.delivered > self.answered:
            self.push("", self.delivered, self.last_reply)
        self.last_reply = self.early = ""

    def stopped(self) -> None:
        """Ken stopped the turn from the phone: what Claude had of his
        messages gets no answer. Those still waiting in the tab do."""
        self.answered = max(self.answered, self.delivered)
        self.early = self.last_reply = ""
        self.cut = True

    def _deliver(self, text: str) -> None:
        got, at = flat(text), 0
        while self.delivered < len(self.said):
            wanted = self.said[self.delivered][:200]
            found = got.find(wanted, at)
            if found < 0:
                return
            at = found + len(wanted)  # each message needs its own words
            self.delivered += 1
            self.cut = False

    @property
    def waiting(self) -> bool:
        """Is an answer, or the certain version of an early one, to come?"""
        return bool(self.early) or any(self.said[self.answered :])


_talks: dict[str, Talk] = {}
_workers: set[str] = set()
_asked_at: dict[str, float] = {}
_changed = threading.Condition()


def is_voice(message: str) -> bool:
    return message.rstrip().endswith(VOICE_MARK)


def said(session_id: str, message: str, transcript: Callable[[], Optional[Path]]) -> dict:
    """A voice message is on its way into the tab. Returns its ``number``
    and the event ``after`` which its answer comes."""
    with _changed:
        talk = _talks.get(session_id)
        if talk is None or not talk.waiting:
            fresh = Talk()
            if talk is not None:  # the numbers and events go on
                fresh.said, fresh.count, fresh.events = talk.said, talk.count, talk.events
                fresh.cut = talk.cut
                fresh.delivered = fresh.answered = len(talk.said)
            path = transcript()
            if path is not None and path.exists():
                fresh.offset = path.stat().st_size
                # Older answers may still be on the screen.
                for raw in terminal_activity._tail_lines(path):
                    if '"assistant"' in raw and "SPEECH" in raw:
                        fresh.known |= {_key(s) for s, _, _ in spoken(_text(_load(raw)))}
            if talk is not None:
                fresh.known |= talk.known
            talk = _talks[session_id] = fresh
        talk.said.append(flat(message))
        number = {"number": len(talk.said), "after": talk.count}
        _asked_at[session_id] = time.monotonic()
        start = session_id not in _workers
        if start:
            _workers.add(session_id)
    if start:
        threading.Thread(target=_watch, args=(session_id, transcript), daemon=True).start()
    return number


def stopped(session_id: str) -> None:
    """The bridge pressed Esc in its tab."""
    with _changed:
        talk = _talks.get(session_id)
        if talk:
            talk.stopped()
            _changed.notify_all()


def taken_back(session_id: str, message: str) -> None:
    """It was deleted from the queue, so no answer will come."""
    with _changed:
        talk = _talks.get(session_id)
        wanted = flat(message)
        if talk and wanted in talk.said[talk.delivered :]:
            talk.said[talk.said.index(wanted, talk.delivered)] = ""  # keeps the numbers
            if not talk.waiting:
                talk.delivered = len(talk.said)
                talk.push("", talk.delivered)
            _changed.notify_all()


def events(session_id: str, after: int, wait: float) -> Optional[list[dict]]:
    """What there is to say after event ``after``, waiting up to ``wait``
    seconds for it. None when nothing is known of a talk here."""
    deadline = time.monotonic() + wait
    with _changed:
        while True:
            talk = _talks.get(session_id)
            if talk is None:
                return None
            _asked_at[session_id] = time.monotonic()
            new = [e for e in talk.events if e["id"] > after]
            left = deadline - time.monotonic()
            if new or left <= 0:
                return new
            _changed.wait(min(left, 5.0))


def _load(raw: "str | bytes") -> dict:
    try:
        event = json.loads(raw)
    except ValueError:
        return {}
    return event if isinstance(event, dict) else {}


def _new_lines(path: Path, offset: int) -> tuple[list[bytes], int]:
    with path.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    end = chunk.rfind(b"\n") + 1
    return chunk[:end].splitlines(), offset + end


def _tab(session_id: str) -> tuple[Optional[str], str]:
    rec = terminal_activity.watch.records().get(session_id)
    if rec is None or rec.get("entrypoint") != "cli":
        return None, ""
    return mac_terminal.tty_of(int(rec["pid"])), str(rec.get("status") or "")


def _watch(session_id: str, transcript: Callable[[], Optional[Path]]) -> None:
    began = time.monotonic()
    steady: tuple[str, float] = ("", 0.0)
    idle_since: Optional[float] = None
    try:
        while True:
            with _changed:
                talk = _talks.get(session_id)
                if talk is None or not talk.waiting or time.monotonic() - began > LIFE_SECONDS:
                    _workers.discard(session_id)
                    return
            try:
                path = transcript()
                if path is not None and path.exists():
                    lines, offset = _new_lines(path, talk.offset)
                    if lines:
                        with _changed:
                            talk.offset = offset
                            for raw in lines:
                                talk.on_line(_load(raw))
                            _changed.notify_all()
                        idle_since = None
                if talk.delivered > talk.answered or talk.early:
                    tty, status = _tab(session_id)
                    now = time.monotonic()
                    if status == "idle":
                        idle_since = idle_since or now
                        if now - idle_since > IDLE_SECONDS:
                            with _changed:
                                talk.ended()
                                _changed.notify_all()
                    else:
                        idle_since = None
                    if tty and status == "busy" and talk.delivered > talk.answered and now - _asked_at.get(session_id, 0.0) < WATCHED_SECONDS:
                        steady = _look(talk, tty, steady)
            except (OSError, ValueError, mac_terminal.OpenError) as err:
                log.warning("talk.unreadable", session_id=session_id, error=str(err)[:200])
                time.sleep(2)
            time.sleep(POLL_SECONDS)
    except Exception as err:  # the phone falls back to the transcript
        log.error("talk.crashed", session_id=session_id, error=str(err)[:300])
        with _changed:
            _workers.discard(session_id)
            _talks.pop(session_id, None)
            _changed.notify_all()


def _look(talk: Talk, tty: str, steady: tuple[str, float]) -> tuple[str, float]:
    """Read the screen once. Returns the words that may still grow."""
    screen = mac_terminal.read_screen(tty) or ""
    found = spoken(latest_part(screen, len(talk.said) - talk.delivered))
    new = [p for p in found if _key(p[0]) not in talk.known]
    if not new:
        return "", 0.0
    text, done, update = new[0]  # in the order he should hear them
    now = time.monotonic()
    if text != steady[0]:
        steady = (text, now)
    if done or (text[-1:] in ".!?" and now - steady[1] >= SETTLE_SECONDS):
        with _changed:
            (talk.on_update if update else talk.on_screen)(text)
            _changed.notify_all()
    return steady
