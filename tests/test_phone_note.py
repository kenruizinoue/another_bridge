"""The bridge's note to Claude travels in the phone message, and only
Claude sees it."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from services import phone_note
from services.session_index import SessionIndex


def test_added_under_the_message_and_taken_out_again() -> None:
    sent = phone_note.add("run the tests\nplease", "Note one.\nNote two.")
    assert sent.startswith("run the tests\nplease\n\n<system-reminder>") and "Note two." in sent
    assert phone_note.strip(sent) == "run the tests\nplease"
    assert phone_note.strip(phone_note.add("", "n")) == ""


def test_a_slash_command_gets_no_note() -> None:
    assert phone_note.add("/compact", "n") == "/compact"


def test_other_text_is_left_alone() -> None:
    for text in ("hi", "what is <system-reminder>\nx\n</system-reminder>?"):
        assert phone_note.strip(text) == text


def _line(content) -> str:
    return json.dumps({
        "type": "user", "entrypoint": "sdk-cli", "timestamp": "2026-12-29T00:00:00Z", "uuid": "u", "cwd": "/w",
        "message": {"role": "user", "content": content},
    })


def test_the_chat_and_its_title_show_only_kens_words(tmp_path: Path) -> None:
    folder = tmp_path / "-w"
    folder.mkdir()
    (folder / "s1.jsonl").write_text("\n".join([
        _line([{"type": "text", "text": phone_note.add("fix the parser", "secret note")}]),
        _line(phone_note.add("and the tests", "secret note")),
    ]) + "\n")
    index = SessionIndex(tmp_path)
    card = index.get_card("s1")
    assert card and card["title"] == "fix the parser"
    page = index.get_messages("s1")
    assert "secret note" not in json.dumps(page, default=str)
    assert "and the tests" in json.dumps(page, default=str)


def test_the_mac_tab_catches_up_without_it(tmp_path: Path) -> None:
    script = Path(__file__).parent.parent / "scripts" / "terminal_catch_up.py"
    spec = importlib.util.spec_from_file_location("catch_up", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.PHONE_NOTE.sub("", phone_note.add("hi", "n")) == "hi"
