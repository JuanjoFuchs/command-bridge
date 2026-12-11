"""Spec 069 through the server's own paths: a brief gets its id, a question is recorded, `say --answers` holds an item
pending on its clip, and the clip's fate (played through, cut, retracted) closes or reopens it.

NO SERVER IS STARTED: the handlers are driven in-process against this test's own TunnelState, on a session dir under
tmp_path, with a fake socket and a fake synthesizer (the shape of test_barge_clip_fate)."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any, cast

import pytest

from command_bridge import owed, server
from command_bridge.canvas import folder as canvas_folder
from command_bridge.canvas import server as canvas_server


class _Sock:
    def __init__(self):
        self.headers = []

    async def send_json(self, payload):
        self.headers.append(payload)

    async def send_bytes(self, data):
        pass


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 200, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("atlas")
    st.lanes.switch("magnus")
    st.liaisons = {"magnus": ["atlas"]}
    st.channel_open = True
    st.cues_enabled = False
    st.consumed_cursor = -1
    st.clients.add(_Sock())
    (tmp_path / "t.canvas" / "magnus").mkdir(parents=True)
    return st


def say(state, text, **body):
    resp = asyncio.run(server.handle_say(cast(Any, _Req(state, {"text": text, "lane": "magnus", **body}))))
    return resp.status, json.loads(resp.text or "{}")


def brief(state, lane, text):
    resp = asyncio.run(server.handle_brief(cast(Any, _Req(state, {"lane": lane, "text": text}))))
    return json.loads(resp.text or "{}")


def receipt(state, clip, **kw):
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip, **kw}), next(iter(state.clients))))


def ask(state, turn_id, text="Is it done?", lane="magnus"):
    server._owed_question(state, {"id": turn_id, "lane": lane, "text": text, "addressed": True})


def owed_now(state):
    return owed.owed("t", "magnus", server._owed_lane_dir(state, "magnus"))


# ---- briefs ---------------------------------------------------------------------------------------------------------

def test_a_brief_to_the_lead_gets_an_id_on_the_queued_item(state):
    brief(state, "magnus", "[from atlas] frame is up")
    assert [b.get("id") for b in state.lane_briefs["magnus"]] == ["b1"]
    assert [(i["kind"], i["id"], i.get("from")) for i in owed_now(state)] == [("brief", "b1", "atlas")]


def test_a_brief_to_a_worker_is_not_numbered_or_owed(state):
    brief(state, "atlas", "[from magnus] do the thing")
    assert "id" not in state.lane_briefs["atlas"][0]
    assert not [r for r in owed.load("t") if r["k"] == "brief"]


def test_a_watch_taking_the_brief_never_closes_it(state):
    """The lost-briefs case: handed to a watch and acked, the brief is still owed."""
    brief(state, "magnus", "[from atlas] two warnings")
    server._hand_over(state.lane_briefs, state, "magnus", "w1")
    server._acked(state.lane_briefs, "magnus", "w1")
    assert not state.lane_briefs.get("magnus")
    status, out = say(state, "something else")
    assert status == 200 and out["owed"]["briefs"] == 1 and out["owed"]["oldest"][0].startswith("b1 ")


# ---- questions ------------------------------------------------------------------------------------------------------

def test_a_question_to_the_lead_is_recorded_by_id_only(state):
    ask(state, 7, "Is it done?")
    ask(state, 8, "Do the fixes yourself.")
    ask(state, 9, "Is it done?", lane="atlas")
    server._owed_question(state, {"id": 10, "lane": "magnus", "text": "what?", "addressed": False})
    recs = [r for r in owed.load("t") if r["k"] == "question"]
    assert [r["turn"] for r in recs] == [7]
    assert "text" not in recs[0]


# ---- say --answers --------------------------------------------------------------------------------------------------

def _clip(state):
    return state.lane_inflight["magnus"][-1]["header"]["id"]


def test_answers_hold_the_item_pending_until_he_heard_it(state):
    ask(state, 7)
    status, out = say(state, "Yes, it is done.", answers="t7")
    assert status == 200
    assert out["owed"]["questions"] == 1 and out["owed"]["answer_pending"] == 1
    clip = _clip(state)
    assert [(i["id"], i["state"], i.get("clip")) for i in owed_now(state)] == [("t7", "pending", clip)]
    receipt(state, clip)
    assert owed_now(state) == []
    status, out = say(state, "Anything else.")
    assert "owed" not in out, "a clean lane carries no owed block"


def test_a_cut_clip_leaves_the_answer_owed(state):
    ask(state, 7)
    say(state, "Yes, it is done.", answers="t7")
    receipt(state, _clip(state), cut="barge_in", heard_s=0.4, duration_s=3.0)
    assert [(i["id"], i["state"]) for i in owed_now(state)] == [("t7", "open")]


def test_a_plain_say_closes_no_question(state):
    ask(state, 7)
    say(state, "Unrelated.")
    receipt(state, _clip(state))
    assert [i["id"] for i in owed_now(state)] == ["t7"]


def test_a_held_clip_retracted_reopens_its_answer(state):
    ask(state, 7)
    state.lanes.switch("atlas")                     # he is elsewhere: the lead's clip is held
    status, out = say(state, "Yes, it is done.", answers="t7")
    assert status == 200 and out["owed"]["answer_pending"] == 1
    held = state.lane_held["magnus"][-1]["header"]["id"]
    asyncio.run(server._retract_held(state, "magnus", [held]))
    assert [(i["id"], i["state"]) for i in owed_now(state)] == [("t7", "open")]


def test_answers_refused_with_a_bad_id(state):
    """An --intent clip with answers is held, not refused: tests/test_intent_answers_held.py."""
    status, out = say(state, "Done.", answers="t7,x9")
    assert status == 400 and "x9" in out["error"]
    assert not [r for r in owed.load("t") if r["k"] == "said"], "a refused say records nothing"


def test_an_id_not_owed_comes_back_unknown_and_the_clip_still_goes(state):
    ask(state, 7)
    status, out = say(state, "Done.", answers="t7,b99")
    assert status == 200 and out["answers_unknown"] == ["b99"] and out.get("spoke") is not False


def test_a_refused_say_records_nothing(state):
    ask(state, 7)
    state.lane_awaiting_read["magnus"] = 5
    from command_bridge import store
    store.append_turn(session="t", text="hold on", t_start=0, t_end=1, addressed=True, lane="magnus", stamp_lane=True)
    status, out = say(state, "Done.", answers="t7")
    assert status == 428
    assert not [r for r in owed.load("t") if r["k"] == "said"]


def test_the_count_survives_a_restart(state):
    ask(state, 7)
    brief(state, "magnus", "[from atlas] x")
    before = [(i["kind"], i["id"]) for i in owed_now(state)]
    owed._cache.clear()
    assert [(i["kind"], i["id"]) for i in owed_now(state)] == before == [("question", "t7"), ("brief", "b1")]


# ---- every other end of a clip reopens what it carried --------------------------------------------------------------

def _pending(state, clip="c9"):
    ask(state, 7)
    owed.record("t", "said", clip=clip, lane="magnus", answers=["t7"])
    assert [(i["id"], i["state"]) for i in owed_now(state)] == [("t7", "pending")]


def _reopened(state):
    return [(i["id"], i["state"]) for i in owed_now(state)] == [("t7", "open")]


def test_a_dropped_clip_reopens(state):
    _pending(state)
    asyncio.run(server._drop_clip(state, "c9", "x", "magnus", "newer_turn", 0.0))
    assert _reopened(state)


def test_a_barge_cut_with_no_receipt_reopens(state):
    _pending(state)
    server._barged_cut_record(state, "magnus", {"header": {"id": "c9"}})
    assert _reopened(state)


def test_a_superseded_held_intent_reopens(state):
    _pending(state)
    state.lanes.switch("atlas")
    state.lane_held["magnus"] = [{"header": {"id": "c9", "intent": True, "lane": "magnus"}, "pcm": b"", "at": 0.0}]
    status, _ = say(state, "The result.")
    assert status == 200
    assert _reopened(state)


def test_a_failed_synthesis_reopens(state, monkeypatch):
    ask(state, 7)

    def boom(*_a, **_k):
        raise server.tts.TTSError("no voice")
    monkeypatch.setattr(server.tts, "synthesize", boom)
    status, _ = say(state, "Done.", answers="t7")
    assert status == 500
    assert _reopened(state)


def test_a_failed_now_clip_reopens(state, monkeypatch):
    _pending(state)

    def boom(*_a, **_k):
        raise server.tts.TTSError("no voice")
    monkeypatch.setattr(server.tts, "synthesize", boom)
    asyncio.run(server._speak_reporting(state, "Done.", None, lane="magnus", clip_id="c9"))
    assert _reopened(state)


# ---- say --show -----------------------------------------------------------------------------------------------------

def test_say_show_closes_a_frame_only_when_heard(state, tmp_path, monkeypatch):
    monkeypatch.setattr(canvas_server, "_is_frame", lambda *_a, **_k: True)
    monkeypatch.setattr(server, "_show_clip_frame", lambda *_a, **_k: None)
    owed_now(state)
    (tmp_path / "t.canvas" / "magnus" / "new.md").write_text("x")
    status, out = say(state, "Here it is.", show="new")
    assert status == 200 and out["owed"]["frames"] == 1 and out["owed"]["answer_pending"] == 1
    receipt(state, _clip(state))
    assert owed_now(state) == []


def test_a_say_on_a_lane_that_is_not_a_lead_owes_nothing(state):
    state.liaisons = {}
    ask(state, 7)
    status, out = say(state, "Done.", answers="t7")
    assert status == 200 and "owed" not in out and out["answers_unknown"] == ["t7"]
    assert not [r for r in owed.load("t") if r["k"] in ("said", "question")]


# ---- frames ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("on_disk", [False, True])
def test_a_frame_shown_the_instant_it_was_written_is_not_owed(state, tmp_path, monkeypatch, on_disk):
    """A fast machine writes and shows inside one millisecond. Neither the clock alone, when the canvas has no file to
    hash, nor the hash alone may read the show as older than the write."""
    lane_dir = tmp_path / "t.canvas" / "magnus"
    assert owed_now(state) == []
    (lane_dir / "new.md").write_text("x")
    wrote = 1797003901.0190902                     # past a whole millisecond by less than half of one
    os.utime(lane_dir / "new.md", (wrote, wrote))
    monkeypatch.setattr(owed.time, "time", lambda: os.stat(lane_dir / "new.md").st_mtime)
    st = canvas_server.CanvasState("t")
    st.liaisons, st.live = frozenset({"magnus"}), "magnus"
    st.lanes = {"magnus": {"new": {"id": "new", "kind": "markdown", "content": "x"}}}
    if on_disk:
        st.store = canvas_folder.FolderStore(tmp_path / "t.canvas")
    canvas_server._owed_shown(st, "magnus", "new")
    assert [bool(r["sha"]) for r in owed.load("t") if r["k"] == "shown"] == [on_disk]
    assert owed_now(state) == []


def test_a_frame_written_after_rollout_is_owed_and_a_point_look_shows_it(state, tmp_path):
    lane_dir = tmp_path / "t.canvas" / "magnus"
    (lane_dir / "old.md").write_text("x")
    assert owed_now(state) == []                    # rollout: the baseline takes old.md as shown
    (lane_dir / "new.md").write_text("x")
    assert [(i["kind"], i["id"]) for i in owed_now(state)] == [("frame", "new")]
    st = canvas_server.CanvasState("t")
    st.liaisons = frozenset({"magnus"})
    st.live = "magnus"
    st.lanes = {"magnus": {"new": {"id": "new", "kind": "markdown", "content": "x"}}}
    code, _ = canvas_server.Handler._camera(cast(Any, None), "/point", {"selector": "new", "look": True}, "magnus", st)
    assert code == 200
    assert owed_now(state) == []


def test_a_plain_point_is_not_a_show(state, tmp_path):
    (tmp_path / "t.canvas" / "magnus").joinpath("seed.md").write_text("x")
    owed_now(state)
    (tmp_path / "t.canvas" / "magnus" / "new.md").write_text("x")
    st = canvas_server.CanvasState("t")
    st.liaisons = frozenset({"magnus"})
    st.live = "magnus"
    st.lanes = {"magnus": {"new": {"id": "new", "kind": "markdown", "content": "x"}}}
    canvas_server.Handler._camera(cast(Any, None), "/point", {"selector": "new"}, "magnus", st)
    assert [i["id"] for i in owed_now(state)] == ["new"]
