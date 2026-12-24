"""`say --replaces` and `retract` — an agent takes back a clip he has not heard.

JJ: *"If I haven't heard it and the agent knows that that turn no longer makes
sense, they should be able to discard it and send a new one."* Caught live: deneb's unmarked
"Deneb here, ready" was held and would have played before its demo explanation, with no way to drop
it — only an `--intent` clip could be superseded (spec 012).

🔴 THESE DRIVE `handle_say` / `handle_retract`, the real endpoints, with TTS stubbed. He is on magnus
throughout, so a kepler or atlas clip is held off-lane.
"""
import asyncio
import json

import pytest

from command_bridge import server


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
        self.headers = {}
        self.query = {}
        self.remote = "127.0.0.1"
        self._body = body

    async def json(self):
        return self._body


@pytest.fixture
def sock():
    return _Sock()


@pytest.fixture
def state(monkeypatch, tmp_path, sock):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.add("kepler")
    st.lanes.add("atlas")
    st.channel_open = True
    st.cues_enabled = False
    st.clients.add(sock)
    return st


@pytest.fixture(autouse=True)
def _fake_tts(monkeypatch):
    def synth(text, voice=None, speed=None, pause=None):
        return (text.encode("utf-8") * 8), 22050

    monkeypatch.setattr(server.tts, "synthesize", synth)
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)


def _call(handler, state, body):
    resp = asyncio.run(handler(_Req(state, body)))
    return resp.status, json.loads(resp.body.decode("utf-8"))


def say(state, lane, text, **extra):
    return _call(server.handle_say, state, {"text": text, "lane": lane, **extra})


def retract(state, lane, clips):
    body = {"clips": clips}
    if lane:
        body["lane"] = lane
    return _call(server.handle_retract, state, body)


def held_texts(state, lane):
    return [(c.get("header") or {}).get("text") for c in state.lane_held.get(lane, [])]


# ------------------------------------------------------------------ say --replaces


def test_replaces_drops_a_held_regular_clip_and_holds_the_new_one(state):
    """The deneb case: a plain (non-intent) clip, held, made stale by what the agent says next."""
    _, ready = say(state, "kepler", "Deneb here, ready.")
    status, body = say(state, "kepler", "Here is the demo, step by step.", replaces=ready["id"])

    assert status == 200
    assert body["replaced"] == [ready["id"]]
    assert held_texts(state, "kepler") == ["Here is the demo, step by step."]


def test_without_replaces_a_held_regular_clip_still_stands(state):
    """The control: a result is never dropped by a newer clip unless the agent says so."""
    say(state, "kepler", "Deneb here, ready.")
    _, body = say(state, "kepler", "Here is the demo.")
    assert "replaced" not in body
    assert held_texts(state, "kepler") == ["Deneb here, ready.", "Here is the demo."]


def test_replaces_names_only_the_clips_it_lists(state):
    _, a = say(state, "kepler", "first")
    _, b = say(state, "kepler", "second")
    _, c = say(state, "kepler", "third")
    _, body = say(state, "kepler", "fourth", replaces=f"{a['id']},{c['id']}")

    assert sorted(body["replaced"]) == sorted([a["id"], c["id"]])
    assert held_texts(state, "kepler") == ["second", "fourth"]
    assert b["id"] in state.snapshot()["lane_held_ids"]["kepler"]


def test_replaces_all_drops_every_held_clip_of_the_lane(state):
    say(state, "kepler", "first")
    say(state, "kepler", "second")
    _, body = say(state, "kepler", "the real answer", replaces="all")

    assert len(body["replaced"]) == 2
    assert held_texts(state, "kepler") == ["the real answer"]


def test_an_agent_cannot_drop_another_lanes_clip(state):
    _, theirs = say(state, "atlas", "atlas's result")
    _, body = say(state, "kepler", "kepler speaking", replaces=theirs["id"])

    assert body["replaced"] == []
    assert body["not_found"] == [theirs["id"]]
    assert held_texts(state, "atlas") == ["atlas's result"]


def test_replaces_all_never_reaches_another_lane(state):
    say(state, "atlas", "atlas's result")
    say(state, "kepler", "kepler's old line")
    say(state, "kepler", "kepler's new line", replaces="all")

    assert held_texts(state, "atlas") == ["atlas's result"]


def test_a_refused_say_drops_nothing(state):
    """No lane in a three-lane session is refused before anything is touched."""
    _, a = say(state, "kepler", "still relevant")
    status, _ = _call(server.handle_say, state, {"text": "x", "replaces": a["id"]})

    assert status == 400
    assert held_texts(state, "kepler") == ["still relevant"]


def test_replacing_a_clip_with_the_same_words_is_not_a_duplicate(state):
    """The duplicate-hold refusal (spec 028) guards against a SECOND copy; the copy being replaced
    is not one."""
    _, a = say(state, "kepler", "The verdict is confirmed.")
    status, body = say(state, "kepler", "The verdict is confirmed.", replaces=a["id"])

    assert status == 200 and body["replaced"] == [a["id"]]
    assert len(state.lane_held["kepler"]) == 1


def test_a_malformed_replaces_is_refused(state):
    status, body = say(state, "kepler", "x", replaces="all,clip-1")
    assert status == 400 and body["code"] == "bad_request"
    assert not state.lane_held.get("kepler")


def test_the_hurried_path_drops_too(state):
    _, a = say(state, "kepler", "old")

    async def scenario():
        resp = await server.handle_say(_Req(state, {"text": "new", "lane": "kepler", "async": True,
                                                    "replaces": a["id"]}))
        for _ in range(1000):
            await asyncio.sleep(0.005)   # real time: it renders on another thread
            if "new" in held_texts(state, "kepler"):
                break
        return json.loads(resp.body.decode("utf-8"))

    body = asyncio.run(scenario())
    assert body["replaced"] == [a["id"]]
    assert held_texts(state, "kepler") == ["new"]


# ------------------------------------------------------------------ retract


def test_retract_drops_without_a_new_clip_and_lowers_the_hand(state, sock):
    _, a = say(state, "kepler", "Deneb here, ready.")
    sock.headers.clear()

    status, body = retract(state, "kepler", [a["id"]])

    assert status == 200
    assert body["retracted"] == [a["id"]]
    assert body["held"] == []
    assert not state.lane_held.get("kepler")
    snap = state.snapshot()
    assert "kepler" not in snap["lane_waiting"] and "kepler" not in snap["lane_held_ids"]
    waiting = [h for h in sock.headers if h.get("type") == "lane_waiting" and h.get("lane") == "kepler"]
    assert waiting and waiting[-1]["waiting"] == 0, "the page's badge must be told"


def test_retract_reports_a_clip_already_sent_to_him(state):
    """He came back to kepler, so its held clip went to his speaker: too late to take back."""
    _, a = say(state, "kepler", "already on its way")
    asyncio.run(server._set_lane(state, "kepler", why="tap"))

    _, body = retract(state, "kepler", [a["id"]])

    assert body["retracted"] == []
    assert body["already_played"] == [a["id"]]
    assert "not_found" not in body


def test_retract_reaches_a_clip_queued_with_the_orb_closed(state):
    """The other place an unheard clip waits: the undelivered queue."""
    state.lanes.switch("kepler")
    state.channel_open = False
    _, a = say(state, "kepler", "said while the orb was off")
    assert any((c["header"] or {}).get("id") == a["id"] for c in state.undelivered)

    _, body = retract(state, "kepler", "all")

    assert body["retracted"] == [a["id"]]
    assert state.undelivered == []


def test_retract_needs_a_lane_when_several_agents_share_the_session(state):
    say(state, "kepler", "x")
    status, body = retract(state, None, "all")
    assert status == 400 and body["code"] == "no_lane"
    assert held_texts(state, "kepler") == ["x"]


def test_status_lists_the_held_ids_retract_takes(state):
    _, a = say(state, "kepler", "one")
    _, b = say(state, "kepler", "two")
    assert state.snapshot()["lane_held_ids"] == {"kepler": [a["id"], b["id"]]}
