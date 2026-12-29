"""The bridge's own instructions to Claude, carried inside a phone message.

They used to go in ``--append-system-prompt``. Claude Code records a chat's
system prompt once and sends that record on every resume, ignoring the flag
until the chat is compacted (seen 2026-12-28 on 2.1.358), so chats that
already existed never got them: talk mode had no spoken answer. In the
message they always arrive. ``strip`` takes them out again wherever a
message is read back, so Ken only sees his own words.
"""

from __future__ import annotations

import re

OPEN = "<system-reminder>\n[another_bridge] "
SCOPE = "This note is about this message only, not later ones. "
CLOSE = "\n</system-reminder>"
_NOTE = re.compile(r"\s*" + re.escape(OPEN) + r".*?" + re.escape(CLOSE), re.S)


def add(message: str, note: str) -> str:
    """``message`` with the note under it. A slash command stays as it is:
    anything after it would become its argument."""
    if message.lstrip().startswith("/"):
        return message
    block = f"{OPEN}{SCOPE}{note}{CLOSE}"
    return f"{message}\n\n{block}" if message else block


def strip(text: str) -> str:
    return _NOTE.sub("", text) if OPEN in text else text
