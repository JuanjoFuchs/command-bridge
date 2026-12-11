"""`command-bridge history`: a lane's past sessions, filtered by kind, small enough to read at boot.

JJ: new sessions instead of resumed ones need "a way ... per lane, per agent,
to show a structured way to filter prompts, agent responses, and filter out tool calls, tool responses" so an
agent "wakes up with history without filling up its context window dramatically", built on the parser the fleet
view already has ("I would like to reuse as much as possible all the logic that we have done for the gatherer").
Deterministic: no model here (AGENTS.md); a model over this output is the caller's own tooling.
"""
import json
import os

import pytest

from command_bridge import fleet
from command_bridge import lane_history as history

T = "2026-11-17T18:00:{:02d}.000Z"


@pytest.fixture(autouse=True)
def _no_real_accounts(monkeypatch):
    """The title scan reads ~/.claude*/projects by default; a test reads only the folders it builds."""
    monkeypatch.setattr(history, "_config_dirs", lambda: [])


def _write(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def _user(text, s=0, **kw):
    return {"type": "user", "timestamp": T.format(s), "message": {"role": "user", "content": text}, **kw}


def _asst(blocks, s=0):
    return {"type": "assistant", "timestamp": T.format(s), "message": {"role": "assistant", "content": blocks}}


def _result(tid, text, s=0):
    return {"type": "user", "timestamp": T.format(s),
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def _session(tmp_path, name="s1"):
    return _write(tmp_path / "cfg" / "projects" / "D--x" / f"{name}.jsonl", [
        {"type": "custom-title", "customTitle": "procyon"},
        _user("<system-reminder>\nnoise\n</system-reminder>", 0),
        _user('\n\n<pasted_content id="ab12">\nYou are procyon, build the history command.\n</pasted_content id="ab12">', 1),
        _asst([{"type": "thinking", "thinking": "private reasoning"},
               {"type": "text", "text": "Reading the fleet parser first."}], 2),
        _asst([{"type": "tool_use", "id": "t1", "name": "Bash",
                "input": {"command": "git -C D:/x commit -F msg.txt"}}], 3),
        _result("t1", "[main abc1234] Fix the hang alarm", 4),
        {"type": "api-request-blob", "timestamp": T.format(5),
         "message": {"content": [{"type": "text", "text": "a copy, never an entry"}]}},
        _asst([{"type": "tool_use", "id": "t2", "name": "Edit",
                "input": {"file_path": "D:/x/history.py", "old_string": "a", "new_string": "b"}}], 6),
        _result("t2", "The file was updated", 7),
        _asst([{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "sleep 999"}}], 8),
        _result("t3", fleet.SESSION_ENDED + " it finished]", 9),
        _user("This session is being continued from a previous conversation that ran out of context.", 10),
        _user("Ship the lane history after the hang fix.\n<system-reminder>\nnoise\n</system-reminder>", 11),
        _asst([{"type": "text", "text": "Committed abc1234; briefing magnus."}], 12),
    ])


def _kinds(got):
    return [e["kind"] for e in got]


def test_the_default_is_his_prompts_and_the_agents_text_and_nothing_else(tmp_path):
    got = history.entries(str(_session(tmp_path)))
    assert _kinds(got) == ["prompt", "text", "prompt", "text"]
    assert got[0]["text"] == "You are procyon, build the history command.", "pasted text unwrapped, reminder dropped"
    assert got[2]["text"] == "Ship the lane history after the hang fix.", "a reminder riding on his prompt is cut"
    assert all("private reasoning" not in e["text"] and "a copy" not in e["text"] for e in got)
    assert all("being continued" not in e["text"] for e in got), "a harness-injected summary is not his prompt"


def test_each_kind_can_be_switched_in(tmp_path):
    got = history.entries(str(_session(tmp_path)), kinds={"tools", "results"})
    assert _kinds(got) == ["tool", "result", "tool", "result", "tool"]
    assert got[0]["tool"] == "Bash" and "git -C D:/x commit" in got[0]["text"]
    assert got[1]["tool"] == "Bash" and "abc1234" in got[1]["text"], "a result names the call it answers"
    assert got[2]["tool"] == "Edit" and got[2]["text"] == "D:/x/history.py"


def test_a_call_its_session_ended_under_has_no_result(tmp_path):
    got = history.entries(str(_session(tmp_path)), kinds={"results"})
    assert all(fleet.SESSION_ENDED not in e["text"] for e in got)


def test_tool_filter_reads_the_command_the_way_the_fleet_view_does(tmp_path):
    got = history.entries(str(_session(tmp_path)), kinds={"tools", "results"}, tool="git")
    assert [(e["kind"], e["tool"]) for e in got] == [("tool", "Bash"), ("result", "Bash")]
    assert _kinds(history.entries(str(_session(tmp_path)), kinds={"tools"}, tool="edit")) == ["tool"]


def test_grep_keeps_only_the_entries_that_say_it(tmp_path):
    got = history.entries(str(_session(tmp_path)), kinds=set(history.KINDS), grep="ABC1234")
    assert _kinds(got) == ["result", "text"]


def test_a_long_entry_is_cut_and_says_so(tmp_path):
    log = _write(tmp_path / "long.jsonl", [_asst([{"type": "text", "text": "x" * 5000}])])
    [e] = history.entries(str(log), width=100)
    assert len(e["text"]) <= 100 and e["cut_chars"] == 4900


# ------------------------------------------------------------------ which sessions are the lane's


def _reg(tmp_path, lane, sid, at, mtime, log=True, config_dir=None):
    path = tmp_path / "cfg" / "projects" / "D--x" / f"{sid}.jsonl"
    if log:
        _write(path, [_user(f"prompt in {sid}")])
        os.utime(path, (mtime, mtime))
    return {"lane": lane, "session_id": sid, "registered_at": at, "pane": "wE:p1",
            "log_path": str(path) if log and config_dir is None else None,
            "config_dir": config_dir}


def test_a_lanes_sessions_newest_first_once_each_without_the_current_one(tmp_path):
    reg = [_reg(tmp_path, "procyon", "old", "2026-11-15T10:00:00-05:00", 1000),
           _reg(tmp_path, "procyon", "mid", "2026-11-16T10:00:00-05:00", 2000),
           _reg(tmp_path, "procyon", "mid", "2026-11-16T11:00:00-05:00", 2000),     # re-registered, one session
           _reg(tmp_path, "procyon", "now", "2026-11-17T13:40:00-05:00", 3000),
           _reg(tmp_path, "lyra", "hers", "2026-11-17T09:00:00-05:00", 4000)]
    got = history.lane_sessions("procyon", reg, exclude="now")
    assert [s["session_id"] for s in got] == ["mid", "old"]


def test_a_registration_without_a_log_path_is_found_by_its_account(tmp_path):
    reg = [_reg(tmp_path, "procyon", "fresh", "2026-11-17T13:40:00-05:00", 3000,
                config_dir=str(tmp_path / "cfg"))]
    [s] = history.lane_sessions("procyon", reg)
    assert s["log"].endswith("fresh.jsonl")


def test_a_session_that_never_registered_is_found_by_the_name_rename_gave_it(tmp_path):
    """procyon's 11-17 morning session never reached the registry; its log carries `customTitle: procyon`."""
    cfg = tmp_path / "cfg"
    named = _write(cfg / "projects" / "D--x" / "unreg.jsonl",
                   [{"type": "custom-title", "customTitle": "procyon"}, _user("hello")])
    other = _write(cfg / "projects" / "D--x" / "lyras.jsonl",
                   [{"type": "custom-title", "customTitle": "lyra"}, _user("hi")])
    stale = _write(cfg / "projects" / "D--x" / "stale.jsonl",
                   [{"type": "custom-title", "customTitle": "procyon"}, _user("old")])
    os.utime(stale, (1000, 1000))
    got = history.lane_sessions("procyon", [], config_dirs=[str(cfg)])
    assert [s["log"] for s in got] == [str(named)]
    assert str(other) not in [s["log"] for s in got]


def test_a_launcher_entry_whose_log_isnt_written_yet_is_left_out(tmp_path):
    reg = [_reg(tmp_path, "procyon", "unborn", "2026-11-17T13:40:00-05:00", 0, log=False,
                config_dir=str(tmp_path / "cfg"))]
    assert history.lane_sessions("procyon", reg) == []


# ------------------------------------------------------------------ the whole answer, capped


def test_the_answer_fits_the_cap_keeps_each_sessions_newest_and_says_what_it_cut(tmp_path):
    recs = [_user(f"turn {i} " + "y" * 200, i % 60) for i in range(60)]
    reg = [{"lane": "procyon", "session_id": "big", "registered_at": "2026-11-17T10:00:00-05:00",
            "log_path": str(_write(tmp_path / "big.jsonl", recs))}]
    out = history.build("procyon", registry=reg, max_bytes=2000)
    assert len(json.dumps(out)) <= 2000
    [s] = out["sessions"]
    assert s["entries"][-1]["text"].startswith("turn 59"), "the newest survive"
    assert s["cut_entries"] == 60 - len(s["entries"]) > 0


def test_no_sessions_is_an_error_with_a_remedy(tmp_path):
    out = history.build("nobody", registry=[])
    assert out["code"] == "no_sessions" and "fleet register script" in out["remedy"]
