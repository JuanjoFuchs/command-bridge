"""A NEW LINE NAMES NO ONE WHO ACTED, AND QUOTES THE OWNER WITH NO DATE OR TIME (scripts/who_when_check.py; the owner's
ruling: "You can quote me, but you cannot specify dates and times"). The pre-commit hook reads only the lines a commit
adds and rewrites nothing; the commit-msg hook reads the message. Light: pure functions, and one throwaway git repository
in a temp folder. The first table is Tokens Not Included's (its pronoun cases left out); the cases are made up here."""
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import who_when_check as w  # noqa: E402


def refused(text: str, kind: str = "c") -> bool:
    return bool(w.breaches(text + "\n", kind))


@pytest.mark.parametrize("line, bad", [
    ("// (vela 11-18 19:06: the rule)", True), ("// mizar's plant of it went red", True),
    ("# a gap mizar on 92f285e found", True), ("// the radio rule (via magnus)", True),
    ("// measured 11-25 20:23, a slow run", True), ("// regulus, 11-14: the case", True),
    ("// vela found it on the page", True), ("// a check procyon asked for", True), ("// (the team rule)", True),
    ("// (art_paths, vela 2026-11-26 14:11)", True), ("// (FR3; vela's placement 19:23)", True),
    ("// live on magnus's 21:56:18 brief to orion", True), ("// (truth, vela 20:46)", True),
    ('// a row: JJ: "the words" (01:02:03)', True), ('// JJ: "he said it at 01:02"', False),
    ("// the user's own words", False), ("// a lane vega at 21:41:03 in the fixture", False),
    ('// JJ 01-02 01:02: "Fine, make it again."', True), ('// (JJ 01:02: "the rule")', True),
    ('// JJ 01-02: "Fine, make it again."', True), ('// (JJ, 2001-01-02: "those are pictures")', True),
    ('// JJ: "Fine, make it again."', False), ('// (JJ: "Vega is talking now.")', False),
    ("// a lane called vega stands at its watch", False), ("// vela's lane holds its radio", False),
    ("// (a7f3c21, 11-18) the rule", True), ("// (a7f3c21) the rule", False), ("// queued 21:31:46.753, ended", False),
    ("// THE GRACE RUNS FROM THE RECORD'S SINCE (11-14, AC11 chunk 1):", True), ("// (2026-11-26, a review)", True),
    ("// 11-13: the gatherer drops an Agent call's open", True),
    ("// the Write at 2026-11-04T03:02:03.749Z in the fixture", False), ("// 10 to 20 px, a row", False),
    # (this repository: a lane name alone is data; a team lead is a thing the product has)
    ("// the two leads (magnus, vela) speak", False), ("// the team lead speaks for its workers", False),
    # (a time never read in part: an em dash after it)
    ("// (JJ 01:02:03— the plan)", True),
])
def test_the_rule(line, bad):
    assert refused(line, "py" if line.startswith("#") else "c") is bad


def test_every_kind_of_text_is_read_where_its_prose_is():
    assert refused('x = 1  # (JJ 01-02: "a")', "py")
    assert refused('"""Doc\n(vela 2026-11-04: b)\n"""', "py")
    assert refused("A rule (JJ 2001-01-02 01:02:03: d).", "md")
    assert refused("<!-- (vela 11-03: e) -->", "html")
    assert refused("# the floor (vela 2026-11-14)", "sh")  # (.toml, .txt, .sh)
    assert refused('{"_about": "the map (vela 2026-11-15 14:30)"}', "json")
    assert not refused('{"2026-11-14": "a key is a name"}', "json")
    # (a page, a style or a script held in a Python string has its own comments read)
    assert refused('PAGE = """<p>\n  // (vela 11-03: a)\n"""', "py")
    # (a bare date there too: only a page's own comment is held to the whole rule, a code string to people only)
    assert refused('PAGE = """<p>\n  // the rule (2026-11-03)\n"""', "py")
    assert not refused('PAGE = """<p>\n  <i>the rule (2026-11-03)</i>\n"""', "py")
    # (describe's strings are prose, read inside their own quote marks, a key and its value together)
    assert refused('D = {"notes": "A RESTART (JJ, 2001-01-02): the watch"}', "pyprose")
    assert refused('D = {"notes": "A RESTART (the merge, 2026-10-27): the watch"}', "pyprose")
    assert not refused('D = {"notes": "A RESTART (the merge, 2026-10-27): the watch"}', "py")
    assert not refused('D = {"notes": "A RESTART (JJ): the watch"}', "pyprose")


def test_a_code_string_is_read_for_people_only_and_a_format_line_says_so():
    assert not refused('t = "2026-11-14"', "py")  # (a date alone is data)
    assert refused('b = "[from magnus] JJ, 01:02:03: ship it"', "py")
    assert refused('b = "a check via vela"', "py")
    assert not refused('b = "[from magnus] JJ, 01:02:03: ship it"  # who-when: format', "py")


def test_his_words_are_never_read_as_a_stamp_a_quote_running_on_included():
    text = ('# the bug (JJ: *"one of the\n# me" and re-held it (JJ: *"Dexter found there was a flag ... so\n'
            '# it holds a watch"*). vela 14:23: the rule\n')
    assert sorted(w.breaches(text, "py")) == [3]


def test_a_mention_carried_over_a_line_break_counts():
    assert sorted(w.breaches("// (JJ approved\n// the switch 01:02 now)\n", "c")) == [2]
    assert sorted(w.breaches("// asked by JJ\n// 01-02, \"Yeah\")\n", "c")) == [2]
    assert w.breaches("// the run\n// at 17:55:34 in the fixture\n", "c") == {}


def test_the_added_lines_are_read_from_the_diff():
    diff = "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -3,0 +4,2 @@\n+a\n+b\n@@ -9 +11 @@\n-c\n+d\n" \
           "diff --git a/y b/y\n--- a/y\n+++ /dev/null\n@@ -1 +0,0 @@\n-gone\n"
    assert w.added_lines(diff) == {"x": {4, 5, 11}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "r"
    r.mkdir()
    g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", "-C", str(r)]
    subprocess.run([*g, "init", "-q"], check=True)
    (r / "a.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n', encoding="utf-8")
    subprocess.run([*g, "add", "a.py"], check=True)
    subprocess.run([*g, "commit", "-q", "-m", "base"], check=True)
    monkeypatch.setattr(w, "REPO", r)
    return r, g


def test_the_hook_reads_only_what_a_commit_adds(repo):
    r, g = repo
    # (a line already there, dated, is never read: a commit that adds a clean line passes)
    (r / "a.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n# the new rule\n', encoding="utf-8")
    subprocess.run([*g, "add", "a.py"], check=True)
    assert w.staged() == []
    assert w.main(["--staged"]) == 0
    # (a dated line it adds is refused, and only that one is named)
    (r / "a.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n# the new rule (magnus 12-02 10:00)\n',
                            encoding="utf-8")
    subprocess.run([*g, "add", "a.py"], check=True)
    found = w.staged()
    assert len(found) == 1 and found[0].startswith("a.py:3:")
    assert w.main(["--staged"]) == 1


def test_a_moved_file_adds_only_what_changed_in_it(repo):
    r, g = repo
    # (renames off in this clone's config: a move still is no new line, the old dated one in it is not read)
    subprocess.run([*g, "config", "diff.renames", "false"], check=True)
    subprocess.run([*g, "mv", "a.py", "b.py"], check=True)
    assert w.staged() == []
    (r / "b.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n# moved (vela 12-02)\n', encoding="utf-8")
    subprocess.run([*g, "add", "b.py"], check=True)
    found = w.staged()
    assert len(found) == 1 and found[0].startswith("b.py:3:")


def test_the_hook_reads_the_index_not_the_working_file(repo):
    r, g = repo
    (r / "a.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n# the new rule\n', encoding="utf-8")
    subprocess.run([*g, "add", "a.py"], check=True)
    (r / "a.py").write_text('# the old rule (vela 2026-11-14)\nx = 1\n# the new rule (vela 12-02)\n', encoding="utf-8")
    assert w.staged() == []


def test_the_commit_msg_hook_reads_the_message_and_skips_gits_own_lines(tmp_path):
    bad, good = tmp_path / "bad", tmp_path / "good"
    bad.write_text('A rule\n\nPrompt: JJ 01-02 01:02:03: "quote me"\n', encoding="utf-8")
    good.write_text('A rule\n\nPrompt: JJ: "quote me"\n# JJ 01-02 in a git comment line\n', encoding="utf-8")
    assert w.main(["--message", str(bad)]) == 1
    assert w.main(["--message", str(good)]) == 0
    (tmp_path / "relay").write_text("A rule\n\nVerified: mizar's plant went red\n", encoding="utf-8")
    assert w.main(["--message", str(tmp_path / "relay")]) == 1


def test_the_hooks_run_the_check():
    root = Path(__file__).resolve().parents[1]
    assert "who_when_check.py --staged" in (root / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    assert 'who_when_check.py --message "$1"' in (root / ".githooks" / "commit-msg").read_text(encoding="utf-8")
