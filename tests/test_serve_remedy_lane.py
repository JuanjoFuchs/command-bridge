"""The 'no server' remedy tells an agent on a lane to report it, not to start a second server.

vela, 2026-11-13 20:48: `_serve_remedy`, shown on every no_server / server_unreachable error, said "start it
detached: command-bridge serve — then IMMEDIATELY command-bridge watch --since -1". On his shared server a
worker starting a second one is the wrong fix, and that watch was laneless (refused `no_lane` on his session)
and, with a lane, a full replay. With a lane: tell whoever runs it, never start another, `watch --lane <you>`
once it is back. `command-bridge serve` stays the fix for whoever owns the server (no lane).
"""
import json

from command_bridge import cli


def run(argv, capsys):
    cli.main(argv)
    out = capsys.readouterr()
    return json.loads(out.out or out.err or "{}")


def test_a_lane_is_told_to_report_it_and_re_arm_by_lane(capsys, tmp_sessions):
    r = run(["say", "--session", "ghost", "--lane", "procyon", "hello"], capsys)
    assert r["code"] == "no_server"
    assert "do NOT start a second one" in r["remedy"] and "your lead" in r["remedy"]
    assert "`command-bridge watch --lane procyon`" in r["remedy"]
    assert "--since" not in r["remedy"]


def test_no_lane_keeps_the_owners_fix_and_never_teaches_a_replay(capsys, tmp_sessions):
    r = run(["status", "--session", "ghost"], capsys)
    assert "command-bridge serve" in r["remedy"] and "command-bridge watch" in r["remedy"]
    assert "--since -1" not in r["remedy"]


def test_a_brief_s_lane_is_the_receiver_so_it_gets_no_lane_remedy(capsys, tmp_sessions):
    r = run(["brief", "--session", "ghost", "--lane", "vela", "hi"], capsys)
    assert r.get("code") == "no_server", r
    assert "watch --lane vela" not in r["remedy"]


def test_a_brief_gets_the_workers_fix_not_the_owners(capsys, tmp_sessions):
    """mizar, via vela 20:51: brief got the owner's 'start it detached'; its callers are mostly workers."""
    r = run(["brief", "--session", "ghost", "--lane", "vela", "hi"], capsys)
    assert "do NOT start a second one" in r["remedy"] and "send the brief again" in r["remedy"]
    assert not r["remedy"].startswith("start it detached")


def test_an_unreachable_server_with_a_lane_gets_the_same_fix():
    r = {"code": "server_unreachable", "remedy": "the runtime file at X points at a server that is gone; "
                                                  + cli._serve_remedy()}
    args = type("A", (), {"lane": "procyon", "cmd": "turns"})()
    out = cli._lane_serve_remedy(dict(r), args)
    assert out["remedy"].startswith("the runtime file at X") and "watch --lane procyon" in out["remedy"]
