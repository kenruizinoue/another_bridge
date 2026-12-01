"""Ticket 35: the incremental transcript reader.

A transcript only grows at its end, so ``TrackedTranscript`` feeds its fold
only the lines added since the last refresh, and starts over when the file
is replaced, shrinks or changes before its stopping point. Long base64
values (screenshots) are cut out of a line before it is decoded.
"""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

from services.transcript_reader import (
    BIG_LINE_BYTES,
    TrackedTranscript,
    complete_lines,
    parse_line,
    strip_base64,
)


def _compact(event: dict) -> bytes:
    """One line the way Claude Code writes it: compact JSON."""
    return json.dumps(event, separators=(",", ":")).encode() + b"\n"


def _screenshot_event(size: int = BIG_LINE_BYTES * 2) -> dict:
    payload = "A" * size
    return {
        "type": "user",
        "timestamp": "2026-11-29T10:00:00Z",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [{"type": "image", "source": {"type": "base64", "data": payload}}],
                }
            ],
        },
        "toolUseResult": {"type": "image", "file": {"base64": payload, "type": "image/png"}},
    }


class Recorder:
    """A fold that records what it was fed."""

    def __init__(self) -> None:
        self.events: list[dict] = []
        self.resets = 0

    def reset(self) -> None:
        self.events = []
        self.resets += 1

    def feed(self, event: dict) -> None:
        self.events.append(event)


def _ids(rec: Recorder) -> list:
    return [e.get("n") for e in rec.events]


# ── Cutting screenshots ──────────────────────────────────────────────


def test_a_short_line_is_left_alone() -> None:
    line = _compact({"type": "user", "data": "B" * 500})
    assert strip_base64(line) is line


def test_both_copies_of_a_screenshot_are_cut() -> None:
    line = _compact(_screenshot_event())
    slim = strip_base64(line)
    assert len(slim) < 1000
    event = json.loads(slim)
    assert event["message"]["content"][0]["content"][0]["source"]["data"] == ""
    assert event["toolUseResult"]["file"]["base64"] == ""
    assert event["toolUseResult"]["file"]["type"] == "image/png"
    assert event["timestamp"] == "2026-11-29T10:00:00Z"


def test_short_values_on_a_big_line_are_kept() -> None:
    event = _screenshot_event()
    event["toolUseResult"]["file"]["base64"] = "short"
    event["note"] = {"data": "keep me"}
    parsed = json.loads(strip_base64(_compact(event)))
    assert parsed["toolUseResult"]["file"]["base64"] == "short"
    assert parsed["note"]["data"] == "keep me"
    assert parsed["message"]["content"][0]["content"][0]["source"]["data"] == ""


def test_a_long_value_with_an_escaped_quote_is_decoded_whole() -> None:
    # Not base64: cutting at the escaped quote breaks the JSON, so the
    # untouched line is decoded instead and nothing is lost.
    text = ("x" * BIG_LINE_BYTES) + '"quoted"' + "tail"
    event = parse_line(_compact({"type": "user", "data": text}))
    assert event is not None and event["data"] == text


def test_blank_and_broken_lines_give_nothing() -> None:
    assert parse_line(b"\n") is None
    assert parse_line(b'{"type": "user"') is None
    assert parse_line(b"[1, 2]\n") is None


# ── Whole lines only ─────────────────────────────────────────────────


def test_lines_across_small_reads_come_out_whole() -> None:
    data = b"one\n" + b"two" * 20 + b"\nthree\npartial"
    lines = list(complete_lines(io.BytesIO(data), chunk_bytes=5))
    assert lines == [b"one\n", b"two" * 20 + b"\n", b"three\n"]


# ── Tracking a file ──────────────────────────────────────────────────


def _append(path: Path, *events: dict) -> None:
    with path.open("ab") as fh:
        for e in events:
            fh.write(_compact(e))


def test_only_new_lines_are_fed(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1}, {"n": 2})
    tracked = TrackedTranscript(Recorder())
    assert tracked.refresh(path) is not None
    assert _ids(tracked.fold) == [1, 2]

    _append(path, {"n": 3})
    tracked.refresh(path)
    assert _ids(tracked.fold) == [1, 2, 3]
    assert tracked.fold.resets == 0  # never started over


def test_an_unchanged_file_is_not_read_again(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    opened = []
    real_open = Path.open
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: opened.append(self) or real_open(self, *a, **k))
    tracked.refresh(path)
    assert opened == []


def test_a_torn_last_line_waits_until_it_is_whole(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1})
    whole = _compact({"n": 2})
    with path.open("ab") as fh:
        fh.write(whole[:5])
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)
    assert _ids(tracked.fold) == [1]

    with path.open("ab") as fh:
        fh.write(whole[5:])
    tracked.refresh(path)
    assert _ids(tracked.fold) == [1, 2]


def test_a_shorter_file_is_read_from_the_top(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1}, {"n": 2}, {"n": 3})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    path.write_bytes(_compact({"n": 9}))
    tracked.refresh(path)
    assert _ids(tracked.fold) == [9]


def test_a_rewrite_before_the_stopping_point_starts_over(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1}, {"n": 2})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    # Same length, different bytes, then one more line: the bytes before
    # where the reader stopped changed, so it must not just read the end.
    path.write_bytes(_compact({"n": 7}) + _compact({"n": 8}) + _compact({"n": 3}))
    tracked.refresh(path)
    assert _ids(tracked.fold) == [7, 8, 3]


def test_a_replaced_file_starts_over(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    other = tmp_path / "new.jsonl"
    _append(other, {"n": 1}, {"n": 2})
    os.replace(other, path)
    tracked.refresh(path)
    assert _ids(tracked.fold) == [1, 2]


def test_the_in_place_resume_mark_does_not_duplicate(tmp_path: Path) -> None:
    # Ticket 33 rewrites the first line's entrypoint in place, same length.
    path = tmp_path / "s.jsonl"
    path.write_bytes(
        b'{"n":1,"entrypoint":"sdk-cli","pad":"' + b"p" * 100 + b'"}\n' + _compact({"n": 2})
    )
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    data = path.read_bytes().replace(b'"entrypoint":"sdk-cli"', b'"entrypoint":"cli"    ', 1)
    with path.open("r+b") as fh:
        fh.write(data)
    _append(path, {"n": 3})
    tracked.refresh(path)
    assert _ids(tracked.fold) == [1, 2, 3]


def test_a_deleted_file_empties_the_fold(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, {"n": 1})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)

    path.unlink()
    assert tracked.refresh(path) is None
    assert tracked.fold.events == []


def test_a_screenshot_line_is_fed_without_its_image(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    _append(path, _screenshot_event(), {"n": 2})
    tracked = TrackedTranscript(Recorder())
    tracked.refresh(path)
    first = tracked.fold.events[0]
    assert first["toolUseResult"]["file"]["base64"] == ""
    assert first["message"]["content"][0]["type"] == "tool_result"
    assert _ids(tracked.fold)[1] == 2
