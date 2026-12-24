"""Every watch that returns says which of the agent's clips he heard to the end, and which he has not yet.

    "I don't like that you ask twice. I answer after your clip finished playing, so there's an issue with your timings."
    "Your next resolved watch should tell you whether or not I finished hearing your clips."

Clip news was handed over only as a watch OPENED. A clip that ended during the watch was told one result late, after
his answer to it, so his agent took the question for unheard and asked again. Drives the real `_speak`, the real receipt
handler and the real take, then the real `watch` against them.
"""
import asyncio
import json
import time

import pytest
from hypothesis import example, given
from hypothesis import strategies as st_

from command_bridge import cli, clip_news, server, watch_text
from tests.test_handed_delivery import Fake, _open
from tests.test_played_receipts import _Sock

LANE = "magnus"


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(server.tts, "synthesize",
                        lambda text, voice=None, speed=None, pause=None: (text.encode("utf-8") * 8, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0)
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry(LANE)
    st.lanes.add("atlas")
    st.channel_open, st.cues_enabled = True, False
    st.clients.add(_Sock())
    return st


def _call(handler, state, body):
    """`(status, body)` of a real handler."""
    class Request:
        app = {"state": state}
        headers: dict = {}
        query: dict = {}
        remote = "127.0.0.1"
        transport = None

        async def json(self):
            return body
    response = asyncio.run(handler(Request()))
    return response.status, json.loads(response.body)


@pytest.fixture
def clock(monkeypatch):
    """The server's clock, set by hand: a test says when a clip was given, when it ended and when he spoke."""
    class Clock:
        now = 1_800_000_000.0

        def at(self, s):
            self.now = 1_800_000_000.0 + s
            return self.now
    c = Clock()
    monkeypatch.setattr(server.time, "time", lambda: c.now)
    return c


def _say(state, text, lane=LANE):
    return asyncio.run(server._speak(state, text, None, lane=lane))["id"]


def _receipt(state, clip, **kw):
    sock = next(iter(state.clients))
    asyncio.run(server._on_control(state, json.dumps({"type": "played", "id": clip, **kw}), sock))


def _take(state, wid="w1", turns=(), lane=LANE):
    status, body = _call(server.handle_clips_take, state, {"lane": lane, "watch_id": wid, "turns": list(turns)})
    assert status == 200, body
    return body


def test_a_clip_that_ended_while_the_watch_waited_is_in_that_watchs_result(state, clock):
    """He answers a while after the question has ended."""
    _open(state, "w1", LANE)
    clip = _say(state, "which tray goes in first?")
    clock.at(40)
    _receipt(state, clip)
    got = _take(state, turns=[{"id": 7, "began": clock.at(65)}])
    assert [p["clip"] for p in got["played"]] == [clip] and "cut" not in got["played"][0]
    assert got["turns"]["7"] == {"heard_last": {"clip": clip, "ended_at": 1_800_000_040.0}}
    assert got["not_heard"] == []


def test_a_turn_he_began_before_the_question_ended_is_not_its_answer(state, clock):
    """The other way round: he spoke while the second clip was still playing, and it ended before the watch closed."""
    _open(state, "w1", LANE)
    first, second = _say(state, "the build is green"), None
    clock.at(20)
    _receipt(state, first)
    clock.at(24)
    second = _say(state, "which tray goes in first?")
    clock.at(50)
    _receipt(state, second)
    got = _take(state, turns=[{"id": 8, "began": 1_800_000_035.0}])
    assert got["turns"]["8"]["heard_last"]["clip"] == first
    assert got["turns"]["8"]["not_ended"] == [second]
    assert [p["clip"] for p in got["played"]] == [first, second]


def test_what_he_has_not_heard_is_named_with_where_it_is(state, clock):
    _open(state, "w1", LANE)
    playing = _say(state, "one")
    other = _say(state, "for later", lane="atlas")
    rows = {r["clip"]: r["where"] for r in _take(state)["not_heard"]}
    assert rows == {playing: "playing"}, "another lane's clip is not this agent's news"
    assert {r["clip"]: r["where"] for r in _take(state, "w2", lane="atlas")["not_heard"]} == {other: "held"}


def test_a_clip_still_being_made_is_named(state):
    state.saying_now["c9"] = {"lane": LANE, "text": "soon"}
    state.saying_now["c8"] = {"lane": "atlas", "text": "not mine"}
    assert _take(state)["not_heard"] == [{"clip": "c9", "where": "being_made", "said_at": None}]


def test_a_clip_whose_page_went_away_while_it_played_is_still_named(state, clock):
    """The page is loaded again while the question plays, and he types: he hasn't heard it out."""
    clip = _say(state, "which tray goes in first?")
    clock.at(8)
    asyncio.run(server._drop_client(state, next(iter(state.clients))))
    assert clip in state.barged_inflight and not state.lane_inflight.get(LANE)
    got = _take(state, turns=[{"id": 1, "began": clock.at(20)}])
    assert [(r["clip"], r["where"]) for r in got["not_heard"]] == [(clip, "unconfirmed")]
    assert got["turns"]["1"] == {"not_ended": [clip]}
    assert _take(state, lane="atlas")["not_heard"] == []


def test_a_clip_on_its_way_back_to_the_hold_is_named_once(state, clock):
    server._coming_back(state, LANE, "c1", {"at": clock.now - 5})
    server._coming_back(state, LANE, "c2")
    server._coming_back(state, "atlas", "c3")
    state.saying_now["c2"] = {"lane": LANE, "text": "x"}
    got = _take(state, turns=[{"id": 1, "began": clock.now}])
    assert [(r["clip"], r["where"]) for r in got["not_heard"]] == [("c1", "held"), ("c2", "held")]
    assert got["turns"]["1"] == {"not_ended": ["c1"]}


def test_a_clip_he_stopped_is_not_the_last_one_he_heard(state, clock):
    _open(state, "w1", LANE)
    clip = _say(state, "a long answer")
    clock.at(4)
    _receipt(state, clip, cut="barge_in", heard_s=2.0, duration_s=9.0)
    got = _take(state, turns=[{"id": 1, "began": 1_800_000_003.0}, {"id": 2, "began": 1_800_000_009.0}])
    assert got["turns"] == {"1": {"not_ended": [clip]}, "2": {}}
    assert got["played"][0]["cut"] == "barge_in"


def test_the_news_is_told_once_and_again_only_if_the_watch_died_before_printing(state, clock):
    _open(state, "w1", LANE)
    clip = _say(state, "one")
    _receipt(state, clip)
    assert len(_take(state)["played"]) == 1
    assert _take(state)["played"] == [], "the same watch is not told twice"
    _open(state, "w2", LANE)                             # w1 never acked: gone before it printed
    assert state.lane_played[LANE][0]["clip"] == clip
    _call(server.handle_handed_ack, state, {"lane": LANE, "watch_id": "w2", "kinds": ["played"]})
    assert _take(state, "w2")["played"] == []


@pytest.mark.parametrize("body", [{}, {"watch_id": 3}, {"watch_id": ""}, {"watch_id": "w", "turns": "x"}, [1]])
def test_a_bad_ask_is_refused(state, body):
    assert _call(server.handle_clips_take, state, body)[0] == 400


def test_a_turn_with_no_time_gets_no_guess(state):
    asked = [{"id": 1}, {"id": 2, "began": "now"}, {"id": "3", "began": 1.0}, {"id": 4, "began": float("nan")}, 5]
    assert _take(state, turns=asked)["turns"] == {}


# ------------------------------------------------------------------ the rule, on any history


TIMES = st_.integers(0, 40)


@example([(0, 1, False), (2, 3, False)], [], 9)
@given(st_.lists(st_.tuples(TIMES, TIMES, st_.booleans()), max_size=8), st_.lists(TIMES, max_size=4), TIMES)
def test_every_clip_given_before_he_spoke_is_on_one_side_of_his_words(ended, waiting, began):
    ends: dict = {}
    for i, (said, took, cut) in enumerate(ended):
        clip_news.ended(ends, "a", f"e{i}", said + took, said, cut)
    rows = [{"clip": f"w{i}", "said_at": s} for i, s in enumerate(waiting)]
    out = clip_news.for_turn(ends.get("a", []), rows, began)
    whole = {f"e{i}": s + t for i, (s, t, cut) in enumerate(ended) if not cut and s + t <= began}
    late = {f"e{i}" for i, (s, t, _) in enumerate(ended) if s <= began < s + t}
    late |= {f"w{i}" for i, s in enumerate(waiting) if s <= began}
    assert set(out.get("not_ended", [])) == late
    if whole:
        assert out["heard_last"]["ended_at"] == max(whole.values()) and out["heard_last"]["clip"] in whole
    else:
        assert "heard_last" not in out


def test_a_second_devices_receipt_moves_nothing_and_a_full_play_replaces_a_stop():
    ends: dict = {}
    clip_news.ended(ends, "a", "c", 10, 1, cut=True)
    clip_news.ended(ends, "a", "c", 11, None, cut=True)
    assert ends["a"] == [{"clip": "c", "at": 10, "said_at": 1, "cut": True}]
    clip_news.ended(ends, "a", "c", 15, None)
    clip_news.ended(ends, "a", "c", 30, 1)
    clip_news.ended(ends, "a", "c", 31, 1, cut=True)
    assert ends["a"] == [{"clip": "c", "at": 15, "said_at": 1, "cut": False}]
    for i in range(200):
        clip_news.ended(ends, "a", f"n{i}", i, i)
    assert len(ends["a"]) == clip_news.KEEP


# ------------------------------------------------------------------ the watch that asks


class _Asks(Fake):
    """`Fake`, with the real `/clips/take` of a real server behind it."""

    def __init__(self, state, turns, old=False):
        super().__init__([], old=old)
        self.state, self.turns = state, turns

    def request(self, session, path, payload=None):
        if path == "/clips/take":
            self.posts.append((path, payload))
            if self.old:
                return {"error": "404: Not Found"}
            return _call(server.handle_clips_take, self.state, payload)[1]
        if path == "/watching" and payload.get("watch_id"):
            self.posts.append((path, payload))
            return _call(server.handle_watching, self.state, payload)[1]
        return super().request(session, path, payload)

    def install(self, monkeypatch, tmp_path):
        clock = cli.time.time
        super().install(monkeypatch, tmp_path)
        monkeypatch.setattr(cli.time, "time", clock)
        given_ = iter([self.turns])
        monkeypatch.setattr(cli.store, "watch",
                            lambda *a, **k: ((t := next(given_, [])), t[-1]["id"] if t else 7))
        return self


def _watch(capsys, *flags):
    assert cli.main(["watch", "--session", "s", "--lane", LANE, "--since", "5", *flags]) == 0
    return capsys.readouterr().out


def _turn(i, began, **kw):
    wall = server._dt.datetime.fromtimestamp(began).astimezone().isoformat(timespec="seconds")
    return {"id": i, "text": "The blue one.", "wall": wall, "lane": LANE, "addressed": True, **kw}


def _lead_status(monkeypatch, **also):
    import tests.test_handed_delivery as hd
    real = hd._status
    monkeypatch.setattr(hd, "_status", lambda **kw: real(lane=LANE, lanes=[LANE, "atlas"], default_lane=LANE,
                                                         lane_states={LANE: "idle"}, **also, **kw))


def _hhmmss(at):
    return time.strftime("%H:%M:%S", time.localtime(at))


@pytest.mark.parametrize("typed", [False, True], ids=["spoken", "typed"])
def test_the_watch_that_brings_his_answer_brings_the_clip_it_answers(typed, state, monkeypatch, tmp_path, capsys):
    now = float(int(time.time()))        # whole: an end is rounded to a tenth before it is shown as a time of day
    clip = _say(state, "which tray goes in first?")
    waiting = _say(state, "and one more thing")
    _receipt(state, clip)
    ended = state.lane_played[LANE][0]["played_at"] = state.lane_clip_ends[LANE][0]["at"] = now - 70
    began = now - 45
    # Another one ended after he began and before his words reached the log: not what he was answering.
    clip_news.ended(state.lane_clip_ends, LANE, "between", now - 20, now - 33)
    turn = _turn(6, began, source="typed") if typed else _turn(6, now - 1, spoke_at=began, spoke_s=1.0)
    state.lane_inflight[LANE][0]["at"] = now - 52
    _lead_status(monkeypatch)
    fake = _Asks(state, [turn]).install(monkeypatch, tmp_path)
    out = _watch(capsys)
    assert f"PLAYED {clip} {_hhmmss(ended)} to the end" in out
    assert f"NOT HEARD YET {waiting} playing" in out
    him = next(ln for ln in out.splitlines() if ln.startswith("HIM"))
    assert f"heard_last: {clip}, ended {_hhmmss(ended)}" in him and f"not_ended: {waiting}" in him
    ack = [p for path, p in fake.posts if path == "/handed/ack"]
    assert ack and ack[0]["kinds"] == ["played"], "printed, so it is not told again"


def test_a_spoken_turn_with_no_start_on_record_gets_no_guess(state, monkeypatch, tmp_path, capsys):
    clip = _say(state, "one")
    _receipt(state, clip)
    _lead_status(monkeypatch)
    _Asks(state, [_turn(6, time.time())]).install(monkeypatch, tmp_path)
    out = json.loads(_watch(capsys, "--json").strip().splitlines()[-1])
    assert "heard_last" not in out["turns"][0] and out["played"][0]["clip"] == clip


def test_a_quiet_watch_says_it_too(state, monkeypatch, tmp_path, capsys):
    clip = _say(state, "one")
    _lead_status(monkeypatch)
    _Asks(state, []).install(monkeypatch, tmp_path)
    out = json.loads(_watch(capsys, "--json").strip().splitlines()[-1])
    assert out["reason"] == "quiet" and [r["clip"] for r in out["not_heard"]] == [clip]


def test_a_watch_that_ends_while_he_still_talks_says_it_too(state, monkeypatch, tmp_path, capsys):
    clip = _say(state, "one")
    _receipt(state, clip)
    waiting = _say(state, "two")
    _lead_status(monkeypatch, user_speaking=True, speech_active=True)
    _Asks(state, []).install(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "WATCH_SPEECH_MAX_S", 0.2)
    out = json.loads(_watch(capsys, "--json").strip().splitlines()[-1])
    assert out["reason"] == "ceiling"
    assert [p["clip"] for p in out["played"]] == [clip] and [r["clip"] for r in out["not_heard"]] == [waiting]


def test_an_older_server_still_gives_him_his_turns(state, monkeypatch, tmp_path, capsys):
    _lead_status(monkeypatch)
    _Asks(state, [_turn(6, time.time())], old=True).install(monkeypatch, tmp_path)
    out = json.loads(_watch(capsys, "--json").strip().splitlines()[-1])
    assert [t["id"] for t in out["turns"]] == [6] and "not_heard" not in out


@pytest.mark.parametrize("took", [False, True], ids=["nobody read it", "a background watch took it"])
def test_a_say_refused_over_his_answer_names_the_clip_it_answers(took, state):
    """The moment an agent is about to ask again."""
    now = float(int(time.time()))        # whole: an end is rounded to a tenth before it is shown as a time of day
    clip, waiting = _say(state, "which tray goes in first?"), _say(state, "and one more thing")
    _receipt(state, clip)
    ended = state.lane_clip_ends[LANE][0]["at"] = now - 70
    state.lane_inflight[LANE][0]["at"] = now - 52
    turn = server.store.append_turn(session="t", text="The blue one.", t_start=0.0, t_end=1.0, addressed=True, reason="wake",
                                    lane=LANE, stamp_lane=True, spoken=(now - 45, 1.0))
    if took:
        state.lane_consumed[LANE] = state.consumed_cursor = turn["id"]
        state.lane_bg_unseen[LANE] = [turn["id"]]
    status, out = _call(server.handle_say, state, {"text": "Which tray goes in first?", "lane": LANE})
    assert status == 428 and out["spoke"] is False
    shown = cli._slim_say(out, type("Args", (), {"lane": LANE}))
    him, = shown["unread"]
    assert him["text"] == "The blue one." and him["heard_last"] == f"{clip}, ended {_hhmmss(ended)}"
    assert him["not_ended"] == waiting
    assert [(r["clip"], r["where"]) for r in shown["not_heard"]] == [(waiting, "playing")]
    logged, = server.store.read_turns("t")
    assert "heard_last" not in logged and all("heard_last" not in t for t in server.store.read_turns_shared("t"))


def test_a_cut_clip_is_never_printed_as_heard_to_the_end():
    text = watch_text.render({"reason": "turns", "played": [{"clip": "a", "played_at": 0}, {"clip": "b", "cut": "barge_in"}]})
    whole, cut = [ln for ln in text.splitlines() if ln.startswith("PLAYED")]
    assert whole.endswith("to the end") and "CUT" in cut and "to the end" not in cut
