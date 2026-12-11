"""`fleet relay`: say first, brief only if the say was accepted (magnus's fleet actions, item 1).

The failure it removes: 45 relays where the brief went out and the say was then refused, so the worker acted on
a ruling and JJ never heard it was passed on. The invariant: never a brief without an accepted say, and every
check that could fail the brief runs before the say."""
import argparse
import types

import pytest

from command_bridge import cli, relay, store

TURN = {"id": 22394, "wall": "2001-01-02T01:02:03-05:00", "lane": "magnus",
        "text": "No, let's not bring back   that many agents.\nUm let's bring back Vela's team only."}


def test_the_quote_is_his_words_and_time_from_the_turn():
    quote, at = relay.quote_of(TURN)
    assert at == "01:02:03"
    assert quote == "No, let's not bring back that many agents. Um let's bring back Vela's team only."


@pytest.mark.parametrize("wall", ["", None, "16:52", "garbage-but-long-enough-to-slice"])
def test_a_turn_without_a_usable_time_quotes_no_time(wall):
    assert relay.quote_of({"text": "x", "wall": wall})[1] == ""


def test_the_brief_is_the_shape_leads_already_send():
    assert relay.brief_text("magnus", "01:02:03", "ship it", "merge e419d03") == \
        "[from magnus] JJ, 01:02:03: 'ship it' merge e419d03"  # who-when: format
    assert relay.brief_text("magnus", "", "ship it", None) == "[from magnus] JJ: 'ship it'"


@pytest.mark.parametrize("result, ok", [
    ({"spoke": True}, True),
    ({"spoke": False, "held_off_lane": True}, True),    # held for when he is back: accepted
    ({"queued": True}, True),
    ({"spoke": False, "code": "unread_turns"}, False),
    ({"spoke": False, "code": "user_speaking"}, False),
    ({"error": "no server", "code": "no_server"}, False),
    ({"error": "boom"}, False),
    (None, False),
])
def test_only_an_accepted_say_lets_the_brief_out(result, ok):
    assert relay.say_accepted(result) is ok


# ---- the action -------------------------------------------------------------------------------------------

@pytest.fixture
def rig(monkeypatch):
    r = types.SimpleNamespace(said=[], briefs=[], say_result={"spoke": True, "id": "c1"},
                              brief_result={"queued": True, "lane": "regulus"})
    monkeypatch.setattr(store, "read_lanes", lambda session: ["magnus", "vela", "regulus"])
    monkeypatch.setattr(store, "read_turns", lambda session: [TURN])

    def fake_say(args):
        r.said.append(args.text)
        return dict(r.say_result)

    r.held = []          # the texts of the lane's unheard clips, as GET /held returns them

    def fake_request(session, path, payload=None):
        if path.startswith("/held?"):
            return {"held": [{"id": str(i), "text": t} for i, t in enumerate(r.held)]}
        assert path == "/brief"
        r.briefs.append(payload)
        return dict(r.brief_result)

    monkeypatch.setattr(cli, "cmd_say", fake_say)
    monkeypatch.setattr(cli, "_request", fake_request)

    def run(**kw):
        a = {"session": "main", "lane": "magnus", "worker": "regulus", "turn": 22394, "quote": None, "at": None,
             "note": "bring your team up", "tell": ["Passed", "to", "regulus."]}
        a.update(kw)
        return cli._fleet_relay(argparse.Namespace(**a))
    r.run = run
    return r


def test_an_accepted_say_then_the_quoted_brief(rig):
    out = rig.run()
    assert out["relayed"] is True and out["briefed"] is True
    assert rig.said == ["Passed to regulus."]
    assert rig.briefs == [{"lane": "regulus", "text": "[from magnus] JJ, 01:02:03: 'No, let's not bring back "  # who-when: format
                                                      "that many agents. Um let's bring back Vela's team only.' "
                                                      "bring your team up"}]


@pytest.mark.parametrize("code", ["unread_turns", "user_speaking"])
def test_a_refused_say_sends_no_brief(rig, code):
    rig.say_result = {"spoke": False, "code": code, "remedy": "command-bridge watch --lane magnus ..."}
    out = rig.run()
    assert rig.briefs == []
    assert out["relayed"] is False and out["briefed"] is False
    assert out["code"] == code and out["remedy"].startswith("command-bridge watch")


@pytest.mark.parametrize("kw, code", [
    ({"lane": None}, "no_lane"),
    ({"worker": "nobody"}, "unknown_lane"),
    ({"turn": None, "quote": "go ahead", "at": None}, "invalid_input"),      # a quote with no time (mizar)
    ({"turn": None, "quote": "go ahead", "at": "soon"}, "invalid_input"),
    ({"turn": None, "quote": "go ahead", "at": "99:99"}, "invalid_input"),   # shape right, not a time (vela)
    ({"turn": None, "quote": "go ahead", "at": "24:00:00"}, "invalid_input"),
    ({"turn": None, "quote": "go ahead", "at": "17:32:60"}, "invalid_input"),
    ({"turn": 1}, "no_such_turn"),
    ({"turn": None, "quote": None}, "invalid_input"),
])
def test_what_would_fail_the_brief_is_refused_before_anything_is_said(rig, kw, code):
    out = rig.run(**kw)
    assert out["code"] == code
    assert rig.said == [] and rig.briefs == []


def test_wait_rides_through_to_the_say(rig, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "cmd_say", lambda a: seen.append((a.wait, a.wait_max)) or {"spoke": True})
    rig.run(wait=True, wait_max="30")
    rig.run()
    assert seen == [(True, "30"), (False, None)]


@pytest.mark.parametrize("final", [
    {"spoke": False, "code": "user_speaking", "wait": "gave_up", "tries": 2},
    {"spoke": False, "code": "unread_turns", "tries": 2, "turns": [{"id": 9, "text": "no, wait"}]},
])
def test_a_say_that_waited_and_still_ended_refused_briefs_nothing(rig, monkeypatch, final):
    """vela 17:40: a waited-then-refused say must still brief nothing. Driven through the REAL `say --wait`
    loop (`_say_waiting`), with only the server faked: refused while he talks, then the final refusal."""
    attempts = [{"spoke": False, "code": "user_speaking"}, final]
    monkeypatch.setattr(cli, "cmd_say", lambda a: cli._say_waiting(a, clock=lambda: 0.0 if attempts else 999.0,
                                                                    sleep=lambda s: None))
    monkeypatch.setattr(cli, "_say", lambda a: dict(attempts.pop(0) if attempts else final))
    real_request = cli._request

    def req(session, path, payload=None):
        if path == "/status":
            return {"reply_held": False}
        return real_request(session, path, payload)
    monkeypatch.setattr(cli, "_request", req)
    monkeypatch.setattr(cli, "_record_unspoken", lambda a, r: None)
    out = rig.run(wait=True)
    assert rig.briefs == []
    assert out["briefed"] is False and out["code"] == final["code"]


@pytest.mark.parametrize("tell", [None, ["  "]])
def test_with_no_tell_he_hears_which_worker_it_went_to(rig, tell):
    """mizar on 842e3b2: two relays with the same clip, and the second say is refused `duplicate_held`, so its
    worker never gets the ruling. The default clip names the worker, so two relays never say the same thing."""
    rig.run(tell=tell)
    rig.run(tell=tell, worker="vela")
    assert rig.said == ["Passed to regulus.", "Passed to vela."]


def test_a_relay_to_a_worker_whose_clip_is_still_held_says_again(rig):
    """vela 11-13: a second relay to the SAME worker while the first default clip was still held said the same
    words and was refused `duplicate_held`. It counts past what is held, and never reads his words back (no
    read-back of his request)."""
    rig.held = ["passed to regulus"]                     # the server's same-sentence test: case and stop ignored
    rig.run(tell=None)
    rig.held = ["Passed to regulus.", "Passed to regulus again."]
    rig.run(tell=None)
    rig.held = ["Passed to vela."]                       # another worker's clip doesn't count
    rig.run(tell=None)
    assert rig.said == ["Passed to regulus again.", "Passed to regulus again, a third one.", "Passed to regulus."]
    assert not any("bring back" in s for s in rig.said)


def test_the_count_never_runs_out():
    held = [relay.default_tell("vela", [])]
    for _ in range(14):
        held.append(relay.default_tell("vela", held))
    assert len({relay.say_key(t) for t in held}) == 15


@pytest.mark.parametrize("text", ["Passed to vela.", "  passed TO vela!! ", "Passed to vela again, a third one."])
def test_the_relays_same_sentence_test_is_the_servers(text):
    from command_bridge import server
    assert relay.say_key(text) == server._say_key(text)


def test_an_unreadable_hold_still_says_the_plain_clip(rig, monkeypatch):
    real = cli._request
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None:
                        {"error": "no server"} if p.startswith("/held?") else real(s, p, payload))
    rig.run(tell=None)
    assert rig.said == ["Passed to regulus."]


@pytest.mark.parametrize("at", ["17:32", "17:32:49", "0:00", "23:59:59"])
def test_a_real_clock_time_is_taken(rig, at):
    out = rig.run(turn=None, quote="go", at=at, note=None)
    assert out["briefed"] is True and rig.briefs[0]["text"] == f"[from magnus] JJ, {at}: 'go'"


def test_a_quote_given_by_hand_is_used_as_is(rig):
    rig.run(turn=None, quote="go  ahead", at="04:05:06", note=None)
    assert rig.briefs[0]["text"] == "[from magnus] JJ, 04:05:06: 'go ahead'"  # who-when: format


def test_a_brief_that_fails_after_he_was_told_says_so_with_a_remedy(rig):
    rig.brief_result = {"error": "server gone", "code": "no_server"}
    out = rig.run()
    assert out["briefed"] is False and out["relayed"] is False
    assert out["say"]["spoke"] is True
    assert out["code"] == "no_server" and "brief --lane regulus" in out["remedy"]


def test_a_brief_kept_for_a_lane_with_no_agent_is_briefed_never_resent(rig):
    from command_bridge import deaf
    rig.brief_result = {"queued": True, "lane": "regulus", "pending": 1, "reader": "none",
                        **deaf.no_agent_reply("regulus")}
    out = rig.run()
    assert out["briefed"] is True and out["reader"] == "none", "the server kept it: it is not lost"
    assert out["code"] == "no_agent"
    assert "no agent is running on regulus" in out["error"] and "Don't resend" in out["error"]
    assert "start an agent on regulus" in out["remedy"] and "brief --lane" not in out["remedy"]
    assert len(rig.briefs) == 1


def test_a_brief_a_running_agent_will_read_passes_its_reader_through(rig):
    rig.brief_result = {"queued": True, "lane": "regulus", "pending": 1, "reader": "running"}
    out = rig.run()
    assert out["briefed"] is True and out["reader"] == "running" and "error" not in out


def test_the_parser_takes_the_relay(monkeypatch):
    a = cli.build_parser().parse_args(["fleet", "relay", "regulus", "--lane", "magnus", "--turn", "22394",
                                       "--note", "go", "--tell", "Passed", "on."])
    assert (a.fleet_action, a.worker, a.lane, a.turn, a.note, a.tell) == \
        ("relay", "regulus", "magnus", 22394, "go", ["Passed", "on."])


def test_describe_documents_the_relay():
    args = cli.cmd_describe(types.SimpleNamespace())["commands"]["fleet"]["args"]
    assert "relay" in args and "say" in args["relay"].lower() and "brief" in args["relay"]
