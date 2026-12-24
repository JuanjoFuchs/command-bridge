"""The board from the gatherer's totals (TNI spec 005 stage 2, "migrate", AC7).

JJ: "I would like all the functionality that enables Command Bridge around visualizing what each
agent and sub-agent is doing ... Everything from the session logs without the need for a hook."

`fleet.cached_board` (the repo canvas, the cards, the dots, `command-bridge fleet`) now reads the gatherer's
`/entities` by default (`COMMAND_BRIDGE_FLEET_SOURCE`), with fleet.py's own parser as the fallback while the gatherer
is down. AC7 is held two ways: the existing fleet tests that hand the board's readers a board now run on the gatherer
path too (`board_source`, `tests/gatherer_path.py`), and each claim the other fleet tests make of fleet.py's parser is
made here of the recorded document, or named (`AC7`, checked against the test files themselves).

`tests/fixtures/gatherer-entities-v1.json` is a recorded `GET /entities` (schema 1, with `window_s`),
cut to five main sessions and their 22 sub-agents (one session with sub-agents of sub-agents). Scrubbed: every id is
a fake, every path segment is `d<n>`/`f<n>`, every sub-agent description is x's, every program and subcommand outside
a short public list is `cmd<n>`/`sub<n>`. Agent names, types and counts are as recorded; every time and length is
invented, in the recorded order.
"""
import ast
import datetime as dt
import http.server
import json
import os
import threading
import time

import pytest

from command_bridge import board_compare, config, fleet, gatherer_board, server
from tests import gatherer_path

DOC = gatherer_path.recorded()
A = {a["id"]: a for a in DOC["agents"]}
ROOTS = {a["name"]: a for a in DOC["agents"] if not a["parent"] and a["name"]}
REG = [{"lane": name, "pane": f"w1:p{i}", "harness": "claude-code", "session_id": e["id"],
        "log_path": f"/nowhere/{e['id']}.jsonl", "registered_at": "2026-11-04T09:00:00"}
       for i, (name, e) in enumerate(sorted(ROOTS.items()))]
HERE = os.path.dirname(__file__)
REAL_FETCH = gatherer_board.fetch_entities        # at import, before any test's monkeypatch


def _descendants(root_id):
    out, todo = [], [root_id]
    while todo:
        parent = todo.pop()
        kids = [a for a in DOC["agents"] if a["parent"] == parent]
        out += kids
        todo += [k["id"] for k in kids]
    return out


@pytest.fixture
def gatherer(monkeypatch):
    """The board's source is the gatherer, serving the recorded document, at the moment it was recorded."""
    calls = []

    def fetch(timeout=None, held=None):
        calls.append(1)
        return json.loads(json.dumps(DOC))
    monkeypatch.delenv("COMMAND_BRIDGE_FLEET_SOURCE", raising=False)
    # A test is an isolated run (conftest's scratch COMMAND_BRIDGE_DIR), which reads no gatherer it did not name
    # (config.isolated, the rig rule); the fetch below is faked, so the URL is only a name.
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(gatherer_board, "fetch_entities", fetch)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [dict(r) for r in REG])
    def fake(files):
        return {p: {**f, "repo": p.split("\\")[1] if "\\" in p else None, "in_repo": "\\" in p, "dirty": False}
                for p, f in files.items()}
    monkeypatch.setattr(fleet, "_annotate_git", fake)
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many, period_s=0.0: [fake(f) for f in many])   # a build's one call
    monkeypatch.setattr(fleet.time, "time", lambda: DOC["t"])
    return calls


def _down(monkeypatch, why="no gatherer here"):
    def fail(timeout=None, held=None):
        raise ConnectionRefusedError(why)
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", "http://127.0.0.1:9")   # named, as in the `gatherer` fixture
    monkeypatch.setattr(gatherer_board, "fetch_entities", fail)


def lanes(board):
    return {r["lane"]: r["activity"] for r in board["lanes"]}


# ---- AC7: every existing fleet test, and how it holds on the gatherer path -------------------------------------------
# `both`: it takes `board_source` and runs on the board the gatherer path makes. `here:<test>`: its claim is about
# what the session logs come to, made here of the recorded document. `parser`: about fleet.py's reading itself (its
# offsets, its file opens), which only the fallback still does; stage 3 deletes it with the parser. `same`: about
# something both sources share and neither changes (the turn log, the registry, the agent-state file, the watcher).
AC7 = {
    "test_fleet_commands.py": {
        "test_a_tool_with_subcommands_keeps_the_subcommand": "here:test_commands_are_named_by_fleets_split",
        "test_a_chain_counts_each_invocation_and_drops_trivial_utilities": "here:test_commands_are_named_by_fleets_split",
        "test_a_script_is_charted_as_the_script": "here:test_commands_are_named_by_fleets_split",
        "test_inline_code_is_one_python_call_not_its_statements": "here:test_commands_are_named_by_fleets_split",
        "test_what_runs_after_a_typed_text_counts_and_the_text_never_does": "here:test_commands_are_named_by_fleets_split",
        "test_a_quoted_path_beside_a_typed_text_is_the_program_it_names": "here:test_commands_are_named_by_fleets_split",
        "test_a_function_the_line_defines_is_no_command": "here:test_commands_are_named_by_fleets_split",
        "test_no_word_of_a_quoted_text_or_a_comment_is_a_command": "here:test_commands_are_named_by_fleets_split",
        "test_a_quoted_word_is_never_a_subcommand": "here:test_commands_are_named_by_fleets_split",
        "test_a_long_line_is_read_in_one_pass": "here:test_commands_are_named_by_fleets_split",
        "test_the_reader_records_commands_per_subcommand": "here:test_the_reader_records_commands_per_subcommand",
    },
    "test_fleet_concurrent_reads.py": {
        "test_concurrent_readers_never_push_the_offset_past_the_file": "parser",
        "test_an_offset_left_past_the_end_reseeds": "parser",
    },
    "test_fleet_freshest_row.py": {
        "test_a_dead_duplicate_listed_last_does_not_blank_the_live_row": "both",
        "test_the_newer_of_two_live_rows_wins_whatever_the_order": "both",
    },
    "test_fleet_hide.py": {
        "test_hide_list_unhide_round_trip_persists": "both",
        "test_unknown_names_are_reported_and_never_stored": "both",
        "test_unhide_with_no_names_and_no_all_is_bad_input": "same",
        "test_bare_fleet_still_reports_every_repo": "both",
        "test_the_page_payload_drops_hidden_repos_case_insensitively": "both",
        "test_a_corrupt_hidden_file_hides_nothing": "same",
        "test_describe_lists_the_new_verbs": "same",
    },
    "test_fleet_registry_prune.py": {
        "test_prune_keeps_the_newest_entry_per_lane_and_archives_the_rest": "same",
        "test_registering_a_lane_supersedes_its_older_panes": "same",
        "test_the_board_never_reads_the_archive_and_history_does": "same",
    },
    "test_fleet_retention.py": {
        "test_the_nth_turn_wins_when_it_reaches_further_back_than_the_hour": "same",
        "test_the_hour_floor_wins_when_his_turns_are_recent": "same",
        "test_fewer_than_n_turns_reach_back_to_the_first": "same",
        "test_no_turns_is_the_floor_alone": "same",
        "test_the_numbers_are_named_config": "same",
        "test_the_tail_reads_appended_bytes_and_keeps_the_last_n": "same",
        "test_a_half_written_line_waits_for_the_rest": "same",
        "test_the_payload_carries_retain_since": "both",
        "test_canon_path_merges_separators_and_drive_case": "here:test_each_file_has_one_spelling",
        "test_canon_path_leaves_posix_paths_alone": "here:test_each_file_has_one_spelling",
        "test_canon_path_keeps_the_rest_of_the_case": "here:test_each_file_has_one_spelling",
        "test_one_file_under_two_spellings_is_one_entry": "here:test_each_file_has_one_spelling",
    },
    "test_fleet_work.py": {
        "test_a_subagents_files_and_commands_count_for_its_parent_lane":
            "here:test_a_subagents_files_and_commands_count_for_its_parent_lane",
    },
    "test_fs_churn.py": {
        "test_log_path_creates_its_directory_once": "same",
        "test_a_watcher_scan_makes_no_per_file_stat_call": "same",
        "test_the_scan_still_sees_an_edit_a_new_file_and_a_deletion": "same",
        "test_a_pass_reads_each_distinct_log_once": "here:test_one_fetch_per_board_however_many_rows",
        "test_a_log_that_has_not_grown_is_not_reopened": "here:test_a_fresh_document_is_not_fetched_again",
    },
}


def _tests_in(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    return {n.name: [a.arg for a in n.args.args] for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")}


def test_every_existing_fleet_test_runs_on_the_gatherer_path_or_says_why():
    """AC7, checked against the files themselves: a fleet test added later, or one whose `both` lost its
    `board_source`, fails here rather than passing unseen on the parser alone."""
    mine = _tests_in(__file__)
    for fname, table in AC7.items():
        found = _tests_in(os.path.join(HERE, fname))
        assert set(found) == set(table), (fname, set(found) ^ set(table))
        for name, how in table.items():
            if how == "both":
                assert "board_source" in found[name], (fname, name)
            elif how.startswith("here:"):
                assert how[5:] in mine, (fname, name, how)
            else:
                assert how in ("parser", "same"), how


# ---- the setting ----------------------------------------------------------------------------------------------------

def test_the_source_is_a_registered_setting_defaulting_to_the_gatherer(monkeypatch):
    keys = {s["key"]: s for s in config.SETTINGS}
    assert "COMMAND_BRIDGE_FLEET_SOURCE" in keys
    monkeypatch.delenv("COMMAND_BRIDGE_FLEET_SOURCE", raising=False)
    monkeypatch.setattr(config, "isolated", lambda: False)   # the default on a real serve (a test is isolated)
    assert config.fleet_source() == "gatherer"
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_SOURCE", "fleet")
    assert config.fleet_source() == "fleet"
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_SOURCE", "nonsense")
    assert config.fleet_source() == "gatherer"


def test_set_to_fleet_the_board_never_asks_the_gatherer(gatherer, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_FLEET_SOURCE", "fleet")
    board = fleet.cached_board()
    assert board["source"] == "fleet" and gatherer == [] and "fallback" not in board


# ---- the claims of the fleet tests, of the recorded document ---------------------------------------------------------

def test_the_board_is_the_gatherers_one_row_per_registration(gatherer):
    """`build_board`'s shape, so every reader of it works unchanged; the totals are the contract's, unchanged."""
    board = fleet.cached_board()
    assert board["source"] == "gatherer" and board["gatherer"]["seq"] == DOC["seq"]
    assert [r["lane"] for r in board["lanes"]] and {r["lane"] for r in board["lanes"]} == set(ROOTS)
    for name, act in lanes(board).items():
        ent = ROOTS[name]
        assert {p: {k: f[k] for k in ent["files"][p]} for p, f in act["files"].items()} == ent["files"]
        assert act["commands"] == ent["commands"]


def test_a_subagents_files_and_commands_count_for_its_parent_lane(gatherer):
    """test_fleet_work's claim. JJ: "what about the activities of those agents? like the files they touch,
    the commands they execute … without asking the sub agents to register." Every sub-agent's file and command is on
    its lane, at every depth, never counted below the sub-agent's own."""
    acts = lanes(fleet.cached_board())
    checked = 0
    for name, root in ROOTS.items():
        subs = _descendants(root["id"])
        assert {s["id"] for s in subs} == {s["id"] for s in acts[name]["subagents"]}
        for s in subs:
            for p, f in s["files"].items():
                lane_f = acts[name]["files"][p]
                assert all(lane_f[k] >= f[k] for k in ("read", "edit", "write", "chars")), (name, p)
                checked += 1
            for k, c in s["commands"].items():
                assert acts[name]["commands"][k]["n"] >= c["n"]
    nested = [s for s in DOC["agents"] if s["parent"] and A[s["parent"]]["parent"]]
    assert nested and checked > 20


def test_the_reader_records_commands_per_subcommand(gatherer):
    """test_fleet_commands' reader claim: one record per program and subcommand, with the tokens in and out, and the
    latest run's own in and out."""
    gs = lanes(fleet.cached_board())["magnus"]["commands"]["git status"]
    assert gs["cmd"] == "git" and gs["sub"] == "status" and gs["n"] >= 1
    assert gs["in_chars"] > 0 and gs["out_chars"] > 0
    assert {"last_in_t", "last_in_chars", "last_out_t", "last_out_chars"} <= set(gs)


def test_commands_are_named_by_fleets_split(gatherer):
    """test_fleet_commands' split claims (subcommands kept, trivial utilities and keywords dropped, a script charted as
    the script, inline code one `python -c (inline)`), of the recorded document: no trivial utility or shell keyword
    is a program, each key is its program and subcommand, and scripts and inline python appear as fleet.py names
    them. The one intended difference: a quoted word is never a program (spec 005)."""
    keys = {k: c for e in DOC["agents"] for k, c in e["commands"].items()}
    assert keys
    for k, c in keys.items():
        assert k == c["cmd"] + (" " + c["sub"] if c["sub"] else "")
        assert c["cmd"] not in fleet._TRIVIAL and c["cmd"] not in fleet._KEYWORDS, k
    assert any(c["cmd"].endswith(".py") for c in keys.values())
    assert "python -c (inline)" in keys and keys["git status"]["sub"] == "status"


def test_each_file_has_one_spelling(gatherer):
    """test_fleet_retention's canon_path claims: the contract spells a path as fleet.py's `canon_path` does, so one
    file is one entry."""
    paths = {p for e in DOC["agents"] for p in e["files"]}
    assert paths and all(fleet.canon_path(p) == p for p in paths)


def test_a_dead_duplicate_listed_last_does_not_blank_the_live_row(gatherer, monkeypatch):
    """test_fleet_freshest_row's claim, of the recorded document: a stale pane file for a session the gatherer no
    longer lists comes last and must not blank the live row."""
    stale = {"lane": "magnus", "pane": "w9:pT", "harness": "claude-code", "session_id": "gone",
             "registered_at": "2026-10-01T00:00:00"}
    monkeypatch.setattr(fleet, "_load_registry", lambda: [dict(r) for r in REG] + [stale])
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    fleet.board_from_source()               # a good document in hand: the push draws it and never waits
    out = server._fleet_activity()
    assert out["source"] == "gatherer"
    assert len(out["lanes"]["magnus"]["files"]) == len(ROOTS["magnus"]["files"])


def test_hidden_repos_leave_the_page_but_not_the_board(gatherer, tmp_sessions, monkeypatch):
    """test_fleet_hide's claims, of the recorded document."""
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    known = fleet.known_repos(fleet.cached_board())
    assert known
    repo = known[0]
    fleet.hide_repos([repo.upper()], known)
    page = server._fleet_activity()["lanes"]
    assert all(f.get("repo") != repo for act in page.values() for f in act["files"].values())
    assert any(f.get("repo") == repo for r in fleet.cached_board()["lanes"] for f in r["activity"]["files"].values())


def test_one_fetch_per_board_however_many_rows(gatherer, monkeypatch):
    """test_fs_churn's claim: one read per board, not one per registry row."""
    monkeypatch.setattr(fleet, "_load_registry", lambda: [dict(r) for r in REG] * 5)
    board = fleet.board_from_source()
    assert len(board["lanes"]) == 5 * len(REG) and gatherer == [1]


def test_a_fresh_document_is_not_fetched_again(gatherer, monkeypatch):
    """test_fs_churn's not-reopened claim, of the gatherer path: a document under GATHERER_REFRESH_S old is drawn
    again, not fetched again."""
    clock = [DOC["t"]]
    monkeypatch.setattr(fleet.time, "time", lambda: clock[0])
    fleet.board_from_source()
    clock[0] += config.GATHERER_REFRESH_S / 2
    fleet.board_from_source()
    assert gatherer == [1]
    clock[0] += config.GATHERER_REFRESH_S
    fleet.board_from_source()
    assert gatherer == [1, 1]


def test_the_committing_ring_is_the_gatherers_commit_fact():
    """The verifier: `_commit_t` read only `git commit`, so a wrapper's commit command lit no ring on 11 lanes. The ring
    (`last_commit_epoch`) and the count are the entity's `commits` / `last_commit` (TNI 7345dbe), fleet.py's rule
    applied to the raw line on the gatherer's side, whatever the command's name."""
    run = {"cmd": "mycommit", "sub": "apply", "n": 2, "t": 900.0, "in_chars": 9, "out_chars": 9, "last_in_t": 900.0}
    e = {"id": "s", "files": {}, "commands": {"mycommit apply": run}, "commits": 1, "last_commit": 880.0}
    act = gatherer_board.activity_of(e)
    assert act["last_commit_epoch"] == 880.0 and act["counts"]["commits"] == 1
    none = gatherer_board.activity_of({**e, "commits": 0, "last_commit": None})
    assert none["last_commit_epoch"] is None and none["counts"]["commits"] == 0
    old = gatherer_board.activity_of({"id": "s", "files": {}, "commands": {"git commit": {**run, "cmd": "git",
                                                                                         "sub": "commit", "n": 3}}})
    assert old["counts"]["commits"] == 3 and old["last_commit_epoch"] == 900.0   # a gatherer before the fact


def test_a_quoted_path_glued_to_an_assignment_is_never_a_program():
    """FR7, the gatherer's new case (TNI 7345dbe), in the comparison's copy of the rules: `$v='C:\\...\\folder'` is a
    value, so its last folder is no program; a quoted path standing as a word of its own still can be."""
    assert fleet.normalize_command(fleet.strip_quoted("$v='C:\\work\\tools\\deploy'; git status")) == [("git", "status")]
    assert fleet.normalize_command(fleet.strip_quoted('& "C:\\Program Files\\Git\\bin\\git.exe" status')) == \
        [("git", "status")]


def test_the_call_operator_on_a_literal_variable_keeps_its_program():
    """The gatherer's rule (TNI 8b996b7), in the comparison's copy: `& $v brief` runs the program `$v` was assigned in
    the same command, so the brief to orion is `command-bridge brief`. Anything not a literal word or path (an
    expansion, a quoted sentence, a variable never assigned) leaves no program."""
    def runs(line):
        return fleet.normalize_command(fleet.strip_quoted(fleet.resolve_called(line)))
    assert runs("$v='C:\\work\\bin\\command-bridge.cmd'; & $v brief --lane orion \"a note\"") == \
        [("command-bridge", "brief")]
    assert runs('$v = "C:\\Program Files\\cb\\command-bridge.cmd"; & $v say "hi"') == [("command-bridge", "say")]
    assert runs("$V='C:\\x\\command-bridge.cmd'; & $v watch") == [("command-bridge", "watch")]    # a variable's case
    for line in ("& $v brief", '$v = "$env:CB\\command-bridge.cmd"; & $v say', "$v = 'hello there'; & $v"):
        assert runs(line) == [], line
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    log_line = _use("b1", "PowerShell", {"command": "$v='C:\\x\\command-bridge.cmd'; & $v brief --lane orion \"n\""}, ts)
    st = {"files": {}, "counts": fleet._blank_counts(), "last": None, "since": None}
    fleet._ingest_line(log_line, st, dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1), spec005=True)
    assert set(st["cmds"]) == {"command-bridge brief"}


def test_the_harness_session_ended_note_is_no_output(tmp_path):
    """The gatherer's rule (TNI 1ff708b), in the comparison's copy: the result the harness writes for a call its session
    ended under is no output (the gatherer ends that call `abandoned` and counts nothing of it)."""
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    ended = fleet.SESSION_ENDED + " this call could complete.]"
    log = tmp_path / "s.jsonl"
    log.write_text("\n".join([
        _use("w1", "Bash", {"command": "command-bridge watch --lane x"}, ts),
        json.dumps({"timestamp": ts, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "w1", "content": [{"type": "text", "text": ended}]}]}}),
        _use("g1", "Bash", {"command": "git status"}, ts),
        json.dumps({"timestamp": ts, "message": {"content": [
            {"type": "tool_result", "tool_use_id": "g1", "content": "x" * 50}]}}),
    ]) + "\n", encoding="utf-8")
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    raw = fleet._read_claude_log(str(log), since, store={})
    assert raw["commands"]["command-bridge watch"]["out_chars"] == len(ended)              # fleet.py as it is
    act = fleet._read_claude_log(str(log), since, store={}, spec005=True)
    assert act["commands"]["command-bridge watch"]["out_chars"] == 0
    assert act["commands"]["command-bridge watch"]["n"] == 1 and act["commands"]["git status"]["out_chars"] == 50


def test_the_contracts_new_fields_change_nothing_on_the_board():
    """TNI 1ff708b: results carry `duration_s` and `outcome`, entities list `open_calls`. The board needs none of them
    yet: the same board and the same lines between agents with them as without."""
    doc = json.loads(json.dumps(DOC))
    for a in doc["agents"]:
        a["open_calls"] = [{"call": "toolu_x", "tool": "Bash", "cmd": "git", "sub": "status", "t": DOC["t"] - 5,
                            "bg": False, "waits": "other"}]
    before = gatherer_board.build_board(DOC, REG, DOC["t"])
    after = gatherer_board.build_board(doc, REG, DOC["t"])
    assert [r["activity"]["files"] for r in after["lanes"]] == [r["activity"]["files"] for r in before["lanes"]]
    assert [r["activity"]["commands"] for r in after["lanes"]] == [r["activity"]["commands"] for r in before["lanes"]]
    ring = gatherer_board.MessageRing()
    ring.add({"seq": 1, "kind": "result", "call": "toolu_x", "chars": 9, "duration_s": 2.5, "outcome": "ok"})
    note = {"seq": 2, "t": DOC["t"], "kind": "message", "from": ROOTS["magnus"]["id"], "to": [ROOTS["sirius"]["id"]],
            "channel": "note", "chars": 3}
    ring.add(note)
    assert ring.since(0) == [note] and ring.last == 2
    assert [(m["from"], m["to"]) for m in gatherer_board.message_lanes(ring.since(0), doc, [])] == [("magnus", "sirius")]


def test_a_registered_session_the_gatherer_does_not_list_is_empty_not_an_error(gatherer, monkeypatch):
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "idle", "harness": "claude-code",
                                                          "session_id": "not-listed"}])
    act = lanes(fleet.cached_board())["idle"]
    assert act["files"] == {} and act["commands"] == {} and "error" not in act


# ---- the window: only the gatherer's own ----------------------------------------------------------------------------

def test_another_window_is_refused_never_relabelled(gatherer, tmp_sessions, capsys):
    """The gatherer's counts cover its 24 h. `fleet --hours 1` used to drop entries older than an hour but keep their
    24-hour counts. Now any other window is refused, with the remedy, exit 2."""
    from tests.test_cli_surface import run
    board = fleet.board_from_source(hours=1)
    assert board["code"] == "invalid_input" and "24 h" in board["error"] and board["lanes"] == []
    code, out, _ = run(["fleet", "--hours", "1"], capsys)
    assert isinstance(out, dict)
    assert code == 2 and out["code"] == "invalid_input" and "COMMAND_BRIDGE_FLEET_SOURCE=fleet" in out["remedy"]
    code, out, _ = run(["fleet", "--hours", "24"], capsys)
    assert isinstance(out, dict)
    assert code == 0 and out["source"] == "gatherer" and out["lanes"]


# ---- the fallback, and a gatherer that never blocks the push ---------------------------------------------------------

def _log(tmp_path):
    log = tmp_path / "s.jsonl"
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    log.write_text(json.dumps({"timestamp": ts, "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/parser.py"}}]}}) + "\n",
                   encoding="utf-8")
    return str(log)


def test_the_gatherer_down_the_board_is_fleet_pys_and_says_why(tmp_path, monkeypatch):
    _down(monkeypatch)
    log = _log(tmp_path)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "l", "harness": "claude-code", "log_path": log}])
    board = fleet.board_from_source()
    assert board["source"] == "fleet" and "no gatherer here" in board["fallback"]
    assert "/x/parser.py" in lanes(board)["l"]["files"]


def test_after_a_failure_the_gatherer_is_tried_again_only_after_the_back_off(tmp_path, monkeypatch):
    _down(monkeypatch)
    log = _log(tmp_path)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "l", "harness": "claude-code", "log_path": log,
                                                          "session_id": ROOTS["magnus"]["id"]}])
    clock = [DOC["t"]]
    monkeypatch.setattr(fleet.time, "time", lambda: clock[0])
    assert fleet.board_from_source()["source"] == "fleet"
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: json.loads(json.dumps(DOC)))
    clock[0] += config.GATHERER_RETRY_S - 1
    assert fleet.board_from_source()["source"] == "fleet"          # still backing off
    clock[0] += 2
    assert fleet.board_from_source()["source"] == "gatherer"       # and back


def test_back_on_the_parser_it_reseeds_from_the_tail(gatherer, tmp_path, monkeypatch):
    """Serving from the gatherer for hours leaves the parser's offsets hours behind; reading everything appended since
    would stall the board (42 s measured for a whole re-read). The parser starts again from each log's tail."""
    fleet.board_from_source()
    fleet._LOG_STATE["/stale/log.jsonl"] = {"offset": 1}
    _down(monkeypatch)
    monkeypatch.setattr(fleet, "_GDOC", {"doc": None, "at": 0.0, "inflight": False})
    assert fleet.board_from_source()["source"] == "fleet"
    assert "/stale/log.jsonl" not in fleet._LOG_STATE


def test_a_document_of_another_schema_is_a_fallback_not_a_board(gatherer, monkeypatch):
    monkeypatch.setattr(gatherer_board, "fetch_entities",
                        lambda timeout=None, held=None: gatherer_board.check({**DOC, "schema": 2}) or DOC)
    board = fleet.board_from_source()
    assert board["source"] == "fleet" and "schema" in board["fallback"]


class _Trickle(http.server.BaseHTTPRequestHandler):
    """A gatherer that answers `/entities` one byte at a time (the verifier's: one byte a second)."""
    delay = 0.05

    def do_GET(self):
        body = json.dumps(DOC).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            for i in range(len(body)):
                self.wfile.write(body[i:i + 1])
                self.wfile.flush()
                time.sleep(self.delay)
        except OSError:
            pass

    def log_message(self, format, *args):  # noqa: A002 (the base class's name)
        pass


@pytest.fixture
def trickle(monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Trickle)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    yield srv
    srv.shutdown()
    srv.server_close()


class _Whole(http.server.BaseHTTPRequestHandler):
    """A gatherer that answers at once, with Content-Length (the verifier: this failed, WinError 10038)."""
    def do_GET(self):
        body = json.dumps(DOC).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        pass


class _Chunked(http.server.BaseHTTPRequestHandler):
    """A gatherer that streams its answer in chunks, as the live one does."""
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = json.dumps(DOC).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        for i in range(0, len(body), 30_000):
            part = body[i:i + 30_000]
            self.wfile.write(f"{len(part):x}\r\n".encode() + part + b"\r\n")
        self.wfile.write(b"0\r\n\r\n")

    def log_message(self, format, *args):  # noqa: A002
        pass


@pytest.mark.parametrize("handler", [_Whole, _Chunked], ids=["content-length", "chunked"])
def test_a_whole_answer_is_read_however_it_is_framed(handler, monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{srv.server_address[1]}")
        doc = REAL_FETCH(timeout=3.0)
        assert doc["seq"] == DOC["seq"] and len(doc["agents"]) == len(DOC["agents"])
    finally:
        srv.shutdown()
        srv.server_close()


class _Tagged(http.server.BaseHTTPRequestHandler):
    """A gatherer that tags its document as the TNI gatherer does ("<seq>-<t>") and answers 304 to that tag. `tags`
    off is an older gatherer: no tag, every answer whole. Every If-None-Match it got is kept in `asked`."""
    tags = True
    asked: list = []

    def do_GET(self):
        body = json.dumps(DOC).encode()
        tag = f'"{DOC["seq"]}-{json.dumps(DOC["t"])}"'
        type(self).asked.append(self.headers.get("If-None-Match"))
        if self.tags and self.headers.get("If-None-Match") == tag:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        if self.tags:
            self.send_header("ETag", tag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):  # noqa: A002
        pass


@pytest.fixture
def tagged(monkeypatch):
    _Tagged.tags, _Tagged.asked = True, []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Tagged)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    yield _Tagged
    srv.shutdown()
    srv.server_close()


def test_the_tag_is_the_documents_own_seq_and_time_as_json_writes_them():
    assert gatherer_board.entities_tag({"seq": 7, "t": 1000000000.25}) == '"7-1000000000.25"'
    assert gatherer_board.entities_tag({"seq": 7, "t": 1000000000}) == '"7-1000000000"'
    for doc in (None, {}, {"seq": 7}, {"t": 1.0}, {"seq": "7", "t": 1.0}, {"seq": True, "t": 1.0}):
        assert gatherer_board.entities_tag(doc) is None, doc


def test_a_document_held_and_unchanged_comes_back_as_it_is_with_nothing_read(tagged):
    """The gatherer republishes only when its stream moves; the board asks every push. An unchanged answer is a 304,
    and the held document itself comes back: nothing read, nothing parsed."""
    held = REAL_FETCH(timeout=3.0)
    assert tagged.asked == [None], "nothing held: nothing named"
    again = REAL_FETCH(timeout=3.0, held=held)
    assert again is held and tagged.asked[-1] == gatherer_board.entities_tag(DOC)
    moved = {**held, "seq": held["seq"] + 1}
    fresh = REAL_FETCH(timeout=3.0, held=moved)
    assert fresh is not moved and fresh["seq"] == DOC["seq"], "a held document the gatherer no longer has: read whole"


def test_a_gatherer_that_knows_no_tags_still_answers_whole(tagged):
    tagged.tags = False
    held = REAL_FETCH(timeout=3.0)
    again = REAL_FETCH(timeout=3.0, held=held)
    assert again is not held and again["seq"] == DOC["seq"] and len(again["agents"]) == len(DOC["agents"])


def test_an_unchanged_answer_keeps_the_held_document_fresh(tagged, monkeypatch):
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    held = json.loads(json.dumps(DOC))
    monkeypatch.setattr(fleet, "_GDOC", {"doc": held, "at": time.time() - 30, "inflight": True})
    fleet._fetch_gatherer_doc()
    assert fleet._GDOC["doc"] is held and time.time() - fleet._GDOC["at"] < 2 and not fleet._GDOC["inflight"]
    assert fleet._SOURCE["error"] is None


def test_every_fetch_runs_on_one_long_lived_thread(gatherer, monkeypatch):
    """One fetch thread for the server's life, not one started per fetch (about 27 a minute while a page is open)."""
    ran: list = []
    # (a fetch thread of an earlier test may still be finishing a slow fetch: only the ones started here are counted)
    before = {t.ident for t in threading.enumerate() if t.name == "gatherer-fetch"}

    def fetch(timeout=None, held=None):
        ran.append((threading.get_ident(), threading.current_thread().name))
        return json.loads(json.dumps(DOC))
    monkeypatch.setattr(gatherer_board, "fetch_entities", fetch)
    for _ in range(3):
        monkeypatch.setattr(fleet, "_GDOC", {"doc": None, "at": 0.0, "inflight": False})
        fleet._GDOC_FIRST.set()
        fleet.board_from_source(wait=False)
        _settle()
    assert len(ran) == 3 and len({i for i, _ in ran}) == 1 and ran[0][1] == "gatherer-fetch"
    assert fleet._GDOC_WORKER["thread"].is_alive()
    assert sum(t.name == "gatherer-fetch" and t.ident not in before for t in threading.enumerate()) == 1


def test_a_fetch_thread_that_died_is_started_again_and_a_replaced_one_steps_aside(gatherer, monkeypatch):
    """A registered thread that is no longer alive is replaced at the next fetch; and a live thread that is no longer the
    registered one leaves on its next wake without fetching, so two threads never fetch at once."""
    ran: list = []

    def fetch(timeout=None, held=None):
        ran.append(threading.get_ident())
        return json.loads(json.dumps(DOC))
    monkeypatch.setattr(gatherer_board, "fetch_entities", fetch)
    fleet._GDOC_FIRST.set()

    def one_fetch():
        monkeypatch.setattr(fleet, "_GDOC", {"doc": None, "at": 0.0, "inflight": False})
        fleet.board_from_source(wait=False)
        _settle()
    one_fetch()
    old = fleet._GDOC_WORKER["thread"]
    assert old.is_alive()
    dead = threading.Thread(target=lambda: None, name="gatherer-fetch")
    dead.start()
    dead.join()
    fleet._GDOC_WORKER["thread"] = dead            # as if the registered thread had died, with `old` still waiting
    ran.clear()
    one_fetch()
    new = fleet._GDOC_WORKER["thread"]
    assert new is not dead and new is not old and new.is_alive()
    old.join(2.0)
    assert not old.is_alive(), "the replaced thread left on its wake"
    assert ran == [new.ident], "only the registered thread fetched"


def test_a_trickling_gatherer_is_cut_off_at_the_whole_fetchs_deadline(trickle, monkeypatch):
    """urllib's timeout is per read, so a byte every 50 ms never trips it (the verifier: one byte a second froze the
    push 45 s+). The fetch's deadline is the whole fetch's."""
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    got: list = []

    def fetch():
        try:
            got.append(gatherer_board.fetch_entities(timeout=0.6))
        except Exception as exc:
            got.append(exc)
    th = threading.Thread(target=fetch, daemon=True)
    t0 = time.monotonic()
    th.start()
    th.join(3.0)                              # a per-read timeout alone would trickle on for hours
    assert not th.is_alive() and time.monotonic() - t0 < 1.5
    assert isinstance(got[0], TimeoutError)


def test_each_board_fetch_is_counted_whole_unchanged_or_failed(monkeypatch):
    """A whole answer is read and parsed (about 11 ms of CPU at the live 1.2 MB); the count says how often."""
    answers = [lambda held: {"schema": 1, "agents": [], "seq": 1},       # whole
               lambda held: held,                                         # a 304: the held document kept
               lambda held: {"schema": 1, "agents": [], "seq": 2},       # whole again
               lambda held: (_ for _ in ()).throw(ConnectionRefusedError("down"))]
    calls = iter(answers)
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: next(calls)(held))
    for _ in answers:
        fleet._fetch_gatherer_doc()
    assert _outcomes() == {"whole": 2, "delta": 0, "unchanged": 1, "failed": 1}


def _outcomes() -> dict:
    return {k: v for k, v in fleet.gatherer_fetch_counts().items() if k in ("whole", "delta", "unchanged", "failed")}


def test_the_first_fetch_with_nothing_held_is_whole(monkeypatch):
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: {"schema": 1, "agents": []})
    fleet._fetch_gatherer_doc()
    assert _outcomes() == {"whole": 1, "delta": 0, "unchanged": 0, "failed": 0}


def test_status_carries_the_fetch_counts_and_they_never_push_a_watch(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(gatherer_board, "fetch_entities", lambda timeout=None, held=None: {"schema": 1, "agents": []})
    fleet._fetch_gatherer_doc()
    st = server.TunnelState("t", token=None, gate_enabled=False)
    snap = st.snapshot()["gatherer_fetches"]
    assert {k: snap[k] for k in ("whole", "delta", "unchanged", "failed")} == {"whole": 1, "delta": 0, "unchanged": 0,
                                                                            "failed": 0}
    assert "bytes" in snap and "parse_s" in snap
    assert "gatherer_fetches" in server._STATUS_VOLATILE


def test_a_port_nobody_listens_on_is_given_up_within_the_connect_deadline(monkeypatch):
    """Windows retries a refused loopback connect for about 2 s; connecting with the whole budget, every first fetch
    with the gatherer down paid it, and the sunflower 2 tab's "isn't answering" came 2 s late. The connect has its own
    deadline, TNI_CONNECT_TIMEOUT_S, inside the budget."""
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                                     # nobody listens on it now
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(config, "GATHERER_TIMEOUT_S", 3.0)
    t0 = time.monotonic()
    with pytest.raises(OSError):                                  # refused, or the connect deadline (TimeoutError)
        gatherer_board.fetch_entities()
    assert time.monotonic() - t0 < config.TNI_CONNECT_TIMEOUT_S + 0.5


def test_a_gatherer_slow_to_answer_after_the_connect_still_gets_the_whole_budget(monkeypatch):
    """The connect deadline is the connect's only: a gatherer that accepts at once and answers after 1.5 s (longer than
    TNI_CONNECT_TIMEOUT_S, inside the budget) is read, not called down."""
    class _Slow(_Whole):
        def do_GET(self):
            time.sleep(1.5)
            super().do_GET()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Slow)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
        monkeypatch.setenv("COMMAND_BRIDGE_GATHERER_URL", f"http://127.0.0.1:{srv.server_address[1]}")
        assert gatherer_board.fetch_entities(timeout=3.0)["schema"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_the_push_never_waits_on_the_gatherer(trickle, monkeypatch, tmp_path):
    """The server's push (`wait=False`) draws the last good document, or the parser, at once, while a bounded fetch runs
    in a thread of its own; and it keeps drawing, every call, however slow the gatherer is."""
    monkeypatch.setattr(gatherer_board, "fetch_entities", REAL_FETCH)
    monkeypatch.setattr(config, "GATHERER_TIMEOUT_S", 0.6)
    log = _log(tmp_path)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "magnus", "harness": "claude-code",
                                                          "log_path": log, "session_id": ROOTS["magnus"]["id"]}])
    # A FRESH server's first call waits for its first fetch, bounded by the fetch's deadline (0.6 s here, + 0.5),
    # rather than parsing every log cold (43.6 s measured; test_cold_board.py). Every call after never waits.
    for i in range(3):
        t0 = time.monotonic()
        board = fleet.board_from_source(wait=False)
        assert time.monotonic() - t0 < (1.4 if i == 0 else 0.3) and board["source"] == "fleet"
        time.sleep(0.1)
    _settle()
    # with a good document in hand, a slow refresh still draws it at once
    monkeypatch.setattr(fleet, "_SOURCE", {"last": None, "down_until": 0.0, "error": None})
    monkeypatch.setattr(fleet, "_GDOC", {"doc": json.loads(json.dumps(DOC)), "at": time.time() - 2, "inflight": False})
    t0 = time.monotonic()
    board = fleet.board_from_source(wait=False)
    assert time.monotonic() - t0 < 0.3 and board["source"] == "gatherer"
    _settle()
    # and the server's own push (`_fleet_activity`, every 2 s) is one of those callers: it never waits either
    monkeypatch.setattr(fleet, "_GDOC", {"doc": None, "at": 0.0, "inflight": False})
    monkeypatch.setattr(fleet, "_SOURCE", {"last": None, "down_until": 0.0, "error": None})
    monkeypatch.setattr(fleet, "_CACHE", {"ts": 0.0, "hours": None, "data": None})
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    t0 = time.monotonic()
    out = server._fleet_activity()
    assert time.monotonic() - t0 < 0.3 and out["source"] == "fleet"
    _settle()


def _settle():
    """Wait out the fetch thread (it ends at its deadline), so none outlives its test or crosses into the next."""
    end = time.monotonic() + 3
    while fleet._GDOC["inflight"] and time.monotonic() < end:
        time.sleep(0.05)
    assert not fleet._GDOC["inflight"]


# ---- the comparison (AC8) -------------------------------------------------------------------------------------------

def _act(files=None, commands=None, counts=None, commit=None, copies=0, quoted=0, cap=0):
    files, commands = files or {}, commands or {}
    c = {"read": 0, "edit": 0, "write": 0, "commits": 0}
    for f in files.values():
        for k in ("read", "edit", "write"):
            c[k] += f.get(k, 0)
    return {"files": files, "commands": commands, "counts": {**c, **(counts or {})}, "last_commit_epoch": commit,
            "spec005": {"copies": copies, "quoted": quoted}, "tail_cap_bytes": cap}


F = {"read": 2, "edit": 1, "write": 0, "chars": 50, "last_op": "edit", "t": 100.0}
C = {"cmd": "git", "sub": "status", "n": 3, "in_chars": 30, "out_chars": 900, "t": 100.0,
     "last_in_t": 99.0, "last_in_chars": 10, "last_out_t": 100.0, "last_out_chars": 300}


def test_equal_lanes_are_equal():
    r = board_compare.compare_lane(_act({"a": F}, {"git status": C}), _act({"a": dict(F)}, {"git status": dict(C)}),
                                   horizon=1e9)
    assert r["verdict"] == "equal" and r["diffs"] == [] and r["compared"] >= 2


def test_any_other_difference_is_reported():
    r = board_compare.compare_lane(_act({"a": F}), _act({"a": {**F, "edit": 2}}), horizon=1e9)
    assert r["verdict"] == "differs"
    assert {"kind": "file", "key": "a", "field": "edit", "gatherer": 1, "fleet": 2} in r["diffs"]


def test_reading_short_differs_even_when_fleets_tail_was_capped():
    """The verifier: allowing 'fleet.py reads short' on a capped lane let a gatherer over-count, a file only the gatherer
    had, and runs 100 times too high all pass. The comparison reads fleet.py past its cap, so nothing is allowed."""
    for g, f in (({"a": F, "b": F}, {"a": F}),                                       # a file only the gatherer has
                 ({"a": {**F, "read": 9}}, {"a": F})):                                # a gatherer over-count
        assert board_compare.compare_lane(_act(g), _act(f, cap=10_000_000), horizon=1e9)["verdict"] == "differs"
    many = board_compare.compare_lane(_act(commands={"git status": {**C, "n": 300}}),
                                      _act(commands={"git status": C}, cap=10_000_000), horizon=1e9)
    assert many["verdict"] == "differs" and many["allowed"]["tail_cap_bytes"] == 10_000_000


def test_counts_commits_and_the_latest_runs_are_compared():
    for g, f in ((_act({"a": F}, counts={"read": 5}), _act({"a": F})),
                 (_act({"a": F}, commit=50.0), _act({"a": F}, commit=60.0)),
                 (_act({"a": F}, counts={"commits": 1}), _act({"a": F})),
                 (_act(commands={"git status": C}), _act(commands={"git status": {**C, "last_out_chars": 1}}))):
        assert board_compare.compare_lane(g, f, horizon=1e9)["verdict"] == "differs"


def test_each_sub_agents_own_totals_are_compared():
    g, f = _act({"a": F}), _act({"a": F})
    same = board_compare.compare_lane(g, f, 1e9, {"s1": _act({"a": F})}, {"s1": _act({"a": F})})
    assert same["verdict"] == "equal" and same["subagents"] == 1
    off = board_compare.compare_lane(g, f, 1e9, {"s1": _act({"a": F})}, {"s1": _act({"a": {**F, "read": 1}})})
    assert off["verdict"] == "differs" and off["diffs"][0]["key"] == "s1:a"
    missing = board_compare.compare_lane(g, f, 1e9, {"s1": _act({"a": F})}, {})
    assert missing["verdict"] == "differs" and missing["diffs"][0]["kind"] == "subagent"


def test_an_entry_touched_after_the_horizon_is_in_flight_not_compared():
    r = board_compare.compare_lane(_act({"a": F}), _act({"a": {**F, "read": 3, "t": 200.0}}), horizon=150.0)
    assert r["verdict"] != "differs" and r["in_flight"] == 1


def test_a_future_stamped_entry_is_a_difference_not_in_flight():
    """The verifier: an entry stamped after the document's own time was skipped as in flight and never compared. The
    gatherer can't have seen a call after its document's `t`, and no log line should be stamped after now."""
    late = board_compare.compare_lane(_act({"a": {**F, "t": 500.0}}), _act({"a": {**F, "t": 500.0}}),
                                      horizon=150.0, doc_t=153.0, now=1000.0)
    assert late["verdict"] == "differs" and late["diffs"][0]["field"] == "future"
    assert late["diffs"][0]["ahead"] == ["gatherer"] and late["in_flight"] == 0
    ahead = board_compare.compare_lane(_act(), _act({"a": {**F, "t": 5000.0}}), horizon=150.0, doc_t=153.0,
                                       now=1000.0)
    assert ahead["verdict"] == "differs" and ahead["diffs"][0]["ahead"] == ["fleet"]
    flying = board_compare.compare_lane(_act({"a": F}), _act({"a": {**F, "read": 3, "t": 152.0}}), horizon=150.0,
                                        doc_t=153.0, now=1000.0)
    assert flying["verdict"] != "differs" and flying["in_flight"] == 1   # fleet read after the document: in flight


def test_a_lane_with_nothing_compared_is_empty_not_equal():
    """The verifier: 7 'equal' lanes compared zero entries."""
    r = board_compare.compare_lane({}, {}, horizon=1e9)
    assert r["verdict"] == "empty"


def test_lanes_pick_the_freshest_row_as_the_page_does():
    board = {"lanes": [{"lane": "k", "activity": {"last_activity_epoch": 5, "files": {"live": F}}},
                       {"lane": "k", "activity": {"last_activity_epoch": None, "files": {}}}]}
    assert board_compare.lanes_of(board)["k"]["files"] == {"live": F}


def _use(tid, name, inp, ts, blob=False):
    rec = {"timestamp": ts, "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}
    if blob:
        rec = {"type": "api-request-blob", "message": rec["message"]}
    return json.dumps(rec, separators=(",", ":"))


def test_fleet_is_read_with_exactly_the_two_named_differences_and_counts_them(tmp_path):
    """A call's `api-request-blob` copy is not counted again, and a quoted word is never a program, which the board's own
    parser now holds too; the activity says how many of each it changed (numbers: a quoted word may be private)."""
    ts = dt.datetime.now(dt.timezone.utc).isoformat()
    log = tmp_path / "s.jsonl"
    log.write_text("\n".join([
        _use("e1", "Edit", {"file_path": "/x/a.py", "new_string": "b"}, ts),
        _use("e1", "Edit", {"file_path": "/x/a.py", "new_string": "b"}, ts, blob=True),
        _use("b1", "Bash", {"command": 'git commit -m "fix it; private words"'}, ts),
    ]) + "\n", encoding="utf-8")
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
    raw = fleet._read_claude_log(str(log), since, store={})
    assert raw["files"]["/x/a.py"]["edit"] == 2                                # fleet.py as it is
    assert set(raw["commands"]) == {"git commit"}                              # a quoted word is no command on the board either
    act = fleet._read_claude_log(str(log), since, store={}, spec005=True)
    assert act["files"]["/x/a.py"]["edit"] == 1
    assert set(act["commands"]) == {"git commit"}
    assert act["spec005"] == {"copies": 1, "quoted": 0}
    assert str(log) not in fleet._LOG_STATE                                           # the board's state untouched


def test_the_comparison_reads_the_whole_window_past_the_tail_cap(tmp_path, monkeypatch):
    """The third named difference taken out, not allowed: the comparison reads from the window's first record, and
    says how many bytes of the window the board's own 6 MB tail misses."""
    monkeypatch.setattr(fleet, "_TAIL_BYTES", 400)
    monkeypatch.setattr(fleet, "_WINDOW_BACKOFF", 0)
    now = dt.datetime.now(dt.timezone.utc)
    log = tmp_path / "s.jsonl"
    lines = [_use(f"o{i}", "Read", {"file_path": f"/x/old{i}.py"}, (now - dt.timedelta(hours=3, minutes=i)).isoformat())
             for i in range(400)][::-1]
    lines += [_use(f"r{i}", "Read", {"file_path": f"/x/{i}.py"}, (now - dt.timedelta(minutes=30 - i)).isoformat())
              for i in range(10)]
    log.write_text("\n".join(lines) + "\n", encoding="utf-8")
    capped = fleet._read_claude_log(str(log), now - dt.timedelta(hours=1), store={})
    assert capped["capped"] is True and len(capped["files"]) < 10
    whole = fleet._read_claude_log(str(log), now - dt.timedelta(hours=1), store={}, from_window=True)
    assert set(whole["files"]) == {f"/x/{i}.py" for i in range(10)} and whole["tail_cap_bytes"] > 0
    assert fleet._window_offset(str(log), now - dt.timedelta(hours=1), log.stat().st_size) > log.stat().st_size // 2


def test_the_comparisons_board_reads_past_the_cap(tmp_path, monkeypatch):
    """`board_compare.fleet_board` (what AC8 compares against) reads each log from the window, not the board's tail."""
    monkeypatch.setattr(fleet, "_TAIL_BYTES", 300)
    monkeypatch.setattr(fleet, "_WINDOW_BACKOFF", 0)
    now = dt.datetime.now(dt.timezone.utc)
    log = tmp_path / "s.jsonl"
    log.write_text("\n".join(_use(f"r{i}", "Read", {"file_path": f"/x/{i}.py"},
                                  (now - dt.timedelta(minutes=30 - i)).isoformat()) for i in range(30)) + "\n",
                   encoding="utf-8")
    board = board_compare.fleet_board([{"lane": "l", "harness": "claude-code", "log_path": str(log)}],
                                      now - dt.timedelta(hours=1))
    assert len(board["lanes"][0]["activity"]["files"]) == 30


def _script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("fleet_compare", os.path.join(HERE, "..", "scripts", "fleet_compare.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_ac8_script_fails_on_nothing_compared(tmp_path, capsys):
    """The verifier: PASS with 0 lanes against a wrong --registry. A missing registry, or a sample comparing nothing,
    is a FAIL; every lane's line says how many entries it compared."""
    out = str(tmp_path / "out.jsonl")
    assert _script().main(["--registry", str(tmp_path / "nowhere"), "--minutes", "0", "--out", out]) == 1
    assert "no registry records" in capsys.readouterr().out
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "p.json").write_text(json.dumps({"lane": "idle", "harness": "claude-code", "session_id": "not-listed",
                                            "log_path": str(tmp_path / "none.jsonl")}), encoding="utf-8")
    assert _script().main(["--registry", str(reg), "--minutes", "0", "--out", out]) == 1
    text = capsys.readouterr().out
    assert "NOTHING COMPARED" in text and "empty   idle: 0 compared" in text


def test_run_once_logs_a_line_per_lane_and_a_summary(tmp_sessions, monkeypatch):
    """The AC8 comparison against a board built from logs that say what the gatherer's document says, sub-agent
    included."""
    t = DOC["t"]
    iso = dt.datetime.fromtimestamp(t - 600, dt.timezone.utc).isoformat()
    before = dt.datetime.fromtimestamp(t - 7200, dt.timezone.utc).isoformat()   # outside the document's window
    edit = {"read": 0, "edit": 1, "write": 0, "t": t - 600, "chars": 1, "last_op": "edit"}
    doc = {"schema": 1, "t": t, "seq": 7, "oldest": 1, "window_s": 3600, "agents": [
        {"id": "s1", "parent": None, "name": "magnus", "files": {"/x/a.py": dict(edit), "/x/b.py": dict(edit)},
         "commands": {}},
        {"id": "k1", "parent": "s1", "name": None, "files": {"/x/b.py": dict(edit)}, "commands": {}}]}
    log = os.path.join(str(tmp_sessions), "s1.jsonl")
    with open(log, "w", encoding="utf-8") as fh:
        fh.write(_use("e0", "Edit", {"file_path": "/x/a.py", "new_string": "b"}, before) + "\n")
        fh.write(_use("e1", "Edit", {"file_path": "/x/a.py", "new_string": "b"}, iso) + "\n")
    os.makedirs(os.path.join(str(tmp_sessions), "s1", "subagents"))
    with open(os.path.join(str(tmp_sessions), "s1", "subagents", "agent-k1.jsonl"), "w", encoding="utf-8") as fh:
        fh.write(_use("k1", "Edit", {"file_path": "/x/b.py", "new_string": "b"}, iso) + "\n")
    reg = [{"lane": "magnus", "harness": "claude-code", "session_id": "s1", "log_path": log}]
    monkeypatch.setattr(fleet, "_annotate_git", lambda files: files)
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: list(many))
    out = board_compare.run_once(doc=doc, registry=reg)
    assert out["equal"] == 1 and out["differs"] == 0 and out["lanes"] == 1 and out["compared"] > 0
    lines = [json.loads(x) for x in open(config.fleet_compare_log(), encoding="utf-8")]
    assert lines[0]["lane"] == "magnus" and lines[0]["verdict"] == "equal" and lines[0]["subagents"] == 1
    assert lines[-1]["summary"] is True

    doc["agents"][1]["files"]["/x/b.py"]["edit"] = 2                                  # a sub-agent's difference shows
    assert board_compare.run_once(doc=doc, registry=reg)["differs"] == 1


def test_the_git_annotation_of_a_build_is_charged_to_its_own_part(monkeypatch):
    """board.source is the mapping of the document plus git for every root: board.source.git says which it is."""
    from command_bridge import loopcost
    monkeypatch.setitem(loopcost.STATE, "parts", {})
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many: list(many))
    gatherer_board.build_board(DOC, [{"lane": "magnus", "harness": "claude-code", "session_id": ROOTS["magnus"]["id"]}],
                               float(DOC.get("t") or 0.0))
    assert loopcost.STATE["parts"]["board.source.git"][0] == 1


# --- a reader that asks once a period accepts a document up to its own period older (fleet._gatherer_doc)

def _held(monkeypatch, age_s):
    """The board holds the recorded document, fetched `age_s` ago, with a fetch already in flight (none woken here)."""
    monkeypatch.setattr(fleet, "_GDOC", {"doc": json.loads(json.dumps(DOC)), "at": DOC["t"] - age_s, "inflight": True})
    fleet._GDOC_FIRST.set()


def test_a_document_older_than_the_push_allows_is_used_by_a_reader_whose_period_covers_it(gatherer, monkeypatch):
    """The alert tick asks every LIAISON_ALERT_TICK_S with no page: the document its last read woke is a period old,
    past the push's GATHERER_STALE_S. Its board is the gatherer's; the push's, with no period, still the parser's."""
    tick = config.LIAISON_ALERT_TICK_S
    _held(monkeypatch, tick + 1)
    assert tick + 1 > config.GATHERER_STALE_S
    pushed = fleet.board_from_source(24, wait=False)
    assert pushed["source"] == "fleet"
    ticked = fleet.board_from_source(24, wait=False, period_s=tick)
    assert ticked["source"] == "gatherer"
    boards = fleet.gatherer_fetch_counts()["boards"]
    assert (boards["parser"], boards["gatherer_built"], boards["gatherer_reused"]) == (1, 1, 0)


def test_a_document_older_than_the_readers_period_is_still_refused(gatherer, monkeypatch):
    tick = config.LIAISON_ALERT_TICK_S
    _held(monkeypatch, tick + config.GATHERER_STALE_S + 1)
    assert fleet.board_from_source(24, wait=False, period_s=tick)["source"] == "fleet"
    assert fleet.gatherer_fetch_counts()["boards"]["parser"] == 1


def test_a_kept_gatherer_board_is_counted_reused(gatherer, monkeypatch):
    _held(monkeypatch, 1)
    fleet.board_from_source(24, wait=False)
    fleet.board_from_source(24, wait=False)
    boards = fleet.gatherer_fetch_counts()["boards"]
    assert (boards["gatherer_built"], boards["gatherer_reused"]) == (1, 1)


def test_the_alert_tick_reads_the_board_with_its_own_period(monkeypatch):
    from command_bridge import server
    asked = []
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: asked.append(period_s) or {})
    server._liaison_alert_inputs(["made-up-worker"])
    assert asked == [config.LIAISON_ALERT_TICK_S]


def test_the_page_activity_with_a_period_carries_it_through_the_cached_board(gatherer, monkeypatch):
    """server._fleet_activity -> fleet.cached_board -> board_from_source: the period reaches the read."""
    _held(monkeypatch, config.LIAISON_ALERT_TICK_S + 1)
    server._fleet_activity(None, period_s=config.LIAISON_ALERT_TICK_S)
    assert fleet.gatherer_fetch_counts()["boards"]["gatherer_built"] == 1


def test_a_reader_with_a_period_gets_git_answers_up_to_that_period_old_through_the_board(gatherer, monkeypatch):
    """board_from_source -> gatherer_board.build_board -> fleet.annotate_git_lanes: the period reaches git."""
    seen = []
    monkeypatch.setattr(fleet, "annotate_git_lanes", lambda many, period_s=0.0: seen.append(period_s) or list(many))
    _held(monkeypatch, 1)
    fleet.board_from_source(24, wait=False, period_s=config.LIAISON_ALERT_TICK_S)
    assert seen == [config.LIAISON_ALERT_TICK_S]
