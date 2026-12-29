"""Read-only index over Claude Code's on-disk conversation transcripts.

Claude Code writes one JSONL file per conversation under
``<projects_dir>/<encoded-cwd>/<sessionId>.jsonl`` (append-only, one
JSON event per line). This module turns that tree into card-shaped
metadata for the mobile session picker — WITHOUT resuming or mutating
anything. It is the ``GET /sessions`` data source.

Two properties matter for a 1,000+ file home directory:

  * **Honest list sort.** Last-activity ordering uses the time of the
    last real message, read during the card parse (which is cached). The
    file's mtime is not used for it: open Claude Code tabs touch their
    transcripts without a new turn, so mtime said a session idle for two
    days was used 41 minutes ago (2026-11-04).

  * **Incremental reads (ticket 35).** Transcripts only grow at the
    end, so each file's card and turn list are kept up to date by reading
    only the lines added since the last request
    (``services.transcript_reader``). An unchanged file costs one stat();
    a live session costs its new lines, not a re-read of the whole file
    (4.5 s for a 2.6 GB session before). Base64 screenshots are cut out
    before a line is decoded.

  * **Bounded memory.** Cards are kept for every session (a few strings
    each); turn lists only for the 20 most recently opened sessions.

Nothing here writes to disk or spawns a process. Resuming a session
(``claude --resume <id>``) is a separate, state-changing concern that
belongs in the runner, not the index.
"""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from config import CLAUDE_PROJECTS_DIR
from services import phone_note
from services.transcript_reader import TrackedTranscript

# Turn lists kept in memory at once (most recently opened sessions).
TURNS_CACHE_SESSIONS = 20
# Sessions whose turns are read at startup (the newest ones).
WARM_CHATS = 5


def _pid_alive(pid: int) -> bool:
    """True if the process exists. os.kill(pid, 0) raises ProcessLookupError
    when it's gone and PermissionError when it exists but isn't ours."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True


def is_session_live(session_id: str) -> bool:
    """True if a Claude Code process currently owns this session. Claude
    tracks running sessions in ``<claude-config>/sessions/*.json`` (pid +
    sessionId). Resuming a session that a terminal still has open would
    mean two processes appending to one transcript, so the resume endpoint
    uses this to refuse (409) rather than corrupt the file."""
    sessions_dir = CLAUDE_PROJECTS_DIR.parent / "sessions"
    if not sessions_dir.exists():
        return False
    for f in sessions_dir.glob("*.json"):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if data.get("sessionId") == session_id:
            pid = data.get("pid")
            if isinstance(pid, int) and _pid_alive(pid):
                return True
    return False

# Title fallbacks stop at the first line that yields real text. A user
# turn's content is either a plain string or a list of blocks (text +
# tool_result + attachments); we only want human-typed text, so
# tool_result / non-text blocks are skipped. Command stubs that Claude
# Code injects (slash-command expansions, caveats) start with these
# markers and would make a useless card title.
_TITLE_MAX = 120
# Harness-injected user turns that are NOT human messages: slash-command
# expansions, caveats, local-command output, background task-notifications,
# and system-reminders. These arrive as user-role turns (some even share
# promptSource "sdk" with real mobile messages), so we discriminate on the
# content wrapper rather than promptSource — otherwise mobile turns, which
# are plain text, would be filtered too.
_SKIP_TEXT_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<local-command",
    "<task-notification>",
    "<system-reminder>",
    "Caveat:",
)


@dataclass(frozen=True)
class SessionCard:
    """One row in the mobile picker. ``session_id`` is the filename
    stem (identical to the ``sessionId`` field inside the transcript),
    which is exactly what ``claude --resume <session_id>`` expects. The
    ``cwd`` is the directory the conversation was born in — the runner
    MUST spawn ``claude`` there for ``--resume`` to find the file."""

    session_id: str
    title: str
    cwd: Optional[str]
    project: str  # human label — basename of cwd, else the encoded dir
    message_count: int  # human turns + assistant turns only
    created_at: Optional[str]  # ISO8601 from the first event, if present
    last_activity: float  # last real message, epoch seconds (list sort key)
    size_bytes: int


def _first_text(content) -> Optional[str]:
    """Pull human-readable text out of a user message's content, which
    is either a string or a list of typed blocks. Returns None when the
    turn carries no real text (e.g. a pure tool_result echo)."""
    if isinstance(content, str):
        return phone_note.strip(content)
    if isinstance(content, list):
        parts = [
            phone_note.strip(b.get("text", ""))
            for b in content
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text")
        ]
        if parts:
            return "\n".join(parts) or None
    return None


def _event_time(event: dict) -> Optional[float]:
    """An event's ISO8601 ``timestamp`` as epoch seconds, None if absent or
    malformed."""
    ts = event.get("timestamp")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _clean_title(text: str) -> Optional[str]:
    text = text.strip()
    if not text or text.startswith(_SKIP_TEXT_PREFIXES):
        return None
    collapsed = " ".join(text.split())
    return collapsed[:_TITLE_MAX] if collapsed else None


def _message_content(event: dict):
    msg = event.get("message")
    return msg.get("content") if isinstance(msg, dict) else None


class _CardFold:
    """Card metadata for one transcript, built one event at a time.

    Title precedence: the latest ``custom-title`` (``-n`` / ``/rename``)
    > the latest ``ai-title`` Claude Code generates > a ``summary`` record
    > the first real user message > a fallback. Claude Code re-appends its
    title events on every turn, so the newest one is the current name.

    ``last_message_at`` is the time of the last real message (user or
    assistant, not a subagent, an injected meta turn or a compaction
    summary). The file's mtime is only the fallback: open Claude Code tabs
    touch their transcripts without a new turn (2026-11-04), so mtime said
    "41 min ago" on a session last used two days earlier.

    ``model`` is the model of the most recent assistant turn, so a phone
    resume continues on the session's own model."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.custom_title: Optional[str] = None
        self.ai_title: Optional[str] = None
        self.last_message_at: Optional[float] = None
        self.summary: Optional[str] = None
        self.first_user_text: Optional[str] = None
        self.cwd: Optional[str] = None
        self.created_at: Optional[str] = None
        self.message_count = 0
        self.model: Optional[str] = None

    def feed(self, event: dict) -> None:
        etype = event.get("type")
        if self.created_at is None and event.get("timestamp"):
            self.created_at = event.get("timestamp")
        if self.cwd is None and event.get("cwd"):
            self.cwd = event.get("cwd")

        if etype == "custom-title":
            self.custom_title = _clean_title(str(event.get("customTitle") or "")) or self.custom_title
        elif etype == "ai-title":
            self.ai_title = (
                _clean_title(str(event.get("aiTitle") or event.get("title") or "")) or self.ai_title
            )
        elif etype == "summary" and not self.summary:
            self.summary = event.get("summary")
        elif etype == "user":
            # Sidechain (subagent), isMeta (injected image/caveat), and
            # isCompactSummary (auto-compaction block) are not human turns:
            # excluded from the count and the title.
            if event.get("isSidechain") or event.get("isMeta") or event.get("isCompactSummary"):
                return
            self.last_message_at = _event_time(event) or self.last_message_at
            self.message_count += 1
            if self.first_user_text is None:
                raw = _first_text(_message_content(event))
                if raw:
                    self.first_user_text = raw
        elif etype == "assistant" and not event.get("isSidechain"):
            self.last_message_at = _event_time(event) or self.last_message_at
            self.message_count += 1
            msg = event.get("message")
            # "<synthetic>" marks a line Claude Code wrote itself (an API
            # error, a stopped turn): not a model a resume can run on.
            if isinstance(msg, dict) and msg.get("model") and not str(msg["model"]).startswith("<"):
                self.model = msg["model"]

    def card(self, path: Path, stat: os.stat_result) -> Optional[SessionCard]:
        """The card, or None for a contentless file (a session that never
        got a turn), so the list drops it rather than show a blank card."""
        title = (
            self.custom_title
            or self.ai_title
            or (self.summary and _clean_title(self.summary))
            or (self.first_user_text and _clean_title(self.first_user_text))
            or "(untitled session)"
        )
        if self.message_count == 0 and title == "(untitled session)":
            return None
        project = Path(self.cwd).name if self.cwd else path.parent.name
        return SessionCard(
            session_id=path.stem,
            title=title,
            cwd=self.cwd,
            project=project or path.parent.name,
            message_count=self.message_count,
            created_at=self.created_at,
            last_activity=self.last_message_at if self.last_message_at is not None else stat.st_mtime,
            size_bytes=stat.st_size,
        )


@dataclass(frozen=True)
class Turn:
    """One renderable line in the conversation view. The transcript is
    an event log (tool calls, tool results, thinking, snapshots), so a
    turn is the filtered human-visible slice of it:

      role 'user'      → text you typed
      role 'assistant' → Claude's text reply (``tool_calls`` = tools it
                         invoked in the same message, shown as a marker)
      role 'tool'      → an assistant step that was ONLY tool calls /
                         thinking (no text); rendered as a dim marker

    ``index`` is a stable 0-based position among EMITTED turns, counted
    from the start of the session. Appends only add higher indices, so
    it is a safe cursor for backward (older) pagination even while a
    live session grows."""

    index: int
    uuid: Optional[str]
    role: str
    text: Optional[str]
    tool_calls: int  # == len(tools); kept for a quick count without the list
    tools: list  # list[ToolRef] — per-tool detail lines for the view
    timestamp: Optional[str]


@dataclass(frozen=True)
class ToolRef:
    """A compact, human-readable summary of one tool call — the mobile
    analogue of the terminal's ``Update(.env.local)  +1 -1`` line. Built
    from the ``tool_use`` block's inputs alone (no result correlation),
    so it stays cheap. ``stat`` is a diff delta for edits, else None."""

    name: str  # raw tool name (Edit, Bash, Read, …)
    label: str  # "Update(.env.local)", "Bash: restart expo", "Read(api.ts)"
    stat: Optional[str]  # "+3 -1" for edits/writes, else None


def _basename(path: Optional[str]) -> Optional[str]:
    return path.rsplit("/", 1)[-1] if path else path


def _line_count(s: Optional[str]) -> int:
    if not s:
        return 0
    return s.count("\n") + 1


def _tool_ref(block: dict) -> ToolRef:
    """Summarize one tool_use block. Mirrors how Claude Code labels tools
    in the terminal so the mobile view reads the same way."""
    name = block.get("name") or "tool"
    inp = block.get("input") or {}

    if name in ("Edit", "MultiEdit"):
        f = _basename(inp.get("file_path"))
        if name == "MultiEdit":
            n = len(inp.get("edits") or [])
            return ToolRef(name, f"Update({f})" if f else "Update", f"{n} edits")
        removed = _line_count(inp.get("old_string"))
        added = _line_count(inp.get("new_string"))
        return ToolRef(name, f"Update({f})" if f else "Update", f"+{added} -{removed}")
    if name == "Write":
        f = _basename(inp.get("file_path"))
        return ToolRef(name, f"Write({f})" if f else "Write", f"+{_line_count(inp.get('content'))}")
    if name == "Read":
        f = _basename(inp.get("file_path"))
        return ToolRef(name, f"Read({f})" if f else "Read", None)
    if name == "Bash":
        desc = inp.get("description") or (inp.get("command") or "").strip().splitlines()[:1]
        desc = desc[0] if isinstance(desc, list) else desc
        desc = (desc or "")[:60]
        return ToolRef(name, f"Bash: {desc}" if desc else "Bash", None)
    if name in ("Grep", "Glob"):
        pat = inp.get("pattern") or inp.get("query") or ""
        return ToolRef(name, f"{name}({pat})" if pat else name, None)
    if name == "Task":
        t = inp.get("subagent_type") or inp.get("description") or ""
        return ToolRef(name, f"Task({t})" if t else "Task", None)
    return ToolRef(name, name, None)


def _unwrap_voice_json(text: Optional[str]) -> Optional[str]:
    """Voice-mode turns run under ``--json-schema`` so the assistant's
    final message IS the structured object ({"reply", "speech"}). For the
    chat view we show the reply; the speech line is delivery metadata."""
    if not text:
        return text
    stripped = text.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return text
    try:
        data = json.loads(stripped)
    except (ValueError, TypeError):
        return text
    if isinstance(data, dict) and isinstance(data.get("reply"), str) and "speech" in data:
        return data["reply"]
    return text


def _structured_reply(block: dict) -> Optional[str]:
    """Voice-mode turns run under ``--json-schema``; the CLI records the
    final answer as a ``StructuredOutput`` tool_use whose input is the
    {"reply", "speech"} object. The reply IS the turn's text — surface it
    instead of a bare tool row so the chat view reads normally."""
    if block.get("name") != "StructuredOutput":
        return None
    inp = block.get("input")
    if isinstance(inp, dict) and isinstance(inp.get("reply"), str) and "speech" in inp:
        return inp["reply"]
    return None


def _assistant_blocks(content) -> tuple[Optional[str], list[ToolRef]]:
    """Return (joined text, tool summaries) for an assistant message's
    content list. Thinking blocks are ignored entirely."""
    if not isinstance(content, list):
        return _unwrap_voice_json(content if isinstance(content, str) else None), []
    texts: list[str] = []
    tools: list[ToolRef] = []
    for b in content:
        if not isinstance(b, dict):
            continue
        bt = b.get("type")
        if bt == "text" and b.get("text"):
            texts.append(b["text"])
        elif bt == "tool_use":
            reply = _structured_reply(b)
            if reply is not None:
                texts.append(reply)
            else:
                tools.append(_tool_ref(b))
    return _unwrap_voice_json("\n".join(texts) if texts else None), tools


def _compacted(event: dict) -> ToolRef:
    """The line that says the chat was compacted, as the Mac tab shows it."""
    meta = event.get("compactMetadata")
    meta = meta if isinstance(meta, dict) else {}

    def number(key: str) -> int:
        value = meta.get(key)
        return int(value) if isinstance(value, (int, float)) else 0

    seconds = round(number("durationMs") / 1000)  # about 0 when prepared ahead
    took = f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"
    before, after = number("preTokens"), number("postTokens")
    return ToolRef(
        "Compact",
        "Conversation compacted" + (f" in {took}" if seconds else ""),
        f"{round(before / 1000)}k to {round(after / 1000)}k tokens" if before and after else None,
    )


class _TurnsFold:
    """The renderable turn list (oldest to newest), one event at a time.
    Skips sidechains, tool-result echoes, command stubs, and thinking-only
    steps."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.turns: list[Turn] = []

    def feed(self, event: dict) -> None:
        # Skip non-human turns:
        #  - isSidechain: subagent transcripts
        #  - isMeta: harness-injected image descriptors / caveats
        #  - isCompactSummary: Claude Code's auto-compaction block
        #    ("This session is being continued ... Summary: ..."),
        #    which is internal context, not a message you sent.
        if event.get("isSidechain") or event.get("isMeta") or event.get("isCompactSummary"):
            return
        etype = event.get("type")
        if etype == "system" and event.get("subtype") == "compact_boundary":
            self.turns.append(
                Turn(len(self.turns), event.get("uuid"), "tool", None, 1, [_compacted(event)], event.get("timestamp"))
            )
            return
        if etype not in ("user", "assistant"):
            return
        content = _message_content(event)
        ts = event.get("timestamp")
        uuid = event.get("uuid")
        idx = len(self.turns)

        if etype == "user":
            text = _first_text(content)  # None for tool_result echoes
            if not text or text.startswith(_SKIP_TEXT_PREFIXES):
                return
            self.turns.append(Turn(idx, uuid, "user", text, 0, [], ts))
            return
        text, tools = _assistant_blocks(content)
        if text:
            self.turns.append(Turn(idx, uuid, "assistant", text, len(tools), tools, ts))
        elif tools:
            self.turns.append(Turn(idx, uuid, "tool", None, len(tools), tools, ts))
        # else: thinking-only step, nothing to render


class SessionIndex:
    """Incrementally updated view over the transcript tree. One instance is
    a module singleton. Each transcript has a card fold (kept for every
    session) and, once opened, a turn fold (kept for the most recent
    ``turns_cache_sessions``); both read only the lines added since their
    last refresh."""

    def __init__(
        self,
        projects_dir: Path = CLAUDE_PROJECTS_DIR,
        turns_cache_sessions: int = TURNS_CACHE_SESSIONS,
    ) -> None:
        self._projects_dir = projects_dir
        self._turns_max = max(1, turns_cache_sessions)
        # Guards the three tables below. Each TrackedTranscript has its own
        # lock for reading its file.
        self._lock = threading.Lock()
        # session id -> transcript path, refreshed on every tree scan.
        self._paths: dict[str, Path] = {}
        # str(path) -> card fold, for every session in the tree.
        self._cards: dict[str, TrackedTranscript[_CardFold]] = {}
        # str(path) -> turn fold, most recently opened last.
        self._turns_cache: OrderedDict[str, TrackedTranscript[_TurnsFold]] = OrderedDict()

    def _iter_transcripts(self) -> list[Path]:
        """Every session transcript, ``<projects>/<encoded-cwd>/<id>.jsonl``.
        Subagent transcripts live one level deeper
        (``<id>/subagents/agent-*.jsonl``, 311 of 342 files on 2026-11-29);
        they are not sessions, so they are not listed or read."""
        if not self._projects_dir.exists():
            return []
        paths = list(self._projects_dir.glob("*/*.jsonl"))
        with self._lock:
            self._paths = {p.stem: p for p in paths}
        return paths

    def _path_for(self, session_id: str) -> Optional[Path]:
        """The session's file: the remembered path while it still exists,
        else a fresh scan (a session created, moved or deleted since)."""
        with self._lock:
            path = self._paths.get(session_id)
        if path is not None and path.exists():
            return path
        for path in self._iter_transcripts():
            if path.stem == session_id:
                return path
        return None

    def _card_fold(self, path: Path) -> TrackedTranscript[_CardFold]:
        key = str(path)
        with self._lock:
            tracked = self._cards.get(key)
            if tracked is None:
                tracked = self._cards[key] = TrackedTranscript(_CardFold())
            return tracked

    def _turns_fold(self, path: Path) -> TrackedTranscript[_TurnsFold]:
        key = str(path)
        with self._lock:
            tracked = self._turns_cache.pop(key, None)
            if tracked is None:
                tracked = TrackedTranscript(_TurnsFold())
            self._turns_cache[key] = tracked
            while len(self._turns_cache) > self._turns_max:
                self._turns_cache.popitem(last=False)
            return tracked

    def _card_for(self, path: Path) -> Optional[SessionCard]:
        tracked = self._card_fold(path)
        with tracked.lock:
            stat = tracked.refresh(path)
            return tracked.fold.card(path, stat) if stat is not None else None

    def _forget_missing(self, paths: list[Path]) -> None:
        """Drop folds of files no longer in the tree (deleted sessions)."""
        present = {str(p) for p in paths}
        with self._lock:
            for key in [k for k in self._cards if k not in present]:
                del self._cards[key]
            for key in [k for k in self._turns_cache if k not in present]:
                del self._turns_cache[key]

    def warm(self, chats: int = WARM_CHATS) -> None:
        """Read every card and the turns of the ``chats`` most recently
        active sessions, so the phone's first list and chat after a restart
        don't wait (15 s for the list of 6.4 GB of transcripts before
        ticket 35, 6 s after). Runs on a background thread at startup."""
        cards, _ = self.list_cards(limit=chats)
        for card in cards:
            self.get_messages(card["session_id"], limit=1)

    def list_cards(
        self,
        *,
        query: Optional[str] = None,
        project: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict], int]:
        """Return (page, total) of cards, newest-activity first.

        ``query`` is a case-insensitive substring matched against title,
        project and cwd. ``limit``/``offset`` paginate the FILTERED,
        already-sorted set so the mobile list can scroll without
        re-fetching everything. ``total`` is the filtered count (before
        pagination) so the client can render "showing N of M"."""
        paths = self._iter_transcripts()
        self._forget_missing(paths)
        cards: list[SessionCard] = []
        for path in paths:
            card = self._card_for(path)
            if card is not None:
                cards.append(card)

        if project:
            cards = [c for c in cards if c.project == project]
        if query:
            q = query.lower()
            cards = [
                c
                for c in cards
                if q in c.title.lower()
                or q in c.project.lower()
                or (c.cwd and q in c.cwd.lower())
            ]

        cards.sort(key=lambda c: c.last_activity, reverse=True)
        total = len(cards)
        limit = max(0, min(limit, 500))
        offset = max(0, offset)
        page = cards[offset : offset + limit]
        return [asdict(c) for c in page], total

    def get_card(self, session_id: str) -> Optional[dict]:
        """Single card by session id, None when no file matches."""
        path = self._path_for(session_id)
        if path is None:
            return None
        card = self._card_for(path)
        return asdict(card) if card else None

    def transcript_path(self, session_id: str) -> Optional[Path]:
        """The session's ``.jsonl`` file, or None when no file matches."""
        return self._path_for(session_id)

    def latest_model(self, session_id: str) -> Optional[str]:
        """The model the session most recently ran on, or None if unknown.
        Read from the card fold, so a resume costs only the new lines."""
        path = self._path_for(session_id)
        if path is None:
            return None
        tracked = self._card_fold(path)
        with tracked.lock:
            if tracked.refresh(path) is None:
                return None
            return tracked.fold.model

    def get_messages(
        self,
        session_id: str,
        *,
        before: Optional[int] = None,
        after: Optional[int] = None,
        limit: int = 50,
    ) -> Optional[dict]:
        """One page of a conversation, NEWEST-FIRST, for an inverted
        chat list. Returns None when the session id resolves to no file.

        Backward (older) pagination: the client asks for the latest page
        first (``before`` unset), then passes back ``next_before`` to
        walk toward the top. ``before`` is an exclusive upper bound on
        turn index, so a page is turns ``[start, before)`` reversed.

        Catching up (ticket 35): ``after`` is an exclusive lower bound, so
        the page holds only turns newer than the phone's newest, capped at
        ``limit`` (the newest kept). Turns never change once written, so
        the phone merges them by index. The response echoes ``after``.

          {"messages": [...newest-first...],
           "total": N, "has_more": bool, "next_before": int|null}
        """
        path = self._path_for(session_id)
        if path is None:
            return None

        limit = max(1, min(limit, 200))
        tracked = self._turns_fold(path)
        with tracked.lock:
            tracked.refresh(path)
            turns = tracked.fold.turns
            total = len(turns)
            if after is not None:
                end = total
                start = min(total, max(0, after + 1, total - limit))
            else:
                end = total if before is None else max(0, min(before, total))
                start = max(0, end - limit)
            page = turns[start:end]

        result = {
            "messages": [asdict(t) for t in reversed(page)],
            "total": total,
            "has_more": start > 0,
            "next_before": start if start > 0 else None,
        }
        if after is not None:
            result["after"] = after
        return result


session_index = SessionIndex()
