"""Spec 059 Stage 0 (AC0a/AC0b) — the end-to-end baseline of TODAY's multi-lane behaviour.

JJ: *"I want to make sure we have a full end-to-end coverage of the current state
so that we can monitor regressions."* Every scenario here starts a REAL server on its own port and
scratch directory (`harness.Bridge`), drives it ONLY through the `command-bridge` CLI as an agent
does, and injects his speech through the server's real audio path — PCM frames over `/ws` into the
segmenter, the recognizer (scripted words, no model), the wake gate and lane routing — never by
writing the turn log. Clips are observed where he would hear them: on a connected page socket.

One fresh server per scenario, so no scenario's lanes, cursors or held clips can leak into the next.
Run on its own with `python -m pytest tests/e2e -q`; it is also part of `python -m pytest tests/`.

This suite must pass UNCHANGED after every later stage of spec 059 (AC0b). A call here never passes
a session beyond the harness's own, so it pins what a call without `--session` does today.
"""
from __future__ import annotations

import os
import time

import pytest

from .harness import Bridge, Page

QUIET_S = 1.5
"""How long a watch that must NOT wake is observed still blocking. Every watch that does wake in
this suite returns in well under a second, so this is three times the slowest expected wake."""


@pytest.fixture
def bridge(tmp_path):
    b = Bridge(str(tmp_path))
    b.start()
    for lane in ("codex", "vega"):
        out = b.cli("lane", "add", lane)
        assert out["_rc"] == 0, out
    yield b
    b.close()


@pytest.fixture
def page(bridge):
    p = Page(bridge)
    yield p
    p.close()


def _still_blocking(*watches) -> bool:
    time.sleep(QUIET_S)
    return not any(w.done() for w in watches)


# ------------------------------------------------------------------ lanes

def test_lanes_register_and_the_default_is_live(bridge):
    out = bridge.cli("lane", "list")

    assert out["lanes"] == ["claude", "codex", "vega"]
    assert out["lane"] == "claude"
    assert out["default_lane"] == "claude"


# ------------------------------------------------------------------ routing

def test_a_turn_reaches_only_the_live_lanes_watch(bridge, page):
    codex = bridge.cli_bg("watch", "--json", "--lane", "codex", "--since", "-1")
    bridge.wait_watching("codex")

    page.speak("hey claude what time is it")
    mine = bridge.cli("watch", "--json", "--lane", "claude", "--since", "-1")

    assert [t["text"] for t in mine["turns"]] == ["hey claude what time is it"]
    assert mine["reason"] == "turns"
    assert _still_blocking(codex), "codex's watch woke on a turn addressed to claude"

    # His next words name codex: the turn moves the conversation and reaches codex's watch alone.
    page.speak("hey codex run the tests")
    theirs = codex.result()
    assert [t["text"] for t in theirs["turns"]] == ["hey codex run the tests"]
    assert bridge.cli("lane", "list")["lane"] == "codex"


# ------------------------------------------------------------------ say: live, held, released

def test_say_on_the_live_lane_plays(bridge, page):
    out = bridge.cli("say", "--lane", "claude", "it is noon")

    # spec 061: `delivered`/`held_off_lane` appear only when not their default; `spoke` is the verdict
    assert out["spoke"] is True and "delivered" not in out and "held_off_lane" not in out, out
    assert page.wait_clip("it is noon")


def test_say_off_lane_is_held_raises_a_hand_and_plays_on_the_switch(bridge, page):
    out = bridge.cli("say", "--lane", "codex", "codex has news")

    assert out["spoke"] == "held" and out["held_off_lane"] is True and out["delivered"] is False, out
    assert bridge.cli("status", "--debug")["lane_waiting"] == {"codex": 1}
    time.sleep(0.5)
    assert "codex has news" not in page.clip_texts(), "a held clip reached his ear"

    bridge.cli("lane", "switch", "codex")

    assert page.wait_clip("codex has news")
    assert not bridge.cli("status", "--debug")["lane_waiting"].get("codex")


def test_an_intent_clip_is_superseded_by_the_next_clip_on_its_lane(bridge, page):
    first = bridge.cli("say", "--lane", "codex", "--intent", "about to run the tests")
    assert first["held_off_lane"] is True, first
    bridge.cli("say", "--lane", "codex", "the tests passed")

    assert bridge.cli("status", "--debug")["lane_waiting"] == {"codex": 1}
    bridge.cli("lane", "switch", "codex")

    assert page.wait_clip("the tests passed")
    assert "about to run the tests" not in page.clip_texts()


def test_say_is_refused_while_he_has_said_something_unread(bridge, page):
    page.speak("hey claude are you there")

    out = bridge.cli("say", "--lane", "claude", "hello")

    assert out["code"] == "unread_turns", out
    assert out["_rc"] != 0
    assert [t["text"] for t in out["unread"]] == ["hey claude are you there"]
    time.sleep(0.5)
    assert "hello" not in page.clip_texts()


# ------------------------------------------------------------------ brief

def test_a_brief_reaches_that_lanes_watch_context(bridge):
    out = bridge.cli("brief", "--lane", "vega", "the build is green")
    assert out["queued"] is True, out

    watch = bridge.cli("watch", "--json", "--lane", "vega", "--since", "-1", "--context")

    assert watch["reason"] == "context"
    assert [c["text"] for c in watch["context"]] == ["the build is green"]


# ------------------------------------------------------------------ lane switch wakes

def test_a_lane_switch_wakes_only_the_lanes_it_crossed(bridge):
    """Today's rule (`cli._lane_event_for`): the lane he moves TO wakes; a bystander lane never
    does; and the lane he silently LEAVES wakes only if it holds a reply — a pure listener stays
    asleep (2026-09-04, *"your watch just resolved when I moved away from you without saying
    anything"*) and catches the switch back to it instead."""
    claude = bridge.cli_bg("watch", "--json", "--lane", "claude", "--since", "-1")
    codex = bridge.cli_bg("watch", "--json", "--lane", "codex", "--since", "-1")
    vega = bridge.cli_bg("watch", "--json", "--lane", "vega", "--since", "-1")
    bridge.wait_watching("claude", "codex", "vega")

    bridge.cli("lane", "switch", "codex")

    entered = codex.result()
    assert (entered["reason"], entered["turns"]) == ("lane", []), entered
    assert entered["live_lane"] == "codex"
    assert _still_blocking(claude, vega), "a listener he left, or a bystander, woke"

    bridge.cli("lane", "switch", "claude")        # he comes back: claude is crossed and wakes

    back = claude.result()
    assert (back["reason"], back["live_lane"]) == ("lane", "claude"), back
    assert _still_blocking(vega), "a switch between claude and codex woke vega"

    bridge.cli("lane", "switch", "vega")
    assert vega.result()["reason"] == "lane"


# ------------------------------------------------------------------ graceful restart

def test_cursors_and_held_clips_survive_a_graceful_restart(bridge, page):
    page.speak("hey claude remember this")
    read = bridge.cli("watch", "--json", "--lane", "claude", "--since", "-1")
    cursor = read["cursor"]
    bridge.cli("say", "--lane", "codex", "held across the restart")
    before = bridge.cli("status", "--debug")
    assert before["lane_consumed"].get("claude") == cursor
    assert before["lane_waiting"] == {"codex": 1}

    stop = bridge.cli("stop", "--restart")
    assert stop["_rc"] == 0, stop
    bridge.wait_exit()
    page.close()
    bridge.start()
    after_page = Page(bridge)
    try:
        after = bridge.cli("status", "--debug")
        assert after["lanes"] == ["claude", "codex", "vega"]
        assert after["lane_consumed"].get("claude") == cursor
        assert after["lane_waiting"] == {"codex": 1}
        # The read cursor held: what he said before the restart does not block claude's next say.
        spoke = bridge.cli("say", "--lane", "claude", "still here")
        assert spoke.get("code") != "unread_turns", spoke
        assert spoke["spoke"] is True, spoke

        bridge.cli("lane", "switch", "codex")
        assert after_page.wait_clip("held across the restart")
    finally:
        after_page.close()


# ------------------------------------------------------------------ canvas

def test_a_frame_written_to_a_lane_folder_shows_for_that_lane_only(bridge):
    folder = bridge.cli("status", "--lane", "vega")["canvas"]["folder"]
    assert os.path.basename(folder.rstrip("/\\")) == "vega"
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "plan.md"), "w", encoding="utf-8") as fh:
        fh.write("# The plan\n\nShip the baseline first.\n")

    deadline = time.monotonic() + 10
    ids: list = []
    while time.monotonic() < deadline:
        lanes = bridge.cli("status", "--lane", "vega", "--debug")["canvas"]["lanes"]
        ids = [f["id"] for f in lanes.get("vega", [])]
        if "plan" in ids:
            break
        time.sleep(0.1)
    assert "plan" in ids, f"vega's frames: {ids}"
    codex = bridge.cli("status", "--lane", "codex", "--debug")["canvas"]["lanes"]
    assert "plan" not in [f["id"] for f in codex.get("codex", [])]


# ------------------------------------------------------------------ turns --lane

def test_turns_lane_returns_only_that_lanes_turns(bridge, page):
    page.speak("hey claude first thing")
    page.speak("hey codex second thing")

    claude = bridge.cli("turns", "--lane", "claude")
    codex = bridge.cli("turns", "--lane", "codex")

    assert [t["text"] for t in claude["turns"]] == ["hey claude first thing"]
    assert [t["text"] for t in codex["turns"]] == ["hey codex second thing"]
    # On a multi-lane session an unscoped read is refused rather than mixing lanes.
    unscoped = bridge.cli("turns")
    assert (unscoped["_rc"], unscoped["reason"], unscoped["turns"]) == (1, "no_lane", []), unscoped
