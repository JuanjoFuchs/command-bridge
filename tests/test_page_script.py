"""tests/page_script.py: the page's own script by its mark, whatever comes before it."""
import pathlib

import pytest

from tests.page_script import page_script

WEB = pathlib.Path(__file__).resolve().parents[1] / "command_bridge" / "web"


def test_the_marked_script_whatever_script_comes_first():
    raw = "<script>window.first = 1</script>\n<script data-page-script>\n(() => { main() })();\n</script><script>last()</script>"
    assert page_script(raw) == "\n(() => { main() })();\n"


def test_none_or_two_marked_is_refused_never_a_guess():
    with pytest.raises(AssertionError, match="found 0"):
        page_script("<script>a()</script>")
    with pytest.raises(AssertionError, match="found 2"):
        page_script("<script data-page-script>a()</script><script data-page-script>b()</script>")


@pytest.mark.parametrize("name", ["index.html", "shell.html"])
def test_each_page_marks_exactly_one_script(name):
    body = page_script((WEB / name).read_text(encoding="utf-8"))
    assert body.lstrip().startswith("(() => {"), "the page's own IIFE"
