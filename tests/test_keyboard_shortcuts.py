"""Keyboard shortcuts: Space toggles the live lane's canvas, 1-9 pick a lead, M mutes.

JJ: "I would like to add keyboard shortcuts to Command Bridge. For example, I would
like the space bar to toggle the canvas of the selected agent." · "maybe one through nine keys
should allow me to switch between first-class agents, the ones that can speak." · "M should mute."

Each key runs the code his tap runs (`toggleCanvasFor`, `switchLane`, `toggleMute`), so the server,
`canvas_view` and the agents see the same thing a tap produces. The page's own functions run under node
(skipped without it); the real page in a browser is the isolated check in the commit.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEB = ROOT / "command_bridge" / "web" / "index.html"
PAGE = ROOT / "command_bridge" / "canvas" / "page.py"
INDEX = WEB.read_text(encoding="utf-8")
CANVAS = PAGE.read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.index(f"function {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    assert NODE is not None
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


def test_the_tests_read_this_worktrees_page():
    # The page is read relative to this file, so a worktree's tests read the worktree's page, never main's.
    assert WEB.is_relative_to(pathlib.Path(__file__).resolve().parents[1])
    assert "function shortcutOf(" in INDEX


# --- which key means what ------------------------------------------------------------------------

_KEYS = _fn(INDEX, "shortcutOf")


def _of(*events) -> list:
    return _node(_KEYS + "\nprocess.stdout.write(JSON.stringify(" + json.dumps(list(events)) + ".map(shortcutOf)));")


@needs_node
def test_space_digits_and_m_are_the_shortcuts():
    assert _of({"key": " "}, {"key": "1"}, {"key": "9"}, {"key": "m"}, {"key": "M"}) == [
        {"kind": "canvas"}, {"kind": "lane", "n": 1}, {"kind": "lane", "n": 9}, {"kind": "mute"}, {"kind": "mute"}]


@needs_node
def test_other_keys_are_not_shortcuts():
    assert _of({"key": "0"}, {"key": "Escape"}, {"key": "Enter"}, {"key": "a"}, {"key": "Tab"}) == [None] * 5


@needs_node
@pytest.mark.parametrize("mod", ["ctrl", "alt", "meta"])
def test_a_held_modifier_leaves_the_key_alone(mod):
    # Ctrl+1 switches browser tabs, Alt+M and Cmd+M belong to the OS: none of them is ours.
    assert _of({"key": " ", mod: True}, {"key": "2", mod: True}, {"key": "m", mod: True}) == [None] * 3


@needs_node
def test_typing_is_never_a_shortcut():
    assert _of({"key": " ", "typing": True}, {"key": "3", "typing": True}, {"key": "m", "typing": True}) == [None] * 3


@needs_node
def test_a_held_key_fires_once():
    # Holding Space would flap the canvas open and shut at the key-repeat rate.
    assert _of({"key": " ", "repeat": True}, {"key": "m", "repeat": True}) == [None, None]


# --- where his focus is ----------------------------------------------------------------------------

@needs_node
def test_a_text_field_select_or_editable_counts_as_typing_and_a_button_does_not():
    prog = _fn(INDEX, "typingIn") + """
const els = [{tagName: "INPUT"}, {tagName: "TEXTAREA"}, {tagName: "SELECT"}, {tagName: "DIV", isContentEditable: true},
             {tagName: "BUTTON"}, {tagName: "BODY"}, null];
process.stdout.write(JSON.stringify(els.map(typingIn)));"""
    assert _node(prog) == [True, True, True, True, False, False, False]


# --- 1-9: the leads, in the order the tree shows them ----------------------------------------------

_LANES = "\n".join(_fn(INDEX, n) for n in ("teamParents", "liaisonGroups", "liaisonTree", "shortcutLanes"))


def _lanes(names, liaisons, teams=None):
    return _node(_LANES + f"\nprocess.stdout.write(JSON.stringify(shortcutLanes({json.dumps(names)}, "
                 f"{json.dumps(liaisons)}, {json.dumps(teams or {})})));")


@needs_node
def test_no_leads_means_every_lane_in_order():
    assert _lanes(["atlas", "vega", "orion"], {}) == ["atlas", "vega", "orion"]


@needs_node
def test_workers_folded_under_a_lead_get_no_number():
    assert _lanes(["dexter", "magnus", "mira", "phoenix"], {"magnus": ["dexter", "mira"], "phoenix": []}) == [
        "magnus", "phoenix"]


@needs_node
def test_the_numbers_follow_the_tree_he_sees_not_the_order_the_lanes_registered():
    # phoenix registered first, but the tree draws magnus first, so 1 is magnus: the key matches the screen.
    names, leads = ["dexter", "phoenix", "magnus"], {"magnus": ["dexter"], "phoenix": []}
    tree = _node(_LANES + f"\nprocess.stdout.write(JSON.stringify(liaisonTree({json.dumps(names)}, "
                 f"{json.dumps(leads)}, {{}}).roots));")
    assert tree == ["magnus", "phoenix"]
    assert _lanes(names, leads) == tree


@needs_node
def test_the_numbers_are_the_trees_order_not_the_leads_sorted_by_name():
    # mizar, 2026-11-12: every map above is already alphabetical, so a sort would pass them. Here the
    # tree draws phoenix first, so 1 is phoenix though magnus sorts first.
    names, leads = ["dexter", "magnus", "phoenix"], {"phoenix": [], "magnus": ["dexter"]}
    assert _lanes(names, leads) == ["phoenix", "magnus"]


@needs_node
def test_a_lead_with_no_lane_up_takes_no_number():
    # vela is a lead in the map but not registered: 1 is magnus and 2 is nothing, not a gap.
    assert _lanes(["magnus", "dexter"], {"vela": [], "magnus": ["dexter"]}) == ["magnus"]


# --- what each key does: his tap's code -------------------------------------------------------------

_SIM = r"""
let liveLane = "magnus", open = false, canvasLane = null, muted = false;
let lanes = ["magnus", "dexter", "phoenix"], liaisons = {magnus: ["dexter"], phoenix: []}, liaisonTeams = {};
let laneActivity = { lanes: { magnus: { has_frame: true }, phoenix: { has_frame: false } } };
const calls = [];
const document = { body: { classList: { contains: () => open, add() { open = true; }, remove() { open = false; } } } };
function openCanvas(name) { calls.push(["open", name]); open = true; liveLane = name; }
function closeCanvas() { calls.push(["close"]); open = false; }
function switchLane(name) { calls.push(["switch", name]); liveLane = name; }
function setMuted(next) { calls.push(["muted", next]); muted = next; }
const F = { mode: "gatherer" };
function setRepoLayout(mode) { calls.push(["layout", mode]); F.mode = mode; }
""" + "\n".join(_fn(INDEX, n) for n in (
    "teamParents", "liaisonGroups", "liaisonTree", "shortcutLanes", "isWorker", "toggleCanvasFor", "canvasByKey",
    "toggleMute", "repoLayoutOf", "nextRepoLayout", "runShortcut"))


def _run(steps: str) -> list:
    return _node(_SIM + "\n" + steps + "\nprocess.stdout.write(JSON.stringify(calls));")


@needs_node
def test_space_opens_then_closes_the_live_lanes_canvas_through_his_taps_code():
    assert _run('runShortcut({kind: "canvas"}); runShortcut({kind: "canvas"});') == [
        ["open", "magnus"], ["close"]]


@needs_node
def test_space_on_a_lane_with_nothing_to_show_does_nothing_and_still_closes_an_open_canvas():
    # No open control on that card, so a tap has nothing to press; an open canvas still has his close.
    assert _run('liveLane = "phoenix"; runShortcut({kind: "canvas"}); open = true; runShortcut({kind: "canvas"});') == [
        ["close"]]


@needs_node
def test_a_number_switches_to_that_lead_and_one_with_no_lead_does_nothing():
    assert _run('runShortcut({kind: "lane", n: 2}); runShortcut({kind: "lane", n: 3}); '
                'runShortcut({kind: "lane", n: 9}); runShortcut({kind: "lane", n: 1});') == [
        ["switch", "phoenix"], ["switch", "magnus"]]


@needs_node
def test_m_flips_mute_both_ways():
    assert _run('runShortcut({kind: "mute"}); runShortcut({kind: "mute"});') == [["muted", True], ["muted", False]]


def test_his_taps_run_the_same_functions_the_keys_do():
    # Not a parallel path: the canvas control's tap and the mic button's click call what the keys call.
    assert "toggleCanvasFor(open.dataset.openLane)" in _fn(INDEX, "tapLaneOrb")
    assert '$mute.addEventListener("click", toggleMute)' in INDEX


# --- the listener: the shortcut wins over a focused control -----------------------------------------

_LISTEN = "let tabWasLast = false, keyFocused = null;\n" + _fn(INDEX, "shortcutOf") + "\n" + _fn(INDEX, "typingIn") \
    + "\n" + _fn(INDEX, "onShortcutKey") + "\n" + _fn(INDEX, "trackFocusArrival") + "\n" + _fn(INDEX, "keyboardFocused") + r"""
// the page's window: its capture listeners first, then the shortcut listener, as the browser runs them
const W = {};
trackFocusArrival({ addEventListener: (t, f) => { (W[t] = W[t] || []).push(f); } });
function fire(t, o) { const e = Object.assign({ type: t, isTrusted: true }, o); (W[t] || []).forEach((f) => f(e)); return e; }
function press(o) { const e = ev(Object.assign({ type: "keydown", isTrusted: true }, o)); (W.keydown || []).forEach((f) => f(e));
                    onShortcutKey(e); return e; }
let viewsShown = true;
function agentViewsShown() { return viewsShown; }
const ran = [];
function runShortcut(a) { if (a) ran.push(a); }   // the real one ignores null too
function ev(o) { const e = Object.assign({ prevented: false, target: { tagName: "BUTTON" } }, o);
                 e.preventDefault = () => { e.prevented = true; }; return e; }
"""


@needs_node
def test_space_on_a_focused_button_toggles_the_canvas_and_never_clicks_the_button():
    out = _node(_LISTEN + r"""
const a = ev({ key: " " }), b = ev({ key: " ", target: { tagName: "TEXTAREA" } }), c = ev({ key: "x" });
[a, b, c].forEach(onShortcutKey);
process.stdout.write(JSON.stringify({ ran, prevented: [a.prevented, b.prevented, c.prevented] }));""")
    assert out == {"ran": [{"kind": "canvas"}], "prevented": [True, False, False]}


@needs_node
def test_one_press_of_space_toggles_once_though_down_and_up_both_reach_the_listener():
    # keyup is listened to only to cancel the button's click; it must never run the shortcut a second time.
    out = _node(_LISTEN + r"""
const down = ev({ key: " ", type: "keydown" }), up = ev({ key: " ", type: "keyup" });
onShortcutKey(down); onShortcutKey(up);
process.stdout.write(JSON.stringify({ ran, prevented: [down.prevented, up.prevented] }));""")
    assert out == {"ran": [{"kind": "canvas"}], "prevented": [True, True]}


@needs_node
def test_a_held_space_keeps_cancelling_the_click_but_toggles_only_once():
    out = _node(_LISTEN + r"""
const evs = [ev({ key: " ", type: "keydown" }), ev({ key: " ", type: "keydown", repeat: true }),
             ev({ key: " ", type: "keydown", repeat: true }), ev({ key: " ", type: "keyup" })];
evs.forEach(onShortcutKey);
process.stdout.write(JSON.stringify({ ran, prevented: evs.map((e) => e.prevented) }));""")
    assert out == {"ran": [{"kind": "canvas"}], "prevented": [True, True, True, True]}


# --- Tab: the agent views -------------------------------------------------------------------------------
# JJ: "The sunflower, tree and colony should switch when I use the tab key on the keyboard."
# vela: never while typing, and Tab focus navigation stays sane. Tab is the browser's focus key, so it is his views'
# only while they are on screen and he is not moving focus by keyboard: Shift+Tab is always the browser's, and once
# focus is on a control by keyboard (reached by Tab or Shift+Tab, not :focus-visible: Chrome gives that to a clicked
# button on the keypress), Tab moves it on. A control he clicked is not keyboard focus.

@needs_node
def test_tab_switches_the_agent_views_only_while_they_are_on_screen():
    assert _of({"key": "Tab", "views": True}, {"key": "Tab"}, {"key": "Tab", "views": False}) == [
        {"kind": "view"}, None, None]


@needs_node
def test_tab_keeps_the_shortcut_guards_and_leaves_shift_tab_and_keyboard_focus_to_the_browser():
    assert _of({"key": "Tab", "views": True, "typing": True}, {"key": "Tab", "views": True, "ctrl": True},
               {"key": "Tab", "views": True, "alt": True}, {"key": "Tab", "views": True, "repeat": True},
               {"key": "Tab", "views": True, "shift": True}, {"key": "Tab", "views": True, "navigating": True}) == [None] * 6


@needs_node
def test_the_views_go_round_in_the_order_of_their_buttons():
    order = re.findall(r'<button type="button" data-mode="(\w+)"', INDEX)
    assert order == ["gatherer", "tree", "colony"]
    prog = _fn(INDEX, "repoLayoutOf") + "\n" + _fn(INDEX, "nextRepoLayout") + """
process.stdout.write(JSON.stringify(["gatherer", "tree", "colony", "office", "sunflower"].map(nextRepoLayout)));"""
    # A remembered "office" is the colony; anything unknown is sunflower ² (repoLayoutOf).
    assert _node(prog) == ["tree", "colony", "gatherer", "gatherer", "tree"]


@needs_node
def test_tab_runs_the_views_toggle_his_click_runs():
    assert _run('runShortcut({kind: "view"}); runShortcut({kind: "view"}); runShortcut({kind: "view"});') == [
        ["layout", "tree"], ["layout", "colony"], ["layout", "gatherer"]]
    assert "setRepoLayout(b.dataset.mode)" in INDEX   # his click on a view's button: the same function


@needs_node
def test_the_listener_takes_tab_from_the_browser_only_when_it_switches_the_view():
    out = _node(_LISTEN + r"""
const btn = { tagName: "BUTTON" }, body = { tagName: "BODY" };
const onBody = press({ key: "Tab", target: body });
const back = press({ key: "Tab", shiftKey: true, target: body });     // Shift+Tab: the browser's, into the controls
fire("focusin", { target: btn });                                     // ...where focus lands by keyboard
const walk = press({ key: "Tab", target: btn });                      // so Tab walks them
const typing = press({ key: "Tab", target: { tagName: "INPUT" } });
viewsShown = false;
const hidden = press({ key: "Tab", target: body });
process.stdout.write(JSON.stringify({ ran, prevented: [onBody, back, walk, typing, hidden].map((e) => e.prevented) }));""")
    assert out == {"ran": [{"kind": "view"}], "prevented": [True, False, False, False, False]}


@needs_node
def test_tab_after_a_click_switches_the_view_though_chrome_calls_the_button_focus_visible():
    # mizar, T3_clean: click tree, Tab, the colony expected; focus moved instead. Chrome makes the clicked
    # button :focus-visible on the keypress itself, before keydown reads it, so focus-visible can't tell a click.
    out = _node(_LISTEN + r"""
const tree = { tagName: "BUTTON", matches: (s) => s === ":focus-visible" };
fire("pointerdown", { target: tree }); fire("focusin", { target: tree });
const t = press({ key: "Tab", target: tree });
process.stdout.write(JSON.stringify({ ran, prevented: t.prevented }));""")
    assert out == {"ran": [{"kind": "view"}], "prevented": True}


@needs_node
def test_a_click_ends_keyboard_navigation_and_a_switching_tab_starts_none():
    out = _node(_LISTEN + r"""
const a = { tagName: "BUTTON" }, body = { tagName: "BODY" };
press({ key: "Tab", shiftKey: true, target: body }); fire("focusin", { target: a });
fire("pointerdown", { target: a }); fire("focusin", { target: a });   // he clicks the control he had tabbed to
const afterClick = press({ key: "Tab", target: a });
fire("focusin", { target: a });                                       // focus that arrives after a switching Tab
const afterSwitch = press({ key: "Tab", target: a });
process.stdout.write(JSON.stringify({ ran, prevented: [afterClick.prevented, afterSwitch.prevented] }));""")
    assert out == {"ran": [{"kind": "view"}, {"kind": "view"}], "prevented": [True, True]}


@needs_node
def test_the_views_are_on_screen_only_on_the_fleet_layout_with_the_canvas_shut():
    prog = r"""
let fleet = true, open = false;
const fleetOn = () => fleet;
const document = { body: { classList: { contains: (c) => c === "canvasopen" && open } } };
""" + _fn(INDEX, "agentViewsShown") + """
const out = [agentViewsShown()]; open = true; out.push(agentViewsShown()); open = false; fleet = false;
out.push(agentViewsShown());
process.stdout.write(JSON.stringify(out));"""
    assert _node(prog) == [True, False, False]


# --- the canvas iframe hands the keys up ---------------------------------------------------------------

def _relay(events_js: str) -> dict:
    js = re.search(r"(function relayShortcutKey\(.*?\n  \})\n", CANVAS, re.S)
    assert js, "canvas/page.py has no relayShortcutKey"
    return _node(r"""
const posted = [];
const window = { parent: { postMessage: (m) => posted.push(m) } };
const location = { origin: "x" };
""" + js.group(1) + r"""
function ev(o) { const e = Object.assign({ prevented: false, type: "keydown", target: { tagName: "DIV" } }, o);
                 e.preventDefault = () => { e.prevented = true; }; return e; }
const evs = """ + events_js + r""";
evs.forEach(relayShortcutKey);
process.stdout.write(JSON.stringify({ posted: posted.map((m) => [m.type, m.key]), prevented: evs.map((e) => e.prevented) }));""")


@needs_node
def test_the_canvas_passes_a_shortcut_up_and_keeps_space_from_scrolling_or_clicking():
    out = _relay('[ev({ key: " " }), ev({ key: "2" }), ev({ key: "m", ctrlKey: true }), '
                 'ev({ key: " ", target: { tagName: "INPUT" } }), ev({ key: "q" })]')
    assert out == {"posted": [["cb-canvas-key", " "], ["cb-canvas-key", "2"]],
                   "prevented": [True, False, False, False, False]}


@needs_node
def test_the_canvas_hands_up_a_held_key_once_and_still_stops_space_scrolling():
    out = _relay('[ev({ key: " " }), ev({ key: " ", repeat: true }), ev({ key: "m" }), ev({ key: "m", repeat: true })]')
    assert out == {"posted": [["cb-canvas-key", " "], ["cb-canvas-key", "m"]],
                   "prevented": [True, True, False, False]}


@needs_node
def test_the_canvas_leaves_meta_and_alt_combinations_to_the_os():
    out = _relay('[ev({ key: "m", metaKey: true }), ev({ key: " ", metaKey: true }), ev({ key: "3", altKey: true })]')
    assert out == {"posted": [], "prevented": [False, False, False]}


@needs_node
def test_the_canvas_never_takes_a_key_he_types_into_an_editable_element():
    out = _relay('[ev({ key: " ", target: { tagName: "DIV", isContentEditable: true } }), '
                 'ev({ key: "m", target: { tagName: "TEXTAREA" } }), ev({ key: "4", target: { tagName: "SELECT" } })]')
    assert out == {"posted": [], "prevented": [False, False, False]}


@needs_node
@needs_node
def test_the_canvas_ignores_select_textarea_and_zero():
    # mizar, 2026-11-12: these three stayed green when dropped from the filters.
    out = _relay('[ev({ key: " ", target: { tagName: "SELECT" } }), ev({ key: "m", target: { tagName: "TEXTAREA" } }),'
                 ' ev({ key: "0" })]')
    assert out == {"posted": [], "prevented": [False, False, False]}


def test_the_canvas_hands_up_one_space_for_a_down_and_up_pair():
    # keyup is listened to only to cancel the toolbar button's click; posting it would toggle twice.
    out = _relay('[ev({ key: " " }), ev({ key: " ", type: "keyup" })]')
    assert out == {"posted": [["cb-canvas-key", " "]], "prevented": [True, True]}


# --- the keyup listeners are registered ---------------------------------------------------------------
# mizar, 2026-11-12: the tests above call onShortcutKey / relayShortcutKey directly, so deleting the keyup
# listener left them green. Without it a focused button fires its click on Space's keyup. Each document's
# own registration lines run here against a window that records listeners, then a Space keyup is sent.

def _keyup_cancelled(src: str, handler: str) -> dict:
    lines = [ln.strip() for ln in src.splitlines()
             if ln.strip().startswith("window.addEventListener(") and handler in ln]
    return _node(r"""
const listeners = {};
const window = { addEventListener: (t, f) => { (listeners[t] = listeners[t] || []).push(f); } };
const seen = [];
function """ + handler + r"""(e) { seen.push(e.type); if (e.key === " ") e.preventDefault(); }
""" + "\n".join(lines) + r"""
const e = { type: "keyup", key: " ", prevented: false, preventDefault() { this.prevented = true; } };
(listeners.keyup || []).forEach((f) => f(e));
process.stdout.write(JSON.stringify({ keyup: (listeners.keyup || []).length, keydown: (listeners.keydown || []).length,
                                      seen, prevented: e.prevented }));""")


@needs_node
def test_the_ui_frame_listens_to_space_keyup_so_a_focused_button_never_clicks():
    assert _keyup_cancelled(INDEX, "onShortcutKey") == {"keyup": 1, "keydown": 1, "seen": ["keyup"], "prevented": True}


@needs_node
def test_the_canvas_listens_to_space_keyup_so_a_toolbar_button_never_clicks():
    assert _keyup_cancelled(CANVAS, "relayShortcutKey") == {"keyup": 1, "keydown": 1, "seen": ["keyup"],
                                                            "prevented": True}


def test_the_ui_frame_runs_what_the_canvas_hands_up_only_from_its_own_canvas():
    listener = INDEX[INDEX.index('"cb-canvas-key"') - 400:INDEX.index('"cb-canvas-key"') + 400]
    assert "isCanvasWindow(e)" in listener and "shortcutOf(" in listener
