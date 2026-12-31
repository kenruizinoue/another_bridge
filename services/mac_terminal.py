"""Open a session in a new terminal tab on the Mac (ticket 25).

The phone's "Open on Mac" button lands here: the bridge opens a new iTerm2
tab (or a Terminal window when iTerm2 isn't installed) that runs
``claude --resume <id>`` in the session's folder, so Ken walks to the
laptop and the conversation is already open.

The command is typed into the new tab's shell (iTerm2 ``write text``,
Terminal ``do script``) instead of replacing the shell, so PATH and
aliases from Ken's shell apply and the tab stays open after claude exits.

Nothing here decides WHEN to open: the router checks that no phone turn
is writing the session first, so two copies never write one transcript.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from pathlib import Path
from typing import Callable

TERMINAL_APPS = ("auto", "iterm", "terminal")
ITERM_APP_PATH = Path("/Applications/iTerm.app")
OSASCRIPT_TIMEOUT_SECONDS = 20

# Claude Code session ids are UUIDs. Anything else never reaches a shell.
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")


class OpenError(Exception):
    """The tab could not be opened (bad input, or osascript failed)."""


def resume_command(session_id: str, cwd: str, *, skip_permissions: bool, claude: str = "claude") -> str:
    """The shell line the new tab runs. Both values are shell-quoted; a
    session id that isn't id-shaped, or a folder with control characters,
    is refused."""
    if not _SESSION_ID.match(session_id):
        raise OpenError(f"not a session id: {session_id!r}")
    if not cwd or any(ord(ch) < 32 for ch in cwd):
        raise OpenError("the session's folder is empty or has control characters")
    flags = " --dangerously-skip-permissions" if skip_permissions else ""
    return f"cd {shlex.quote(cwd)} && {claude}{flags} --resume {shlex.quote(session_id)}"


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def iterm_script(command: str) -> str:
    """A new tab in the front iTerm2 window (a new window when none is
    open), with ``command`` typed into its shell."""
    cmd = _applescript_string(command)
    return "\n".join(
        [
            'tell application "iTerm"',
            "    activate",
            "    if (count of windows) is 0 then",
            "        set w to (create window with default profile)",
            "    else",
            "        set w to current window",
            "        tell w to create tab with default profile",
            "    end if",
            f"    tell current session of w to write text {cmd}",
            "end tell",
        ]
    )


def terminal_script(command: str) -> str:
    """A new Terminal window running ``command`` in its shell."""
    cmd = _applescript_string(command)
    return "\n".join(
        [
            'tell application "Terminal"',
            "    activate",
            f"    do script {cmd}",
            "end tell",
        ]
    )


def pick_app(preference: str, *, iterm_installed: bool) -> str:
    """``iterm`` or ``terminal``. ``auto`` and ``iterm`` use iTerm2 when it
    is installed and fall back to Terminal, which every Mac has."""
    if preference not in TERMINAL_APPS:
        raise OpenError(f"unknown terminal app {preference!r} (use one of {', '.join(TERMINAL_APPS)})")
    if preference == "terminal":
        return "terminal"
    return "iterm" if iterm_installed else "terminal"


def open_tab(
    command: str,
    app: str,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> None:
    """Run the AppleScript for ``app``. Raises OpenError with osascript's
    message when it fails, for example when macOS has not yet allowed the
    bridge to control the terminal app (Settings, Privacy and Security,
    Automation)."""
    script = iterm_script(command) if app == "iterm" else terminal_script(command)
    try:
        result = run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=OSASCRIPT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise OpenError(f"osascript failed: {err}") from err
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:300]
        raise OpenError(f"osascript exited {result.returncode}: {detail}")


def resume_processes(
    session_id: str,
    *,
    exclude_parent: int,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[int]:
    """Pids of processes started with ``--resume <session_id>``, other than
    children of ``exclude_parent`` (the bridge's own phone turns).

    Claude Code writes its ``sessions/<pid>.json`` record only after its
    startup questions, such as "trust this folder", which it asks in the
    home folder every time. A tab opened a moment ago that still waits on
    that question has no record yet, so without this check a second tap
    opened a second tab (2026-11-05). Errors fail open (an empty list)."""
    try:
        out = run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    pids: list[int] = []
    for line in (out.stdout or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        pid, ppid, args = int(parts[0]), int(parts[1]), parts[2].split()
        if ppid == exclude_parent:
            continue
        for flag, value in zip(args, args[1:]):
            if flag in ("--resume", "-r") and value == session_id:
                pids.append(pid)
                break
    return pids


def validate_config(terminal_app: str, new_session_cwd: Path) -> None:
    """Boot check: an unknown ANOTHER_BRIDGE_TERMINAL_APP or a missing
    ANOTHER_BRIDGE_NEW_SESSION_CWD stops the server instead of failing on
    the first tap from the phone."""
    if terminal_app not in TERMINAL_APPS:
        raise OpenError(
            f"ANOTHER_BRIDGE_TERMINAL_APP={terminal_app!r} is not one of {', '.join(TERMINAL_APPS)}"
        )
    if not new_session_cwd.is_dir():
        raise OpenError(f"ANOTHER_BRIDGE_NEW_SESSION_CWD={str(new_session_cwd)!r} is not a folder")


# Ticket 30: stop a session working in a Mac tab by pressing Esc in it,
# the same key that stops Claude at the keyboard. The tab is found by its
# terminal device (iTerm2 knows each session's tty). Tested 2026-11-05 on
# a throwaway tab: the Esc reached that tab only.
_TTY = re.compile(r"^/dev/ttys\d{1,4}$")


def tty_of(pid: int, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """The terminal device of a process, like /dev/ttys004, or None."""
    try:
        out = run(["ps", "-o", "tty=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    name = (out or "").strip()
    tty = f"/dev/{name}" if name and not name.startswith("/") else name
    return tty if _TTY.match(tty or "") else None


def iterm_escape_script(tty: str) -> str:
    """Press Esc in the iTerm2 session on ``tty``; prints sent or missing."""
    if not _TTY.match(tty):
        raise OpenError(f"not a terminal device: {tty!r}")
    return "\n".join(
        [
            'tell application "iTerm"',
            "    repeat with aWindow in windows",
            "        repeat with aTab in tabs of aWindow",
            "            repeat with aSession in sessions of aTab",
            f'                if tty of aSession is "{tty}" then',
            "                    tell aSession to write text (character id 27) newline no",
            '                    return "sent"',
            "                end if",
            "            end repeat",
            "        end repeat",
            "    end repeat",
            '    return "missing"',
            "end tell",
        ]
    )


def press_escape(tty: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> bool:
    """True when an iTerm2 session on ``tty`` got the Esc, False when no
    iTerm2 session has that tty (a Terminal window, say). OpenError when
    osascript fails."""
    script = iterm_escape_script(tty)
    try:
        result = run(["osascript", "-e", script], capture_output=True, text=True, timeout=OSASCRIPT_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as err:
        raise OpenError(f"osascript failed: {err}") from err
    if result.returncode != 0:
        raise OpenError(f"osascript exited {result.returncode}: {(result.stderr or '').strip()[:300]}")
    return (result.stdout or "").strip() == "sent"


# Ticket 40 (Synced mode): type a phone message into the session's own
# iTerm2 tab. Tested 2026-12-28 on throwaway tabs. Two traps found there:
# iTerm2 names tabs by position, so when another tab closes while text is
# being typed, a loop variable points at the NEXT tab. Every piece is
# therefore written to the session by its unique id, and looked up again
# by tty when that fails. And a big piece (or a bracketed paste) reaches
# Claude wrapped as "pasted content", so text goes in small pieces.
_FIND_SESSION = """on find(theTTY)
    tell application "iTerm"
        repeat with aWindow in windows
            set n to 0
            repeat with aTab in tabs of aWindow
                set n to n + 1
                repeat with aSession in sessions of aTab
                    try
                        if tty of aSession is theTTY then return {id of aWindow, n, unique id of aSession}
                    end try
                end repeat
            end repeat
        end repeat
    end tell
    return missing value
end find

on locate(theTTY, w, n, u)
    if u is not "" then
        try
            set w to w as integer
            set n to n as integer
            tell application "iTerm" to if tty of session id u of tab n of window id w is theTTY then return {w, n, u}
        end try
    end if
    return find(theTTY)
end locate
"""

TYPE_SCRIPT = _FIND_SESSION + """on run argv
    set f to my locate(item 1 of argv, item 2 of argv, item 3 of argv, item 4 of argv)
    if f is missing value then return "missing"
    repeat with i from 6 to (count of argv)
        if i is (count of argv) then delay ((item 5 of argv) as integer) / 1000
        set done to false
        repeat 4 times
            try
                tell application "iTerm" to tell session id (item 3 of f) of tab (item 2 of f) of window id (item 1 of f) to write text (item i of argv) newline no
                set done to true
                exit repeat
            on error
                delay 0.1
                set f to my find(item 1 of argv)
                if f is missing value then return "gone"
            end try
        end repeat
        if not done then return "failed"
        delay 0.02
    end repeat
    return "sent " & (item 1 of f) & " " & (item 2 of f) & " " & (item 3 of f)
end run
"""

SCREEN_SCRIPT = _FIND_SESSION + """on run argv
    set f to my locate(item 1 of argv, item 2 of argv, item 3 of argv, item 4 of argv)
    if f is missing value then return "missing"
    tell application "iTerm" to tell session id (item 3 of f) of tab (item 2 of f) of window id (item 1 of f) to return "screen " & (item 1 of f) & " " & (item 2 of f) & " " & (item 3 of f) & linefeed & contents
end run
"""


def _osascript(script: str, args: list[str], timeout: float, run: Callable[..., subprocess.CompletedProcess]) -> str:
    # Over stdin with the values as arguments, so no text is ever quoted
    # into AppleScript source.
    try:
        result = run(["osascript", "-", *args], input=script, capture_output=True, text=True, timeout=timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        raise OpenError(f"osascript failed: {err}") from err
    if result.returncode != 0:
        raise OpenError(f"osascript exited {result.returncode}: {(result.stderr or '').strip()[-300:]}")
    return result.stdout or ""


# Where each tab was last time. Looking through every tab takes 0.2 s; one
# question tells if it is still there.
_places: dict[str, list[str]] = {}


def _place(tty: str) -> list[str]:
    return _places.get(tty) or ["", "", ""]


def _remember(tty: str, head: str) -> str:
    """Keep the place from an answer like "sent 12 3 <id>"; its first word."""
    word, *place = head.split() or [""]
    if len(place) == 3:
        _places[tty] = place
    else:
        _places.pop(tty, None)
    return word


def type_pieces(
    tty: str, pieces: list[str], run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    *, last_after: float = 0,
) -> bool:
    """Type ``pieces`` in order into the iTerm2 session on ``tty``, the last
    one ``last_after`` seconds after the others (an Enter; a call of its own
    takes a quarter of a second more). False
    when no iTerm2 session has that tty (nothing was typed). OpenError when
    it stopped partway: part of the text may be in the tab."""
    if not _TTY.match(tty):
        raise OpenError(f"not a terminal device: {tty!r}")
    out = _osascript(
        TYPE_SCRIPT, [tty, *_place(tty), str(round(last_after * 1000)), *pieces],
        OSASCRIPT_TIMEOUT_SECONDS + last_after + 0.1 * len(pieces), run,
    ).strip()
    word = _remember(tty, out)
    if word == "missing":
        return False
    if word != "sent":
        raise OpenError(f"typing stopped partway: {out[:60]}")
    return True


def read_screen(tty: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> str | None:
    """The text on the iTerm2 session's screen, or None when no iTerm2
    session has that tty. A tab in the background redraws about once a
    second, so this can be 1 to 3 seconds old."""
    if not _TTY.match(tty):
        raise OpenError(f"not a terminal device: {tty!r}")
    out = _osascript(SCREEN_SCRIPT, [tty, *_place(tty)], OSASCRIPT_TIMEOUT_SECONDS, run)
    head, _, body = out.partition("\n")
    return body if _remember(tty, head) == "screen" else None
