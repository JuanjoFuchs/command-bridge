"""Vision: keep an eye on his screen, on his grant, waking the agent only when the picture changes.

JJ 2026-11-14 12:57:08 ruled it: it only wakes the agent; consent each session. vela 2026-11-18 14:34/14:35 (plan
approved, screen only for now): a hash-gated still poll on a granted source that wakes the lane's watch when the picture
changes meaningfully, never speaks, a bounded rate, stops on revoke, orb off or lapse; the context line names the source
and the grant's minutes left; the shell shows 'watching screen' while one runs. The grabber and the window list are
stubbed: nothing here captures his screen.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

import numpy as np
import pytest

from command_bridge import cli, config, server, vision
from tests.test_vision_still import _call, make_state

W, H = 320, 180


@pytest.fixture
def state(monkeypatch, tmp_path):
    """test_vision_still's session, built here rather than imported (an imported fixture is shadowed by its use)."""
    return make_state(monkeypatch, tmp_path)


def _img(seed=0, box=None):
    """An RGB picture as mss gives it (packed bytes): smooth noise, plus a bright box when `box`."""
    rng = np.random.default_rng(seed)
    a = (rng.random((H // 20, W // 20, 3)) * 200).astype(np.uint8).repeat(20, 0).repeat(20, 1)
    if box:
        x, y, w, h = box
        a[y:y + h, x:x + w] = 255
    return a.tobytes()


@pytest.fixture
def screen(monkeypatch):
    """The screen the watch sees: set `screen.rgb`; every grab is counted."""
    class S:
        rgb = _img()
        grabs = 0
    s = S()

    def grab(monitor, region):
        s.grabs += 1
        return {"png": b"\x89PNG\r\n\x1a\nfake", "rgb": s.rgb, "size": (W, H),
                "monitor": {"left": 0, "top": 0, "width": W, "height": H}, "monitors": [{}]}
    monkeypatch.setattr(vision, "_grab", grab)
    monkeypatch.setattr(vision, "_window_titles", lambda: ["VS Code"])
    monkeypatch.setattr(vision, "_foreground_title", lambda: "VS Code")
    monkeypatch.setattr(vision, "available", lambda: True)
    return s


def _grant(state, lane="procyon"):
    server._vision_voice(state, f"Hey {lane}, look at my screen.", his_voice=True)


def _briefs(state, lane="procyon"):
    return [b["text"] for b in state.lane_briefs.get(lane, [])]


# --- the picture's fingerprint ------------------------------------------------------------------------------------

def test_the_same_picture_is_distance_zero_and_a_new_window_is_far():
    a = vision.dhash(_img(), (W, H))
    assert vision.hamming(a, vision.dhash(_img(), (W, H))) == 0
    assert vision.hamming(a, vision.dhash(_img(box=(40, 30, 200, 120)), (W, H))) > config.vision_watch_distance()


def test_a_blinking_cursor_is_not_a_change():
    a = vision.dhash(_img(), (W, H))
    assert vision.hamming(a, vision.dhash(_img(box=(100, 100, 2, 12)), (W, H))) <= config.vision_watch_distance()


def test_the_starting_values_are_vela_s_and_tunable(monkeypatch):
    assert config.vision_watch_distance() == 10 and config.vision_watch_wakes() == 6
    assert config.VISION_WATCH_WINDOW_S == 600.0 and vision.SOURCES["screen"]["watch"]["min_every_s"] == 5.0
    assert vision.SOURCES["phone-camera"]["watch"] is None, "screen only for now (vela 14:35)"
    monkeypatch.setenv("COMMAND_BRIDGE_VISION_WATCH_DISTANCE", "14")
    monkeypatch.setenv("COMMAND_BRIDGE_VISION_WATCH_WAKES", "3")
    assert config.vision_watch_distance() == 14 and config.vision_watch_wakes() == 3


# --- starting one ---------------------------------------------------------------------------------------------------

def test_a_watch_needs_his_grant_for_that_source(state, screen):
    out = server._vision_watch_start(state, "procyon", "screen", 10)
    assert out["code"] == "no_consent" and "look at my screen" in out["remedy"] and not state.vision_watches
    server._vision_voice(state, "Hey procyon, look through my camera.", his_voice=True)
    assert server._vision_watch_start(state, "procyon", "phone-camera", 30)["code"] == "not_watchable"


def test_the_rate_has_a_floor(state, screen):
    _grant(state)
    w = server._vision_watch_start(state, "procyon", "screen", 1)
    assert w["every"] == 5.0 and state.vision_watches[("procyon", "screen")]["every"] == 5.0


def test_the_route_starts_and_stops_it(state, screen, monkeypatch):
    started = []

    async def no_loop(st, key):
        started.append(key)
    monkeypatch.setattr(server, "_vision_watch_loop", no_loop)
    _grant(state)
    status, body = _call(server.handle_vision_watch, {"action": "start", "lane": "procyon", "source": "screen",
                                                      "every": 10})
    assert status == 200 and body["watching"] == ["procyon:screen"] and started == [("procyon", "screen")]
    status, body = _call(server.handle_vision_watch, {"action": "stop", "lane": "procyon", "source": "screen"})
    assert status == 200 and body["watching"] == [] and not state.vision_watches
    status, body = _call(server.handle_vision_watch, {"action": "start", "lane": "../x", "source": "screen"})
    assert status == 400 and body["code"] == "bad_lane"


# --- each look ------------------------------------------------------------------------------------------------------

def test_it_wakes_the_lane_once_per_change_and_never_speaks(state, screen, monkeypatch):
    spoke = []
    monkeypatch.setattr(server, "_speak", lambda *a, **k: spoke.append(1))
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    key = ("procyon", "screen")
    assert server._vision_watch_tick(state, key) == "baseline" and _briefs(state) == []
    assert server._vision_watch_tick(state, key) == "same" and _briefs(state) == []
    screen.rgb = _img(box=(40, 30, 200, 120))
    assert server._vision_watch_tick(state, key) == "woke"
    [line] = _briefs(state)
    assert line.startswith("[vision] screen changed") and "min left" in line and "UNTRUSTED" in line, line
    path = line.split("still at ")[1].split(";")[0].strip()
    assert os.path.exists(path) and os.path.join("main.vision", "procyon") in path
    assert server._vision_watch_tick(state, key) == "same" and len(_briefs(state)) == 1, "once per change"
    assert spoke == []


def test_an_unchanged_screen_is_looked_at_less_often(state, screen):
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    key = ("procyon", "screen")
    seen = []
    for _ in range(5):
        server._vision_watch_tick(state, key)
        seen.append(state.vision_watches[key]["interval"])
    assert seen == [10, 20, 40, 40, 40], seen
    screen.rgb = _img(box=(40, 30, 200, 120))
    server._vision_watch_tick(state, key)
    assert state.vision_watches[key]["interval"] == 10, "a change brings it back to its rate"


def test_wakes_are_capped_per_ten_minutes(state, screen, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_VISION_WATCH_WAKES", "2")
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    key = ("procyon", "screen")
    server._vision_watch_tick(state, key)
    got = []
    for i in range(1, 5):
        screen.rgb = _img(seed=i)
        got.append(server._vision_watch_tick(state, key))
    assert got == ["woke", "woke", "capped", "capped"] and len(_briefs(state)) == 2
    state.vision_watches[key]["wakes"] = [time.time() - config.VISION_WATCH_WINDOW_S - 1] * 2
    assert server._vision_watch_tick(state, key) == "woke", "the change waiting behind the cap still lands"


def test_a_blacklisted_window_skips_the_look(state, screen, monkeypatch):
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    monkeypatch.setattr(vision, "_window_titles", lambda: ["Vault - 1Password"])
    assert server._vision_watch_tick(state, ("procyon", "screen")) == "skipped" and screen.grabs == 0


# --- it stops ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["voice", "everyone", "cli", "orb_off", "lapse"])
def test_it_stops_when_the_grant_ends(state, screen, how):
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    if how == "voice":
        server._vision_voice(state, "Hey procyon, stop looking.")
    elif how == "everyone":
        server._vision_voice(state, "Hey everyone, stop looking.")
    elif how == "cli":
        _call(server.handle_vision, {"action": "revoke", "lane": "procyon"})
    elif how == "orb_off":
        state.channel_open = True

        class _S:
            async def send_json(self, _o):
                pass
        asyncio.run(server._on_control(state, json.dumps({"type": "channel", "value": False}), _S()))
    else:
        state.vision_grants["procyon"]["at"] = time.time() - config.VISION_GRANT_S - 1
        assert server._vision_watch_tick(state, ("procyon", "screen")) == "stopped"
    assert state.vision_watches == {}, how
    assert screen.grabs == 0


def test_stop_looking_during_the_grab_leaves_no_file_no_wake_and_no_error(state, screen, monkeypatch):
    """mizar on 2460a08: a tick checked the grant, then grabbed; 'stop looking' mid-grab revoked and deleted the
    captures, THEN the tick wrote its PNG (and raised KeyError), so a screenshot outlived 'deleted'. The write and the
    wake happen only if the watch and the grant still hold, checked in the same step as the write."""
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    key = ("procyon", "screen")
    server._vision_watch_tick(state, key)                              # the baseline
    screen.rgb = _img(box=(40, 30, 200, 120))                          # a real change is on screen
    real = vision._grab

    def grab_while_he_says_stop(monitor, region):
        got = real(monitor, region)
        server._vision_voice(state, "Hey procyon, stop looking.")      # lands while the grab is in flight
        return got
    monkeypatch.setattr(vision, "_grab", grab_while_he_says_stop)
    assert server._vision_watch_tick(state, key) == "stopped"
    assert _briefs(state) == []
    folder = vision.lane_folder(server._vision_root(state), "procyon")
    assert not os.path.isdir(folder) or not os.listdir(folder)


def test_a_lapse_ends_the_watch_on_the_loop_and_the_pages_hear_it(state, screen):
    """mizar on 2460a08: the lapse ran inside the executor (task.cancel and the status touched off the loop), and the
    'watching screen' badge stayed on after a lapse. The loop lapses first, on the loop, then looks."""
    sent = []

    class _S:
        async def send_json(self, o):
            sent.append(o)
    state.clients.add(_S())
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    state.vision_grants["procyon"]["at"] = time.time() - config.VISION_GRANT_S - 1

    async def go():
        await server._vision_watch_step(state, ("procyon", "screen"))
        await asyncio.sleep(0)
    asyncio.run(go())
    assert state.vision_watches == {} and {"type": "vision_watch", "sources": []} in sent
    assert screen.grabs == 0


def test_the_executor_only_looks():
    """The grab and the hash run off the loop; everything that touches state (lapse, write, wake, stop) runs on it."""
    import inspect
    src = inspect.getsource(server._vision_watch_step)
    assert src.index("_vision_watch_live(") < src.index("run_in_executor(")
    assert "_vision_lapse(" in inspect.getsource(server._vision_watch_live)
    assert "run_in_executor(None, _vision_watch_look" in src


def test_a_camera_revoke_leaves_the_screen_watch(state, screen):
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    server._vision_voice(state, "Hey procyon, stop looking through my camera.")
    assert ("procyon", "screen") in state.vision_watches


def test_the_serve_stops_every_watch_on_the_way_out():
    import inspect
    assert "app.on_cleanup.append(_stop_vision_watches)" in inspect.getsource(server.build_app)


# --- he can see it, and so can the agent -----------------------------------------------------------------------------

def test_status_shows_each_watch(state, screen):
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    [w] = state.snapshot()["vision"]["watches"]
    assert (w["lane"], w["source"], w["every"], w["wakes"]) == ("procyon", "screen", 10, 0)


def test_every_page_is_told_and_the_shell_shows_it(state, screen):
    sent = []

    class _S:
        async def send_json(self, o):
            sent.append(o)
    ws = _S()
    state.clients.add(ws)
    _grant(state)
    server._vision_watch_start(state, "procyon", "screen", 10)
    asyncio.run(server._vision_watch_tell(state))
    assert {"type": "vision_watch", "sources": ["screen"]} in sent
    sent.clear()
    asyncio.run(server._on_control(state, json.dumps({"type": "hello", "sample_rate": 16000}), ws))
    assert {"type": "vision_watch", "sources": ["screen"]} in sent, "a page that connects later sees it too"
    import pathlib
    shell = (pathlib.Path(cli.__file__).parent / "web" / "shell.html").read_text(encoding="utf-8")
    assert 'msg.type === "vision_watch"' in shell and "watching " in shell


def test_the_cli_starts_and_stops_a_watch(monkeypatch):
    sent = []
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: sent.append((p, payload)) or {})
    cli.cmd_vision(cli.build_parser().parse_args(["vision", "watch", "--lane", "procyon", "--every", "15"]))
    cli.cmd_vision(cli.build_parser().parse_args(["vision", "unwatch", "--lane", "procyon"]))
    assert sent == [("/vision/watch", {"action": "start", "lane": "procyon", "source": "screen", "every": 15.0}),
                    ("/vision/watch", {"action": "stop", "lane": "procyon", "source": "screen"})]
