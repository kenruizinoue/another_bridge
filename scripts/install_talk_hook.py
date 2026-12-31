#!/usr/bin/env python3
"""Add the talk mode hook (scripts/talk_lines.sh) to ~/.claude/settings.json,
or take it out with --remove. Everything else in the file stays as it is.
Safe to run twice."""

import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "talk_lines.sh"
EVENT = "MessageDisplay"


def changed(settings: dict, remove: bool = False) -> dict:
    hooks = dict(settings.get("hooks") or {})
    kept = [
        entry for entry in hooks.get(EVENT, [])
        if not any("talk_lines.sh" in str(h.get("command", "")) for h in entry.get("hooks", []))
    ]
    if not remove:
        path = shlex.quote(str(SCRIPT))
        # A moved repo must not show an error on every reply.
        command = f"[ ! -x {path} ] || {path}"
        kept.append({"hooks": [{"type": "command", "command": command, "timeout": 2}]})
    if kept:
        hooks[EVENT] = kept
    else:
        hooks.pop(EVENT, None)
    return {**settings, "hooks": hooks}


def main() -> None:
    path = Path.home() / ".claude" / "settings.json"
    path = path.resolve()  # a link stays a link
    old = json.loads(path.read_text()) if path.exists() else {}
    new = changed(old, "--remove" in sys.argv)
    if new == old:
        print("nothing to change")
        return
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".settings")
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(new, indent=2, ensure_ascii=False) + "\n")
    os.chmod(name, path.stat().st_mode & 0o777 if path.exists() else 0o600)
    os.replace(name, path)
    print("removed" if "--remove" in sys.argv else "added")


if __name__ == "__main__":
    main()
