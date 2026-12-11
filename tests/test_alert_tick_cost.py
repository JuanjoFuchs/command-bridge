"""The alert tick costs what it must: it reuses the board the push just built, trusts the server's pane list as long as
the rest of the server does, and doesn't re-read an unchanged session log.

Profiled on 3a9a621 out of process: one tick was 0.42 s CPU, of which 0.27 s rebuilt the fleet board the push builds
every 2 s, 0.16 s wall was two herdr processes (the pane list re-read because the cached one was older than the 20 s
tick), and 0.12 s re-hashed one session log. And the parser's board (the page's while the gatherer is down) still
asked git lane by lane. Light: an agent-state fixture file, fakes for herdr and the board, logs in tmp; no server.
"""
import json
import time
from typing import Any

import pytest

from command_bridge import agent_state, config, fleet, own_lines, server
from tests.test_agent_state import write_fixture

WORKERS = ["kepler", "deneb", "phoenix"]


@pytest.fixture
def tick(monkeypatch, tmp_path):
    """One alert tick's inputs with counters on the board build and the herdr pane list."""
    calls = {"board": 0, "herdr_panes": 0}
    path = write_fixture(tmp_path, t=time.time())
    monkeypatch.setattr(agent_state, "path", lambda: path)
    monkeypatch.setitem(agent_state.AUTOSTART, "on", False)
    monkeypatch.setattr(fleet, "herdr_pane_tail", lambda pane, lines=40: "all good\n")

    def board(session=None, period_s=0.0):
        calls["board"] += 1
        return {"lanes": {"kepler": {"files": {"D:/r/built.md": {"edit": 1}}}}}
    monkeypatch.setattr(server, "_fleet_activity", board)

    def run(*, pushed=None, cached=({"kepler": "wA:p5"}, 1.0), listed=None):
        monkeypatch.setattr(fleet, "cached_agent_panes", lambda: cached)

        def herdr_panes():
            calls["herdr_panes"] += 1
            return listed if listed is not None else {"kepler": "wA:p5"}
        monkeypatch.setattr(fleet, "herdr_panes", herdr_panes)
        return server._liaison_alert_inputs(WORKERS, None, None, "main", pushed)
    out: Any = run
    out.calls, out.path = calls, path
    return out


def _pushed(age_s, files=None):
    return {"server_epoch": time.time() - age_s,
            "lanes": {"kepler": {"files": files or {"D:/r/pushed.md": {"edit": 1}}}}}


# ---------------------------------------------------------------------- the board the push built
def test_a_fresh_pushed_board_is_used_not_built_again(tick):
    got = tick(pushed=_pushed(1.0))
    assert tick.calls["board"] == 0
    assert "D:/r/pushed.md" in (got["kepler"]["activity"] or {}).get("files", {})


def test_a_pushed_board_older_than_its_freshness_is_built_again(tick):
    got = tick(pushed=_pushed(config.ALERT_BOARD_FRESH_S + 2))
    assert tick.calls["board"] == 1
    assert "D:/r/built.md" in (got["kepler"]["activity"] or {}).get("files", {})


def test_no_pushed_board_yet_is_built(tick):
    tick(pushed=None)
    assert tick.calls["board"] == 1


def test_a_workers_state_change_reaches_the_very_next_tick_on_a_reused_board(tick):
    """The state comes from the agent-state file each tick, never from the reused board: a worker going blocked is
    in the next tick's inputs, and the blocked alert fires on its usual clock."""
    first = tick(pushed=_pushed(1.0))
    doc = json.loads(tick.path.read_text(encoding="utf-8"))
    for a in doc["agents"]:
        if a.get("lane") == "kepler":
            a["activity"], a["up"] = "waiting", True
    doc["t"] = time.time()
    tick.path.write_text(json.dumps(doc), encoding="utf-8")
    second = tick(pushed=_pushed(1.0))
    assert first["kepler"]["state"] == "working" and second["kepler"]["state"] == "blocked"
    assert tick.calls["board"] == 0


# ---------------------------------------------------------------------- the tick's parts, by name
def test_the_tick_charges_each_part_by_name(tick, monkeypatch):
    """Live, the tick read 0.54 s of CPU a call where out of process it read under 0.1: only a live counter can say
    which part spends it, so `status --debug` loop_cost.parts names each one."""
    from command_bridge import loopcost
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    tick(pushed=None, cached=({"kepler": "wA:p5"}, config.PANES_STALE_S + 1))
    parts = loopcost.STATE["parts"]
    for name in ("alert.agent_state", "alert.job_cpu", "alert.progress", "alert.pane_list", "alert.board_build",
                 "alert.resume_points", "alert.stall_screen"):
        assert name in parts and parts[name][0] >= 1, name
    assert parts["alert.stall_screen"][0] == len(WORKERS), "one per worker"


def test_a_herdr_process_is_counted_to_the_part_that_started_it(monkeypatch):
    """`herdr_calls` counted pane reads but not who asked: 34 a minute had no owner until a part counted them."""
    import sys

    from command_bridge import loopcost
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    monkeypatch.setattr(config, "herdr_exe", lambda: sys.executable)    # a harmless process stands in for herdr
    with loopcost.part("board.context_fill"):
        fleet._herdr_run(["-c", "pass"])
    fleet._herdr_run(["-c", "pass"])                                    # outside a part: no row gains it
    assert loopcost.STATE["parts"]["board.context_fill"][3] == 1


def test_a_reused_board_charges_no_build(tick, monkeypatch):
    from command_bridge import loopcost
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    tick(pushed=_pushed(1.0))
    assert "alert.board_build" not in loopcost.STATE["parts"] and "alert.pane_list" not in loopcost.STATE["parts"]


# ---------------------------------------------------------------------- the pane list
def test_the_cached_pane_list_is_trusted_up_to_its_stale_age(tick):
    tick(cached=({"kepler": "wA:p5"}, config.PANES_STALE_S - 1))
    assert tick.calls["herdr_panes"] == 0, "the server's own list, under 90 s old: no herdr process"


def test_a_pane_gone_from_herdr_reads_gone_within_the_stale_age(tick):
    """The server's refresh drops a gone pane from its list every PANES_REFRESH_S; past PANES_STALE_S the tick lists
    herdr itself. Either way a gone pane reads gone within 90 s."""
    got = tick(cached=({}, 31.0))                                       # the refresh already dropped it
    assert got["kepler"]["pane"] == "" and tick.calls["herdr_panes"] == 0
    got = tick(cached=({"kepler": "wA:p5"}, config.PANES_STALE_S + 1), listed={})   # stale list: herdr is asked
    assert got["kepler"]["pane"] == "" and tick.calls["herdr_panes"] == 1
    assert config.PANES_STALE_S <= 90


# ---------------------------------------------------------------------- the session log
def _log(tmp_path, n):
    p = tmp_path / "s.jsonl"
    lines = [json.dumps({"message": {"content": [{"type": "tool_use", "name": "Write",
                                                  "input": {"file_path": "D:/r/a.md", "content": f"line {i} long enough"}}]}})
             for i in range(n)]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(p)


def test_an_unchanged_log_is_not_read_again(tmp_path, monkeypatch):
    own_lines._LOG_HASHES.clear()
    reads = []
    real = own_lines._read_hashes
    monkeypatch.setattr(own_lines, "_read_hashes", lambda p, paths, start=0: reads.append(start) or real(p, paths, start))
    log, paths = _log(tmp_path, 3), {own_lines._norm("D:/r/a.md")}
    a = own_lines.hashes_from_log(log, paths)
    b = own_lines.hashes_from_log(log, paths)
    assert len(reads) == 1 and a == b and b is not None
    b[next(iter(b))].add("changed by a caller")
    assert own_lines.hashes_from_log(log, paths) == a, "a caller's change never reaches what is kept"


def test_a_grown_log_or_other_paths_are_read_again(tmp_path, monkeypatch):
    own_lines._LOG_HASHES.clear()
    reads = []
    real = own_lines._read_hashes
    monkeypatch.setattr(own_lines, "_read_hashes", lambda p, paths, start=0: reads.append(start) or real(p, paths, start))
    log, paths = _log(tmp_path, 3), {own_lines._norm("D:/r/a.md")}
    first = own_lines.hashes_from_log(log, paths)
    _log(tmp_path, 5)
    grown = own_lines.hashes_from_log(log, paths)
    own_lines.hashes_from_log(log, paths | {own_lines._norm("D:/r/b.md")})
    assert grown is not None and first is not None
    assert len(reads) == 3 and len(grown[own_lines._norm("D:/r/a.md")]) > len(first[own_lines._norm("D:/r/a.md")])


def _bytes(log):
    with open(log, "rb") as fh:
        return len(fh.read())


def test_a_grown_log_is_read_only_from_where_the_last_read_ended(tmp_path, monkeypatch):
    """An idle lane's log still moves (a watch returning, a brief), and a key on the whole file re-read and re-hashed
    the whole log each time: 0.26 of the live tick's 0.27 s of CPU. A session log only grows: read what was appended."""
    own_lines._LOG_HASHES.clear()
    reads = []
    real = own_lines._read_hashes
    monkeypatch.setattr(own_lines, "_read_hashes", lambda p, paths, start=0: reads.append(start) or real(p, paths, start))
    log, paths = _log(tmp_path, 3), {own_lines._norm("D:/r/a.md")}
    three = _bytes(log)
    own_lines.hashes_from_log(log, paths)
    _log(tmp_path, 5)
    grown = own_lines.hashes_from_log(log, paths)
    assert reads == [0, three], "the second read starts where the first ended"
    own_lines._LOG_HASHES.clear()
    assert own_lines.hashes_from_log(log, paths) == grown, "the same hashes as reading the whole log"


def test_a_line_still_being_written_is_read_once_it_is_whole(tmp_path):
    own_lines._LOG_HASHES.clear()
    log, paths = _log(tmp_path, 2), {own_lines._norm("D:/r/a.md")}
    whole = json.dumps({"message": {"content": [{"type": "tool_use", "name": "Write",
                                                 "input": {"file_path": "D:/r/a.md", "content": "the late line, long"}}]}})
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(whole[:40])                          # half a line: the writer hasn't finished it
    before = own_lines.hashes_from_log(log, paths)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(whole[40:] + "\n")
    after = own_lines.hashes_from_log(log, paths)
    late = own_lines.line_hash("the late line, long")
    assert before is not None and after is not None
    assert late not in before[own_lines._norm("D:/r/a.md")] and late in after[own_lines._norm("D:/r/a.md")]


def test_a_log_shorter_than_what_was_read_is_read_from_the_start(tmp_path, monkeypatch):
    own_lines._LOG_HASHES.clear()
    reads = []
    real = own_lines._read_hashes
    monkeypatch.setattr(own_lines, "_read_hashes", lambda p, paths, start=0: reads.append(start) or real(p, paths, start))
    log, paths = _log(tmp_path, 5), {own_lines._norm("D:/r/a.md")}
    own_lines.hashes_from_log(log, paths)
    _log(tmp_path, 2)                                 # rewritten, shorter
    got = own_lines.hashes_from_log(log, paths)
    assert reads == [0, 0] and got is not None and len(got[own_lines._norm("D:/r/a.md")]) == 2


# ---------------------------------------------------------------------- the parser's board
def test_the_parser_board_annotates_every_lane_in_one_call(monkeypatch):
    regs = [{"lane": f"l{i}", "harness": "claude-code", "log_path": f"/x/{i}.jsonl"} for i in range(4)]
    monkeypatch.setattr(fleet, "_load_registry", lambda: regs)
    monkeypatch.setitem(fleet.READERS, "claude-code",
                        lambda log, since: {"files": {f"D:/r/{log[-7]}.md": {"edit": 1}}, "counts": {}})
    monkeypatch.setattr(fleet, "commits_by_repo", lambda d: {})
    calls = []
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: calls.append(len(many)) or list(many))
    monkeypatch.setattr(fleet, "_annotate_git", lambda files: pytest.fail("a lane annotated on its own"))
    board = fleet.build_board()
    assert calls == [4] and len(board["lanes"]) == 4


BOARD_PARTS = ("board.source", "board.frames", "board.context_fill", "board.docs", "board.attention", "board.hidden",
               "board.retain_since", "board.pins")


def test_each_piece_of_the_board_build_is_charged_by_name_and_the_board_is_unchanged(monkeypatch):
    """With no page open the alert tick builds the board every tick, and only context_fill had a name: the other
    0.15 s a build could not be placed. Each piece now has its own part, once a build; what the board says is as before."""
    from command_bridge import loopcost
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    monkeypatch.setattr(fleet, "cached_board", lambda wait=True, period_s=0.0: {
        "server_epoch": 100.0, "source": "gatherer",
        "lanes": [{"lane": "kepler", "activity": {"last_activity_epoch": 5}},
                  {"lane": "deneb", "activity": {"last_activity_epoch": 6}}]})
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: {"kepler"})
    monkeypatch.setattr(server, "_lane_context", lambda logs=None: {"kepler": {"used": 10}})
    monkeypatch.setattr(server, "_lane_docs", lambda logs=None: {"kepler": ["a.md"]})
    monkeypatch.setattr(server, "_lane_attention", lambda session, lanes: {"deneb": {"since": 3}})
    monkeypatch.setattr(fleet, "load_hidden", lambda: {})
    monkeypatch.setattr(fleet, "filter_hidden", lambda lanes, hidden: lanes)
    monkeypatch.setattr(fleet, "retain_since", lambda session, now: 42.0)
    monkeypatch.setattr(fleet, "load_pins", lambda: {"kepler": [1, 2]})
    out = server._fleet_activity(None)
    assert out["lanes"] == {"kepler": {"last_activity_epoch": 5, "has_frame": True, "context": {"used": 10, "docs": ["a.md"]}},
                            "deneb": {"last_activity_epoch": 6, "has_frame": False, "attention": {"since": 3}}}
    assert (out["retain_since"], out["pins"], out["source"], out["server_epoch"]) == (42.0, {"kepler": [1, 2]}, "gatherer", 100.0)
    parts = loopcost.STATE["parts"]
    assert {n: parts[n][0] for n in BOARD_PARTS if n in parts} == dict.fromkeys(BOARD_PARTS, 1)
