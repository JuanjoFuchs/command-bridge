"""His turn's second reading, shown on his page: a turn the bracket build made ("Oars [or: The doors] go under the bench.")
draws its "[or: ...]" as a marked aside in the transcript row, and so in his bubble, which is a copy of that row.
His ask: "the second transcription pass. When it gives you the edits, I would like to see them as well in the
bubbles or in the transcription view."

Every row without a second reading is drawn exactly as before: its text set whole, nothing parsed. The page parses
a bracket only on a row the server marked as made by the bracket build (a live turn carrying `readings`, a history
row carrying `bracketed`), so words he typed with a bracket in them stay plain text.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from command_bridge import config, server, store

WEB = pathlib.Path(server.__file__).parent / "web"
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


_FAKE_DOM = """
const mk = (tag) => ({tag, className: "", title: "", textContent: "", kids: [],
  append(...k) { this.kids.push(...k); }});
const document = {createElement: mk, createTextNode: (t) => ({node: "text", text: t})};
const dump = (el) => ({kids: el.kids.map((k) => k.node === "text" ? {text: k.text}
  : {cls: k.className, text: k.textContent, title: k.title}), text: el.textContent});
"""


def _node(js):
    return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


def _page_js():
    return _FAKE_DOM + _block(INDEX, "function bracketParts(") + "\n" + _block(INDEX, "function fillText(")


# ---- the parts ------------------------------------------------------------------------------------------------------

@needs_node
def test_a_bracketed_turn_splits_into_his_words_and_the_second_readings():
    out = _node(_block(INDEX, "function bracketParts(") + """
console.log(JSON.stringify([
  bracketParts("Oars [or: The doors] go under the bench."),
  bracketParts("Oars [or: The doors] go under the bench and the lid [or: lead] is loose"),
  bracketParts("we [or: we will] ship"),
  bracketParts("Tie the rope up [or: rope] round the post."),
  bracketParts("Ship it."),
]));""")
    assert out[0] == [{"text": "Oars "}, {"text": "[or: The doors]", "alt": "The doors"}, {"text": " go under the bench."}]
    assert [p.get("alt") for p in out[1]] == [None, "The doors", None, "lead", None]
    assert "".join(p["text"] for p in out[1]) == "Oars [or: The doors] go under the bench and the lid [or: lead] is loose", \
        "the parts put back together are the turn's text, word for word"
    assert out[2] == [{"text": "we "}, {"text": "[or: we will]", "alt": "we will"}, {"text": " ship"}]
    assert out[3][-1] == {"text": " round the post."}
    assert out[4] is None, "no bracket, no parts"


# ---- drawing them ---------------------------------------------------------------------------------------------------

@needs_node
def test_a_row_without_a_second_reading_is_set_whole_as_before():
    out = _node(_page_js() + """
const a = mk("span"); fillText(a, "Ship it.", false);
const b = mk("span"); fillText(b, "Ship it.", true);
const typed = mk("span"); fillText(typed, "use [or: this] as a label", false);
console.log(JSON.stringify([dump(a), dump(b), dump(typed)]));""")
    assert out[0] == {"kids": [], "text": "Ship it."}
    assert out[1] == {"kids": [], "text": "Ship it."}, "marked but no bracket in it: drawn as before"
    assert out[2] == {"kids": [], "text": "use [or: this] as a label"}, "a bracket he typed is plain text"


@needs_node
def test_a_bracketed_turn_draws_each_second_reading_as_a_marked_aside():
    out = _node(_page_js() + """
const t = mk("span"); fillText(t, "Oars [or: The doors] go under the bench and the lid [or: lead] is loose", true);
console.log(JSON.stringify(dump(t)));""")
    assert out["kids"] == [
        {"text": "Oars "},
        {"cls": "alt", "text": "[The doors]", "title": "the second pass heard: The doors"},
        {"text": " go under the bench and the lid "},
        {"cls": "alt", "text": "[lead]", "title": "the second pass heard: lead"},
        {"text": " is loose"},
    ], "his words as text, each second reading its own marked span, in order, nothing dropped"


@needs_node
def test_his_page_shows_the_second_reading_in_brackets_without_the_or_and_the_agent_keeps_it():
    """His ruling on the still: "Yes, drop it" (the "or:"). Only his page drops it, at draw time: the turn's text, which
    is what the agent receives and what is stored, still carries "[or: ...]", the shape he approved for the agent."""
    from command_bridge import brackets
    text, n = brackets.bracket("Oars go under the bench.", "The doors go under the bench.")
    assert text == "Oars [or: The doors] go under the bench." and n == 1, "the agent's text is unchanged"
    out = _node(_page_js() + """
const t = mk("span"); fillText(t, %s, true);
const plain = mk("span"); fillText(plain, "How deep is the pond?", true);
console.log(JSON.stringify([dump(t), dump(plain)]));""" % json.dumps(text))
    assert [k["text"] for k in out[0]["kids"]] == ["Oars ", "[The doors]", " go under the bench."]
    assert "or:" not in "".join(k["text"] for k in out[0]["kids"])
    assert out[1] == {"kids": [], "text": "How deep is the pond?"}, "a row with no reading is as before"


def test_the_aside_has_its_own_look():
    rule = re.search(r"\.row \.text \.alt\s*\{([^}]*)\}", INDEX)
    assert rule, "a CSS rule for the second reading inside a row's text (the bubble is a copy of the row)"
    # his ruling: the stronger grey, --dim (about 5:1 on the card in both themes; --faint was under 3:1)
    assert re.search(r"color:\s*var\(--dim\)", rule.group(1)), rule.group(1)


# ---- where the mark comes from --------------------------------------------------------------------------------------

def test_add_row_draws_its_text_through_fill_text_and_keeps_the_mark():
    add_row = _block(INDEX, "function addRow(")
    assert add_row.startswith("function addRow(tag, text, cls, id, lane, restoring, bracketed)")
    assert "fillText(t, text, bracketed)" in add_row
    assert "t.textContent = text" not in add_row, "one way to set the text"
    assert re.search(r"logRows\.push\(\{[^}]*bracketed", add_row), "a restored row keeps its mark"


def test_every_his_turn_caller_passes_the_mark():
    """The live turn (its `readings`), the history load and the older-rows load (the row's `bracketed`), and the
    saved-log restore (the saved `bracketed`)."""
    live = INDEX[INDEX.index('if (msg.type === "turn") {'):][:900]
    assert "!!msg.readings" in live
    history = _block(INDEX, "async function loadHistory(")
    assert "h.bracketed" in history
    older = INDEX[INDEX.index("BUILT APART, INSERTED ONCE"):][:1200]
    assert "h.bracketed" in older
    assert "addRow(r.tag, r.text, r.cls, r.id, r.lane, true, r.bracketed)" in _block(INDEX, "function restoreLog(")


def test_the_mock_feeds_a_turns_readings_so_a_still_shows_the_aside():
    """`?mock=brackets` (transcript) and `?mock=brackets_folded` (his bubbles) render with no server."""
    render = _block(INDEX, "function renderMock(")
    assert "readings: t.readings" in render and "if (s.collapsed) setCollapsed(true);" in render
    for name in ("brackets:", "brackets_folded:"):
        scenario = INDEX[INDEX.index("    " + name):][:900]
        assert "[or: " in scenario and "readings:" in scenario


def test_a_history_row_is_marked_only_when_its_turn_kept_two_readings(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "session_dir", lambda: str(tmp_path))
    store.append_turn("main", "Oars [or: The doors] go under the bench.", 0, 1, True,
                      readings={"preview": "Oars go under the bench.", "final": "The doors go under the bench."})
    store.append_turn("main", "Ship it.", 1, 2, True)
    rows = server.transcript_history("main")
    assert [r.get("bracketed") for r in rows] == [True, None], \
        "the bracketed turn is marked; a plain one has no new key, so its row is as before"
