"""Clips held while he was away play the moment he turns the orb on, already refreshed.

His ask: every queued clip plays as soon as he turns the orb on, and what he hears is fresh, prepared ahead of time.
The agent keeps a held clip fresh with `edit` (spoken again at once, so nothing renders at the orb), and turning the
orb on plays the live lane's held clips with no wait for him to speak. A clip from another lane stays a raised hand:
only the live lane speaks.

A real server on its own port and scratch directory (`harness.Bridge`), driven only through the CLI; clips are
observed where he would hear them, on the page's socket.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from .harness import SESSION, Bridge, Page

ORB_ON_BOUND_S = 2.0
"""How long after the orb comes on the refreshed clip must reach his page. The clip was synthesized at the edit, so
this is delivery alone; a clip rendered only at the orb would take the voice's whole synthesis time on top."""


def spoken(page: Page) -> list[str]:
    """The agents' clips the page got, in order. An earcon (`cue-…`, the chime that says a lane has a reply ready) is
    not a clip: it sounds on every lane, the orb off included, by design."""
    with page._lock:
        return [c.get("text", "") for c in page.clips if not str(c.get("id") or "").startswith("cue-")]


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


def test_turning_the_orb_on_plays_the_refreshed_held_clip_at_once(bridge, page):
    page.orb(False)
    held = bridge.cli("say", "--lane", "claude", "the draft from an hour ago")
    assert held.get("id"), held
    edited = bridge.cli("edit", "--lane", "claude", held["id"], "the fresh answer")
    assert edited.get("edited") == held["id"], edited
    other = bridge.cli("say", "--lane", "codex", "news from another lane")
    assert other.get("id"), other
    turns_before = bridge.turn_count()
    assert spoken(page) == [], "no agent clip plays while the orb is off"

    start = time.monotonic()
    page.orb(True)
    assert page.wait_clip("the fresh answer", timeout=ORB_ON_BOUND_S), \
        f"the refreshed clip did not reach his page within {ORB_ON_BOUND_S} s of the orb: {page.clip_texts()}"
    took = time.monotonic() - start

    assert bridge.turn_count() == turns_before, "he said nothing: the clip played on the orb alone"
    # Settled by the server, not by a sleep: the page's played receipt takes claude's clip off the hold, and codex's
    # stays a raised hand.
    deadline, waiting = time.monotonic() + 10, None
    while time.monotonic() < deadline:
        waiting = bridge.cli("status", "--debug")["lane_waiting"]
        if waiting == {"codex": 1}:
            break
        time.sleep(0.1)
    assert waiting == {"codex": 1}, waiting
    texts = spoken(page)
    assert not any("the draft from an hour ago" in t for t in texts), texts
    assert not any("news from another lane" in t for t in texts), "another lane's clip played on his live lane"

    # PREPARED AHEAD, judged by ORDER, not by speed: the test voice renders a short line well inside any bound, so a
    # server that synthesized only at the orb would pass a timer. The edit's new audio was made (clip_edited is stamped
    # once it is) before the orb came on, and nothing was synthesized between the orb and the clip going out.
    log = [json.loads(ln) for ln in open(os.path.join(bridge.dir, f"{SESSION}.timing.jsonl"), encoding="utf-8") if ln.strip()]
    edited = next(r["mono"] for r in log if r["stage"] == "clip_edited" and r.get("clip") == held["id"])
    orb = next(r["mono"] for r in log if r["stage"] == "channel" and r.get("open") is True and r["mono"] > edited)
    sent = next(r["mono"] for r in log if r["stage"] == "clip_sent" and r.get("id") == held["id"])
    # (the clip can go out in the same millisecond the orb comes on: the stamps are to the ms, so equal is in order)
    assert edited < orb <= sent, (edited, orb, sent)
    assert not [r for r in log if r["stage"] in ("synthesized", "synthesized_all") and orb <= r["mono"] <= sent], \
        "a clip was synthesized after the orb came on: it was not prepared ahead"
    print(f"orb on -> refreshed clip at the page: {took:.3f} s")
