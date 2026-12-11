"""No backdrop blur anywhere on the page: the glass is a translucent fill.

A backdrop blur over the full-page view is re-rendered whenever anything under it moves. Measured with
scripts/pagecpu.py (static ?mock=meeting, median of 3): all Chromium processes 0.34 of a core with the blur, 0.17
without it; the orb's level write and the CSS animations changed nothing. So the property is kept off the page, the
shell and the canvas page, in CSS and in script alike. Reads files only; no browser."""
from __future__ import annotations

import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGES = ["command_bridge/web/index.html", "command_bridge/web/shell.html", "command_bridge/canvas/page.py"]
# A declaration in CSS (`backdrop-filter:`, with or without -webkit-) or a property set from script (`backdropFilter`).
BLUR = re.compile(r"backdrop-filter\s*:|backdropFilter", re.IGNORECASE)


def blur_lines(text: str) -> list[int]:
    """1-based line numbers that set a backdrop filter."""
    return [i for i, line in enumerate(text.splitlines(), 1) if BLUR.search(line)]


@pytest.mark.parametrize("page", PAGES)
def test_the_page_sets_no_backdrop_filter(page):
    with open(os.path.join(ROOT, page), encoding="utf-8") as f:
        lines = blur_lines(f.read())
    assert lines == [], f"{page} sets a backdrop filter at line(s) {lines}: use a translucent fill instead"


def test_the_check_sees_every_spelling():
    assert blur_lines("a{ -webkit-backdrop-filter:blur(8px); }\nb{ backdrop-filter : blur(2px) }\n"
                      "el.style.backdropFilter = 'blur(4px)'\nplain text\n") == [1, 2, 3]
