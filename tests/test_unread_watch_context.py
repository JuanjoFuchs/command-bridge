"""A BRIEF PRINTED TO A BACKGROUND WATCH'S OUTPUT FILE AND NEVER READ IS REPORTED LOST (scripts/unread_watch_context.py).
Light: a made-up session log and output files in a temp folder, the shape a Claude Code log gives a background Bash
call, its completion notice and a later read."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import unread_watch_context as u  # noqa: E402


def _start(use_id: str, command: str, task: str, out: Path, ts: str) -> list[dict]:
    """The two entries a background Bash call leaves: the call, and its 'running in background' result."""
    return [
        {"timestamp": ts, "message": {"content": [{"type": "tool_use", "id": use_id,
                                                   "input": {"command": command, "run_in_background": True}}]}},
        {"timestamp": ts, "message": {"content": [{"type": "tool_result", "tool_use_id": use_id,
                                                   "content": f"Command running in background with ID: {task}."}]},
         "toolUseResult": {"backgroundTaskId": task, "backgroundOutputPath": str(out)}},
    ]


def _notice(task: str, mid_turn: bool) -> dict:
    return {"type": "queue-operation", "content": f"<task-notification><task-id>{task}</task-id>"
            "<status>completed</status></task-notification>", **({"reason": "absorbed_mid_turn"} if mid_turn else {})}


def _cat(use_id: str, out: Path) -> dict:
    return {"message": {"content": [{"type": "tool_use", "id": use_id, "input": {"command": f'cat "{out}"'}}]}}


def _write(out: Path, result: dict) -> Path:
    out.write_text(json.dumps(result) + "\n\n[exited with code 0]\n", encoding="utf-8")
    return out


BRIEF = {"text": "[from a worker] frame is up (copy it)", "at": "2026-01-01T10:00:00-05:00"}
CTX = {"finished": False, "reason": "context", "cursor": 5, "turns": [], "context": [BRIEF]}
QUIET = {"finished": True, "reason": "quiet", "cursor": 5, "turns": []}


def test_a_result_with_context_nobody_read_is_lost(tmp_path):
    out = _write(tmp_path / "bctx.output", CTX)
    log = [*_start("u1", "command-bridge watch --lane lead --context", "bctx", out, "t1"), _notice("bctx", True)]
    lost, counts = u.lost_briefs(log)
    assert [b["text"] for b in lost] == [BRIEF["text"]]
    assert lost[0]["notified_mid_turn"] is True and lost[0]["reason"] == "context"
    assert counts == {"watches": 1, "carried_context": 1, "lost": 1, "running": 0, "unreadable": [],
                      "carried_turns": 0, "lost_turns": []}


TURN = {"id": 28389, "lane": "lead", "text": "I want you to increase your effort to high."}
TURNS = {"finished": False, "reason": "turns", "cursor": 28389, "turns": [TURN]}


def test_a_turn_printed_to_an_output_nobody_read_is_lost(tmp_path):
    """Turn 28389: a background watch took it and printed it to a file; the next watch, two seconds later in the
    foreground, found it already consumed and came back quiet, and he was never answered."""
    taken = _write(tmp_path / "bbg.output", TURNS)
    quiet = _write(tmp_path / "bfg.output", QUIET)
    log = [*_start("u1", "command-bridge watch --lane lead --context --background", "bbg", taken, "t1"),
           _notice("bbg", True),
           *_start("u2", "command-bridge watch --lane lead --context", "bfg", quiet, "t2"), _cat("u3", quiet)]
    _lost, counts = u.lost_briefs(log)
    assert [(t["turn"], t["text"]) for t in counts["lost_turns"]] == [(28389, TURN["text"])]
    assert counts["carried_turns"] == 1


def test_a_turn_result_that_was_read_is_not_lost(tmp_path):
    out = _write(tmp_path / "bbg.output", TURNS)
    log = [*_start("u1", "command-bridge watch --lane lead --context", "bbg", out, "t1"), _cat("u2", out)]
    assert u.lost_briefs(log)[1]["lost_turns"] == []


def test_main_exits_red_on_a_lost_turn(tmp_path, capsys):
    out = _write(tmp_path / "bbg.output", TURNS)
    red = tmp_path / "red.jsonl"
    red.write_text("\n".join(json.dumps(e) for e in _start("u1", "command-bridge watch --lane lead", "bbg", out, "t1")),
                   encoding="utf-8")
    assert u.main([str(red)]) == 1
    assert "LOST TURN  28389" in capsys.readouterr().out


def test_a_result_read_later_is_not_lost(tmp_path):
    out = _write(tmp_path / "bctx.output", CTX)
    log = [*_start("u1", "command-bridge watch --lane lead --context", "bctx", out, "t1"), _notice("bctx", False),
           _cat("u2", out)]
    assert u.lost_briefs(log)[0] == []


def test_reading_a_newer_watch_does_not_count_for_the_older_one(tmp_path):
    """The lead re-armed, then read the NEW watch's file: the first result, which held the brief, stays unread."""
    first = _write(tmp_path / "bold.output", CTX)
    second = _write(tmp_path / "bnew.output", QUIET)
    log = [*_start("u1", "command-bridge watch --lane lead --context", "bold", first, "t1"), _notice("bold", True),
           *_start("u2", "command-bridge watch --lane lead --context", "bnew", second, "t2"), _cat("u3", second)]
    lost, counts = u.lost_briefs(log)
    assert [b["task"] for b in lost] == ["bold"]
    assert counts["carried_context"] == 1


def test_a_read_before_the_watch_started_does_not_count(tmp_path):
    out = _write(tmp_path / "bctx.output", CTX)
    log = [_cat("u0", out), *_start("u1", "command-bridge watch --lane lead --context", "bctx", out, "t1")]
    assert len(u.lost_briefs(log)[0]) == 1


def test_quiet_results_and_other_background_calls_are_not_counted(tmp_path):
    quiet = _write(tmp_path / "bq.output", QUIET)
    other = _write(tmp_path / "bo.output", CTX)        # holds a context key, but it isn't a watch
    log = [*_start("u1", "command-bridge watch --lane lead --context", "bq", quiet, "t1"),
           *_start("u2", "python scripts/e2e.py", "bo", other, "t2")]
    lost, counts = u.lost_briefs(log)
    assert lost == [] and counts == {"watches": 1, "carried_context": 0, "lost": 0, "running": 0, "unreadable": [],
                                     "carried_turns": 0, "lost_turns": []}


def test_only_this_tools_watch_counts_by_any_path(tmp_path):
    """Another tool's `watch` subcommand is not a command-bridge watch; the shim by full path and the .cmd are."""
    out = _write(tmp_path / "b.output", CTX)
    mine = ["command-bridge watch --lane lead --context", "D:/x/command-bridge/bin/command-bridge watch --context",
            '"C:/x/bin/command-bridge.cmd" watch --context', "python -m command_bridge watch --context"]
    others = ["python scripts/mail_watch.py watch", "notes watch --days 2", "python scripts/chat_watch.py watch",
              "command-bridge say --lane lead watch it", "git log --grep watch"]
    for cmd in mine:
        assert u.WATCH.search(cmd), cmd
    for cmd in others:
        assert not u.WATCH.search(cmd), cmd
    log = [*_start("u1", others[0], "b1", out, "t1"), *_start("u2", others[1], "b2", out, "t2")]
    assert u.lost_briefs(log)[1]["watches"] == 0


def test_an_output_that_cannot_be_read_is_unknown_never_empty(tmp_path, capsys):
    """Missing, not JSON, or empty once the task has ended: listed as unreadable and the run fails. Empty with no end
    notice is a watch still running, and is not a failure."""
    gone = tmp_path / "bgone.output"                                     # never written, or deleted
    junk = tmp_path / "bjunk.output"
    junk.write_text("Traceback (most recent call last):\n", encoding="utf-8")
    hollow = tmp_path / "bhollow.output"
    hollow.write_text("", encoding="utf-8")
    live = tmp_path / "blive.output"
    live.write_text("", encoding="utf-8")
    w = "command-bridge watch --lane lead --context"
    log = [*_start("u1", w, "bgone", gone, "t1"), *_start("u2", w, "bjunk", junk, "t2"),
           *_start("u3", w, "bhollow", hollow, "t3"), _notice("bhollow", False), *_start("u4", w, "blive", live, "t4")]
    lost, counts = u.lost_briefs(log)
    assert lost == []
    assert {x["task"]: x["why"] for x in counts["unreadable"]} == {"bgone": "missing", "bjunk": "not JSON",
                                                                    "bhollow": "empty"}
    assert counts["running"] == 1
    f = tmp_path / "log.jsonl"
    f.write_text("\n".join(json.dumps(e) for e in log), encoding="utf-8")
    assert u.main([str(f)]) == 1
    assert "UNREADABLE  task bjunk" in capsys.readouterr().out
    only_live = tmp_path / "live.jsonl"
    only_live.write_text("\n".join(json.dumps(e) for e in _start("u4", w, "blive", live, "t4")), encoding="utf-8")
    assert u.main([str(only_live)]) == 0


def test_main_exits_red_on_a_lost_brief_and_green_once_it_is_read(tmp_path, capsys):
    out = _write(tmp_path / "bctx.output", CTX)
    start = _start("u1", "command-bridge watch --lane lead --context", "bctx", out, "t1")
    red = tmp_path / "red.jsonl"
    red.write_text("\n".join(json.dumps(e) for e in start) + "\nnot json\n", encoding="utf-8")
    assert u.main([str(red)]) == 1
    assert "LOST  task bctx" in capsys.readouterr().out
    green = tmp_path / "green.jsonl"
    green.write_text("\n".join(json.dumps(e) for e in [*start, _cat("u2", out)]), encoding="utf-8")
    assert u.main([str(green), "--json"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["briefs"] == [] and printed["lost"] == 0


def test_main_refuses_bad_arguments(tmp_path):
    assert u.main([]) == 2
    assert u.main([str(tmp_path / "missing.jsonl")]) == 2
