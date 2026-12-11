"""The `sunflower ²` tab's lines between agents: the gatherer's `message` events, mapped to lanes.

JJ: "I see the Sunflower two working fine. I haven't seen the communications between agents though."
The old tab draws a brief between two lanes from the server's own `brief` push (spec 060); `sunflower ²` now draws the
same line from the gatherer's stream (spec 005 FR10, FR11), followed by the server and handed to the page with each
`/fleet/gatherer` answer.

`tests/fixtures/gatherer-messages-v1.json` is a recorded slice of the live `GET /events` (6,000 events),
its 417 `message` events kept, with the entities its parties need for the mapping. Scrubbed: every id is a fake,
consistent across events and entities; agent names (the roster's) and channels are as recorded, times and lengths invented in that order; every
file, command and description is dropped. Hand-counted from it: 82 notes, of which 18 vela -> vela and 1 magnus ->
magnus run inside one lane (a sub-agent and its session), leaving 63 lines.
"""
import asyncio
import collections
import json
import os
import time

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from command_bridge import gatherer_board as gb
from command_bridge import server

REAL_FETCH = gb.fetch_entities        # at import, before conftest's stand-in replaces it for each test

FIX = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "gatherer-messages-v1.json"), encoding="utf-8"))
DOC, EVENTS = FIX["entities"], FIX["events"]
ROOT = {a["name"]: a["id"] for a in DOC["agents"] if not a["parent"] and a["name"]}
TOKEN = "probe-token"


def test_notes_between_two_lanes_are_lines_and_nothing_else_is():
    lines = gb.message_lanes(EVENTS, DOC, [])
    pairs = collections.Counter((m["from"], m["to"]) for m in lines)
    assert len(lines) == 63
    assert pairs[("vega", "phoenix")] == 15 and pairs[("vela", "magnus")] == 13 and pairs[("lyra", "magnus")] == 9
    assert all(m["from"] != m["to"] and m["channel"] in ("note", "mail") for m in lines)
    seqs = {e["seq"]: e for e in EVENTS}
    assert all(seqs[m["seq"]]["channel"] == m["channel"] for m in lines)
    # spawn and return (a lane and its own sub-agent), speech, prompt and reply (a person): no line
    assert not {seqs[m["seq"]]["channel"] for m in lines} & {"spawn", "return", "speech", "prompt", "reply"}


def test_only_agent_to_agent_channels_draw_whatever_the_parties():
    """A line is a note or mail between two agents. Even between two lanes, a spawn, a return or any word with a
    person draws nothing: the old tab draws briefs, not launches or speech."""
    for ch in ("spawn", "return", "speech", "prompt", "reply"):
        ev = {"seq": 1, "t": 1.0, "kind": "message", "from": ROOT["vega"], "to": [ROOT["phoenix"]], "channel": ch}
        assert gb.message_lanes([ev], DOC, []) == [], ch
    ev = {"seq": 1, "t": 1.0, "kind": "message", "from": ROOT["vega"], "to": [ROOT["phoenix"]], "channel": "mail"}
    assert len(gb.message_lanes([ev], DOC, [])) == 1


def test_a_sub_agents_note_is_its_lanes():
    """A sub-agent is no node on the tree: its note to another lane is drawn from its own lane."""
    by_id = {a["id"]: a for a in DOC["agents"]}

    def lane(a):
        while a["parent"]:
            a = by_id[a["parent"]]
        return a["name"]
    sub = next(a for a in DOC["agents"] if a["parent"] and lane(a) not in (None, "phoenix"))
    ev = {"seq": 1, "t": 1.0, "kind": "message", "from": sub["id"], "to": [ROOT["phoenix"]], "channel": "note"}
    assert gb.message_lanes([ev], DOC, []) == [{"seq": 1, "t": 1.0, "from": lane(sub), "to": "phoenix",
                                                "channel": "note"}]


def test_lanes_are_the_registrys_first_as_the_board_maps_them():
    reg = [{"lane": "vega-renamed", "session_id": ROOT["vega"], "registered_at": "2026-11-04T09:00:00"}]
    pairs = {(m["from"], m["to"]) for m in gb.message_lanes(EVENTS, DOC, reg)}
    assert ("vega-renamed", "phoenix") in pairs and ("vega", "phoenix") not in pairs


def test_an_address_is_a_lane_only_when_it_names_one():
    evs = [{"seq": 1, "t": 1.0, "kind": "message", "from": ROOT["vega"], "channel": "mail",
            "to": [{"kind": "address", "value": "magnus"}, {"kind": "address", "value": "nobody-by-that-name"},
                   "person"]}]
    assert [(m["from"], m["to"]) for m in gb.message_lanes(evs, DOC, [])] == [("vega", "magnus")]


def test_sse_text_parses_in_any_cut_and_a_bad_block_is_dropped():
    text = "".join(f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n" for e in EVENTS[:5]) + "data: {not json\n\n"
    for cut in (1, 37, 500, len(text) - 3):
        got, tail = gb.parse_sse(text[:cut])
        more, tail = gb.parse_sse(tail + text[cut:])
        assert [d["seq"] for _i, _k, d in got + more] == [e["seq"] for e in EVENTS[:5]] and tail == ""
    assert gb.parse_sse("event: error\ndata: {\"oldest\": 3}\n\n")[0] == [(None, "error", {"oldest": 3})]


def test_the_ring_is_bounded_ordered_and_keeps_only_messages():
    ring = gb.MessageRing(keep=10)
    for i in range(1, 40):
        ring.add({"seq": i, "kind": "message" if i % 2 else "call"})
    ring.add({"seq": 5, "kind": "message"})                               # an old seq again: dropped
    assert ring.last == 39 and len(ring.events) == 10
    assert [e["seq"] for e in ring.since(30)] == [31, 33, 35, 37, 39]


def test_the_server_follows_the_stream_and_hands_the_page_its_lines(monkeypatch, tmp_path):
    """Real `build_app` in front of a stub gatherer. The follower's first connect REPLAYS a bounded window (the
    snapshot's `seq` less REPLAY_EVENTS, no older than its `oldest`): an old command end in it reaches the ring (a
    restart keeps the dots' last ends), an old note in it is history and never reaches the page. Then the recorded
    slice's notes stream live, then the stream drops. The page's first poll gets no backlog; the next, with the cursor
    it was given, gets the live lines, each once; the reconnect sends `Last-Event-ID`; the token never goes upstream."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_REGISTRY", str(tmp_path / "panes"))
    monkeypatch.setattr(server, "GATHERER_FOLLOW_RETRY_S", 0.1)
    # the route reads the board's own document (fleet._gatherer_doc): its real fetch, from the stub gatherer below
    monkeypatch.setattr(gb, "fetch_entities", REAL_FETCH)
    notes = [e for e in EVENTS if e["channel"] == "note"][:20]
    first_seq = notes[0]["seq"]
    snap_seq, oldest = notes[-1]["seq"] + gb.REPLAY_EVENTS // 2, 5
    old_t = 1_000_000.0                               # long before now: history
    drawn = next(e for e in notes if gb.message_lanes([e], DOC, []))   # one that would draw a line, if handed over
    replay = [{**drawn, "seq": first_seq - 3, "t": old_t},             # an old note
              {"seq": first_seq - 2, "t": old_t, "kind": "call", "agent": ROOT["vega"], "cmd": "git", "sub": "status",
               "call": "c-old", "bg": False},
              {"seq": first_seq - 1, "t": old_t + 4, "kind": "result", "agent": ROOT["vega"], "call": "c-old",
               "duration_s": 4.0, "outcome": "error"}]
    connects: list = []

    async def entities(request):
        return web.json_response({**DOC, "seq": snap_seq, "oldest": oldest})

    async def events(request):
        connects.append({"query": request.query_string, "last": request.headers.get("Last-Event-ID"),
                         "auth": request.headers.get("Authorization")})
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        start = int(connects[-1]["last"] or request.query.get("since") or 0)
        await asyncio.sleep(0.1)                      # after the page's first poll: its cursor is 0, so the replayed
        for e in replay:                              # note is after it and only its age keeps it from the page
            if e["seq"] > start:
                await resp.write(f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n".encode())
        await asyncio.sleep(0.3)                      # after the page's first poll: live
        for e in notes:
            if e["seq"] > start:
                live = {**e, "t": time.time()}
                await resp.write(f"id: {e['seq']}\ndata: {json.dumps(live)}\n\n".encode())
        await asyncio.sleep(0.2)
        return resp                                   # the stream drops; the follower comes back

    async def go():
        up = web.Application()
        up.router.add_get("/entities", entities)
        up.router.add_get("/events", events)
        upstream = TestServer(up)
        await upstream.start_server()
        monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", str(upstream.make_url("/")))
        client = TestClient(TestServer(server.build_app("t", token=TOKEN)), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await client.start_server()
        try:
            first = await (await client.get(f"/fleet/gatherer?token={TOKEN}")).json()
            assert first["messages"] == [] and first["msg_seq"] == 0        # before the replay: the cursor is 0
            cursor, got = first["msg_seq"], []
            for _ in range(40):
                await asyncio.sleep(0.1)
                p = await (await client.get(f"/fleet/gatherer?token={TOKEN}&msg_since={cursor}")).json()
                got += p["messages"]
                cursor = p["msg_seq"]
                if len(connects) >= 2 and got:
                    break
            want = gb.message_lanes(notes, DOC, [])
            assert want and [(m["from"], m["to"], m["seq"]) for m in got] == \
                [(m["from"], m["to"], m["seq"]) for m in want]                   # each once, in order
            assert len(connects) >= 2 and connects[0]["last"] is None and connects[1]["last"] == str(notes[-1]["seq"])
            assert connects[0]["query"] == f"since={max(oldest, snap_seq - gb.REPLAY_EVENTS)}"   # a bounded replay
            assert all(c["query"] == "" for c in connects[1:])                                 # then the cursor
            assert all(c["auth"] is None and TOKEN not in json.dumps(c) for c in connects)
            # the replayed end is kept (a restart keeps the dots' last ends); the replayed note was never handed over
            assert [(e["cmd"], e["sub"], e["outcome"]) for e in gb.STREAM.ended] == [("git", "status", "error")]
            assert all(m["seq"] != first_seq - 3 for m in got)
            # a page opened now starts from now: no backlog of lines already drawn and gone
            fresh = await (await client.get(f"/fleet/gatherer?token={TOKEN}")).json()
            assert fresh["messages"] == [] and fresh["msg_seq"] >= notes[-1]["seq"]
        finally:
            await client.close()
            await upstream.close()

    asyncio.run(go())
