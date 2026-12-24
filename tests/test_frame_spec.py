"""A frame app is declared, never hand-written: `frame check` refuses a spec the tool could not build safely.

The three apps written by hand (the code map, the Tasks board, the team kanban) broke in the same few ways: pixel sizes
that overlapped, markup taken from data, taps sending arguments nobody checked, data with a clock in it that repainted
the board every refresh. A spec names the data command, a layout, the kind of each card field and the actions; the
check refuses each of those failure classes before anything is built. Pure: no server, no browser.
"""
import json
import sys

import pytest

from command_bridge import cli, framespec

KANBAN = {
    "name": "team-kanban",
    "data": {"from": ["tasks-cli", "list"], "every": "10m", "items": "tasks"},
    "layout": {"kind": "board", "columns": "state", "rows": "owner"},
    "card": {"title": "text", "owner": "lane", "asked": "age", "note": "link"},
    "actions": {"drag": ["{python}", "move.py", "--key", "{key}", "--to", "{column}"]},
}


def codes(spec, data=None):
    return [p["code"] for p in framespec.check(spec, data)]


def test_the_kanban_spec_passes():
    assert codes(KANBAN) == []


def test_every_problem_carries_where_it_is_and_its_remedy():
    bad = {**KANBAN, "layout": {"kind": "carousel"}}
    (p,) = framespec.check(bad)
    assert p["code"] == "unknown_layout" and p["at"] == "layout.kind" and "board" in p["remedy"]


def test_raw_markup_is_refused_anywhere():
    for spec in ({**KANBAN, "card": {**KANBAN["card"], "title": "<b>text</b>"}},
                 {**KANBAN, "style": "color: red"},
                 {**KANBAN, "layout": {**KANBAN["layout"], "script": "alert(1)"}}):
        assert "raw_markup" in codes(spec), spec


def test_the_commands_a_spec_runs_are_not_scanned_for_markup_or_colours():
    """data.from and an action's argv are passed to a program as words and never drawn: "a<b" or "#fade" there is an
    argument, and refusing it would refuse a working command."""
    spec = {**KANBAN, "data": {**KANBAN["data"], "from": ["tasks-cli", "list", "--where", "a<b", "--tag", "#fade"]},
            "actions": {"drag": [*KANBAN["actions"]["drag"], "--note", "<b>", "--colour", "#ff8800", "12px"]}}
    assert codes(spec) == []
    # what the page draws is still scanned: the title, a layout value, the card
    assert "raw_markup" in codes({**spec, "title": "<b>Team</b>"})
    assert "pixel_or_hex" in codes({**spec, "layout": {**KANBAN["layout"], "accent": "#ff8800"}})


@pytest.mark.parametrize("name", ["<img src=x onerror=1>", "Drag", "mark done", "-x", "", "9lives"])
def test_an_action_name_is_lower_case_words_joined_by_hyphens(name):
    """Out of the look scan with the rest of actions, a name still becomes a manifest key and the page's message: it is
    held to the spec name's rule."""
    probs = framespec.check({**KANBAN, "actions": {name: KANBAN["actions"]["drag"]}})
    assert [(p["code"], p["at"]) for p in probs] == [("bad_spec", f"actions.{name}")]


def test_an_action_cannot_take_the_tool_s_own_refresh_name():
    """The manifest's scheduled read is `refresh`; a spec action by that name would replace it."""
    probs = framespec.check({**KANBAN, "actions": {"refresh": KANBAN["actions"]["drag"]}})
    assert [(p["code"], p["at"]) for p in probs] == [("bad_spec", "actions.refresh")]
    assert codes({**KANBAN, "actions": {"mark-done": KANBAN["actions"]["drag"]}}) == []


def test_pixel_sizes_and_hex_colours_are_refused():
    assert "pixel_or_hex" in codes({**KANBAN, "layout": {**KANBAN["layout"], "width": "320px"}})
    assert "pixel_or_hex" in codes({**KANBAN, "layout": {**KANBAN["layout"], "accent": "#ff8800"}})
    # by the key alone: a bare number is still a size the tool owns
    assert "pixel_or_hex" in codes({**KANBAN, "layout": {**KANBAN["layout"], "width": 320}})


def test_a_layout_the_tool_lacks_is_refused():
    assert codes({**KANBAN, "layout": {"kind": "carousel"}}) == ["unknown_layout"]
    for kind in ("board", "list", "grid"):
        assert "unknown_layout" not in codes({**KANBAN, "layout": {**KANBAN["layout"], "kind": kind}})


def test_a_field_kind_the_tool_lacks_is_refused():
    assert codes({**KANBAN, "card": {**KANBAN["card"], "title": "markdown"}}) == ["unknown_field_kind"]


def test_an_action_placeholder_the_spec_does_not_declare_is_refused():
    act = {"drag": ["{python}", "move.py", "--key", "{key}", "--to", "{column}", "--who", "{user}"]}
    assert codes({**KANBAN, "actions": act}) == ["undeclared_placeholder"]


def test_a_card_field_is_a_declared_placeholder():
    act = {"open": ["{python}", "open.py", "{note}"]}
    assert codes({**KANBAN, "actions": act}) == []


def test_a_clock_field_is_refused():
    """A wall clock in the data changes every refresh, so the board repaints for nothing; age is computed instead."""
    assert codes({**KANBAN, "card": {**KANBAN["card"], "updated_at": "text"}}) == ["clock_field"]
    assert codes({**KANBAN, "card": {**KANBAN["card"], "now": "text"}}) == ["clock_field"]


def test_a_field_the_data_does_not_have_is_refused():
    data = {"tasks": [{"title": "a", "owner": "vela", "asked": "2026-12-09", "note": "x", "state": "todo", "key": "k"}]}
    assert codes(KANBAN, data) == []
    data["tasks"][0].pop("owner")
    assert codes(KANBAN, data) == ["missing_field"]


def test_the_data_list_must_be_where_the_spec_says():
    assert codes(KANBAN, {"other": []}) == ["no_items"]


def test_a_layout_field_the_card_and_data_do_not_have_is_refused():
    data = {"tasks": [{"title": "a", "owner": "vela", "asked": "x", "note": "x", "key": "k"}]}
    assert codes(KANBAN, data) == ["missing_field"], "the board's columns field, state, is not in the data"


def test_structure_errors_are_named():
    assert "bad_spec" in codes({"name": "x"})
    assert "bad_spec" in codes({**KANBAN, "data": {"from": "tasks-cli list", "every": "10m"}})
    assert "bad_spec" in codes({**KANBAN, "data": {**KANBAN["data"], "every": "soon"}})
    assert "bad_spec" in codes({**KANBAN, "extra": 1})


# ---- the CLI ----------------------------------------------------------------------------------------------------------

def _args(**kw):
    import argparse
    a = {"spec": None, "run": False, "frame_cmd": "check"}
    a.update(kw)
    return argparse.Namespace(**a)


def test_frame_check_reads_a_spec_file_and_says_ok(tmp_path):
    f = tmp_path / "kanban.frame.json"
    f.write_text(json.dumps(KANBAN), encoding="utf-8")
    out = cli.cmd_frame(_args(spec=str(f)))
    assert out == {"ok": True, "name": "team-kanban", "problems": []}


def test_frame_check_lists_problems_and_fails(tmp_path):
    f = tmp_path / "bad.frame.json"
    f.write_text(json.dumps({**KANBAN, "layout": {"kind": "carousel"}}), encoding="utf-8")
    out = cli.cmd_frame(_args(spec=str(f)))
    assert out["ok"] is False and out["problems"][0]["code"] == "unknown_layout" and out["code"] == "spec_refused"


def test_frame_check_run_checks_the_fields_against_the_data_command_once(tmp_path):
    item = {"title": "a", "owner": "vela", "asked": "x", "note": "x", "state": "todo", "key": "k"}
    script = tmp_path / "data.py"
    script.write_text(f"import json; print(json.dumps({{'tasks': [{item!r}]}}))".replace("'", '"'), encoding="utf-8")
    spec = {**KANBAN, "data": {**KANBAN["data"], "from": [sys.executable, str(script)]}}
    f = tmp_path / "k.frame.json"
    f.write_text(json.dumps(spec), encoding="utf-8")
    assert cli.cmd_frame(_args(spec=str(f), run=True))["ok"] is True
    item.pop("owner")
    script.write_text(f"import json; print(json.dumps({{'tasks': [{item!r}]}}))".replace("'", '"'), encoding="utf-8")
    assert [p["code"] for p in cli.cmd_frame(_args(spec=str(f), run=True))["problems"]] == ["missing_field"]


def test_frame_check_on_an_unreadable_spec_is_bad_input(tmp_path):
    f = tmp_path / "x.json"
    f.write_text("{not json", encoding="utf-8")
    assert cli.cmd_frame(_args(spec=str(f)))["code"] == "invalid_input"


def test_describe_documents_frame_check():
    c = cli.DESCRIBE["commands"]["frame"]
    text = json.dumps(c)
    for code in ("raw_markup", "pixel_or_hex", "unknown_layout", "unknown_field_kind", "undeclared_placeholder",
                 "clock_field", "missing_field", "no_items", "bad_spec", "every_too_short"):
        assert code in text, code


@pytest.mark.parametrize("every", ["60s", "90s", "1m", "10m", "1h"])
def test_every_takes_seconds_minutes_or_hours(every):
    assert codes({**KANBAN, "data": {**KANBAN["data"], "every": every}}) == []


@pytest.mark.parametrize("every", ["0s", "1s", "30s", "59s", "0m", "0h"])
def test_a_refresh_under_a_minute_is_refused(every):
    """The server raises a shorter schedule to a minute without a word, so the board would refresh less often than
    its spec says: the check refuses it where the agent can see why."""
    (p,) = framespec.check({**KANBAN, "data": {**KANBAN["data"], "every": every}})
    assert p["code"] == "every_too_short" and p["at"] == "data.every" and "1m" in p["remedy"]


# ---- what a tap can make run --------------------------------------------------------------------------------------

REFUSED_RUNNERS = [
    # the earlier inline flags
    ["python", "-c", "print('{key}')"], ["{python}", "-c", "import x"], ["bash", "-c", "mv {key} done"],
    ["powershell", "-Command", "Get-Item"], ["pwsh.exe", "-EncodedCommand", "AAAA"], ["node", "--eval", "1"],
    # 1. combined flags
    ["bash", "-lc", "{key}"], ["python", "-Ic", "{key}"], ["node", "-pe", "{key}"], ["sh", "-ec", "{key}"],
    # 2. names with a version, a w, a case or a path
    ["python3.12", "-c", "{key}"], ["pythonw", "-c", "{key}"], ["Python.EXE", "-c", "{key}"],
    ["C:/Python311/python.exe", "-c", "{key}"],
    # 3. PowerShell parameter prefixes
    ["powershell", "-Comm", "{key}"], ["pwsh", "-co", "{key}"], ["powershell", "-enc", "{key}"],
    # 4. subcommands
    ["deno", "eval", "{key}"], ["bun", "eval", "{key}"], ["deno", "run", "{key}"],
    # 5. the file is the value, or a module
    ["bash", "{key}"], ["python", "{key}"], ["node", "{key}"], ["python", "-m", "{key}"],
    # 6. a flag before the file that loads code
    ["node", "--require", "{key}", "app.js"], ["python", "-X", "importtime", "-c", "{key}"],
    # 7. behind a launcher
    ["env", "bash", "-c", "{key}"], ["uv", "run", "python", "-c", "{key}"], ["wsl", "bash", "-c", "{key}"],
    ["cmd", "/c", "python", "-c", "{key}"], ["npx", "node", "-e", "{key}"],
    # 8. cmd itself
    ["cmd", "/k", "{key}"], ["cmd.exe", "/C", "{key}"],
    # the value as the program
    ["{key}", "x.py"],
    # any Windows executable extension, not only .exe
    ["python.cmd", "-c", "{key}"], ["python.bat", "-c", "{key}"], ["node.com", "-e", "{key}"],
    ["C:/tools/bash.CMD", "-c", "{key}"],
    # more runners
    ["mshta", "{key}"], ["rundll32", "{key}"], ["powershell_ise", "-c", "{key}"], ["busybox", "sh", "-c", "{key}"],
]
REFUSED_PLACEHOLDERS = [
    # a program that is not an interpreter running a literal file can run what it is handed (git -c, find -exec,
    # and long flags too: rsync --rsh, git --upload-pack), so it takes no placeholder at all
    ["git", "-c", "{key}", "log"], ["find", ".", "-exec", "{key}", ";"], ["rsync", "--rsh", "{key}", "a", "b"],
    ["tasks-cli", "list", "{key}"], ["tasks-cli", "list", "set", "--key", "{key}"],
]
ACCEPTED_RUNNERS = [["{python}", "move.py", "--key", "{key}"], ["node", "move.js", "{key}"],
                    ["python", "move.py", "{key}", "-c"], ["python3.11", "move.py", "{key}"], ["pwsh", "start.ps1", "{key}"],
                    ["node", "node.js", "{key}"], ["bash", "time.sh", "{key}"],
                    ["python", "C:/frames/move.py", "{key}"], ["python", "/opt/frames/move.py", "{key}"],
                    ["C:/Python311/python.exe", "move.py", "{key}"], ["bash", "/usr/local/bin/sync.sh", "{key}"],
                    ["{python}", "move.py", "--key", "{key}", "--to", "{column}"],
                    ["tasks-cli", "list", "list"]]


@pytest.mark.parametrize("argv", REFUSED_PLACEHOLDERS)
def test_a_placeholder_goes_only_to_a_script_run_by_its_interpreter(argv):
    """The ruling: a placeholder is allowed only among the arguments after an interpreter and its literal file, which
    the frame's own script checks; in every other command it is refused, flag or no flag."""
    assert "placeholder_outside_script" in codes({**KANBAN, "actions": {"drag": argv}}), argv


@pytest.mark.parametrize("argv", REFUSED_RUNNERS)
def test_an_interpreter_or_launcher_runs_only_a_literal_file(argv):
    """The ruling: an interpreter (by name, any version or w suffix) or a launcher may only run a literal file,
    [interp, <file>, ...]: no flag before the file and no placeholder in its place. Anything else could hand a tap's
    value to it as code."""
    assert "interpreter_file" in codes({**KANBAN, "actions": {"drag": argv}}), argv


@pytest.mark.parametrize("argv", ACCEPTED_RUNNERS)
def test_a_literal_file_run_by_an_interpreter_or_a_plain_command_is_fine(argv):
    assert codes({**KANBAN, "actions": {"drag": argv}}) == [], argv


@pytest.mark.parametrize("word", ["--key={key}", "a{key}", "{key}.md", "{key}{column}"])
def test_a_placeholder_is_a_whole_argument_never_part_of_one(word):
    (p,) = framespec.check({**KANBAN, "actions": {"drag": ["{python}", "move.py", "set", word]}})
    assert p["code"] == "placeholder_in_word" and p["at"] == "actions.drag[3]" and "whole" in p["remedy"]


# ---- a card's minutes in its column need a key that does not move ------------------------------------------------

SINCE = {**KANBAN, "card": {**KANBAN["card"], "in_column": "since_column"}}


def test_since_column_needs_a_declared_stable_key():
    """The minutes follow a card by its key across reads; a list index moves when the list reorders."""
    (p,) = framespec.check(SINCE)
    assert p["code"] == "no_stable_key" and p["at"] == "data.key"
    assert codes({**SINCE, "data": {**SINCE["data"], "key": "id"}}) == []
    assert codes({**SINCE, "data": {**SINCE["data"], "key": 3}}) == ["bad_spec"]


def test_the_declared_key_is_on_every_item_and_unique():
    spec = {**SINCE, "data": {**SINCE["data"], "key": "id"}}
    item = {"title": "a", "owner": "vela", "asked": "x", "note": "x", "state": "todo"}
    ok = {"tasks": [dict(item, id="1"), dict(item, id="2")]}
    assert codes(spec, ok) == []
    assert codes(spec, {"tasks": [dict(item, id="1"), dict(item)]}) == ["missing_field"]
    (p,) = framespec.check(spec, {"tasks": [dict(item, id="1"), dict(item, id="1")]})
    assert p["code"] == "duplicate_key" and p["at"] == "data.key"
