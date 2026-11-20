"""Each agent card shows how full its context window is.

JJ, 2026-10-16 (by voice from the car): *"something for our backlog in Command Bridge. I need to see in
each agent's context window."* View (1) of two (the second, which documents are in it, comes later).

USED is objective: the last main-chain assistant message's usage in the lane's own session log (input +
cache read + cache creation), so a compaction lowers it by itself. The LIMIT is not in the log (a 1M
session's model id reads the same as a 200k one), so it comes from the Claude Code status bar
(`490k/1000k`) read through herdr; with no status bar the card shows tokens only and never a guessed
percent (vela, 2026-11-13 12:11). The amber/red thresholds are settings JJ can move.
"""
import json
import os
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import config, context_fill, server

WEB = pathlib.Path(server.WEB_DIR)
INDEX = (WEB / "index.html").read_text(encoding="utf-8")
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


def _assistant(used_parts, side=False, ts="2026-11-13T17:00:00Z"):
    i, cr, cc = used_parts
    return json.dumps({"type": "assistant", "isSidechain": side, "timestamp": ts,
                       "message": {"model": "claude-opus-5-5", "usage": {
                           "input_tokens": i, "cache_read_input_tokens": cr,
                           "cache_creation_input_tokens": cc, "output_tokens": 900}}})


# ------------------------------------------------------------------------- USED, from the log

def test_used_is_the_last_main_chain_assistant_usage():
    lines = [_assistant((5, 100_000, 2_000)),
             json.dumps({"type": "user", "message": {"content": "hi"}}),
             _assistant((2, 486_092, 2_717), ts="2026-11-13T17:10:50Z"),
             _assistant((1, 9_000, 0), side=True),                 # a sub-agent's turn: not this window
             '{"type": "api-request-blob", "message": {"usage": {"input_tokens": 999999}}}',
             "not json"]
    got = context_fill.used_from_lines(lines)
    assert got == {"used": 488_811, "at": "2026-11-13T17:10:50Z", "model": "claude-opus-5-5"}


def test_a_compaction_lowers_it_by_itself():
    lines = [_assistant((2, 700_000, 0)), json.dumps({"type": "system", "subtype": "compact_boundary"}),
             _assistant((2, 40_000, 3_000))]
    assert context_fill.used_from_lines(lines)["used"] == 43_002


def _synthetic(text, ts="2026-11-13T17:20:00Z"):
    # What the harness logs when the API never answered: a stand-in assistant message, model "<synthetic>",
    # every usage field zero. mizar's real case: a session ending in "You've hit your weekly limit".
    return json.dumps({"type": "assistant", "isSidechain": False, "timestamp": ts, "message": {
        "model": "<synthetic>", "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                  "output_tokens": 0}}})


def test_a_synthetic_or_zero_line_never_resets_the_reading():
    # mizar FAIL on 83361ac: the card read 0%, green, exactly when the agent was stopped on its limit.
    lines = [_assistant((2, 701_000, 1_000), ts="2026-11-13T17:10:00Z"),
             _synthetic("You've hit your weekly limit · resets 7pm")]
    assert context_fill.used_from_lines(lines) == {"used": 702_002, "at": "2026-11-13T17:10:00Z",
                                                   "model": "claude-opus-5-5"}
    zero = json.loads(_assistant((0, 0, 0)))
    zero["message"]["model"] = "claude-opus-5-5"
    assert context_fill.used_from_lines([_assistant((1, 50_000, 0)), json.dumps(zero)])["used"] == 50_001
    assert context_fill.used_from_lines([_synthetic("Prompt is too long")]) is None


def test_the_limit_comes_from_the_status_bar_line_only():
    # mizar: never "the last NNk/NNNk anywhere in the tail" — agent output can carry the same shape.
    tail = ("  token budget was 120k/200k at the last step\n"
            "─────────── procyon ─\n❯\n"
            "  v2.1.323  Opus 5.5  medium  ▓▓▓▓▓░░░░░ 490k/1000k\n"
            "  ⏵⏵ bypass permissions on · 1 shell\n"
            "  and later output mentioning 64k/128k too\n")
    assert context_fill.parse_limit(tail) == 1_000_000
    assert context_fill.parse_limit("ran with 64k/128k context\n❯\n") is None   # no status bar line


def test_a_hidden_footer_keeps_the_last_limit(monkeypatch):
    # Live, 2026-11-13: while a tool runs the footer reads "Showing detailed transcript", no bar. The limit
    # only changes with the model, so the card keeps its percent instead of dropping to tokens only.
    context_fill._limit_cache.clear()
    clock = [1000.0]
    monkeypatch.setattr(context_fill.time, "monotonic", lambda: clock[0])
    screens = iter(["  Opus 5.5  medium  ▓▓░░ 300k/1000k", "  Showing detailed transcript · ctrl+o"])
    read = lambda pane: next(screens)   # noqa: E731
    assert context_fill._limit_for("wA:p9", read) == 1_000_000
    clock[0] += context_fill.LIMIT_TTL_S + 1
    assert context_fill._limit_for("wA:p9", read) == 1_000_000


def test_no_usage_is_no_reading():
    assert context_fill.used_from_lines(['{"type": "user"}']) is None
    assert context_fill.used_from_lines([]) is None


def test_the_log_is_read_from_its_tail(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text("\n".join(["x" * 5000] * 50 + [_assistant((1, 1000, 0))]) + "\n", encoding="utf-8")
    assert context_fill.read_used(str(p), tail_bytes=4096)["used"] == 1001
    assert context_fill.read_used(str(tmp_path / "missing.jsonl")) is None


# ------------------------------------------------------------------------- LIMIT, from the status bar

@pytest.mark.parametrize("bar,limit", [
    ("  v2.1.323  Opus 5.5  medium  ▓▓▓▓▓░░░░░ 490k/1000k", 1_000_000),
    ("  ... medium ... 615k/1.0M (61%)", 1_000_000),
    ("  Sonnet 5.5  high  ▓▓░░ 52k/200k", 200_000),
])
def test_the_limit_is_read_from_the_status_bar(bar, limit):
    assert context_fill.parse_limit("❯\n" + bar + "\n  ⏵⏵ bypass permissions on") == limit


def test_no_status_bar_is_no_limit():
    assert context_fill.parse_limit("just some output\n❯") is None
    assert context_fill.parse_limit(None) is None


# ------------------------------------------------------------------------- the reading and its level

def test_a_reading_with_a_limit_has_a_percent_and_a_level(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_CONTEXT_WARN_PCT", raising=False)
    monkeypatch.delenv("COMMAND_BRIDGE_CONTEXT_FULL_PCT", raising=False)
    assert context_fill.view(490_000, 1_000_000) == {"used": 490_000, "limit": 1_000_000, "pct": 49,
                                                      "level": "ok"}
    assert context_fill.view(810_000, 1_000_000)["level"] == "warn"
    assert context_fill.view(930_000, 1_000_000)["level"] == "full"


def test_no_limit_means_tokens_only_never_a_guessed_percent():
    assert context_fill.view(490_000, None) == {"used": 490_000}


def test_the_thresholds_are_settings_he_can_move(monkeypatch):
    keys = {s["key"] for s in config.SETTINGS}
    assert {"COMMAND_BRIDGE_CONTEXT_WARN_PCT", "COMMAND_BRIDGE_CONTEXT_FULL_PCT"} <= keys
    monkeypatch.setenv("COMMAND_BRIDGE_CONTEXT_WARN_PCT", "40")
    assert context_fill.view(490_000, 1_000_000)["level"] == "warn"


# ------------------------------------------------------------------------- per lane, on the activity push

def test_each_lane_gets_the_reading_from_its_freshest_log(tmp_path, monkeypatch):
    old, new = tmp_path / "old.jsonl", tmp_path / "new.jsonl"
    old.write_text(_assistant((1, 900_000, 0)) + "\n", encoding="utf-8")
    new.write_text(_assistant((1, 300_000, 0)) + "\n", encoding="utf-8")
    os.utime(old, (1_000, 1_000))
    reg = [{"lane": "vela", "harness": "claude-code", "log_path": str(old), "pane": "wA:p1"},
           {"lane": "vela", "harness": "claude-code", "log_path": str(new), "pane": "wA:p2"},
           {"lane": "codexy", "harness": "codex", "log_path": str(new), "pane": "wA:p3"}]
    bars = {"wA:p2": "▓▓ 300k/1000k"}
    got = context_fill.for_lanes(reg, lambda pane: bars.get(pane))
    assert got == {"vela": {"used": 300_001, "limit": 1_000_000, "pct": 30, "level": "ok"}}


# ------------------------------------------------------------------------- LIMIT, from the model id
# mizar's slot, 2026-11-13: every real pane runs the verbose transcript view, so there is no status-bar footer
# and no lane ever got a percent. The model id in the log, mapped to its window by a setting he owns, is the
# second source; the footer still wins when it shows, and neither gives tokens only (vela).

def _lane(tmp_path, name, model, used=300_000):
    p = tmp_path / f"{name}.jsonl"
    line = json.loads(_assistant((1, used, 0)))
    line["message"]["model"] = model
    p.write_text(json.dumps(line) + "\n", encoding="utf-8")
    return {"lane": name, "harness": "claude-code", "log_path": str(p), "pane": f"wA:{name}"}


def test_with_no_footer_the_model_id_gives_the_limit(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_CONTEXT_WINDOWS", raising=False)
    context_fill._limit_cache.clear()
    got = context_fill.for_lanes([_lane(tmp_path, "vela", "claude-opus-5-5")],
                                 lambda pane: "  Showing detailed transcript · ctrl+o to toggle")
    assert got["vela"]["limit"] == 1_000_000 and got["vela"]["pct"] == 30


def test_the_footer_wins_over_the_model_map(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_CONTEXT_WINDOWS", "claude-opus-5-5=1000000")
    context_fill._limit_cache.clear()
    got = context_fill.for_lanes([_lane(tmp_path, "vela", "claude-opus-5-5", used=100_000)],
                                 lambda pane: "  Opus 5.5  medium  ▓▓ 100k/200k")
    assert got["vela"]["limit"] == 200_000


def test_an_unmapped_model_is_tokens_only(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_CONTEXT_WINDOWS", raising=False)
    context_fill._limit_cache.clear()
    got = context_fill.for_lanes([_lane(tmp_path, "fable", "claude-fable-5-2")], lambda pane: None)
    assert got["fable"] == {"used": 300_001}


def test_the_model_windows_are_a_setting_he_owns(monkeypatch):
    assert "COMMAND_BRIDGE_CONTEXT_WINDOWS" in {s["key"] for s in config.SETTINGS}
    env = (pathlib.Path(config.__file__).parent.parent / ".env.example").read_text(encoding="utf-8")
    assert "COMMAND_BRIDGE_CONTEXT_WINDOWS=" in env
    monkeypatch.setenv("COMMAND_BRIDGE_CONTEXT_WINDOWS", "claude-x=200000, bad, claude-y=zero, claude-z=1.5M")
    assert config.context_windows() == {"claude-x": 200_000}, "bad entries are skipped, never guessed"
    monkeypatch.delenv("COMMAND_BRIDGE_CONTEXT_WINDOWS")
    assert config.context_windows() == {"claude-opus-5-5": 1_000_000}


def test_the_activity_push_carries_it(monkeypatch):
    from command_bridge import fleet
    monkeypatch.setattr(fleet, "cached_board", lambda wait=False: {
        "server_epoch": 1.0, "lanes": [{"lane": "vela", "activity": {"last_activity_epoch": 1}}]})
    monkeypatch.setattr(fleet, "retain_since", lambda *a, **k: 0.0)
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    monkeypatch.setattr(server, "_lane_context", lambda: {"vela": {"used": 5, "limit": 10, "pct": 50,
                                                                  "level": "ok"}})
    out = server._fleet_activity("main")
    assert out["lanes"]["vela"]["context"] == {"used": 5, "limit": 10, "pct": 50, "level": "ok"}


# ------------------------------------------------------------------------- the card

def _block(src, marker):
    start = src.index(marker)
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@needs_node
def test_the_card_text_is_a_percent_or_tokens():
    js = _block(INDEX, "function contextView(") + "\nconsole.log(JSON.stringify(["
    js += "contextView({used: 490000, limit: 1000000, pct: 49, level: 'ok'}),"
    js += "contextView({used: 489000}), contextView(null), contextView({used: 1200})]));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out[0] == {"text": "49%", "pct": 49, "level": "ok", "title": "context 490k of 1000k (49%)"}
    assert out[1] == {"text": "489k", "pct": None, "level": "ok", "title": "context 489k used (limit unknown)"}
    assert out[2] is None
    assert out[3]["text"] == "1k"


def test_the_card_paints_it():
    assert "contextView(" in INDEX and "ctxbar" in INDEX
    painter = INDEX[INDEX.index('nm.className = "nm";'):]
    assert "paintContext(" in painter[:3000]


# A fake DOM just big enough for the painter: what it appends, where, with which class and level.
_FAKE_DOM = """
const mk = (tag) => ({tag, className: "", dataset: {}, title: "", textContent: "", kids: [],
  style: {vars: {}, setProperty(k, v) { this.vars[k] = v; }}, append(...k) { this.kids.push(...k); }});
const document = {createElement: mk};
const dump = (el) => ({cls: el.className, text: el.textContent, level: el.dataset.level || null,
  title: el.title, ctx: el.style.vars ? el.style.vars["--ctx"] || null : null});
"""


@needs_node
def test_paint_context_draws_the_bar_and_puts_the_number_only_in_the_hover():
    """JJ 15:39:49, 2026-11-13: "I don't like the percentage, I just like the bars." The bar along the card's
    bottom edge stays; no figure is written on the card; the reading is the card's hover title."""
    js = _FAKE_DOM + _block(INDEX, "function contextView(") + "\n" + _block(INDEX, "function paintContext(")
    js += """
const card = mk("button");
card.title = "vela · working";
const got = paintContext(card, {used: 655566, limit: 1000000, pct: 66, level: "warn"});
const bare = mk("button");
const none = paintContext(bare, undefined);
const tcard = mk("button");
paintContext(tcard, {used: 508883});
console.log(JSON.stringify({card: card.kids.map(dump), title: card.title, got: got && got.title,
  none, bare: bare.kids.length, bareTitle: bare.title, tok: tcard.kids.length, tokTitle: tcard.title}));
"""
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out["card"] == [{"cls": "ctxbar", "text": "", "level": "warn", "title": "", "ctx": "66%"}], \
        "the bar and nothing else: no figure on the card"
    assert out["title"] == "vela · working · context 656k of 1000k (66%)", "the number is in the hover"
    assert out["got"] == "context 656k of 1000k (66%)"
    assert out["none"] is None and out["bare"] == 0 and out["bareTitle"] == "", "no reading: nothing"
    assert out["tok"] == 0 and out["tokTitle"] == "context 509k used (limit unknown)", \
        "tokens only: no bar, the reading in the hover"


def test_no_card_writes_the_figure():
    """No context text node in either painter, and no style left for one."""
    assert "ctxtxt" not in INDEX
    for painter in (_block(INDEX, "if (isWorker(row.name)) {"),
                    INDEX[INDEX.index('nm.className = "nm";'):][:3000]):
        assert "ctx.text" not in painter and "wctx.text" not in painter


def test_a_worker_card_shows_it_too():
    """JJ 15:15:07, 2026-11-13, on the live page in liaison mode: "why is it not there for the rest of
    agents?" Every lane but magnus draws as a worker chip (spec 038), and the chip's branch returned before
    the context was painted. magnus 15:15:12: "fix so every agent's card shows it". Mutation: drop the call
    from the worker branch and this goes red."""
    worker = _block(INDEX, "if (isWorker(row.name)) {")
    assert "return b;" in worker, "the marker must be the worker branch of the card painter"
    assert "paintContext(b, " in worker
