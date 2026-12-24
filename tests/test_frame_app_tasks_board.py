"""What the Tasks board needs from the frame tool, added once with its tests rather than written inside one app.

A tasks board lets a card be dragged up or down within its column, and shows
only the agents running now at a tap. A board built from a spec has both: a `{position}` slot, the place in the cell
a card was dropped at, run by the one action that names it (the reorder) when a card is dropped in its own cell; and
`layout.running_toggle`, a button that shows only the rows whose name is a lane CB says is running.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from command_bridge import frame_app_template as app
from command_bridge import framegen, framespec

TASKS = "D:/board/scripts/tasks.py"
SPEC = {
    "name": "tasks-board",
    "data": {"from": ["{python}", TASKS, "tasks"], "every": "10m", "items": "tasks"},
    "layout": {"kind": "board", "columns": "state", "rows": "owner", "column_order": ["todo", "doing"],
               "running_toggle": True},
    "card": {"task": "text", "owner": "lane"},
    "actions": {"drag": ["{python}", TASKS, "tasks", "set", "--key", "{key}", "--to", "{column}"],
                "order": ["{python}", TASKS, "tasks", "place", "--owner", "{row}", "--key", "{key}",
                          "--to", "{position}", "--among", "{column}"]},
}
ITEMS = [{"key": k, "task": f"ask {k}", "owner": o, "state": s}
         for k, o, s in (("a", "kepler", "todo"), ("b", "kepler", "todo"), ("c", "kepler", "todo"),
                         ("d", "hadar", "doing"), ("e", "vela", "todo"))]


def codes(spec):
    return [p["code"] for p in framespec.check(spec)]


# ---- the spec ---------------------------------------------------------------------------------------------------------

def test_a_reorder_and_the_running_toggle_pass_the_check():
    assert codes(SPEC) == []


def test_two_actions_naming_position_are_refused():
    spec = {**SPEC, "actions": {**SPEC["actions"], "nudge": ["{python}", TASKS, "tasks", "place", "--to", "{position}"]}}
    assert "bad_spec" in codes(spec)


def test_position_is_a_board_slot_only():
    spec = {**SPEC, "layout": {"kind": "list", "sort": "owner"},
            "actions": {"order": ["{python}", TASKS, "tasks", "place", "--to", "{position}"]}}
    assert "undeclared_placeholder" in codes(spec)


# ---- the board the app shapes ----------------------------------------------------------------------------------------

def _board(running=("kepler", "vela", "nobody")):
    return app.shape(SPEC, ITEMS, None, time.time(), {}, list(running))


def test_the_board_names_each_action_s_values_and_the_reorder():
    b = _board()
    assert b["drag_args"] == ["column", "key"]
    assert b["reorder"] == {"action": "order", "args": ["column", "key", "position", "row"]}


def test_the_running_rows_are_the_lanes_running_now_that_have_a_row():
    assert _board()["running"] == ["kepler", "vela"]
    assert "running" not in app.shape({**SPEC, "layout": {**SPEC["layout"], "running_toggle": False}},
                                      ITEMS, None, time.time())


@pytest.mark.parametrize("pos, ok", [("1", True), ("3", True), ("4", False), ("0", False), ("x", False), ("-1", False)])
def test_a_dropped_position_is_a_place_in_that_cell(pos, ok):
    args = {"key": "a", "column": "todo", "row": "kepler", "position": pos}
    if ok:
        app.targets(args, _board())
    else:
        with pytest.raises(app.AppError):
            app.targets(args, _board())


def test_the_reorder_fills_its_command_from_the_drop():
    argv = app.fill(SPEC, "order", {"key": "b", "column": "todo", "row": "kepler", "position": "1"})
    assert argv[-8:] == ["--owner", "kepler", "--key", "b", "--to", "1", "--among", "todo"]


# ---- the page, in a browser -------------------------------------------------------------------------------------------

HARNESS = """<!doctype html><html><body style="margin:0">
<iframe id="f" src="%s" style="border:0;width:1380px;height:860px"></iframe>
<script>
window.acts = [];
addEventListener("message", (e) => { if (e.data && e.data.type === "cb-live-act") window.acts.push(e.data); });
document.getElementById("f").addEventListener("load", () => {
  document.getElementById("f").contentWindow.postMessage(
      {type: "cb-live-data", data: %s, version: 1, viewport: {width: 1380, height: 860}}, "*");
});
</script></body></html>"""


@pytest.fixture()
def page(tmp_path):
    pw = pytest.importorskip("playwright.sync_api")
    from command_bridge import browser_low
    from tests.no_chromium import no_chromium
    src = tmp_path / "tasks-board.live"
    src.mkdir()
    for name, text in framegen.files(SPEC).items():
        (src / name).write_text(text, encoding="utf-8")
    harness = tmp_path / "harness.html"
    harness.write_text(HARNESS % ((src / "index.html").as_uri(), json.dumps(_board())), encoding="utf-8")
    with pw.sync_playwright() as p:
        try:
            b = browser_low.launch(p)
        except Exception as exc:  # noqa: BLE001
            no_chromium(exc)
        pg = b.new_page(viewport={"width": 1400, "height": 900})
        pg.goto(Path(harness).as_uri())
        frame = pg.frame_locator("#f")
        frame.locator("#fa-card-a").wait_for(timeout=10000)
        yield pg, frame
        b.close()


def test_a_card_dropped_lower_in_its_own_cell_runs_the_reorder_at_that_place(page):
    pg, frame = page
    frame.locator("#fa-card-a").drag_to(frame.locator("#fa-card-c"), target_position={"x": 10, "y": 40})
    pg.wait_for_function("window.acts.length > 0", timeout=5000)
    act = pg.evaluate("window.acts[0]")
    assert act["action"] == "order", act
    assert act["args"] == {"key": "a", "column": "todo", "row": "kepler", "position": "3"}, act


def test_a_card_dropped_in_another_column_runs_drag_with_only_its_values(page):
    pg, frame = page
    frame.locator("#fa-card-a").drag_to(frame.locator('.fa-cell[data-column="doing"][data-row="kepler"]'))
    pg.wait_for_function("window.acts.length > 0", timeout=5000)
    act = pg.evaluate("window.acts[0]")
    assert act["action"] == "drag" and act["args"] == {"key": "a", "column": "doing"}, act


def test_the_running_toggle_shows_only_the_running_agents(page):
    pg, frame = page
    rows = "() => [...document.querySelectorAll('.fa-rowhead')].map(n => n.textContent)"
    before = frame.locator("body").evaluate(rows.replace("() =>", "(b) =>"))
    frame.locator("#fa-running").click()
    after = frame.locator("body").evaluate(rows.replace("() =>", "(b) =>"))
    assert [r for r in before if "hadar" in r] and not [r for r in after if "hadar" in r], (before, after)
    assert len(after) == 2, after
