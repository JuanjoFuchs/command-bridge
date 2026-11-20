"""A watch with no `--since` resumes where its lane has read to, so it re-arms with the same line every time
(deneb's waste #2, 2026-11-13: every wake cost two full-context requests, one to read the result for its
cursor and one to re-arm with it; vela 17:44 GO: refuse with no_cursor, never guess; superseded exits 5)."""
import argparse
import types

import pytest

from command_bridge import cli, store

# ---- where it resumes: the cursor of the last result this lane PRINTED ------------------------------------

def test_the_delivered_cursor_for_the_lane():
    state = {"delivered": {"procyon": 420, "magnus": 900}}
    assert cli._delivered_cursor(state, "procyon") == 420


def test_never_another_lanes_or_the_servers_cursor():
    """mizar on 6fd0acf: the server's `lane_consumed` can be past turns no watch printed; another lane's (or the
    session's) number can be past this lane's turns."""
    assert cli._delivered_cursor({"delivered": {"magnus": 900}, "lane_consumed": {"procyon": 950}},
                                 "procyon") is None


@pytest.mark.parametrize("value", [-1, "-1", None, "x", True])
def test_minus_one_or_garbage_is_no_cursor_never_a_replay(value):
    assert cli._delivered_cursor({"delivered": {"procyon": value}}, "procyon") is None


@pytest.mark.parametrize("state", [{}, None, {"delivered": "nope"}])
def test_nothing_recorded_is_no_cursor(state):
    assert cli._delivered_cursor(state, "procyon") is None   # type: ignore[arg-type]


def test_a_single_lane_session_keys_on_the_empty_lane():
    assert cli._delivered_cursor({"delivered": {"": 12}}, None) == 12


@pytest.fixture
def statedir(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return tmp_path


def test_a_printed_watch_result_records_where_the_lane_was_handed_turns(statedir, monkeypatch, capsys):
    monkeypatch.setattr(cli, "cmd_watch", lambda a: {"finished": False, "reason": "turns", "cursor": 431,
                                                     "turns": [{"id": 431, "text": "x"}]})
    from command_bridge import audit
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)
    cli.main(["watch", "--session", "t", "--lane", "procyon", "--since", "420"])
    assert cli._delivered_cursor(cli._session_state("t"), "procyon") == 431


def test_a_watch_killed_before_it_printed_leaves_the_cursor_behind(statedir, monkeypatch, capsys):
    cli._update_session_state("t", delivered={"procyon": 420})

    def killed(a):
        raise KeyboardInterrupt("the harness stopped it")
    monkeypatch.setattr(cli, "cmd_watch", killed)
    from command_bridge import audit
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)
    with pytest.raises(KeyboardInterrupt):
        cli.main(["watch", "--session", "t", "--lane", "procyon"])
    assert cli._delivered_cursor(cli._session_state("t"), "procyon") == 420


@pytest.mark.parametrize("result", [
    {"code": "no_cursor", "cursor": None},
    {"code": "server_moved", "cursor": 999},
    {"reason": "quiet", "cursor": -1},
    "not a dict",
])
def test_a_refusal_or_a_cursorless_result_records_nothing(statedir, result):
    cli._update_session_state("t", delivered={"procyon": 420})
    cli._record_delivered(argparse.Namespace(session="t", lane="procyon"), result)
    assert cli._delivered_cursor(cli._session_state("t"), "procyon") == 420


def test_mizars_case_a_watch_holding_after_it_consumed_then_killed_skips_nothing(statedir, monkeypatch):
    """mizar's ra_kill.py, as a test: the REAL `_watch_once` collects turn 101, posts /consumed for it, and keeps
    holding because he is still talking; the watch is then killed. The server's cursor is now 101, but nothing
    printed, so the next no-`--since` watch must resume from 100 and hand 101 over again."""
    import threading
    import time as _t
    cli._update_session_state("t", delivered={"procyon": 100})
    lane_consumed = {"procyon": 100}
    stop = threading.Event()

    class Killed(Exception):
        pass

    def fake_watch(session, cursor, timeout=None, **kw):
        if stop.is_set():
            raise Killed()
        if cursor < 101:
            return [{"id": 101, "text": "first half", "lane": "procyon", "addressed": True}], 101
        _t.sleep(0.05)
        return [], cursor

    def fake_req(session, path, body=None, *a, **k):
        if stop.is_set():
            raise Killed()
        if path == "/consumed":
            lane_consumed["procyon"] = max(lane_consumed["procyon"], body["cursor"])
            return {"ok": True, "consumed_cursor": body["cursor"]}
        if path.startswith("/status"):
            return {"lanes": ["magnus", "procyon"], "consumed_cursor": lane_consumed["procyon"],
                    "lane_consumed": dict(lane_consumed), "watching_lanes": ["procyon"], "user_speaking": True,
                    "speech_active": True, "utterance_open": True, "reply_held": True, "speech_pending": 1,
                    "lane": "procyon", "uptime_s": 100, "channel_open": True}
        return {"ok": True}

    monkeypatch.setattr(store, "watch", fake_watch)
    monkeypatch.setattr(cli, "_request", fake_req)
    for name in ("_server_ident", "read_runtime"):
        monkeypatch.setattr(cli, name, lambda *a, **k: None)
    th = threading.Thread(target=lambda: cli._watch_once(_args(session="t")), daemon=True)
    th.start()
    deadline = _t.time() + 8
    while lane_consumed["procyon"] < 101 and _t.time() < deadline:
        _t.sleep(0.05)
    assert lane_consumed["procyon"] == 101, "the watch never consumed 101: the case did not happen"
    assert th.is_alive(), "it returned instead of holding: the case did not happen"
    stop.set()                                      # killed: it never printed
    th.join(5)
    assert cli._delivered_cursor(cli._session_state("t"), "procyon") == 100
    # ...and the NEXT no-`--since` watch resumes from 100, so 101 comes back.
    stop.clear()
    seen = {}

    def caught(since, status):
        seen["since"] = since
        raise Killed()
    monkeypatch.setattr(cli, "_resume_cursor", caught)
    with pytest.raises(Killed):
        cli._watch_once(_args(session="t"))
    assert seen["since"] == 100


# ---- the watch itself -------------------------------------------------------------------------------------

def _args(**kw):
    a = {"session": "t", "lane": "procyon", "since": None, "background": True, "context": True, "idle": None,
         "fleet": False, "all_turns": False, "reply": False, "retired_timeout": None, "force": False}
    a.update(kw)
    return argparse.Namespace(**a)


def test_no_cursor_is_refused_before_anything_waits(monkeypatch, statedir):
    monkeypatch.setattr(cli, "_request", lambda s, p, b=None: {"lanes": ["magnus", "procyon"],
                                                                "consumed_cursor": 900,
                                                                "lane_consumed": {"magnus": 900, "procyon": 950},
                                                                "watching_lanes": []})

    def waited(since, status):
        raise AssertionError(f"it went on to wait from {since}: a guessed resume point")
    monkeypatch.setattr(cli, "_resume_cursor", waited)   # a regression fails here instead of hanging
    out = cli._watch_once(_args())
    assert out["code"] == "no_cursor" and out["turns"] == []
    assert "--since" in out["remedy"]


def test_the_delivered_cursor_becomes_the_resume_point(monkeypatch, statedir):
    """Resolved, then handed to the normal wait as if passed: the clamp, the wait and the payload see 420."""
    cli._update_session_state("t", delivered={"procyon": 420})
    monkeypatch.setattr(cli, "_request", lambda s, p, b=None: {"lanes": ["magnus", "procyon"],
                                                                "lane_consumed": {"procyon": 500}})
    seen = {}

    def stop(since, status):
        seen["since"] = since
        raise RuntimeError("stop here, before any wait")
    monkeypatch.setattr(cli, "_resume_cursor", stop)
    args = _args()
    with pytest.raises(RuntimeError):
        cli._watch_once(args)
    assert seen["since"] == 420 and args.since_from_lane is True


def test_next_is_the_same_line_without_a_cursor_when_run_without_one():
    args = _args(since=420, since_from_lane=True)
    line = cli._watch_cmd(args, 431, flags=["--context", "--background"])
    assert "--since" not in line
    assert line == "command-bridge watch --session t --lane procyon --context --background"
    # and it is the same line whatever cursor the result carried
    assert cli._watch_cmd(args, 9999, flags=["--context", "--background"]) == line


def test_a_say_remedy_still_names_the_cursor():
    # Not a watch (no `rearm_by_lane`): a say's remedy and a laneless caller keep the cursor.
    assert "--since 431" in cli._watch_cmd(_args(since=420), 431, flags=[])
    assert "--since 431" in cli._watch_cmd(types.SimpleNamespace(session="t", lane="procyon"), 431, flags=[])


def test_a_lane_watch_run_with_since_re_arms_without_it(monkeypatch, statedir):
    """vela 20:34: one no_cursor recovery (`--since N`) and every `next` after carried --since forever. Any
    printed watch records the lane's delivered cursor, so a lane's watch always re-arms with the bare line."""
    monkeypatch.setattr(cli, "_request", lambda s, p, b=None: {"lanes": ["magnus", "procyon"]})

    def stop(since, status):
        raise RuntimeError("stop here, before any wait")
    monkeypatch.setattr(cli, "_resume_cursor", stop)
    args = _args(since=22471)
    with pytest.raises(RuntimeError):
        cli._watch_once(args)
    assert args.since == 22471                                     # it still waits from the cursor it was given
    assert "--since" not in cli._watch_cmd(args, 22498, flags=["--context"])


def test_a_dead_server_re_arm_keeps_its_cursor():
    # Its result carries a `code`, so `_record_delivered` records nothing to resume from.
    args = _args(since=420, rearm_by_lane=True)
    assert "--since 431" in cli._watch_cmd(args, 431, flags=[], keep_since=True)


def test_a_laneless_watch_still_names_its_cursor():
    args = _args(lane=None, since=420)
    assert "--since 431" in cli._watch_cmd(args, 431, flags=[])


def test_the_retired_name_remedy_re_arms_by_lane():
    out = cli._unknown_command(["drain"], cli.build_parser())
    assert out is not None and out["remedy"].startswith("command-bridge watch --lane <you>")
    assert "consumed_cursor" not in out["remedy"]
    assert cli._unknown_command(["drain", "--since", "42"], cli.build_parser())["remedy"] == \
        "command-bridge watch --since 42"


def test_the_parser_leaves_since_unset_and_still_takes_minus_one():
    p = cli.build_parser()
    assert p.parse_args(["watch", "--lane", "procyon"]).since is None
    assert p.parse_args(["watch", "--lane", "procyon", "--since", "-1"]).since == -1


# ---- exit 5 -------------------------------------------------------------------------------------------------

def _exit_for(monkeypatch, result: dict, cmd: str = "watch") -> int:
    monkeypatch.setattr(cli, "cmd_watch", lambda a: dict(result))
    monkeypatch.setattr(cli, "cmd_status", lambda a: dict(result))
    from command_bridge import audit
    monkeypatch.setattr(audit, "record", lambda *a, **k: None)
    argv = ["watch", "--lane", "procyon"] if cmd == "watch" else ["status", "--lane", "procyon"]
    return cli.main(argv)


def test_a_superseded_watch_exits_5(monkeypatch, capsys):
    assert _exit_for(monkeypatch, {"finished": False, "reason": "superseded", "turns": []}) == 5


@pytest.mark.parametrize("result", [
    {"finished": False, "reason": "turns", "turns": [{"id": 1}]},   # superseded WITH turns: read them, exit 0
    {"finished": False, "reason": "context", "turns": []},
    {"finished": False, "reason": "quiet", "turns": []},
])
def test_every_other_watch_return_still_exits_0(monkeypatch, capsys, result):
    assert _exit_for(monkeypatch, result) == 0


def test_only_watch_uses_5(monkeypatch, capsys):
    assert _exit_for(monkeypatch, {"reason": "superseded"}, cmd="status") == 0


def test_describe_documents_exit_5_and_no_cursor():
    d = cli.cmd_describe(types.SimpleNamespace())
    assert "5" in d["exit_codes"] and "superseded" in d["exit_codes"]["5"].lower()
    assert "no_cursor" in d["error_codes"]
    assert "omit it" in d["commands"]["watch"]["args"]["--since"].lower()
