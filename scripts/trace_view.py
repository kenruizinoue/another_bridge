#!/usr/bin/env python3
"""Print the timeline of the phone and the bridge (ticket 52).

    scripts/trace_view.py                    the last 10 minutes
    scripts/trace_view.py --last 2h --session 084d5567
    scripts/trace_view.py --turns            each spoken message, and where its time went
    scripts/trace_view.py --grep draft --all

Requests that only ask again and again are left out, unless they failed or
were slow; ``--all`` shows them. The phone's clock is set to the Mac's.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

DEFAULT = Path.home() / ".another_coder" / "trace"
_POLL = re.compile(r"/(messages|resume/status|live|talk|resume/attach)(\?|$)|^/(sessions|processes)(\?|$)")
_HIDE = {"t", "e", "s", "from", "run", "app", "skew", "n"}


def seconds(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", text)
    if not m:
        raise argparse.ArgumentTypeError("like 90s, 15m, 2h or 1d")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "": 60}[m.group(2)]


def read(folder: Path, since: float, until: float) -> list[dict]:
    out: list[dict] = []
    first, last = (datetime.fromtimestamp(t).strftime("%Y-%m-%d") for t in (since, until))
    for f in sorted(folder.glob("????-??-??.jsonl")):
        if not first <= f.stem <= max(last, first):
            continue
        with f.open(encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    out.append(json.loads(raw))
                except ValueError:
                    continue
    # The fastest batch of a run has the least travel time in its skew.
    skew: dict[str, float] = {}
    for e in out:
        if e.get("from") == "phone":
            skew[e["run"]] = min(skew.get(e["run"], 1e12), e["skew"])
    for e in out:
        if e.get("from") == "phone":
            e["t"] += skew[e["run"]]
    out = [e for e in out if since <= e["t"] <= until]
    out.sort(key=lambda e: e["t"])
    return out


def is_noise(e: dict) -> bool:
    if e["e"] != "http" or e.get("method") != "GET" or not _POLL.search(str(e.get("path"))):
        return False
    waits = re.search(r"/(live|talk|resume/attach)", str(e.get("path")))
    return e.get("status") == 200 and (bool(waits) or e.get("ms", 0) < 1500)


def show(events: list[dict]) -> None:
    before = None
    for e in events:
        at = datetime.fromtimestamp(e["t"]).strftime("%H:%M:%S.%f")[:-3]
        gap = "" if before is None else f"+{e['t'] - before:.2f}"
        before = e["t"]
        rest = "  ".join(
            f"{k}={json.dumps(v, ensure_ascii=False) if isinstance(v, (str, dict, list)) else v}"
            for k, v in e.items() if k not in _HIDE and v not in (None, "")
        )
        print(f"{at} {gap:>8}  {'PHONE ' if e['from'] == 'phone' else 'bridge'}  {str(e.get('s') or '')[:6]:6}  {e['e']:<20} {rest}")


def turns(events: list[dict]) -> list[dict]:
    """Each spoken message: when each step was, in seconds after his last word."""
    out = []
    word = 0.0
    for i, e in enumerate(events):
        if e["from"] == "phone" and e["e"] == "talk.words":
            word = e["t"]
        if e["from"] != "phone" or e["e"] != "talk.send":
            continue
        steps: dict[str, float] = {"sent": e["t"]}
        for x in events[i + 1 :]:
            if x["from"] == "phone" and x["e"] == "talk.send":
                break
            if x.get("s") and e.get("s") and x["s"] != e["s"]:
                continue
            name = {
                ("bridge", "queue.add"): "bridge", ("bridge", "synced.typing"): "typing",
                ("bridge", "synced.sent"): "in the tab", ("bridge", "talk.answer"): "answer",
                ("phone", "speech.sound"): "voice",
            }.get((x["from"], x["e"]))
            if name:
                steps.setdefault(name, x["t"])
        zero = word if word and e["t"] - word < 60 else e["t"]
        out.append({"at": zero, "text": e.get("text", ""), "steps": {k: round(t - zero, 1) for k, t in steps.items()}})
        word = 0.0
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--last", type=seconds, default=600.0, help="how far back (default 10m)")
    p.add_argument("--until", type=seconds, default=0.0, help="stop this long ago")
    p.add_argument("--session", default="", help="the start of a session id")
    p.add_argument("--grep", default="", help="only lines with this text")
    p.add_argument("--turns", action="store_true", help="only the spoken messages and their times")
    p.add_argument("--all", action="store_true", help="repeated requests too")
    p.add_argument("--dir", type=Path, default=DEFAULT)
    a = p.parse_args(argv)
    now = time.time()
    events = read(a.dir, now - a.last, now - a.until)
    if a.session:
        events = [e for e in events if not e.get("s") or str(e["s"]).startswith(a.session)]
    if a.turns:
        for t in turns(events):
            print(f"{datetime.fromtimestamp(t['at']):%H:%M:%S}  {str(t['text'])[:60]}")
            print("          " + "  ".join(f"{k} {v:.1f}s" for k, v in t["steps"].items()))
        return 0
    if not a.all:
        events = [e for e in events if not is_noise(e)]
    if a.grep:
        events = [e for e in events if a.grep.lower() in json.dumps(e, ensure_ascii=False).lower()]
    show(events)
    return 0


if __name__ == "__main__":
    sys.exit(main())
