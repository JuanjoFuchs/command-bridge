"""A lane's file activity includes its sub-agents' (JJ).

The working-vs-waiting tests that lived here (watches, background jobs, listeners, async sub-agents)
moved with their rule to the agent-state gatherer in Tokens Not Included (spec 002 AC16, ported and
seen red there). Command Bridge now reads that state from the gatherer's file (`agent_state.py`) and
derives none of it; what `fleet` still reads from a session log is what each lane touched.
"""
import datetime as dt
import json

from command_bridge import fleet


def _use(tid, name, inp, ts):
    return json.dumps({"timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}})


def _now(offset_s=0):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_s)).isoformat()


def test_a_subagents_files_and_commands_count_for_its_parent_lane(tmp_path):
    """JJ: "what about the activities of those agents? like the files they touch, the commands they
    execute … without asking the sub agents to register." Claude Code writes subagent transcripts to
    `<session>/subagents/agent-*.jsonl`; the lane's reader folds them in."""
    parent = tmp_path / "sess.jsonl"
    parent.write_text(_use("p1", "Read", {"file_path": "/x/parent.py"}, _now(-30)) + "\n", encoding="utf-8")
    subs = tmp_path / "sess" / "subagents"
    subs.mkdir(parents=True)
    (subs / "agent-abc.jsonl").write_text("\n".join([
        _use("s1", "Edit", {"file_path": "/x/child.py", "old_string": "a", "new_string": "b"}, _now(-10)),
        _use("s2", "Bash", {"command": "git status"}, _now(-5)),
    ]) + "\n", encoding="utf-8")
    for p in (str(parent), str(subs / "agent-abc.jsonl")):
        fleet._LOG_STATE.pop(p, None)
    act = fleet._read_claude_session(str(parent), dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1))
    assert "/x/parent.py" in act["files"] and "/x/child.py" in act["files"]
    assert act["files"]["/x/child.py"]["edit"] == 1
    assert "git status" in act["commands"]
