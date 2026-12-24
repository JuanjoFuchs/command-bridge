"""A `played` receipt says what the phone saw of the output, and a clip it knows was inaudible reaches its agent as cut.

The app receipted `played` when its track's playhead reached the last frame, which proves the mixer took the audio and
nothing about what was heard. The
app now sends an `out` block (where the track went, the voice-call volume, a muted stream, the audio mode, underruns,
the screen), and `cut: "inaudible"` with its reason when it knows the clip could not be heard. The server stamps the
facts on the `played` record and tells the agent the cut and its reason.

Drives the real `played` handler through `_on_control`.
"""
import asyncio
import json

import pytest

from command_bridge import server

OUT = {"routed": 2, "volume": 0, "volume_min": 0, "volume_max": 10, "stream_muted": False, "mode": 3,
       "comm_device": 2, "wanted": 2, "underruns": 0, "screen_on": False}


class _Sock:
    async def send_json(self, obj):
        pass


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    return st


def _played(state, **msg):
    ws = _Sock()
    state.clients.add(ws)
    state.clip_owner["clip-1"] = "magnus"
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": "clip-1", **msg}), ws))  # type: ignore[arg-type]


def _stamps(tmp_path, stage):
    log = next(tmp_path.rglob("t.timing.jsonl"))
    return [r for r in (json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()) if r.get("stage") == stage]


def test_the_played_record_carries_what_the_app_saw(state, tmp_path):
    _played(state, out=OUT)
    rec = _stamps(tmp_path, "played")[-1]
    assert rec["out"] == OUT


def test_an_inaudible_clip_reaches_its_agent_as_cut_with_the_reason(state, tmp_path):
    _played(state, cut="inaudible", inaudible="volume_0", heard_s=0.0, duration_s=10.4, out=OUT)
    rec = _stamps(tmp_path, "played")[-1]
    assert rec["cut"] == "inaudible" and rec["inaudible"] == "volume_0"
    told = state.lane_played["magnus"][-1]
    assert told["cut"] == "inaudible" and told["inaudible"] == "volume_0"


def test_only_known_fields_of_simple_types_are_kept(state, tmp_path):
    """The block is the phone's word: an unknown key, a nested value or a long string never reaches the log."""
    _played(state, out={**OUT, "extra": 1, "mode": {"x": 1}, "volume": "x" * 500}, inaudible="y" * 500)
    rec = _stamps(tmp_path, "played")[-1]
    assert "extra" not in rec["out"] and "mode" not in rec["out"] and "volume" not in rec["out"]
    assert "inaudible" not in rec, "an inaudible reason with no cut is not a cut"


def test_an_inaudible_reason_rides_only_on_an_inaudible_cut(state, tmp_path):
    """A clip he talked over is cut `barge_in`: a stray `inaudible` beside it must not relabel why it stopped."""
    _played(state, cut="barge_in", inaudible="volume_0", heard_s=2.0, duration_s=10.4)
    rec = _stamps(tmp_path, "played")[-1]
    assert rec["cut"] == "barge_in" and "inaudible" not in rec
    assert "inaudible" not in state.lane_played["magnus"][-1]


def test_only_finite_numbers_reach_the_log(state, tmp_path):
    """The phone's numbers are its word: NaN or Infinity (JSON can carry them from a lax sender) never reach the timing
    log, in the out block or in the cut's heard and duration."""
    raw = '{"type": "played", "id": "clip-1", "cut": "barge_in", "heard_s": NaN, "duration_s": Infinity, ' \
          '"out": {"volume": NaN, "volume_max": Infinity, "underruns": -Infinity, "mode": 3}}'
    ws = _Sock()
    state.clients.add(ws)
    state.clip_owner["clip-1"] = "magnus"
    asyncio.run(server._on_control(state, raw, ws))  # type: ignore[arg-type]
    text = next(tmp_path.rglob("t.timing.jsonl")).read_text(encoding="utf-8")
    assert "NaN" not in text and "Infinity" not in text
    rec = _stamps(tmp_path, "played")[-1]
    assert rec["out"] == {"mode": 3} and "heard_s" not in rec and "duration_s" not in rec
    told = state.lane_played["magnus"][-1]
    assert "heard_s" not in told and "duration_s" not in told


def test_a_number_too_big_for_a_float_is_dropped_and_the_socket_goes_on(state, tmp_path):
    """An int past float range is dropped like NaN, and the next receipt on the same socket is stamped as usual."""
    huge = "9" * 400
    raw = ('{"type": "played", "id": "clip-1", "cut": "barge_in", "heard_s": %s, "duration_s": 3.0, '
           '"out": {"volume": %s, "mode": 3}}' % (huge, huge))
    ws = _Sock()
    state.clients.add(ws)
    state.clip_owner["clip-1"] = "magnus"
    state.clip_owner["clip-2"] = "magnus"
    asyncio.run(server._on_control(state, raw, ws))  # type: ignore[arg-type]
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": "clip-2", "out": OUT}), ws))  # type: ignore[arg-type]
    recs = _stamps(tmp_path, "played")
    assert recs[-2]["out"] == {"mode": 3} and "heard_s" not in recs[-2] and recs[-2]["duration_s"] == 3.0
    assert recs[-1]["clip"] == "clip-2" and recs[-1]["out"] == OUT


def test_a_receipt_from_an_older_app_is_stamped_as_before(state, tmp_path):
    _played(state)
    rec = _stamps(tmp_path, "played")[-1]
    assert "out" not in rec and "cut" not in rec
