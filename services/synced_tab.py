"""Synced mode (ticket 40): a phone message is typed into the session's own
iTerm2 tab, so Claude answers there and the Mac shows the same chat.

The router's queue worker drives this in two steps, and asks again every
second or so while the first one says "wait":

1. ``prepare`` returns a ``Ready`` tab, or the reason the message waits:

   - ``opening``: the session had no tab, so one is being opened.
   - ``trust``: the new tab asks "Trust this folder?".
   - ``question``: Claude, or Claude Code itself, waits for an answer there.
     Only Ken answers either one, at the Mac or with a tap on the phone
     (``question`` and ``answer`` below); a message is never typed there.
   - ``tab_busy``: Claude is working there. ``force`` types anyway, and
     Claude Code queues the message, as at the keyboard.
   - ``background``: the tab must be reloaded (below) but a job it started
     still runs, and a reload would drop it. ``over_background`` reloads
     anyway; ``force`` alone never does.
   - ``draft``: Ken is typing in the tab right now, or his unsent text can't
     be set aside (the tab must reload, or holds a stashed draft already).
     Otherwise his text is set aside with Claude Code's own stash key, and
     Claude Code puts it back once the message is sent (ticket 51).
   - ``no_tab``: the session isn't in an iTerm2 tab the bridge can reach.

2. ``type_message`` types it, presses Enter and looks for the message in
   the transcript. False means it never showed up there: the message is
   kept and not typed again by itself, since it could end up sent twice.

A tab doesn't see turns another process added to its chat. After Phone
mode turns its copy is old, so ``prepare`` first reloads the chat in the
same tab with ``/resume <its own id>``.

Checked against Claude Code 2.1.358 on 2026-12-28.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

import structlog

from services import mac_terminal, process_view, tab_question, terminal_activity, trace
from services.tab_question import TRUST_QUESTION, Question

log = structlog.get_logger()

PIECE_CHARS = 150
ENTER_DELAY_SECONDS = 0.3
CONFIRM_SECONDS = 10.0
SCREEN_SECONDS = 4.0  # how long a background tab may take to redraw
RELOAD_SECONDS = 25.0
OPEN_SECONDS = 30.0  # a new tab gets this long before "no_tab"
SETTLE_SECONDS = 15.0  # a started Claude gets this long to draw its box
POLL_SECONDS = 0.3
# Phone turns have many big lines (images); look further back than the
# activity check does.
STALE_TAIL_BYTES = 4 * 1024 * 1024

ENTER, NEWLINE, ERASE, STASH = "\r", "\n", "\x7f", "\x13"
STASHED = "stashed"  # below the box while a draft is set aside
HANDS_OFF_SECONDS = 3.0  # nobody touched the Mac for this long: nobody types
UP, DOWN = "\x1b[A", "\x1b[B"
# A new tab may ask something before Claude Code records it; look for that
# this long after the bridge opened it.
STARTUP_SECONDS = 30 * 60
QUESTION_CACHE_SECONDS = 1.5  # reading a screen takes a moment, and phones poll

# These end or leave the chat in the tab, and the phone would lose it.
LEAVING_COMMANDS = frozenset({"/clear", "/new", "/reset", "/exit", "/quit", "/resume", "/continue"})

# Everything a terminal would act on instead of writing, Escape above all.
_CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f]")
_HINT = re.compile(r'^Try ".*"$')


@dataclass(frozen=True)
class Ready:
    pid: int
    tty: str
    stash: bool = False  # set aside what is in the box first


_guard = threading.Lock()
_opened: dict[str, float] = {}  # session -> when the bridge opened a tab
_reloaded: dict[tuple[str, int], float] = {}  # (session, pid) -> last reload
_reloading: dict[str, int] = {}  # session -> pid whose reload didn't finish
_drafts: dict[str, str] = {}  # tty -> text known to be Ken's draft
_screens: dict[str, str] = {}  # session -> what a waiting tab shows
_awaited: dict[str, float] = {}  # session -> when a tab for it was opened
_asked: dict[str, tuple[float, Optional[Question]]] = {}  # session -> (read at, question)


# ── Text ──────────────────────────────────────────────────────────────


def leaving_command(text: str) -> Optional[str]:
    """``/clear`` and the like, or None."""
    first = text.split(maxsplit=1)[0].lower() if text.strip() else ""
    return first if first in LEAVING_COMMANDS else None


def typeable(text: str) -> str:
    """The message as it can be typed: no control characters, and spaces
    where a key would mean something else ("!" runs a shell command, an
    ending "@file" picks a suggestion on Enter, an ending backslash turns
    Enter into a new line)."""
    clean = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    clean = _CONTROL.sub("", clean).strip()
    if clean[:1] in ("!", "?", "&"):
        clean = " " + clean
    last = clean.split()[-1] if clean.split() else ""
    if "@" in last or clean.endswith("\\"):
        clean += " "
    return clean


def pieces_of(text: str) -> list[str]:
    """Small pieces, with a Ctrl+J (a new line in Claude's box) between lines."""
    out: list[str] = []
    for i, line in enumerate(text.split("\n")):
        if i:
            out.append(NEWLINE)
        out += [line[j : j + PIECE_CHARS] for j in range(0, len(line), PIECE_CHARS)]
    return out


# ── Screen ────────────────────────────────────────────────────────────


def prompt_box(screen: str) -> Optional[str]:
    """What is in Claude's input box ('' when empty), or None when the
    screen doesn't end in one (a menu, a question, a shell)."""
    lines = [line.rstrip().replace("\xa0", " ") for line in screen.split("\n")]
    rules = [i for i, line in enumerate(lines) if line.startswith("─" * 20)]
    if len(rules) < 2:
        return None
    box = lines[rules[-2] + 1 : rules[-1]]
    if not box or not box[0].startswith("❯"):
        return None
    return "\n".join(box)[1:].strip()


def screen_tail(screen: str, count: int = 14) -> str:
    lines = [line.rstrip().replace("\xa0", " ") for line in screen.split("\n")]
    kept = [line[:160] for line in lines if line.strip() and not line.startswith("─" * 20)]
    return "\n".join(kept[-count:])


def question_part(screen: str) -> str:
    """The end of the screen after Ken's last message, which starts at the
    left edge; the choices of a question are indented."""
    lines = screen.replace("\xa0", " ").split("\n")
    starts = [i for i, line in enumerate(lines) if line.startswith("❯ ")]
    after = "\n".join(lines[starts[-1] + 1 :]) if starts else screen
    return screen_tail(after) or screen_tail(screen)


def _box(tty: str) -> Optional[str]:
    screen = mac_terminal.read_screen(tty)
    return None if screen is None else prompt_box(screen)


def _until(tty: str, good: Callable[[Optional[str]], bool], seconds: float) -> Optional[str]:
    """Read the box until ``good`` accepts it, or time is up."""
    deadline = time.monotonic() + seconds
    while True:
        box = _box(tty)
        if good(box) or time.monotonic() >= deadline:
            return box
        time.sleep(POLL_SECONDS)


def _hands_off_seconds() -> float:
    """Since the Mac's keyboard or mouse was last touched, 0 if unknown."""
    try:
        out = subprocess.run(
            ["/usr/sbin/ioreg", "-c", "IOHIDSystem", "-r", "-d", "1", "-k", "HIDIdleTime"],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0.0
    found = re.search(r'"HIDIdleTime" = (\d+)', out)
    return int(found.group(1)) / 1e9 if found else 0.0


def _being_typed(tty: str, box: str) -> bool:
    if _hands_off_seconds() >= HANDS_OFF_SECONDS:
        return False
    time.sleep(1.2)
    return _box(tty) != box


def _has_stash(screen: str) -> bool:
    lines = screen.split("\n")
    rules = [i for i, line in enumerate(lines) if line.startswith("─" * 20)]
    return bool(rules) and STASHED in "\n".join(lines[rules[-1] + 1 :])


def _is_draft(tty: str, box: str) -> bool:
    """Is the text in the box Ken's, or one of Claude Code's gray hints?
    The screen text has no colors, so one letter is typed and erased: a
    hint disappears behind it, a draft keeps its own text."""
    if not box or _HINT.match(box):
        return False
    if _drafts.get(tty) == box:
        return True  # known, so don't keep typing into it
    time.sleep(1.2)
    if _box(tty) != box:
        return True  # being typed right now
    mac_terminal.type_pieces(tty, ["x"])
    try:
        after = _until(tty, lambda b: b is not None and b != box, SCREEN_SECONDS)
    finally:
        mac_terminal.type_pieces(tty, [ERASE])
    if after == "x":
        _drafts.pop(tty, None)
        return False
    _drafts[tty] = box
    return True


# ── Transcript ────────────────────────────────────────────────────────


def _phone_turns_newer(path: Optional[Path], since: float) -> bool:
    """Did a phone turn write to the transcript after the tab did, and
    after ``since`` (when the tab last loaded the chat)?"""
    if path is None:
        return False
    for raw in reversed(terminal_activity._tail_lines(path, STALE_TAIL_BYTES)):
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") not in ("user", "assistant") or event.get("isSidechain"):
            continue
        stamp = terminal_activity._epoch(event.get("timestamp"))
        if stamp is None:
            continue
        return event.get("entrypoint") == "sdk-cli" and stamp > since
    return False


def _flat(text: str) -> str:
    return " ".join(text.split())


def _said(event: dict) -> Iterator[str]:
    """The texts of a transcript line that can be a message typed in a tab:
    a user turn, or one Claude Code queued while busy."""
    if event.get("type") == "user":
        content = (event.get("message") or {}).get("content")
        if isinstance(content, str):
            yield content
        elif isinstance(content, list):
            yield " ".join(b.get("text") or "" for b in content if isinstance(b, dict))
    elif event.get("type") == "queue-operation":
        yield str(event.get("content") or "")
    elif event.get("type") == "attachment":
        yield str((event.get("attachment") or {}).get("prompt") or "")


def _arrived(path: Path, offset: int, text: str) -> bool:
    wanted = _flat(text)[:200]
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            lines = fh.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return False
    for raw in lines:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict) and any(wanted in _flat(said) for said in _said(event)):
            return True
    return False


# ── The tab ───────────────────────────────────────────────────────────


def _record(session_id: str) -> Optional[dict]:
    rec = terminal_activity.watch.records().get(session_id)
    return rec if rec is not None and rec.get("entrypoint") == "cli" else None


def _record_of_pid(pid: int) -> dict:
    try:
        path = terminal_activity.watch.sessions_dir / f"{pid}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _starting_tty(session_id: str) -> Optional[str]:
    """The tty of a ``claude --resume <id>`` that has no record yet."""
    for pid in mac_terminal.resume_processes(session_id, exclude_parent=os.getpid()):
        tty = mac_terminal.tty_of(pid)
        if tty:
            return tty
    return None


def _background_commands(rec: dict) -> bool:
    entries = process_view.snapshot([rec], process_view.read_ps(), os.getpid())
    return any(entry["commands"] for entry in entries)


def _reload(session_id: str, ready: Ready) -> bool:
    """Load the chat again in its tab. False when the tab shows something
    else afterwards (Claude Code may ask how to resume a big chat)."""
    now = time.time()
    mac_terminal.type_pieces(ready.tty, pieces_of(f"/resume {session_id}"))
    time.sleep(ENTER_DELAY_SECONDS)
    mac_terminal.type_pieces(ready.tty, [ENTER])
    _reloaded[(session_id, ready.pid)] = now
    _reloading[session_id] = ready.pid
    time.sleep(2.5)  # past the redraw, so the old screen isn't read
    deadline = time.monotonic() + RELOAD_SECONDS
    while time.monotonic() < deadline:
        rec = _record_of_pid(ready.pid)
        box = _box(ready.tty)
        if rec.get("sessionId") == session_id and rec.get("status") == "idle":
            if box is not None and "/resume" not in box:
                _reloading.pop(session_id, None)
                log.info("synced.reloaded", session_id=session_id)
                return True
        if rec.get("status") == "waiting":
            break
        time.sleep(POLL_SECONDS)
    log.warning("synced.reload_unfinished", session_id=session_id)
    return False


def screen_of(session_id: str) -> Optional[str]:
    """What the tab shows while a message waits on a question there."""
    return _screens.get(session_id)


def _hold(session_id: str, reason: str, screen: Optional[str] = None) -> str:
    if screen is not None and reason in ("trust", "question"):
        _screens[session_id] = question_part(screen) if reason == "question" else screen_tail(screen)
    else:
        _screens.pop(session_id, None)
    return reason


def note_opened(session_id: str) -> None:
    """The bridge opened a tab for the session, so its first questions
    (before Claude Code records the process) are looked for."""
    _awaited[session_id] = time.time()


def _asking_tty(session_id: str) -> Optional[str]:
    """The tab of the session when it may be showing a question."""
    rec = _record(session_id)
    if rec is not None:
        _awaited.pop(session_id, None)
        return mac_terminal.tty_of(int(rec["pid"])) if rec.get("status") == "waiting" else None
    pid = _reloading.get(session_id)
    if pid is not None:
        return mac_terminal.tty_of(pid)
    if time.time() - _awaited.get(session_id, 0.0) < STARTUP_SECONDS:
        return _starting_tty(session_id)
    return None


def _read_question(session_id: str, tty: str) -> Optional[Question]:
    screen = mac_terminal.read_screen(tty)
    asked = tab_question.parse(screen) if screen else None
    if asked is None and screen and _record(session_id) is not None:
        # Claude waits, but on something this can't read: text only.
        asked = Question(text=question_part(screen))
    before = _asked.get(session_id, (0.0, None))[1]
    if asked is not None and (before is None or before.id != asked.id):
        trace.event("question.shown", session_id, id=asked.id, text=asked.text[-400:], options=[o.label for o in asked.options])
    _asked[session_id] = (time.monotonic(), asked)
    return asked


_COMPACTING = re.compile(r"^(?![⏺●❯])[^\w\s]\s+Compacting conversation(?:…|\.\.\.)\s*(?:\(([^·)]*))?")
COMPACTING_SECONDS = 2.0  # one screen read serves this long
_compacting: dict[str, tuple[float, Optional[str]]] = {}


def compacting_part(screen: str) -> Optional[str]:
    """How long the tab has been compacting the chat ("14s", or "" before
    it says), None when it isn't. Only the lines right above the input box
    count: the same words can be part of a reply."""
    lines = [line.rstrip() for line in screen.replace("\xa0", " ").split("\n")]
    rules = [i for i, line in enumerate(lines) if line.startswith("─" * 20)]
    end = rules[-2] if len(rules) >= 2 else len(lines)
    for line in [line for line in lines[:end] if line][-8:]:
        found = _COMPACTING.match(line)
        if found:
            return (found.group(1) or "").strip()
    return None


def compacting(session_id: str, pid: int) -> Optional[str]:
    """``compacting_part`` of the tab's screen now, None when unreadable."""
    now = time.monotonic()
    at, last = _compacting.get(session_id, (0.0, None))
    if at and now - at < COMPACTING_SECONDS:
        return last
    try:
        tty = mac_terminal.tty_of(pid)
        found = compacting_part(mac_terminal.read_screen(tty) or "") if tty else None
    except mac_terminal.OpenError:
        found = None
    _compacting[session_id] = (now, found)
    return found


def question(session_id: str) -> Optional[Question]:
    """What the session's tab asks right now, for the phone. None when it
    asks nothing, or the tab can't be read."""
    try:
        tty = _asking_tty(session_id)
        if tty is None:
            _asked.pop(session_id, None)
            return None
        seen = _asked.get(session_id)
        if seen and time.monotonic() - seen[0] < QUESTION_CACHE_SECONDS:
            return seen[1]
        return _read_question(session_id, tty)
    except mac_terminal.OpenError as err:
        log.warning("question.unreadable", session_id=session_id, error=str(err)[:200])
        return None


class AnswerError(Exception):
    """The answer was not given. ``stale``: the question changed or is gone."""

    def __init__(self, message: str, stale: bool = False) -> None:
        super().__init__(message)
        self.stale = stale


def _until_question(tty: str, good: Callable[[Optional[Question]], bool], seconds: float) -> Optional[Question]:
    deadline = time.monotonic() + seconds
    while True:
        screen = mac_terminal.read_screen(tty)
        asked = tab_question.parse(screen) if screen else None
        if good(asked) or time.monotonic() >= deadline:
            return asked
        time.sleep(POLL_SECONDS)


def answer(session_id: str, question_id: str, choice: int, text: str = "") -> None:
    """Give Ken's tap to the question in the tab: move to the choice, check
    on the screen that it is the current one, then press Enter. Nothing is
    pressed when the question isn't the one Ken saw."""
    with _guard:
        tty = _asking_tty(session_id)
        asked = _until_question(tty, lambda q: q is not None and q.id == question_id, 1.0) if tty else None
        if tty is None or asked is None or asked.id != question_id:
            _asked.pop(session_id, None)
            trace.event("question.refused", session_id, wanted=question_id, now=asked.id if asked else None, text=asked.text[-400:] if asked else "")
            raise AnswerError("the question in the Mac tab changed, look at it again", stale=True)
        if not 0 <= choice < len(asked.options):
            raise AnswerError("that is not one of the choices")
        option = asked.options[choice]
        words = _flat(typeable(text)) if option.typed else ""
        if option.typed and not words:
            raise AnswerError("write the answer first")

        steps = choice - asked.cursor
        if steps:
            mac_terminal.type_pieces(tty, [DOWN if steps > 0 else UP] * abs(steps))
            now = _until_question(
                tty, lambda q: q is not None and q.id == question_id and q.cursor == choice, SCREEN_SECONDS
            )
            if now is None or now.id != question_id or now.cursor != choice:
                raise AnswerError("the Mac tab did not move to that choice, so nothing was pressed")
        if words:
            mac_terminal.type_pieces(tty, pieces_of(words))
            start = words[:20]
            now = _until_question(
                tty,
                lambda q: q is not None and q.cursor == choice and q.options[q.cursor].label.startswith(start),
                SCREEN_SECONDS,
            )
            if now is None or now.cursor != choice or not now.options[choice].label.startswith(start):
                raise AnswerError("the answer did not show up in the Mac tab, so Enter was not pressed")
        mac_terminal.type_pieces(tty, [ENTER])
        # The screen shows it a moment later; without this the phone would
        # still offer the old choices.
        _until_question(tty, lambda q: q is None or q.id != question_id, SCREEN_SECONDS)
        _asked.pop(session_id, None)
        _opened[session_id] = time.time()  # a tab that is starting gets its time again
        log.info("question.answered", session_id=session_id, trust=asked.trust, choice=choice, of=len(asked.options))


def forget_open(session_id: str) -> None:
    """A new message, or Send now, may open a tab again."""
    _opened.pop(session_id, None)


def prepare(
    session_id: str, transcript: Optional[Path], open_tab: Callable[[], None], *, force: bool = False,
    over_background: bool = False,
) -> "Ready | str":
    """The tab, ready to type into, or why the message waits (see the
    module notes). Raises mac_terminal.OpenError when macOS refuses."""
    with _guard:
        return _prepare(session_id, transcript, open_tab, force, over_background)


def _prepare(
    session_id: str, transcript: Optional[Path], open_tab: Callable[[], None], force: bool, over_background: bool
) -> "Ready | str":
    rec = _record(session_id)
    if rec is None:
        pid = _reloading.get(session_id)
        if pid is not None:
            tty = mac_terminal.tty_of(pid)
            if tty:  # our reload waits on a question; not a reason for a second tab
                return _hold(session_id, "question", mac_terminal.read_screen(tty))
            _reloading.pop(session_id, None)
        tty = _starting_tty(session_id)
        if tty:
            screen = mac_terminal.read_screen(tty)
            _awaited.setdefault(session_id, time.time())
            if screen and TRUST_QUESTION in screen_tail(screen):
                return _hold(session_id, "trust", screen)
            if screen and tab_question.parse(screen) is not None:
                return _hold(session_id, "question", screen)
            return _hold(session_id, "opening")
        opened = _opened.get(session_id)
        if opened is None:
            open_tab()
            _opened[session_id] = time.time()
            note_opened(session_id)
            log.info("synced.opened_tab", session_id=session_id)
            return _hold(session_id, "opening")
        return _hold(session_id, "opening" if time.time() - opened < OPEN_SECONDS else "no_tab")

    pid = int(rec["pid"])
    tty = mac_terminal.tty_of(pid)
    screen = mac_terminal.read_screen(tty) if tty else None
    if tty is None or screen is None:
        return _hold(session_id, "no_tab")
    if rec.get("status") == "waiting":
        return _hold(session_id, "question", screen)
    busy = rec.get("status") == "busy"
    if busy and not force:
        return _hold(session_id, "tab_busy")

    started = float(rec.get("startedAt") or 0) / 1000
    box = prompt_box(screen)
    if box is None:
        if time.time() - started < SETTLE_SECONDS:
            return _hold(session_id, "opening")
        return _hold(session_id, "question", screen)
    old_copy = _phone_turns_newer(transcript, max(started, _reloaded.get((session_id, pid), 0.0)))
    stash = False
    if box and not _HINT.match(box):
        # Ken's text or a gray hint. The stash key does nothing to a hint, so
        # there is no need to find out, which took a second or two.
        if old_copy or _has_stash(screen):
            if _is_draft(tty, box):
                return _hold(session_id, "draft")
        elif _being_typed(tty, box):
            return _hold(session_id, "draft")
        else:
            stash = True

    ready = Ready(pid=pid, tty=tty, stash=stash)
    if old_copy:
        if busy:
            return _hold(session_id, "tab_busy")  # it can't reload mid-turn
        state = terminal_activity.watch.state(session_id, transcript, records={session_id: rec})
        if not over_background and ((state and state.agents) or _background_commands(rec)):
            return _hold(session_id, "background")
        if not _reload(session_id, ready):
            return _hold(session_id, "question", mac_terminal.read_screen(tty))
    _reloading.pop(session_id, None)
    _hold(session_id, "")
    return ready


def type_message(session_id: str, ready: Ready, message: str, transcript: Optional[Path]) -> bool:
    """Type the message, press Enter, and check that it arrived."""
    text = typeable(message)
    with _guard:
        offset = transcript.stat().st_size if transcript is not None and transcript.exists() else 0
        if ready.stash:
            if not mac_terminal.type_pieces(ready.tty, [STASH]):
                return False
            time.sleep(ENTER_DELAY_SECONDS)
        if not mac_terminal.type_pieces(ready.tty, [*pieces_of(text), ENTER], last_after=ENTER_DELAY_SECONDS):
            return False
        if _confirm(ready, text, transcript, offset):
            return True
        # Still in the box: the Enter got lost, so press it once more.
        box = _box(ready.tty)
        if box and _flat(text)[:40] in _flat(box):
            mac_terminal.type_pieces(ready.tty, [ENTER])
            if _confirm(ready, text, transcript, offset):
                return True
        log.warning("synced.unconfirmed", session_id=session_id)
        return False


def _confirm(ready: Ready, text: str, transcript: Optional[Path], offset: int) -> bool:
    command = text.lstrip().startswith("/")
    start = _flat(text)[:40]
    began = time.monotonic()
    while time.monotonic() - began < CONFIRM_SECONDS:
        time.sleep(POLL_SECONDS)
        if transcript is not None and _arrived(transcript, offset, text):
            return True
        # A slash command is written down in its own form, or not at all:
        # it ran once it left the box. Not before the box had time to redraw.
        if command and time.monotonic() - began > 2.5:
            if _record_of_pid(ready.pid).get("status") in ("busy", "waiting"):
                return True
            box = _box(ready.tty)
            if box is None or start not in _flat(box):
                return True
    return False

