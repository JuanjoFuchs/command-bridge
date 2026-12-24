"""A frame app is built from its spec by the tool: the manifest, the script and the page are the tool's, the same for
every app. Made-up data commands only; no server, no browser.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys

import pytest

from command_bridge import cli, framegen
from command_bridge import frame_app_template as app

SPEC = {
    "name": "team-kanban", "title": "Team kanban",
    "data": {"from": ["{python}", "data.py"], "every": "1m", "items": "tasks", "key": "key",
             "filter": {"owner": ["kepler", "hadar"]}},
    "layout": {"kind": "board", "columns": "state", "rows": "owner", "column_order": ["next", "doing", "done"],
               "column_map": {"todo": "next", "blocked": "next"}, "column_labels": {"doing": "In progress"},
               "limit": {"column": "doing", "max": 1}, "flag_empty": "doing"},
    "card": {"title": "text", "owner": "lane", "in_column": "since_column"},
    "actions": {"drag": ["{python}", "move.py", "--key", "{key}", "--to", "{column}"]},
}

ITEMS = [{"key": "a", "title": "one", "owner": "kepler", "state": "doing"},
         {"key": "b", "title": "two", "owner": "kepler", "state": "doing"},
         {"key": "c", "title": "three", "owner": "hadar", "state": "todo"},
         {"key": "d", "title": "other team", "owner": "vela", "state": "doing"},
         {"key": "e", "title": "<b>bold</b>", "owner": "hadar", "state": "blocked", "secret": "x"}]


# ---- the manifest -------------------------------------------------------------------------------------------------------

def test_the_manifest_refreshes_on_the_spec_schedule_and_each_action_takes_its_placeholders():
    m = framegen.manifest(SPEC)
    assert m["page"] == "index.html" and m["actions"]["refresh"]["every_s"] == 60
    assert m["actions"]["drag"]["args"] == ["column", "key"]
    assert all(a["argv"] == ["{python}", "app.py"] for a in m["actions"].values())


def test_a_schedule_is_the_spec_every_in_seconds():
    assert framegen.every_s("90s") == 90 and framegen.every_s("2m") == 120 and framegen.every_s("2h") == 7200


def test_ship_refuses_a_schedule_under_a_minute_and_installs_nothing(tmp_path):
    """The server would raise it to a minute without a word; ship refuses it before anything is written."""
    p = tmp_path / "fast.json"
    p.write_text(json.dumps({**SPEC, "data": {**SPEC["data"], "every": "10s"}}), encoding="utf-8")
    out = _ship(p, tmp_path / "lane")
    assert out["code"] == "spec_refused" and [q["code"] for q in out["problems"]] == ["every_too_short"]
    assert not (tmp_path / "lane").exists()


# ---- the board ----------------------------------------------------------------------------------------------------------

def shaped(prev=None, now=1000.0, items=ITEMS, roster=None):
    return app.shape(SPEC, items, prev, now, roster)


def test_columns_follow_the_order_map_and_labels():
    d = shaped()
    assert [c["id"] for c in d["columns"]] == ["next", "doing", "done"]
    assert d["columns"][1]["label"] == "In progress"
    assert {c["key"]: c["column"] for c in d["cards"]}["c"] == "next", "todo falls in next"


def test_the_filter_keeps_only_the_named_rows_and_their_empty_rows_still_show():
    d = shaped()
    assert "d" not in [c["key"] for c in d["cards"]]
    assert d["rows"] == ["hadar", "kepler"]


def test_only_the_spec_fields_reach_the_page_as_text():
    d = shaped()
    e = next(c for c in d["cards"] if c["key"] == "e")
    assert set(e["fields"]) == {"title", "owner", "in_column"} and e["fields"]["title"]["text"] == "<b>bold</b>"


def test_a_row_over_its_limit_and_a_row_with_nothing_in_progress_are_flagged():
    d = shaped()
    assert d["flags"] == {"kepler": ["over_limit"], "hadar": ["empty"]}


def test_a_card_keeps_its_entry_time_while_it_stays_and_restarts_when_it_moves():
    first = shaped(now=1000.0)
    again = shaped(prev=first, now=5000.0)
    def a(d):
        return next(c for c in d["cards"] if c["key"] == "a")["fields"]["in_column"]["since"]
    assert a(first) == 1000 and a(again) == 1000
    moved = [dict(i, state="done") if i["key"] == "a" else i for i in ITEMS]
    assert a(shaped(prev=again, now=9000.0, items=moved)) == 9000


def test_a_lane_field_takes_his_roster_colour():
    d = shaped(roster={"kepler": {"hue": 210}})
    assert next(c for c in d["cards"] if c["key"] == "a")["fields"]["owner"]["hue"] == 210


def test_a_column_can_keep_only_recent_cards():
    """Done today: a card in the done column shows only if its date is within the days given (0 is today)."""
    import time as _t
    spec = dict(SPEC, layout=dict(SPEC["layout"], recent={"done": {"field": "done_date", "days": 0}}))
    now = _t.mktime((2026, 12, 9, 15, 0, 0, 0, 0, -1))
    items = [{"key": "t", "title": "today", "owner": "kepler", "state": "done", "done_date": "2026-12-09"},
             {"key": "y", "title": "yesterday", "owner": "kepler", "state": "done", "done_date": "2026-12-08"},
             {"key": "n", "title": "no date", "owner": "kepler", "state": "done", "done_date": ""},
             {"key": "o", "title": "open", "owner": "kepler", "state": "todo", "done_date": ""}]
    keys = [c["key"] for c in app.shape(spec, items, None, now)["cards"]]
    assert keys == ["t", "o"]
    spec2 = dict(SPEC, layout=dict(SPEC["layout"], recent={"done": {"field": "done_date", "days": 1}}))
    assert [c["key"] for c in app.shape(spec2, items, None, now)["cards"]] == ["t", "y", "o"]


# ---- a tap's arguments --------------------------------------------------------------------------------------------------

def test_a_tap_fills_only_declared_plain_arguments():
    argv = app.fill(SPEC, "drag", {"key": "a", "column": "done"})
    assert argv[1:] == ["move.py", "--key", "a", "--to", "done"] and argv[0] == sys.executable
    for bad in ({"key": "a"}, {"key": "a", "column": "done", "x": "1"}, {"key": "a\n", "column": "done"},
                {"key": "a" * 201, "column": "done"}, {"key": 1, "column": "done"}):
        with pytest.raises(app.AppError):
            app.fill(SPEC, "drag", bad)
    with pytest.raises(app.AppError):
        app.fill(SPEC, "nope", {})


def test_a_value_that_starts_with_a_dash_is_refused_so_it_cannot_become_a_flag():
    for v in ("-rf", "--to=elsewhere", "-"):
        with pytest.raises(app.AppError) as e:
            app.fill(SPEC, "drag", {"key": v, "column": "done"})
        assert e.value.code == "bad_args"


def _spec_tests():
    """test_frame_spec's module, for the one acceptance list both sides are held to."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_frame_spec.py")
    s = importlib.util.spec_from_file_location("_frame_spec_lists", path)
    assert s and s.loader
    m = importlib.util.module_from_spec(s)
    s.loader.exec_module(m)
    return m


_LISTS = _spec_tests()
REFUSED_RUNNERS = _LISTS.REFUSED_RUNNERS + _LISTS.REFUSED_PLACEHOLDERS
ACCEPTED_RUNNERS = _LISTS.ACCEPTED_RUNNERS


@pytest.mark.parametrize("argv", REFUSED_RUNNERS)
def test_the_app_refuses_an_interpreter_that_is_not_running_a_literal_file(argv):
    """The app holds the same line as frame check, in case a spec.json was edited after the check."""
    spec = dict(SPEC, actions={"drag": argv})
    args = {p: "x" for w in argv for p in app.PLACEHOLDER.findall(w) if p != "python"}
    with pytest.raises(app.AppError) as e:
        app.fill(spec, "drag", args)
    assert e.value.code == "not_in_spec", argv


def test_the_app_and_the_check_hold_the_same_runner_rule():
    """app.py stands alone, so it carries its own copy of the rule: the two must not drift apart."""
    from command_bridge import framespec
    assert app.RUNNER.pattern == framespec.RUNNER.pattern
    assert app.LITERAL_FILE.pattern == framespec.LITERAL_FILE.pattern
    assert app.TAKES_A_TAP.pattern == framespec.TAKES_A_TAP.pattern
    assert app.POSIX_FILE.pattern == framespec.POSIX_FILE.pattern
    assert app.EXEC_EXT.pattern == framespec.EXEC_EXT.pattern


@pytest.mark.parametrize("argv", ACCEPTED_RUNNERS)
def test_the_app_fills_a_literal_file_run(argv):
    spec = dict(SPEC, actions={"drag": argv})
    args = {p: "x" for w in argv for p in app.PLACEHOLDER.findall(w) if p != "python"}
    assert app.fill(spec, "drag", args)


def test_a_spec_edited_after_the_check_to_run_code_inline_runs_nothing(tmp_path):
    folder = _folder(tmp_path)
    board = _run(folder, {"action": "refresh", "args": {}, "data": None, "context": {}})["data"]
    spec_path = os.path.join(folder, "spec.json")
    spec = json.load(open(spec_path, encoding="utf-8"))
    spec["actions"]["drag"] = ["{python}", "-c", "{key}"]
    with open(spec_path, "w", encoding="utf-8") as fh:
        json.dump(spec, fh)
    out = _run(folder, {"action": "drag", "args": {"key": "c", "column": "doing"}, "data": board, "context": {}})
    assert out["error"]["code"] == "not_in_spec"


def test_the_app_fills_only_a_placeholder_that_is_a_whole_argument():
    """The check refuses a spec with one inside a word; the app refuses it again, in case a spec.json was edited."""
    spec = dict(SPEC, actions={"drag": ["{python}", "move.py", "--key={key}"]})
    with pytest.raises(app.AppError) as e:
        app.fill(spec, "drag", {"key": "a"})
    assert e.value.code == "not_in_spec"


def test_a_tap_names_a_card_column_and_row_on_the_board_it_was_made_on():
    """A drop of text dragged in from outside becomes the key: nothing runs unless the key is a card on the board the
    page drew, and the column and row are the board's."""
    board = shaped()
    app.targets({"key": "a", "column": "done"}, board)
    for bad in ({"key": "zzz", "column": "done"}, {"key": "a", "column": "nowhere"},
                {"key": "a", "column": "done", "row": "nobody"}):
        with pytest.raises(app.AppError) as e:
            app.targets(bad, board)
        assert e.value.code == "stale_target", bad
    with pytest.raises(app.AppError) as e:
        app.targets({"key": "a", "column": "done"}, None)
    assert e.value.code == "stale_target", "no board, nothing to check against: refused"


def test_the_card_key_comes_from_the_declared_field_and_a_repeat_is_refused():
    spec = dict(SPEC, data=dict(SPEC["data"], key="id"))
    items = [dict(i, id="id-" + i["key"]) for i in ITEMS]
    assert {c["key"] for c in app.shape(spec, items, None, 1000.0)["cards"]} == {"id-a", "id-b", "id-c", "id-e"}
    with pytest.raises(app.AppError) as e:
        app.shape(spec, items + [dict(items[0])], None, 1000.0)
    assert e.value.code == "duplicate_key"


def test_a_reordered_list_keeps_each_cards_minutes():
    first = shaped(now=1000.0)
    again = shaped(prev=first, now=5000.0, items=list(reversed(ITEMS)))
    def since(d):
        return {c["key"]: c["fields"]["in_column"]["since"] for c in d["cards"]}
    assert since(again) == since(first)


# ---- G3: data is text, and only the card fields count -------------------------------------------------------------

def test_a_script_tag_in_the_data_stays_text_and_never_reaches_the_page_file():
    items = [dict(ITEMS[0], title="</script><script>alert(1)</script>")]
    d = app.shape(SPEC, items, None, 1000.0)
    assert d["cards"][0]["fields"]["title"]["text"] == "</script><script>alert(1)</script>"
    spec = dict(SPEC, title="Team <kanban> & \"co\"")
    assert framegen.files(spec)["index.html"] == framegen.PAGE.read_text(encoding="utf-8"), \
        "the page file is the template, byte for byte: no spec or data value is written into it"
    assert app.shape(spec, items, None, 1000.0)["title"] == "Team <kanban> & \"co\"", "drawn with textContent"


def test_two_reads_that_differ_only_outside_the_card_shape_the_same_board():
    """The board compared between reads holds only the spec's fields, so a field nobody draws (a counter, a clock)
    changing never repaints it."""
    first = shaped(now=1000.0)
    noisy = [dict(i, secret=f"changed-{n}", fetched_at="12:00") for n, i in enumerate(ITEMS)]
    assert shaped(prev=first, now=1000.0, items=noisy) == first


# ---- the generated app, run as CB runs it ------------------------------------------------------------------------------

def _folder(tmp_path, items=ITEMS):
    lane = tmp_path / "lane"
    lane.mkdir()
    out = framegen.install(SPEC, str(lane))
    folder = out["folder"]
    with open(os.path.join(folder, "data.py"), "w", encoding="utf-8") as fh:
        fh.write(f"import json; print(json.dumps({{'tasks': {items!r}}}))")
    with open(os.path.join(folder, "move.py"), "w", encoding="utf-8") as fh:
        fh.write("import sys; open('moved.txt', 'w').write(' '.join(sys.argv[1:]))")
    return folder


def _run(folder, req):
    r = subprocess.run([sys.executable, "app.py"], cwd=folder, input=json.dumps(req), capture_output=True,
                       text=True, timeout=60, check=False)
    return json.loads(r.stdout)


def test_the_generated_app_refreshes_and_runs_a_tap(tmp_path):
    folder = _folder(tmp_path)
    out = _run(folder, {"action": "refresh", "args": {}, "data": None, "context": {}})
    assert out["result"]["cards"] == 4 and out["data"]["flags"]["kepler"] == ["over_limit"]
    out = _run(folder, {"action": "drag", "args": {"key": "c", "column": "doing"}, "data": out["data"], "context": {}})
    assert "error" not in out
    assert open(os.path.join(folder, "moved.txt")).read() == "--key c --to doing"


def test_the_generated_app_refuses_a_bad_tap_with_its_error(tmp_path):
    folder = _folder(tmp_path)
    out = _run(folder, {"action": "drag", "args": {"key": "c"}, "data": None, "context": {}})
    assert out["error"]["code"] == "bad_args"
    assert not os.path.exists(os.path.join(folder, "moved.txt"))


def test_the_generated_app_refuses_a_tap_on_a_card_not_on_the_board(tmp_path):
    folder = _folder(tmp_path)
    board = _run(folder, {"action": "refresh", "args": {}, "data": None, "context": {}})["data"]
    for args, data in (({"key": "dragged text", "column": "doing"}, board), ({"key": "c", "column": "x"}, board),
                       ({"key": "c", "column": "doing"}, None)):
        out = _run(folder, {"action": "drag", "args": args, "data": data, "context": {}})
        assert out["error"]["code"] == "stale_target", args
    assert not os.path.exists(os.path.join(folder, "moved.txt"))


# ---- the page -----------------------------------------------------------------------------------------------------------

def test_the_page_never_builds_html_from_data_or_evaluates_strings():
    page = framegen.PAGE.read_text(encoding="utf-8")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert banned not in page, banned
    assert "textContent" in page and "cb-live-data" in page and "cb-live-act" in page


def test_the_page_takes_data_only_from_its_parent():
    """Any frame can post a message; only the canvas that holds this one may hand it a board."""
    page = framegen.PAGE.read_text(encoding="utf-8")
    listener = page[page.index("window.addEventListener('message'"):]
    listener = listener[:listener.index("});") + 3]
    assert "e.source !== window.parent" in listener and "return" in listener
    assert listener.index("e.source !== window.parent") < listener.index("state.data = m.data")


# ---- install and ship ---------------------------------------------------------------------------------------------------

def test_install_leaves_an_existing_app_alone_unless_replace_and_keeps_its_data(tmp_path):
    folder = _folder(tmp_path)
    open(os.path.join(folder, "data.json"), "w").write('{"version": 3}')
    assert framegen.install(SPEC, str(tmp_path / "lane"))["code"] == "exists"
    assert framegen.install(SPEC, str(tmp_path / "lane"), replace=True)["files"] == [
        "live.json", "spec.json", "app.py", "index.html"]
    assert open(os.path.join(folder, "data.json")).read() == '{"version": 3}'


def _ship(spec_path, lane_dir, replace=False):
    return cli.cmd_frame(argparse.Namespace(frame_cmd="ship", spec=str(spec_path), run=False, into=str(lane_dir),
                                            replace=replace))


def test_ship_refuses_a_spec_that_fails_the_check_and_installs_nothing(tmp_path):
    bad = dict(SPEC, layout={"kind": "carousel"})
    p = tmp_path / "bad.json"
    p.write_text(json.dumps(bad), encoding="utf-8")
    out = _ship(p, tmp_path / "lane")
    assert out["code"] == "spec_refused" and not (tmp_path / "lane").exists()


def test_ship_installs_and_proves_a_refresh_but_never_trusts(tmp_path):
    spec = dict(SPEC, data=dict(SPEC["data"], **{"from": [sys.executable, str(tmp_path / "data.py")]}))
    (tmp_path / "data.py").write_text(f"import json; print(json.dumps({{'tasks': {ITEMS!r}}}))", encoding="utf-8")
    p = tmp_path / "k.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    out = _ship(p, tmp_path / "lane")
    assert out["ok"] is True and out["refresh"]["cards"] == 4 and out["trusted"] is False
    assert "live trust" in out["next"]
    assert not os.path.exists(os.path.join(out["folder"], "data.json")), "data.json is CB's to write"


# ---- a ship that fails leaves the lane as it was ------------------------------------------------------------------------

def _spec_file(tmp_path, data_py, **data):
    """A spec whose data command is `data_py` (a script's text), written beside the lane."""
    (tmp_path / "data.py").write_text(data_py, encoding="utf-8")
    spec = dict(SPEC, data=dict(SPEC["data"], **{"from": [sys.executable, str(tmp_path / "data.py")]}, **data))
    p = tmp_path / "k.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    return p


GOOD = f"import json; print(json.dumps({{'tasks': {ITEMS!r}}}))"


def _tree(lane):
    """{relative path: bytes} of everything in the lane folder, dot folders included."""
    return {str(f.relative_to(lane)): f.read_bytes() for f in sorted(lane.rglob("*")) if f.is_file()}


def _working_app(tmp_path):
    """A shipped app, with data.json as CB writes it: the lane as it stood before a bad ship."""
    lane = tmp_path / "lane"
    assert _ship(_spec_file(tmp_path, GOOD), lane)["ok"] is True
    (lane / "team-kanban.live" / "data.json").write_text('{"version": 3}', encoding="utf-8")
    return lane, _tree(lane)


def test_a_replace_the_data_check_refuses_leaves_the_working_app_untouched(tmp_path):
    lane, before = _working_app(tmp_path)
    p = _spec_file(tmp_path, "import json; print(json.dumps({'tasks': [{'key': 'a'}]}))",
                   every="5m")                                             # a new spec, so its files would differ
    out = _ship(p, lane, replace=True)
    assert out["code"] == "spec_refused" and "missing_field" in [q["code"] for q in out["problems"]]
    assert _tree(lane) == before, "the old app, its manifest and its data, byte for byte; no staging left"


def _fails_second_time(tmp_path):
    """A data command that passes ship's data check (its first run) and fails the app's refresh (its second)."""
    ran = str(tmp_path / "ran-once")
    return (f"import json, os, sys\nif os.path.exists({ran!r}):\n    sys.exit('the data source went away')\n"
            f"open({ran!r}, 'w').close()\nprint(json.dumps({{'tasks': {ITEMS!r}}}))\n")


def test_a_fresh_app_whose_refresh_fails_is_not_left_in_the_lane(tmp_path):
    out = _ship(_spec_file(tmp_path, _fails_second_time(tmp_path)), tmp_path / "lane")
    assert out["ok"] is False and out["code"] == "refresh_failed" and "nothing was installed" in out["remedy"]
    assert not list((tmp_path / "lane").iterdir())


def test_a_replace_whose_refresh_fails_leaves_the_working_app_untouched(tmp_path):
    lane, before = _working_app(tmp_path)
    out = _ship(_spec_file(tmp_path, _fails_second_time(tmp_path), every="5m"), lane, replace=True)
    assert out["code"] == "refresh_failed" and _tree(lane) == before


def test_a_refresh_that_times_out_returns_its_code_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "FRAME_REFRESH_TIMEOUT_S", 0.01)       # under any interpreter's start
    out = _ship(_spec_file(tmp_path, GOOD), tmp_path / "lane")
    assert out["ok"] is False and out["code"] == "refresh_timeout" and out["remedy"]
    assert not list((tmp_path / "lane").iterdir())


def _fail_replace(monkeypatch, fail_on):
    """os.replace in framegen, failing on the calls numbered in `fail_on` (1 = the first)."""
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append((src, dst))
        if len(calls) in fail_on:
            raise OSError(f"replace {len(calls)} failed")
        return real(src, dst)
    monkeypatch.setattr(framegen.os, "replace", flaky)
    return calls


def test_a_swap_whose_move_in_fails_puts_the_old_app_back(tmp_path, monkeypatch):
    lane, before = _working_app(tmp_path)
    _fail_replace(monkeypatch, {2})          # 1 moves the old app aside, 2 (the new one in) fails, 3 puts it back
    out = _ship(_spec_file(tmp_path, GOOD, every="5m"), lane, replace=True)
    assert out["code"] == "install_failed" and _tree(lane) == before


def test_when_the_restore_fails_too_the_old_app_is_kept_aside_never_deleted(tmp_path, monkeypatch):
    lane, before = _working_app(tmp_path)
    _fail_replace(monkeypatch, {2, 3})
    out = _ship(_spec_file(tmp_path, GOOD, every="5m"), lane, replace=True)
    assert out["code"] == "install_failed" and not (lane / "team-kanban.live").exists()
    (old,) = [p for p in lane.iterdir() if p.name.endswith(".old")]
    assert out["kept"] == str(old) and "by hand" in out["remedy"], "the remedy names where the old app is"
    assert {str(f.relative_to(old)): f.read_bytes() for f in old.rglob("*") if f.is_file()} == \
        {k.split(os.sep, 1)[1]: v for k, v in before.items()}, "the old app, whole, beside where it was"


def test_an_install_that_fails_halfway_leaves_nothing_and_says_so(tmp_path, monkeypatch):
    lane, before = _working_app(tmp_path)
    real = framegen.files
    # the second file can't be written (its folder doesn't exist): the first is already on disk in staging
    monkeypatch.setattr(framegen, "files", lambda spec: {**real(spec), "no-such-dir/x.txt": "x"})
    out = _ship(_spec_file(tmp_path, GOOD, every="5m"), lane, replace=True)
    assert out["code"] == "install_failed" and "nothing was changed" in out["remedy"]
    assert _tree(lane) == before
    shutil.rmtree(lane)
    out = _ship(_spec_file(tmp_path, GOOD), lane)
    assert out["code"] == "install_failed" and not list(lane.iterdir())
