"""Spec 059 Stage 1 (AC1e, AC1-AC4, FR10) — several sessions in one server, driven only by the CLI.

The Stage 0 harness, with the server started on the DEFAULT session (`main`) so that a call with no
`--session` is the agent that was never told about another session. One flow, in the order JJ would
live it: name a demo session and switch to it, speak while it is active, have a main agent speak
while he is away, switch back, then watch the switch wake exactly the two sessions it crosses.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from command_bridge import config

from . import harness
from .harness import Bridge, Page, pcm_utterance

QUIET_S = 1.5
MAIN = config.DEFAULT_SESSION


def _cli(bridge: Bridge, *args: str) -> dict:
    """The CLI exactly as typed — NO `--session` unless the call passes one."""
    out = subprocess.run([sys.executable, "-m", "command_bridge", *args], cwd=bridge.root,
                         env=bridge.env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    return harness._parse(out.stdout, out.stderr, out.returncode)


def _cli_bg(bridge: Bridge, *args: str) -> harness.Background:
    bg = harness.Background(subprocess.Popen(
        [sys.executable, "-m", "command_bridge", *args], cwd=bridge.root, env=bridge.env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8"))
    bridge.background.append(bg)
    return bg


def _turns(bridge: Bridge, session: str) -> list[dict]:
    path = os.path.join(bridge.dir, f"{session}.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(ln) for ln in fh if ln.strip()]


def _speak_into(page: Page, bridge: Bridge, text: str, session: str, timeout: float = 15) -> dict:
    """He speaks; return the turn once it lands in `session`'s log (whichever session that is)."""
    before = len(_turns(bridge, session))
    bridge.script(text)
    pcm = pcm_utterance()

    async def send() -> None:
        step = harness.SR // 10 * 2
        for i in range(0, len(pcm), step):
            await page._ws.send_bytes(pcm[i:i + step])

    page._call(send())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = _turns(bridge, session)
        if len(got) > before:
            return got[-1]
        time.sleep(0.05)
    raise AssertionError(f"no turn for {text!r} landed in {session}.jsonl")


def _watching(bridge: Bridge, session: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _cli(bridge, "status", "--session", session, "--debug").get("watch_open"):
            return
        time.sleep(0.1)
    raise AssertionError(f"no watch opened on {session}")


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "SESSION", MAIN)       # serve on the default session
    b = Bridge(str(tmp_path))
    b.start()
    yield b
    b.close()


@pytest.fixture
def page(bridge):
    p = Page(bridge)
    yield p
    p.close()


def test_sessions_side_by_side_through_the_cli(bridge, page):
    pid = bridge.proc.pid

    # AC1 — name a session, switch to it, list both; the same process throughout.
    made = _cli(bridge, "session", "tinkerers", "--purpose", "AI Tinkerers demo")
    assert made["_rc"] == 0, made
    listed = _cli(bridge, "session")
    by_name = {s["name"]: s for s in listed["sessions"]}
    assert set(by_name) == {MAIN, "tinkerers"}
    assert by_name["tinkerers"]["purpose"] == "AI Tinkerers demo"
    assert listed["active"] == "tinkerers" and by_name["tinkerers"]["active"] is True
    assert listed["default"] == MAIN
    assert bridge.proc.poll() is None and bridge.proc.pid == pid
    # Both runtime files name ONE server process (the venv launcher's pid is not the server's on
    # Windows, so the comparison is file to file).
    rts = {}
    for s in (MAIN, "tinkerers"):
        with open(os.path.join(bridge.dir, f"{s}.server.json"), encoding="utf-8") as fh:
            rts[s] = json.load(fh)
    assert rts["tinkerers"]["pid"] == rts[MAIN]["pid"]
    assert rts["tinkerers"]["port"] == bridge.port and rts["tinkerers"]["session"] == "tinkerers"
    assert listed["session"] == MAIN                     # FR10: the session the call went through

    # AC2 — he speaks while tinkerers is active: the turn is tinkerers', and a flagless watch on
    # main never sees it.
    turn = _speak_into(page, bridge, "hey claude this is the demo", "tinkerers")
    assert turn["text"] == "hey claude this is the demo"
    assert [t["text"] for t in _turns(bridge, MAIN)] == []
    main_watch = _cli(bridge, "watch", "--json", "--since", "-1", "--reply")
    assert main_watch["turns"] == [] and main_watch["session"] == MAIN, main_watch

    # AC3 — a main agent speaks with no flag while he is in tinkerers: held, hand up on main,
    # nothing reaches the page; it plays once he is back on main.
    clips_before = len(page.clip_texts())
    said = _cli(bridge, "say", "The site check passed.")
    assert said["_rc"] == 0, said
    assert said["spoke"] == "held" and said["held_off_lane"] is True and said["delivered"] is False, said
    assert said["session"] == MAIN and said.get("session_active") is False, said
    assert _cli(bridge, "status", "--debug")["lane_waiting"] == {"claude": 1}
    time.sleep(0.5)
    assert len(page.clip_texts()) == clips_before, "a held clip reached the page"
    back = _cli(bridge, "session", MAIN)
    assert back["active"] == MAIN, back
    assert page.wait_clip("The site check passed."), page.clip_texts()

    # AC4 — a switch wakes the watch on the session he LEFT and the one he ENTERED, with the new
    # active session and its purpose; a third session's watch keeps waiting; no cursor moves.
    _cli(bridge, "session", "third", "--purpose", "elsewhere")
    _cli(bridge, "session", MAIN)
    main_since = _cli(bridge, "status")["last_turn_id"]
    tink_since = _cli(bridge, "status", "--session", "tinkerers")["last_turn_id"]
    third_since = _cli(bridge, "status", "--session", "third")["last_turn_id"]
    w_main = _cli_bg(bridge, "watch", "--json", "--since", str(main_since))
    w_tink = _cli_bg(bridge, "watch", "--json", "--session", "tinkerers", "--since", str(tink_since))
    w_third = _cli_bg(bridge, "watch", "--json", "--session", "third", "--since", str(third_since))
    for s in (MAIN, "tinkerers", "third"):
        _watching(bridge, s)

    switched = _cli(bridge, "session", "tinkerers")
    assert switched["active"] == "tinkerers", switched

    # FR6 as JJ ruled it live: *"I think the watch should not resolve if I am moving
    # away or into a session that an agent is not on. Or at all, even."* A switch wakes NO watch.
    time.sleep(QUIET_S)
    for w, s in ((w_main, MAIN), (w_tink, "tinkerers"), (w_third, "third")):
        assert not w.done(), f"a watch on {s} woke on a session switch"
    assert _cli(bridge, "status")["last_turn_id"] == main_since
    # Where he is stays readable: `status` names the active session, and a watch result carries it.
    assert _cli(bridge, "status")["active_session"] == "tinkerers"
    # His words in the session he entered reach the watch there as turns.
    _speak_into(page, bridge, "hey claude welcome to the demo", "tinkerers")
    got = w_tink.result(timeout=20)
    assert got["reason"] == "turns", got
    # He is IN this watch's session, so neither `active` nor `session` is echoed (spec 061 FR7);
    # both appear only when his page shows a session other than the caller's (main_watch above).
    assert "active" not in got and "session" not in got, got
    assert _cli(bridge, "status", "--session", "third")["last_turn_id"] == third_since
