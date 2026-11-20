"""`say --wait` decisions (magnus's fleet actions, item 2; vela 2026-11-13 17:32: tests and the pure function
first). The invariant that matters most: words he said are never spoken past; an `unread_turns` refusal is
returned, never retried."""
import pytest

from command_bridge import say_wait as sw


@pytest.mark.parametrize("value, want", [
    (None, 120.0), ("", 120.0), ("90", 90.0), (45, 45.0),
    ("0", 1.0), ("-5", 1.0), ("0.2", 1.0),           # the floor
    ("900", 600.0), ("1e9", 600.0),                   # the ceiling
    ("inf", 120.0), ("nan", 120.0), ("-inf", 120.0), ("soon", 120.0),
])
def test_wait_max_is_parsed_clamped_and_never_infinite(value, want):
    assert sw.parse_wait_max(value) == want


def test_the_default_and_bounds_are_the_decided_literals():
    assert (sw.WAIT_MAX_DEFAULT_S, sw.WAIT_MAX_FLOOR_S, sw.WAIT_MAX_CEILING_S) == (120.0, 1.0, 600.0)


def test_unread_turns_are_returned_never_retried_whatever_the_time_left():
    refused = {"ok": False, "code": "unread_turns", "marked_read": True, "turns": [{"id": 9, "text": "wait"}]}
    for waited in (0.0, 5.0, 119.0, 500.0):
        assert sw.next_step(refused, waited, 120.0) == "unread"


def test_him_still_talking_waits_while_there_is_time():
    refused = {"ok": False, "code": "user_speaking"}
    assert sw.next_step(refused, 0.0, 120.0) == "wait"
    assert sw.next_step(refused, 119.9, 120.0) == "wait"


def test_him_still_talking_at_the_limit_gives_up():
    refused = {"ok": False, "code": "user_speaking"}
    assert sw.next_step(refused, 120.0, 120.0) == "gave_up"
    assert sw.next_step(refused, 300.0, 120.0) == "gave_up"


@pytest.mark.parametrize("result", [
    {"ok": True, "spoke": True, "clip": "c1"},
    {"ok": True, "spoke": False, "held_off_lane": True},           # held for a lane he is not on: not ours to wait
    {"ok": False, "code": "no_lane", "remedy": "..."},             # waiting can't fix these
    {"ok": False, "code": "server_restarting"},
    {},
    None,
])
def test_anything_else_is_returned_as_it_is(result):
    assert sw.next_step(result, 0.0, 120.0) == "done"


# ---- the loop in the CLI: a fake `_say` (which records its own refusals, as the real one does), a fake
# `/status` and a fake clock, so nothing waits and no server is needed ---------------------------------------

import types  # noqa: E402

from command_bridge import cli  # noqa: E402

SPEAKING = {"spoke": False, "code": "user_speaking", "error": "he is speaking"}
UNREAD = {"spoke": False, "code": "unread_turns", "error": "unread", "marked_read": True,
          "turns": [{"id": 7, "text": "actually, stop"}]}
SPOKE = {"spoke": True, "id": "clip-1"}


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    r = types.SimpleNamespace(results=[], statuses=[], says=0, t=0.0)

    def fake_say(args):
        r.says += 1
        res = dict(r.results.pop(0) if r.results else r.last)
        r.last = res
        cli._record_unspoken(args, res)        # the real `_say` writes a refusal down here
        return res

    def fake_request(session, path, payload=None):
        assert path == "/status"
        return r.statuses.pop(0) if r.statuses else {"reply_held": False}

    def sleep(s):
        r.t += s

    r.last = SPOKE
    monkeypatch.setattr(cli, "_say", fake_say)
    monkeypatch.setattr(cli, "_request", fake_request)
    r.run = lambda wait_max=None: cli._say_waiting(
        types.SimpleNamespace(session="t", lane="procyon", wait=True, wait_max=wait_max),
        clock=lambda: r.t, sleep=sleep)
    r.unspoken = lambda: cli._take_unspoken(types.SimpleNamespace(session="t", lane="procyon"))
    return r


def test_waits_out_his_talking_then_speaks_and_leaves_no_unspoken(rig):
    rig.results = [SPEAKING, SPOKE]
    rig.statuses = [{"reply_held": True}, {"reply_held": True}, {"reply_held": False}]
    out = rig.run()
    assert out["spoke"] is True and out["tries"] == 2 and out["waited_s"] == 1.5
    assert rig.unspoken() == []              # waited out and spoken: not a say he missed


def test_unread_words_come_back_at_once_and_are_never_spoken_past(rig):
    rig.results = [UNREAD]
    out = rig.run()
    assert out["code"] == "unread_turns" and out["turns"] == UNREAD["turns"] and out["tries"] == 1
    assert rig.says == 1
    assert [u["code"] for u in rig.unspoken()] == ["unread_turns"]


def test_words_he_says_while_it_waits_stop_the_retry(rig):
    rig.results = [SPEAKING, UNREAD]
    out = rig.run()
    assert out["code"] == "unread_turns" and out["tries"] == 2 and rig.says == 2


def test_still_talking_at_the_limit_gives_up_with_one_unspoken(rig):
    rig.last = SPEAKING
    rig.results = [SPEAKING]
    rig.statuses = [{"reply_held": True}] * 1000
    out = rig.run(wait_max="5")
    assert out["wait"] == "gave_up" and out["wait_max_s"] == 5.0 and out["code"] == "user_speaking"
    assert out["waited_s"] >= 5.0 and rig.says == 2   # the try after the wait ran out, then stop
    assert [u["code"] for u in rig.unspoken()] == ["user_speaking"]


def test_a_retry_waits_for_the_server_to_stop_holding(rig):
    rig.results = [SPEAKING, SPOKE]
    rig.statuses = [{"reply_held": True}] * 6 + [{"reply_held": False}]
    rig.run()
    assert rig.says == 2 and rig.t == pytest.approx(3.5)


def test_without_wait_a_say_is_tried_once(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "_say", lambda args: calls.append(1) or dict(SPEAKING))
    monkeypatch.setattr(cli, "_on_its_way", lambda r, a: r)
    monkeypatch.setattr(cli, "_with_canvas_view", lambda r, a: r)
    monkeypatch.setattr(cli, "_stamp_cli_refusal", lambda a, r: None)
    cli.cmd_say(types.SimpleNamespace(session="t", lane="procyon", wait=False))
    assert calls == [1]


def test_describe_documents_both_flags():
    say = cli.cmd_describe(types.SimpleNamespace())["commands"]["say"]["args"]
    assert "--wait" in say and "--wait-max" in say


@pytest.mark.parametrize("status, want", [
    ({"reply_held": True}, False),
    ({"reply_held": False}, True),
    ({}, True),
    (None, True),
])
def test_a_retry_goes_out_once_the_server_stops_holding_for_him(status, want):
    assert sw.may_retry(status) is want
