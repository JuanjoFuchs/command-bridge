"""What scripts/errline.py calls readable, on made-up measurements: the browser run is only as good as this judgment.

The first case is the fault as it was: the header's buttons on top of the words, and the line inside the header.
"""
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
errline = pytest.importorskip("errline")

GOOD = {"lines": 2, "over": [], "dimmed": [], "solid": True, "px": 12.4, "contrast": 5.4, "headBottom": 104, "taps": "none",
        "box": {"left": 60, "right": 352, "top": 110, "bottom": 160}, "w": 412, "h": 880}


def test_a_readable_line_has_no_problems():
    assert errline.problems(GOOD) == []


@pytest.mark.parametrize("change, said", [
    ({"over": ["HEADER#head", "BUTTON#mic"]}, "covered by HEADER#head, BUTTON#mic"),
    ({"box": {**GOOD["box"], "top": 2}}, "inside the header"),
    ({"box": {**GOOD["box"], "left": -4}}, "off the screen"),
    ({"box": {**GOOD["box"], "right": 420}}, "off the screen"),
    ({"box": {**GOOD["box"], "bottom": 900}}, "off the screen"),
    ({"solid": False}, "shows through"),
    ({"contrast": 4.4}, "contrast 4.4"),
    ({"dimmed": ["stage"]}, "dimmed by stage"),
    ({"px": 11.4}, "under 12"),
    ({"taps": "auto"}, "takes the taps"),
    ({"lines": 0}, "not on screen"),
])
def test_each_thing_that_stops_him_reading_it_is_said(change, said):
    found = errline.problems({**GOOD, **change})
    assert len(found) == 1 and said in found[0]


def test_the_line_lives_in_the_header():
    """On the stage it is under the bar, and hidden with it while the page still waits for the server."""
    page = open(os.path.join(ROOT, "command_bridge", "web", "index.html"), encoding="utf-8").read()
    head = re.search(r'<header id="head">.*?</header>', page, re.S)
    assert head and head.group(0).count('id="err"') == 1 and page.count('id="err"') == 1
