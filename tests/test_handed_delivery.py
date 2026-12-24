"""What a watch is handed survives the watch dying before it printed (lyra's code reading).

Briefs, alerts and the expired / played notices were popped the moment a watch asked for them. A watch killed or
superseded between that request and its printed result (harnesses do both) took them with it, and the CLI read the
loss as "no context". JJ: "Yeah, perfect, do it."; vela: at-least-once with the watch's id, ack after
the result is printed and flushed, redelivered marked, and a CLI and a server from either side of the change still
deliver, because the two go live at different times.

Server endpoints are driven directly; the watch loop runs against a scripted `_request`, as test_watch_idle does.
"""
import asyncio
import json
import types

import pytest

from command_bridge import cli, server

# ------------------------------------------------------------------ the server


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token=None, gate_enabled=False)


def _call(handler, state, body):
    async def go():
        return json.loads((await handler(_Req(state, body))).body)
    return asyncio.run(go())


def _open(st, wid, lane="vela"):
    """A watch opening on the lane: it becomes the lane's owner, and is handed the expired / played notices."""
    return _call(server.handle_watching, st, {"open": True, "lane": lane, "watch_id": wid})


def _brief(st, text, lane="vela"):
    _call(server.handle_brief, st, {"lane": lane, "text": text})


def test_a_watch_that_dies_after_the_take_loses_no_brief(monkeypatch, tmp_path):
    """The bug: w1 takes the brief and dies before printing; the next watch must still get it, marked."""
    st = _state(monkeypatch, tmp_path)
    _brief(st, "[from magnus] ship it")
    _open(st, "w1")
    assert [b["text"] for b in _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})["context"]] \
        == ["[from magnus] ship it"]
    # w1 is killed here: no ack. The agent re-arms.
    _open(st, "w2")
    again = _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w2"})["context"]
    assert [(b["text"], b.get("redelivered")) for b in again] == [("[from magnus] ship it", True)]


def test_an_acked_brief_is_gone_and_never_handed_twice(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    _brief(st, "one")
    _open(st, "w1")
    first = _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})["context"]
    assert [b["text"] for b in first] == ["one"] and "redelivered" not in first[0]
    assert "_handed_to" not in first[0], "the mark is the server's, never the agent's"
    assert _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})["context"] == [], \
        "the same watch is never handed the same brief twice"
    assert _call(server.handle_handed_ack, st, {"lane": "vela", "watch_id": "w1", "kinds": ["context"]}
                 )["acked"] == {"context": 1}
    _open(st, "w2")
    assert _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w2"})["context"] == []


def test_a_brief_out_with_the_live_watch_does_not_count_as_pending_and_does_once_that_watch_is_gone(monkeypatch,
                                                                                                    tmp_path):
    """Counted while its watch holds it, it would wake the very watch holding it; once that watch is gone, it must
    wake the next one."""
    st = _state(monkeypatch, tmp_path)
    _brief(st, "one")
    assert st.snapshot()["lane_briefs_pending"] == {"vela": 1}
    _open(st, "w1")
    _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})
    assert st.snapshot()["lane_briefs_pending"] == {}
    _open(st, "w2")
    assert st.snapshot()["lane_briefs_pending"] == {"vela": 1}


def test_a_brief_queued_after_the_take_is_not_acked_with_it(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    _brief(st, "before")
    _open(st, "w1")
    _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})
    _brief(st, "after")
    _call(server.handle_handed_ack, st, {"lane": "vela", "watch_id": "w1", "kinds": ["context"]})
    _open(st, "w2")
    assert [b["text"] for b in _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w2"})["context"]] \
        == ["after"]


def test_an_old_cli_that_names_no_watch_is_handed_once_as_before(monkeypatch, tmp_path):
    """Old CLI, new server: no `watch_id` on the take, so it pops, or an old CLI would pin its briefs forever."""
    st = _state(monkeypatch, tmp_path)
    _brief(st, "one")
    assert [b["text"] for b in _call(server.handle_briefs_take, st, {"lane": "vela"})["context"]] == ["one"]
    assert _call(server.handle_briefs_take, st, {"lane": "vela"})["context"] == []
    assert st.snapshot()["lane_briefs_pending"] == {}


def _alert(lead="vela", kind="frame_edited"):
    return {"lead": lead, "lane": lead, "kind": kind, "at": 1.0}


def test_an_alert_survives_a_watch_that_dies_after_the_take(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    monkeypatch.setattr(st.alert_tracker, "current", lambda a: True)
    server.queue_alerts(st, [_alert()])
    _open(st, "w1")
    assert len(_call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w1"})["alerts"]) == 1
    _open(st, "w2")
    again = _call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w2"})["alerts"]
    assert len(again) == 1 and again[0].get("redelivered") is True
    _call(server.handle_handed_ack, st, {"lane": "vela", "watch_id": "w2", "kinds": ["alerts"]})
    assert _call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w2"})["alerts"] == []
    assert st.snapshot()["lane_alerts_pending"] == {}


def test_an_ended_alert_episode_still_leaves_the_queue_at_take(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    monkeypatch.setattr(st.alert_tracker, "current", lambda a: False)
    server.queue_alerts(st, [_alert()])
    _open(st, "w1")
    out = _call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w1"})
    assert out["alerts"] == [] and out["dropped"] == 1 and st.lane_alerts == {}


@pytest.mark.parametrize("kind,queue", [("expired", "lane_expired"), ("played", "lane_played")])
def test_a_notice_handed_at_open_survives_a_watch_that_dies_before_printing(kind, queue, monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    getattr(st, queue).setdefault("vela", []).append({"clip": "c1", "text": "the release is green"})
    assert [n["clip"] for n in _open(st, "w1")[kind]] == ["c1"]
    assert kind not in _open(st, "w1"), "the same watch re-opening is not handed it again"
    again = _open(st, "w2")[kind]                 # w1 died: its replacement opens
    assert [(n["clip"], n.get("redelivered")) for n in again] == [("c1", True)]
    _call(server.handle_handed_ack, st, {"lane": "vela", "watch_id": "w2", "kinds": [kind]})
    assert kind not in _open(st, "w3")


def test_an_ack_takes_only_the_kinds_the_result_carried(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    monkeypatch.setattr(st.alert_tracker, "current", lambda a: True)
    _brief(st, "one")
    server.queue_alerts(st, [_alert()])
    _open(st, "w1")
    _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})
    _call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w1"})
    _call(server.handle_handed_ack, st, {"lane": "vela", "watch_id": "w1", "kinds": ["context"]})
    _open(st, "w2")
    assert _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w2"})["context"] == []
    assert len(_call(server.handle_alerts_take, st, {"lane": "vela", "watch_id": "w2"})["alerts"]) == 1


def test_a_reopen_mid_watch_hands_over_without_claiming_the_lane(monkeypatch, tmp_path):
    """`take_as` names who is handed the notices; only `watch_id` makes a watch the lane's owner."""
    st = _state(monkeypatch, tmp_path)
    _open(st, "w2")
    st.lane_expired.setdefault("vela", []).append({"clip": "c1"})
    got = _call(server.handle_watching, st, {"open": True, "lane": "vela", "take_as": "w1"})
    assert [n["clip"] for n in got["expired"]] == ["c1"]
    assert st.lane_watch_ids["vela"] == "w2"
    assert [n["clip"] for n in st.lane_expired.get("vela", [])] == ["c1"], "kept until w1 acks it, not popped"


def test_a_bad_ack_is_refused(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    assert _call(server.handle_handed_ack, st, {"lane": "vela", "kinds": ["context"]})["code"] == "bad_request"


def test_handed_briefs_cross_a_graceful_restart(monkeypatch, tmp_path):
    """A brief handed to a watch the restart killed is waiting again on the new server (nobody owns the lane yet)."""
    st = _state(monkeypatch, tmp_path)
    _brief(st, "one")
    _open(st, "w1")
    _call(server.handle_briefs_take, st, {"lane": "vela", "watch_id": "w1"})
    server._persist_held(st)
    st2 = server.TunnelState("t", token=None, gate_enabled=False)
    asyncio.run(server._restore_held_on_startup({"state": st2}))
    assert st2.snapshot()["lane_briefs_pending"] == {"vela": 1}
    got = _call(server.handle_briefs_take, st2, {"lane": "vela", "watch_id": "w9"})["context"]
    assert [(b["text"], b.get("redelivered")) for b in got] == [("one", True)]


# ------------------------------------------------------------------ the CLI


NOW = 1_800_000_000.0


def _status(**kw):
    base = {"clients": 1, "capturing": True, "muted": False, "channel_open": True, "verbose": False,
            "watch_open": False, "user_speaking": False, "speech_active": False, "speech_pending": 0,
            "utterance_open": False, "lane": "vela", "lanes": ["vela", "electra"], "default_lane": "vela",
            "lane_last_played": {}, "lane_idle_fired": {}, "lane_unanswered": {}, "lane_holds_turns": {},
            "lane_states": {"vela": "idle"}, "lane_waiting": {}}
    base.update(kw)
    return base


class Fake:
    """A server for the watch loop. `old=True` is one from before the ack: it pops on take, has no /handed/ack."""

    def __init__(self, briefs, old=False):
        self.briefs, self.old, self.posts = list(briefs), old, []

    def request(self, session, path, payload=None):
        if path == "/status":
            return _status()
        self.posts.append((path, payload))
        if path == "/briefs/take":
            out, self.briefs = [{"text": t} for t in self.briefs], []
            return {"context": out}
        if path == "/handed/ack" and self.old:
            return {"error": "404: Not Found"}
        return {}

    def install(self, monkeypatch, tmp_path):
        monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
        monkeypatch.setattr(cli, "_request", self.request)
        monkeypatch.setattr(cli.store, "watch", lambda *a, **k: ([], a[1] if len(a) > 1 else k.get("cursor")))
        monkeypatch.setattr(cli.time, "time", lambda: NOW)
        monkeypatch.setattr(cli, "_backoff_cap", lambda *a, **k: 0.3)
        return self


def _run_watch(capsys):
    code = cli.main(["watch", "--session", "s", "--lane", "vela", "--since", "5", "--context", "--json"])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.mark.parametrize("old", [False, True], ids=["new server", "old server"])
def test_the_watch_names_itself_on_the_take_and_acks_after_printing(old, monkeypatch, tmp_path, capsys):
    """New CLI against a new server (acks what it printed) and against an old one (the ack 404s, the brief still
    arrives, nothing raises)."""
    fake = Fake(["[from magnus] go"], old=old).install(monkeypatch, tmp_path)
    code, out = _run_watch(capsys)
    assert code == 0 and [c["text"] for c in out["context"]] == ["[from magnus] go"]
    take = next(p for path, p in fake.posts if path == "/briefs/take")
    ack = [p for path, p in fake.posts if path == "/handed/ack"]
    assert ack == [{"watch_id": take["watch_id"], "kinds": ["context"], "lane": "vela"}]
    assert [path for path, _ in fake.posts].index("/handed/ack") > [path for path, _ in fake.posts].index(
        "/briefs/take")


@pytest.mark.parametrize("form,mark", [((), "BRIEF"), (("--json",), '"context"')], ids=["lines", "json"])
def test_a_watch_killed_before_it_printed_acks_nothing(form, mark, monkeypatch, tmp_path, capsys):
    fake = Fake(["[from magnus] go"]).install(monkeypatch, tmp_path)

    def dies(*a, **k):
        raise KeyboardInterrupt
    real_print = print
    monkeypatch.setattr("builtins.print", lambda *a, **k: dies() if a and mark in str(a[0]) else real_print(*a, **k))
    with pytest.raises(KeyboardInterrupt):
        cli.main(["watch", "--session", "s", "--lane", "vela", "--since", "5", "--context", *form])
    assert not any(path == "/handed/ack" for path, _ in fake.posts)


class _FullDisk:
    """A stdout that takes the write into its buffer and fails the flush, as a full disk does."""
    encoding = "utf-8"

    def write(self, s):
        return len(s)

    def flush(self):
        raise OSError(28, "No space left on device")

    def reconfigure(self, **kw):
        pass


def test_a_result_whose_flush_failed_acks_nothing(monkeypatch, tmp_path):
    """stdout gone (a closed pipe, a full disk): `main` swallows the flush error, so the ack must not follow it."""
    fake = Fake(["[from magnus] go"]).install(monkeypatch, tmp_path)
    monkeypatch.setattr(cli.sys, "stdout", _FullDisk())
    cli.main(["watch", "--session", "s", "--lane", "vela", "--since", "5", "--context"])
    assert any(path == "/briefs/take" for path, _ in fake.posts)
    assert not any(path == "/handed/ack" for path, _ in fake.posts)


def test_no_ack_for_a_superseded_watch_or_a_result_that_carried_none(monkeypatch):
    posts = []
    monkeypatch.setattr(cli, "_request", lambda s, path, payload=None: posts.append((path, payload)) or {})
    monkeypatch.setattr(cli, "_HANDED_TO", "w1")
    args = types.SimpleNamespace(session="s", lane="vela")
    cli._ack_handed(args, {"reason": "superseded", "context": [{"text": "x"}]})
    cli._ack_handed(args, {"reason": "quiet"})
    cli._ack_handed(args, {"code": "server_restarting", "context": [{"text": "x"}]})
    assert posts == []
    cli._ack_handed(args, {"reason": "context", "context": [{"text": "x"}], "expired": [{"clip": "c"}]})
    assert posts == [("/handed/ack", {"watch_id": "w1", "kinds": ["context", "expired"], "lane": "vela"})]
