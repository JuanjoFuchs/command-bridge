"""After `say --show`, the result says whether the frame landed in front of him: yes, no, or cannot tell.

`canvas_view` came back null while his phone's canvas read `visible: false`, so the caller could not tell whether the
frame landed on the Android app. The log of that case: the look reached three pages, only one answered, and it said
`landed` while it reported itself hidden. A hidden page "landing" is no landing he saw. So each look's answers are kept
by its `at`, per page, beside how many pages it reached, and the verdict counts only a VISIBLE page landing in view:
`yes`; `no` when a page in front answered and none landed (another lane, superseded, landed out of view); `cannot_tell`
when no page in front answered, said in the pages' own terms, never a guess at why.

Drives canvas.server's own functions and the real `/canvas/look-outcome` route; no server process, no browser.
"""
import asyncio

import pytest

from command_bridge.canvas import aio as canvas_aio
from command_bridge.canvas import server as canvas


@pytest.fixture
def st():
    return canvas.CanvasState("t")


def _answer(st, at, view, outcome, visible, in_view=None):
    canvas.look_answered(st, at, view, outcome=outcome, visible=visible, in_view=in_view)


def test_a_hidden_page_that_says_landed_is_not_a_landing(st):
    """The case of the card: reached 3, one page answered framed then landed, hidden."""
    canvas.look_reached(st, 100.0, 3)
    _answer(st, 100.0, "phone", "framed", False)
    _answer(st, 100.0, "phone", "landed", False, in_view=True)
    got = canvas.look_verdict(st, 100.0)
    assert got["landed"] == "cannot_tell", got
    assert (got["reached"], got["answered"], got["visible"]) == (3, 1, 0)
    assert "3 pages reached, 1 answered, 0 visible" in got["why"]


def test_a_visible_page_landing_in_view_is_yes(st):
    canvas.look_reached(st, 100.0, 2)
    _answer(st, 100.0, "laptop", "framed", True)
    _answer(st, 100.0, "laptop", "landed", True, in_view=True)
    _answer(st, 100.0, "phone", "parked_hidden", False)
    got = canvas.look_verdict(st, 100.0)
    assert got["landed"] == "yes" and (got["answered"], got["visible"]) == (2, 1), got
    assert "why" not in got


@pytest.mark.parametrize("outcome,in_view", [("other_lane", None), ("superseded", None), ("expired", None),
                                             ("landed", False)])
def test_a_page_in_front_that_did_not_land_it_is_no(st, outcome, in_view):
    canvas.look_reached(st, 100.0, 1)
    _answer(st, 100.0, "laptop", outcome, True, in_view=in_view)
    assert canvas.look_verdict(st, 100.0)["landed"] == "no"


def test_a_look_nobody_answered_cannot_tell(st):
    canvas.look_reached(st, 100.0, 2)
    got = canvas.look_verdict(st, 100.0)
    assert got["landed"] == "cannot_tell" and (got["reached"], got["answered"]) == (2, 0), got


def test_the_route_keeps_each_pages_answer_for_the_verdict(st, monkeypatch):
    """The real `/canvas/look-outcome` handler records outcome and visibility, not only that the page answered."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(canvas_aio, "_st", lambda request: st)
    canvas.look_reached(st, 100.0, 1)

    async def go():
        app = web.Application()
        app.router.add_post("/canvas/look-outcome", canvas_aio.handle_look_outcome)
        async with TestClient(TestServer(app)) as c:
            for outcome, extra in (("framed", {}), ("landed", {"in_view": True, "seen": 1})):
                r = await c.post("/canvas/look-outcome", json={"at": 100.0, "kind": "clip", "outcome": outcome,
                                                               "lane": "magnus", "view": "laptop1", "visible": True,
                                                               "shown": True, **extra})
                assert r.status == 200
    asyncio.run(go())
    assert canvas.look_verdict(st, 100.0)["landed"] == "yes"


def test_waiting_returns_as_soon_as_it_is_decided_and_at_the_grace_otherwise(st):
    canvas.look_reached(st, 100.0, 1)
    canvas.look_reached(st, 200.0, 1)

    async def go():
        async def later():
            await asyncio.sleep(0.05)
            _answer(st, 100.0, "laptop", "landed", True, in_view=True)
        asyncio.get_running_loop().create_task(later())
        t0 = asyncio.get_running_loop().time()
        decided = await canvas.await_landed(st, 100.0, grace=2.0, step=0.01)
        quick = asyncio.get_running_loop().time() - t0
        undecided = await canvas.await_landed(st, 200.0, grace=0.1, step=0.01)
        return decided, quick, undecided
    decided, quick, undecided = asyncio.run(go())
    # the page in front answered landed at 0.05 s: the say returns then, never the 2 s grace (a reply-time cost he feels)
    assert decided["landed"] == "yes" and quick < 0.3, quick
    assert undecided["landed"] == "cannot_tell"


def test_a_page_in_front_that_did_not_land_it_also_returns_at_once(st):
    canvas.look_reached(st, 300.0, 1)

    async def go():
        async def later():
            await asyncio.sleep(0.05)
            _answer(st, 300.0, "laptop", "other_lane", True)
        asyncio.get_running_loop().create_task(later())
        t0 = asyncio.get_running_loop().time()
        got = await canvas.await_landed(st, 300.0, grace=2.0, step=0.01)
        return got, asyncio.get_running_loop().time() - t0
    got, took = asyncio.run(go())
    assert got["landed"] == "no" and took < 0.3, (got, took)


def test_nothing_is_waited_for_when_no_page_can_answer(st):
    """A look that reached no page (his canvas closed, nothing connected), or whose every page has already answered
    without deciding, has nothing left to wait for: the say returns at once, never after the grace."""
    canvas.look_reached(st, 400.0, 0)
    canvas.look_reached(st, 500.0, 1)
    _answer(st, 500.0, "phone", "parked_hidden", False)

    async def go():
        loop = asyncio.get_running_loop()
        out = []
        for at in (400.0, 500.0):
            t0 = loop.time()
            got = await canvas.await_landed(st, at, grace=2.0, step=0.01)
            out.append((got["landed"], loop.time() - t0))
        return out
    for verdict, took in asyncio.run(go()):
        assert verdict == "cannot_tell" and took < 0.3, (verdict, took)


def test_the_wait_delays_only_the_answer_to_the_agent_never_his_clip(monkeypatch, tmp_path):
    """The real `_speak` with `--show`: the clip (with its look) is already on his socket when the wait for the
    pages' answers begins, so the wait costs the agent's reply time, never a moment of his audio; and the say's
    result carries the verdict."""
    from command_bridge import server

    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    state = server.TunnelState("t", token=None)
    state.lanes = server.lanes_mod.LaneRegistry("magnus")
    state.channel_open, state.cues_enabled, state.muted = True, False, False

    class Sock:
        def __init__(self):
            self.headers = []

        async def send_json(self, payload):
            self.headers.append(payload)

        async def send_bytes(self, data):
            pass
    sock = Sock()
    state.clients.add(sock)
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None: (b"\0\0" * 64, 22050))
    monkeypatch.setattr(server.config, "SPEAK_GRACE_S", 0.0, raising=False)
    seen = {}

    async def fake_await(st_, at, grace, step=0.05):
        seen["clip_out"] = [h for h in sock.headers if h.get("type") == "audio_header" and h.get("show")]
        seen["at"] = at
        return {"landed": "yes", "reached": 1, "answered": 1, "visible": 1}
    monkeypatch.setattr(canvas, "await_landed", fake_await)
    got = asyncio.run(server._speak(state, "look at this one", None, lane="magnus", show="the-frame"))
    assert seen["clip_out"], "the clip with its look was sent before the wait began"
    assert seen["at"] == seen["clip_out"][0]["look_at"]
    assert got["landed"]["landed"] == "yes", got


def test_the_agent_is_told_in_the_pages_own_counts_when_it_cannot_tell(monkeypatch, tmp_path):
    """The CLI: a say whose result says cannot_tell carries that `why` as its next_why, every time (an event, not a
    state: each show is its own); a say that landed carries none of it."""
    import types

    import command_bridge.cli as cli
    from command_bridge import config
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))            # never the real sessions/ (its why memo)
    monkeypatch.setattr(config, "session_dir", lambda: str(tmp_path))
    why = "no page of his in front answered: 2 pages reached, 1 answered, 0 visible; it lands when he brings one forward"
    clip = {"queued": True, "id": "clip-1", "seconds": 1.0, "held_for": 0.9, "held_for_speech": False,
            "delivered": True, "reason": None, "unread": [], "unread_count": 0, "cursor": 7, "running": True}

    def say(result):
        monkeypatch.setattr(cli, "_request", lambda *a, **k: dict(result))
        return cli.cmd_say(types.SimpleNamespace(session="s", text="look", voice=None, now=False, lane="magnus"))
    unseen = {**clip, "landed": {"landed": "cannot_tell", "reached": 2, "answered": 1, "visible": 0, "why": why}}
    assert say(unseen).get("next_why") == why
    assert say(unseen).get("next_why") == why, "every show is its own event: said again"
    seen = say({**clip, "landed": {"landed": "yes", "reached": 1, "answered": 1, "visible": 1}})
    assert "lands when he brings one forward" not in str(seen.get("next_why", ""))


def test_a_page_with_no_view_id_is_one_page_however_often_it_answers(st):
    """mizar: a page that names no view got a new key per answer, so its `framed` then `landed` counted as two answers;
    with two pages reached, the wait ended as if both had answered, before the other page could: a wrong cannot_tell.
    A view-less page is keyed by where it posts from, so its answers are one page's latest word."""
    canvas.look_reached(st, 700.0, 2)
    canvas.look_answered(st, 700.0, None, outcome="framed", visible=False, peer="192.0.2.7")
    canvas.look_answered(st, 700.0, None, outcome="landed", visible=False, in_view=True, peer="192.0.2.7")
    got = canvas.look_verdict(st, 700.0)
    assert (got["reached"], got["answered"]) == (2, 1), got

    async def go():
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        out = await canvas.await_landed(st, 700.0, grace=0.4, step=0.01)
        return out["landed"], loop.time() - t0
    verdict, took = asyncio.run(go())
    assert verdict == "cannot_tell" and took >= 0.35, "the other page still could answer: the wait runs to the grace"


def test_through_the_route_a_view_less_page_answering_twice_is_one_answer(st, monkeypatch):
    """The real handler: a page that sends no view id posts framed then landed; with two pages reached, that is one
    page answered, not two."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(canvas_aio, "_st", lambda request: st)
    canvas.look_reached(st, 800.0, 2)

    async def go():
        app = web.Application()
        app.router.add_post("/canvas/look-outcome", canvas_aio.handle_look_outcome)
        async with TestClient(TestServer(app)) as c:
            for outcome, extra in (("framed", {}), ("landed", {"in_view": True, "seen": 1})):
                r = await c.post("/canvas/look-outcome", json={"at": 800.0, "kind": "clip", "outcome": outcome,
                                                               "lane": "magnus", "visible": False, "shown": True,
                                                               **extra})
                assert r.status == 200
    asyncio.run(go())
    got = canvas.look_verdict(st, 800.0)
    assert (got["reached"], got["answered"]) == (2, 1), got


def test_two_view_less_pages_behind_one_address_never_unland_a_landing(st):
    """mizar: two view-less pages behind ONE address share a key, so a later word overwrote the earlier: a visible
    page's landed replaced by the other tab's other_lane flipped yes to no. A landing in view on a visible page is the
    strongest word a key can hold; a later weaker word never replaces it."""
    canvas.look_reached(st, 900.0, 2)
    canvas.look_answered(st, 900.0, None, outcome="landed", visible=True, in_view=True, peer="192.0.2.2")
    canvas.look_answered(st, 900.0, None, outcome="other_lane", visible=True, peer="192.0.2.2")
    assert canvas.look_verdict(st, 900.0)["landed"] == "yes"


def test_through_the_route_two_view_less_pages_at_two_addresses_are_two_answers(st, monkeypatch):
    """The route keys a view-less page by the request's peer (the test sets it through Request.clone, mizar's way)."""
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    monkeypatch.setattr(canvas_aio, "_st", lambda request: st)
    canvas.look_reached(st, 950.0, 2)

    @web.middleware
    async def peer(request, handler):
        return await handler(request.clone(remote=request.headers.get("X-Test-Peer", request.remote)))

    async def go():
        app = web.Application(middlewares=[peer])
        app.router.add_post("/canvas/look-outcome", canvas_aio.handle_look_outcome)
        async with TestClient(TestServer(app)) as c:
            for addr in ("192.0.2.2", "192.0.2.3"):
                r = await c.post("/canvas/look-outcome", headers={"X-Test-Peer": addr},
                                 json={"at": 950.0, "kind": "clip", "outcome": "framed", "lane": "magnus",
                                       "visible": False, "shown": True})
                assert r.status == 200
    asyncio.run(go())
    got = canvas.look_verdict(st, 950.0)
    assert (got["reached"], got["answered"]) == (2, 2), got


def test_the_memory_of_looks_is_bounded(st):
    for i in range(100):
        canvas.look_reached(st, float(i), 1)
    assert len(st.look_answers) <= canvas.LOOK_ANSWERS_KEPT
