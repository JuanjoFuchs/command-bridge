"""Two things a slow or silent clip could not say. (1) `synthesized` carries the synth's own time and the machine's
load beside it (`synth_s`, `proc_cpu_pct`, `sys_cpu_pct`): a 2.1 s first piece was read as the voice or the machine
by inference only. (2) a frame's media that would not go to his speaker says the browser's name for why
(`canvas_view.sound_error`), and only for the lane he is on (the canvas page counts that lane's players alone).
Pure parts here; the page's own behaviour is in tests/test_canvas_media_sink.py (a browser)."""
import asyncio
import time

import pytest

from command_bridge import server, timing
from tests.test_acknowledgement_cue import _Client


def test_the_load_over_a_synth_is_numbers_for_the_stamp(monkeypatch):
    marks = iter([(10.0, 5.0, 100.0, 400.0), (10.5, 5.2, 102.0, 404.0)])
    monkeypatch.setattr(server, "_cpu_mark", lambda: next(marks))
    got = server._cpu_since(server._cpu_mark())
    assert got == {"synth_s": 0.5, "proc_cpu_pct": 40.0, "sys_cpu_pct": 50.0}


def test_too_short_a_window_reads_as_nothing_never_as_idle(monkeypatch):
    """Windows moves its CPU counters in 15.6 ms ticks: over a few ms neither moves, and 0 % would be made up."""
    marks = iter([(10.0, 5.0, 100.0, 400.0), (10.004, 5.0, 100.0, 400.0)])
    monkeypatch.setattr(server, "_cpu_mark", lambda: next(marks))
    got = server._cpu_since(server._cpu_mark())
    assert got == {"synth_s": 0.004, "proc_cpu_pct": None, "sys_cpu_pct": None}


def test_no_counters_no_numbers_and_never_a_failure(monkeypatch):
    assert server._cpu_since(None) == {}
    monkeypatch.setattr(server, "_cpu_mark", lambda: None)
    assert server._cpu_since((1.0, 1.0, 1.0, 1.0)) == {}


def test_a_real_mark_reads_this_machine():
    m = server._cpu_mark()
    assert m is not None and len(m) == 4 and m[3] >= m[2] >= 0


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None, gate_enabled=False)
    st.consumed_cursor = -1
    st.clients.add(_Client())
    return st


def _synth(seconds):
    def synthesize(text, voice=None, speed=1.0, pause=0.0):
        time.sleep(seconds)                         # long enough for the counters to move: a real synth's order
        return b"\x00\x00" * 100, 22050
    return synthesize


def test_the_synthesized_stamp_carries_the_synth_time_and_the_load(state, monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", _synth(0.08))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0)
    state.channel_open = True
    asyncio.run(server._speak(state, "here you go", None))
    (row,) = [e for e in timing.read("t") if e.get("stage") == "synthesized"]
    assert row["synth_s"] >= 0.08 and isinstance(row["sys_cpu_pct"], float) and isinstance(row["proc_cpu_pct"], float), row


def test_the_synth_time_includes_its_wait_behind_another_synth(state, monkeypatch):
    """A clip queued behind another lane's synthesis: its first piece is late by that wait too, and synth_s says so."""
    monkeypatch.setattr(server.tts, "synthesize", _synth(0.06))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0)
    state.channel_open = True

    async def go():
        other = asyncio.create_task(server._SYNTH_GATE.run((1, 0), lambda: time.sleep(0.4)))   # another lane's synth
        await asyncio.sleep(0.05)
        await server._speak(state, "here you go", None)
        await other
    asyncio.run(go())
    (row,) = [e for e in timing.read("t") if e.get("stage") == "synthesized"]
    assert row["synth_s"] >= 0.38, f"the wait in the queue is part of the synth time: {row}"


NOW = 1000.0
BASE = {"visible": True, "open": True, "lane": "atlas", "frame": "f", "at": NOW}


def test_canvas_view_says_why_a_refused_sound_was_refused():
    got = server.page_view_now({"a": dict(BASE, sound="refused", sound_error="AbortError")}, NOW)
    assert got["sound"] == "refused" and got["sound_error"] == "AbortError"
    assert "sound_error" not in server.page_view_now({"a": dict(BASE, sound=None, sound_error="AbortError")}, NOW)


def test_only_a_known_error_name_is_kept_from_a_report():
    assert "Error" in server.PAGE_SINK_ERRORS and "AbortError" in server.PAGE_SINK_ERRORS
    src = open(server.__file__, encoding="utf-8").read()
    assert 'body.get("sound_error") in PAGE_SINK_ERRORS' in src


def test_the_canvas_page_counts_only_the_lane_he_is_on_and_says_the_error():
    from command_bridge.canvas import page
    src = page.PAGE if hasattr(page, "PAGE") else open(page.__file__, encoding="utf-8").read()
    body = src[src.index("function soundTrouble()"):src.index("function tellSound()")]
    assert "canvases.get(live).el" in body, "the lane he is on, not the whole document"
    assert "m.dataset.cbsinkerr = SINK_ERRORS.includes(name) ? name : \"Error\"" in src
    use = src[src.index("function useLane(lane)"):src.index("function useLane(lane)") + 1500]
    assert "tellSound()" in use, "switching lanes re-tells the word"
