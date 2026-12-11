"""A turn a background watch took and nobody read is never lost (his 28389, "I want you to increase your effort to
high": a background watch printed it to a file nobody read, the foreground watch two seconds later found it consumed
and returned quiet, and he was never answered).

The rule: nothing changes for background watches. A FOREGROUND watch also returns, marked `redelivered`, every turn a
background watch of the lane took that has not been seen; and `say` refuses with their full text (which counts as
reading them) unless it carries `--seen` at or past them, which every watch result's `next_say` does.

NO SERVER IS STARTED: the CLI half runs against a scripted fake (test_watch's shape), the server half against this
test's own TunnelState, in-process."""
from __future__ import annotations

import asyncio
import json
import types
from typing import Any, cast

import pytest

import command_bridge.cli as cli
from command_bridge import server, store

# ---- the CLI: a foreground watch reads again from the earliest unseen turn -----------------------------------------

def _turn(tid, text="hello"):
    return {"id": tid, "session": "s", "text": text, "addressed": True, "final": True, "lane": "magnus"}


QUIET = {"clients": 1, "capturing": True, "muted": False, "channel_open": True, "verbose": False,
         "watch_open": False, "user_speaking": False, "speech_active": False, "speech_pending": 0}


class Fake:
    """`/watching` answers with `redeliver_since`; the turn log holds turns 5 and 6; every post is recorded."""

    def __init__(self, redeliver_since=None):
        self.redeliver_since = redeliver_since
        self.posts: list[tuple[str, Any]] = []
        self.cursors: list[int] = []

    def request(self, session, path, payload=None):
        self.posts.append((path, payload))
        if path == "/watching" and payload and payload.get("open") and self.redeliver_since is not None:
            return {"redeliver_since": self.redeliver_since}
        return QUIET if path == "/status" else {}

    def watch(self, session, cursor, timeout=0.0, addressed_only=True, lane=None, default_lane=None):
        self.cursors.append(cursor)
        got = [t for t in (_turn(5, "I want you to increase your effort to high."), _turn(6)) if t["id"] > cursor]
        return (got, got[-1]["id"]) if got else ([], cursor)

    def install(self, monkeypatch):
        monkeypatch.setattr(cli, "_request", self.request)
        monkeypatch.setattr(cli.store, "watch", self.watch)
        return self


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))


def _args(**kw):
    base = {"session": "s", "since": 5, "force": False, "timeout": 0.3, "all_turns": False, "lane": "magnus",
            "background": False}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _consumed(fake):
    return [p for path, p in fake.posts if path == "/consumed"]


def test_a_foreground_watch_hands_back_the_turn_a_background_watch_took(monkeypatch):
    fake = Fake(redeliver_since=4).install(monkeypatch)
    out = cli.cmd_watch(_args())
    assert fake.cursors[0] == 4, "it reads again from just before the earliest unseen turn"
    assert [(t["id"], t.get("redelivered", False)) for t in out["turns"]] == [(5, True), (6, False)]
    assert _consumed(fake)[0]["turn_ids"] == [5, 6] and "background" not in _consumed(fake)[0]


def test_a_background_watch_never_rewinds_and_says_it_is_background(monkeypatch):
    fake = Fake(redeliver_since=4).install(monkeypatch)
    out = cli.cmd_watch(_args(background=True))
    assert fake.cursors[0] == 5
    assert [t["id"] for t in out["turns"]] == [6] and not out["turns"][0].get("redelivered")
    assert _consumed(fake)[0]["background"] is True and _consumed(fake)[0]["turn_ids"] == [6]
    opens = [p for path, p in fake.posts if path == "/watching" and p.get("open")]
    assert opens[0]["background"] is True


def test_a_background_result_with_turns_carries_the_reply_with_seen(monkeypatch):
    Fake().install(monkeypatch)
    out = cli.cmd_watch(_args(background=True))
    assert out["next_say"] == f"command-bridge say --session s --lane magnus --seen {out['cursor']} \"<your reply>\""


def test_a_foreground_result_carries_no_next_say(monkeypatch):
    """Its turns are never unseen, so a plain say is the same reply and the field would only cost words."""
    Fake().install(monkeypatch)
    assert "next_say" not in cli.cmd_watch(_args())


def test_an_explicit_since_is_sent_as_seen_and_a_cursor_from_the_lane_is_not(monkeypatch):
    fake = Fake().install(monkeypatch)
    cli.cmd_watch(_args(since=6))
    assert [p for path, p in fake.posts if path == "/watching" and p.get("open")][0]["seen"] == 6
    fake2 = Fake().install(monkeypatch)
    cli.cmd_watch(_args(since=6, since_from_lane=True))
    assert "seen" not in [p for path, p in fake2.posts if path == "/watching" and p.get("open")][0]


def test_say_sends_seen(monkeypatch):
    sent: dict[str, Any] = {}

    def req(session, path, payload=None, **_k):
        if path == "/say":
            sent.update(payload or {})
        return {}
    monkeypatch.setattr(cli, "_request", req)
    monkeypatch.setattr(cli, "_brief_failed_refusal", lambda args: None)
    args = cli.build_parser().parse_args(["say", "--lane", "magnus", "--seen", "28389", "--now", "Done."])
    cli._resolve_message(args)
    cli._say(args)
    assert sent.get("seen") == 28389


# ---- the server: what is unseen, and the say gate -------------------------------------------------------------------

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
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(server.tts, "synthesize", lambda text, voice=None, speed=None, pause=None:
                        (text.encode("utf-8") * 200, 22050))
    st = server.TunnelState("t", token=None)
    st.lanes = server.lanes_mod.LaneRegistry("magnus")
    st.lanes.switch("magnus")
    st.channel_open = True
    st.cues_enabled = False
    for i in range(3):
        store.append_turn(session="t", text=f"turn {i}?", t_start=0, t_end=1, addressed=True, lane="magnus",
                          stamp_lane=True)
    st.consumed_cursor = 2
    st.lane_consumed["magnus"] = 2
    return st


def _post(handler, state, body):
    resp = asyncio.run(handler(cast(Any, _Req(state, body))))
    return resp.status, json.loads(resp.text or "{}")


def test_a_background_consume_is_unseen_and_a_foreground_open_is_told_where_to_read_again(state):
    _post(server.handle_consumed, state, {"cursor": 2, "lane": "magnus", "turn_ids": [1, 2], "background": True})
    assert state.lane_bg_unseen["magnus"] == [1, 2]
    _s, out = _post(server.handle_watching, state, {"open": True, "lane": "magnus", "watch_id": "w2"})
    assert out["redeliver_since"] == 0
    _s, out = _post(server.handle_watching, state, {"open": True, "lane": "magnus", "watch_id": "w3",
                                                   "background": True})
    assert "redeliver_since" not in out, "a background watch's result may go unread again"


def test_an_explicit_since_at_or_past_a_turn_counts_as_seen(state):
    """A watch run with `--since N` is the agent saying it read through N: nothing there is handed back."""
    state.lane_bg_unseen["magnus"] = [1, 2]
    _s, out = _post(server.handle_watching, state, {"open": True, "lane": "magnus", "watch_id": "w2", "seen": 1})
    assert out["redeliver_since"] == 1 and state.lane_bg_unseen["magnus"] == [2]
    _s, out = _post(server.handle_watching, state, {"open": True, "lane": "magnus", "watch_id": "w3", "seen": 2})
    assert "redeliver_since" not in out and "magnus" not in state.lane_bg_unseen


def test_a_foreground_consume_clears_what_it_handed_over(state):
    state.lane_bg_unseen["magnus"] = [1, 2]
    _post(server.handle_consumed, state, {"cursor": 2, "lane": "magnus", "turn_ids": [1]})
    assert state.lane_bg_unseen["magnus"] == [2]
    _post(server.handle_consumed, state, {"cursor": 2, "lane": "magnus", "turn_ids": [2]})
    assert "magnus" not in state.lane_bg_unseen


def test_a_say_without_seen_is_refused_with_the_text_and_that_counts_as_read(state):
    state.lane_bg_unseen["magnus"] = [1]
    status, out = _post(server.handle_say, state, {"text": "Done.", "lane": "magnus"})
    assert status == 428 and out["code"] == server.config.UNREAD_REFUSAL_CODE
    assert [t["text"] for t in out["unread"]] == ["turn 1?"] and out["marked_read"] is True
    assert "magnus" not in state.lane_bg_unseen
    status, _ = _post(server.handle_say, state, {"text": "Done.", "lane": "magnus"})
    assert status == 200, "the worst case is one refusal"


def test_a_say_carrying_seen_at_or_past_them_passes_and_one_short_of_them_is_refused(state):
    state.lane_bg_unseen["magnus"] = [1, 2]
    status, out = _post(server.handle_say, state, {"text": "Done.", "lane": "magnus", "seen": 1})
    assert status == 428 and [t["id"] for t in out["unread"]] == [2]
    state.lane_bg_unseen["magnus"] = [1, 2]
    status, _ = _post(server.handle_say, state, {"text": "Done.", "lane": "magnus", "seen": 2})
    assert status == 200 and "magnus" not in state.lane_bg_unseen


def test_unseen_survives_a_graceful_restart_as_ids_only(state, tmp_path):
    state.lane_bg_unseen["magnus"] = [1, 2]
    server._persist_held(state)
    raw = open(server._held_path("t"), "rb").read()
    assert b"turn 1?" not in raw, "his words are never kept in the restart file"
    fresh = server.TunnelState("t", token=None)
    server._restore_held(fresh)
    assert fresh.lane_bg_unseen == {"magnus": [1, 2]}
