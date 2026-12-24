"""The public scan's two readers (scripts/strip_quote_dates.py): a mention of the owner with a date or a time, and where
each language's comment text is. Every case is made up."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import strip_quote_dates as s  # noqa: E402

OWNER = "Ada"
DATED = s.dated(OWNER)
# (a made-up owner, put in for NAME as a case runs: beside the real name, the release check reads each stamp as his)


@pytest.mark.parametrize("line", [
    '// (NAME 02-03: "water the beans twice")',
    "// NAME, 2001-02-03 08:00:00-20: a kettle",
    "A rule (NAME 2001-02-04 05:06:07: d).",
    "// a kettle on NAME's 02-05 shelf",
    "// beans, oats, rice (NAME 02-06 and 02-07)",
    "NAME sowed beans on 2001-02-08, all in one row",
    "02-09 NAME on the oars",                  # (a stamp set just before the name)
    "// (02-10; NAME: soup)",
    "// (NAME ~08:15:00: more salt)",
    "// (NAME / 09:45:00: boiled)",
    "// (the pond, NAME 2001-02-21/02-22: ducks)",
])
def test_a_mention_of_him_with_a_date_or_a_time_is_dated(line):
    assert DATED.search(line.replace("NAME", OWNER)), line


@pytest.mark.parametrize("line", [
    "// the ferry at 07:20:00",         # (a moment, and no name)
    "// (lanes: magnus, vela)",
    "NAME mixed it 30:4000 with water",                 # (a ratio: no time is taken out of a longer number)
    "NAME read page 7:512",
])
def test_what_is_no_dated_mention_of_him_is_not(line):
    assert not DATED.search(line.replace("NAME", OWNER)), line


def test_every_languages_comment_text():
    assert s.comment_spans(['x = 1  # (a)'], "py") == [(8, 12)]
    assert s.comment_spans(['"""Doc', "(b)", '"""'], "py") == [(0, 6), (0, 3), (0, 3)]
    assert s.comment_spans(["A rule."], "md") == [(0, 7)]
    assert s.comment_spans(["<p>x</p> <!-- (e) -->"], "html") == [(9, 18)]
    assert s.comment_spans(["  # a step", "echo x"], "sh") == [(3, 10), None]
    assert s.comment_spans(["/** the", " transport */", "code();"], "c") == [(0, 7), (0, 11), None]
    assert s.comment_spans(["f(); // the rule"], "c") == [(7, 16)]
    assert s.comment_spans(['u = "https://x"'], "c") == [None], "a URL's // is no comment"


def test_python_is_read_by_its_tokenizer_and_a_page_in_a_string_by_its_own_comments():
    page = ['PAGE = """<p>', "  // (a)", '"""', 'X = "a #b"  # (c)']
    spans = s.comment_spans(page, "py")
    # (the three quotes closing the page open no docstring; X's string is code, and its # no comment)
    assert spans[1] is None and spans[2] is None and spans[3] == (13, 17)
    assert s.comment_spans(page, "pypage")[1] == (4, 8), "in the canvas page's file, the page's own comments are read"


def test_describes_strings_are_prose():
    text = ['NOTES = ("THE POT BOILS OVER: "', '         "lift the lid.")']
    assert all(s.comment_spans(text, "pyprose"))
    assert not any(s.comment_spans(text, "py"))
