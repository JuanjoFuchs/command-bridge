"""The colony starts with the page when it is the tab he left on.

His colony_switch stamps: a cold open took about 3.6 s from the page loading to a drawn colony, and its first sync
waited on the fleet's first update, which waits on the socket's `ready` (a median 390 ms laptop, 636 ms app). Now
the frame is built as the page script runs, so TNI's boot overlaps Command Bridge's own.

The call runs at script load, so every `let`/`const` the colony code reads must already be declared above it: a
binding declared below would throw (temporal dead zone) and stop the whole page script. This test pins that order,
so a later edit that moves a declaration below the call fails here instead of on his phone.
"""
import pathlib
import re

PAGE = (pathlib.Path(__file__).resolve().parent.parent / "command_bridge" / "web" / "index.html").read_text(
    encoding="utf-8")
CALL = 'if (F.mode === "colony" && !new URLSearchParams(location.search).has("mock")) colonySync();'

# Every top-level binding colonySync, colonyInsets, colonySwitchStart and colonyTell read on this path.
BINDINGS = ["$colony", "colonyFrame", "colonyTimer", "colonyShown", "colonyInsetsSent", "colonyLoads",
            "colonyReloadsAway", "colonySwitch", "colonySwitchTimer", "COLONY_SWITCH_LOOK_MS", "UI_LOADED",
            "glassNow", "fleetOn", "token", "SELF_CPU", "$log", "wvBand", "wvTop", "REPO_LAYOUT_KEY"]


def _declared_at(name: str) -> int:
    m = re.search(r"(?:const|let)\s+(?:[\w$]+\s*=[^;,]*,\s*)*" + re.escape(name) + r"\b", PAGE)
    assert m, f"no let/const declares {name}"
    return m.start()


def test_the_page_starts_the_colony_at_load_when_it_is_the_remembered_tab():
    assert PAGE.count(CALL) == 1


def test_everything_the_early_start_reads_is_declared_above_it():
    at = PAGE.index(CALL)
    late = [n for n in BINDINGS if _declared_at(n) > at]
    assert not late, f"declared below the early colony start (a temporal dead zone at load): {late}"
