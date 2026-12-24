"""The release copy is built from main by a merge, and refused when it holds what must not ship (scripts/release_copy.py).

Pure functions on made-up lines, and one throwaway repository for the whole command."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import release_copy as rc  # noqa: E402

WORDS = ["Plum Orchard", "re:(?i)\\bzork\\d+", "quince"]
KNOWN = {"271828182", "3141592653"}


HELD = {"731", "2461.75"}


def found(check: str, *lines: str) -> list[int]:
    """The lines (1-based) one check refuses, through the reader every check goes through."""
    tests = rc.checks(WORDS, KNOWN, HELD)
    new = {"a.py": list(enumerate(lines, 1))}
    return [r["line"] for r in rc.refusals(new, {**tests, **{k: lambda _t: [] for k in tests if k != check}}, set())]


@pytest.mark.parametrize("line, bad", [
    ("a plum orchard here", True), ("PLUM-ORCHARD", True), ("plum_orchard.md", True), ("quince", True), ("zork12", True),
    ("plumorchardist", False), ("quinces", False), ("zork", False), ("a plum, then an orchard", False),
])
def test_a_private_word_is_refused_as_it_may_stand_in_a_line(line, bad):
    assert bool(found("word", line)) is bad


def test_a_word_split_over_a_line_break_is_refused_where_it_starts():
    assert found("word", "# it came from the Plum", "#   Orchard, once") == [1]
    assert found("word", "// plum", "x = 1", "// orchard") == []


def test_lines_that_do_not_follow_on_are_never_read_as_one():
    new = {"a.py": [(1, "# plum"), (9, "# orchard")]}
    assert rc.refusals(new, rc.checks(WORDS, KNOWN), set()) == []


@pytest.mark.parametrize("line, bad", [
    ("27-1828182", True), ("id 271828182", True), ("call (314) 159-2653", True),
    ("two seven one eight two eight one eight two", True), ("twenty-seven, eighteen twenty-eight, eighteen two", True),
    ("27 and 1828", False), ("two seven one eight", False), ("271828183", False), ("1234567", False),
])
def test_a_real_number_is_refused_in_digits_or_in_words(line, bad):
    assert bool(found("number", line)) is bad


def test_a_number_split_over_a_line_break_is_refused():
    assert found("number", "# 2718", "# 28182") == [1]


@pytest.mark.parametrize("line, bad", [
    ('NAME, 01:02: "a"', True), ("NAME ruled it 2001-02-03", True), ('NAME: "a" · on the mock, 01:02:03: "b"', True),
    ('NAME: "a" · on the mock, 01:02:03, "b"', True), ('NAME: "a" · "b"', False), ("a run at 01:02", False), ('NAME: "a". Much later the server started, on its own, at 01:02.', False),
])
def test_a_time_beside_his_words_is_refused(line, bad):
    assert bool(found("time", line.replace("NAME", rc.NAME))) is bad


def test_a_recorded_moment_is_refused_and_a_made_up_one_is_not():
    assert found("moment", f'"t": {1_700_000_000}.123') == [1]
    assert found("moment", '"t": 1700000000.5', "1700000000", "PIN = 1_700_000_000.0") == []


@pytest.mark.parametrize("line, bad", [
    ("it was his aunt's kettle", True), ("HIS OLDER AUNT rows a boat", True), (f"{rc.NAME}'s cousins", True),
    ("my tall niece planted beans", True), ("the owner's uncle", True), ("his grandparents", True),
    *((f"his {who}", True) for who in "family partner girlfriend boyfriend fiancée in-laws".split()),
    ("someone else's words", False), ("his sonar", False), ("the child process", False), ("a parent folder", False),
    ("his page, the child of a frame", False),
])
def test_a_relative_of_the_owners_is_refused(line, bad):
    assert bool(found("relative", line)) is bad


def test_a_relative_split_over_a_line_break_is_refused_where_it_starts():
    assert found("relative", "# the kettle is his", "# aunt's, and it whistles") == [1]


@pytest.mark.parametrize("line, bad", [
    ("it cost $731", True), ("$731.00 then", True), ("731 dólares", True), ("US$ 2,461.75", True), ("S/ 731", True), ("€731.", True),
    ("$732", False), ("$7,310", False), ("$731.50", False), ("731 files", False), ("$2461", False), ("docs/731", False), ("$1731", False),
])
def test_an_amount_the_private_documents_hold_is_refused(line, bad):
    assert bool(found("amount", line)) is bad


def test_a_small_amount_is_anyones():
    assert rc.amounts(f"it cost $40, then $99.50 and ${100}") == [("100", 29)]


def test_a_line_the_public_side_took_out_is_refused_when_it_comes_back():
    line = "    # and the soup needs a pinch of salt"
    was, public = f"a\n{line}\nb\n## Unreleased\n", "a\n    # and the soup is ready\nb\n"
    new = [(4, "one line that is new here"), (5, line.strip()), (6, "## Unreleased")]
    assert rc.undone(new, was, public) == [5]
    assert rc.undone(new, public, was) == [], "main never had it"
    assert rc.undone(new, was, was) == [], "public has it still, so nothing was taken out"


def test_numbers_of_a_private_document_are_the_ones_that_are_someones():
    text = "EIN 27-1828182\nphone (314) 159-2653\naccount: 1234567\nport 8765\norder 5555555\ncase 2001-02-03 04, case 2001-02-03"
    assert rc.known_numbers(text) == {"271828182", "3141592653"}


def test_a_file_named_by_a_private_word_is_refused():
    assert rc.refusals({"docs/quince.md": [(1, "x")]}, rc.checks(WORDS, KNOWN), set()) == [
        {"check": "word", "file": "docs/quince.md", "line": 0}]


def test_what_the_private_list_lets_pass_passes_there_and_nowhere_else():
    new = {"a.py": [(1, "quince")], "b.py": [(1, "quince")]}
    assert [r["file"] for r in rc.refusals(new, rc.checks(WORDS, KNOWN), {("word", "a.py")})] == ["b.py"]


def test_a_file_with_no_line_to_read_is_still_read_by_its_name():
    assert rc.refusals({}, rc.checks(WORDS, KNOWN), set(), ["art/quince.png"]) == [
        {"check": "word", "file": "art/quince.png", "line": 0}]


def test_an_added_line_that_looks_like_a_header_is_a_line():
    diff = ("--- a/one.md\n+++ b/one.md\n@@ -1 +1,3 @@\n--- gone\n+++ b/two.md\n+after it\n+@@ -1 +9 @@\n"
            "--- /dev/null\n+++ b/a name.md\t\n@@ -0,0 +1 @@\n+last\n")
    assert rc.added(diff) == {"one.md": [(1, "++ b/two.md"), (2, "after it"), (3, "@@ -1 +9 @@")],
                              "a name.md": [(1, "last")]}


def test_a_file_read_short_or_not_at_all_is_named():
    new = {"whole.py": [(1, "x")], "short.py": [(1, "x")], "extra.py": [(1, "x")]}
    counts = rc.counted("1\t0\twhole.py\x002\t0\tshort.py\x003\t1\tmissed.py\x00-\t-\tpic.png\x000\t4\tcut.py\x00")
    assert counts["pic.png"] is None
    assert rc.unread(new, counts) == ["extra.py", "missed.py", "short.py"]


A = "mizar"                      # (a team name)


@pytest.mark.parametrize("line, bad", [
    (f"the tap drips ({A}).", True), (f"the oar floats ({A}: 3 m), and", True), (f"THE LID FITS ({A}, weighing the pot", True),
    (f"THE ROPE HOLDS ({A}, after lunch", True), (f"(rice.py; {A}).", True), (f"# --- {A}'s attacks on the kettle", True),
    (f"{A}'s small garden probe", True), (f"{A}'s 9 runs", True), (f"{A} found a leak", True), ("Weighed by the verifier: two onions", True),
    (f"{A.capitalize()}'s soup.py `stir()` loader", True), (f"measured by {A}.", True), (f"per {A}, it floats", True),
    (f"thanks to {A}", True), (f"({A}'s B7, about the oars)", True), (f"# {A}: the lid fits", True), (f"x = 1  # {A}: the lid fits", True),
    (f"{A}, checking the ropes", True), (f"{A} built a raft", True), (f"as {A} proved", True), (f"{A}'s prior art", True),
    (f"boiled (vela, {A})", True), (f"({A} 01-02 03:04, the pot", True), ("The lead noticed a puddle", True),
    ("a worker planted beans", True),
    *((f"the checker's {what}", True) for what in "suggestion ruling catch idea finding review probe edges question".split()),
    (f"{A}'s 3 clips wait", False), (f"{A}'s branch is main", False), ("the verifier lane", False), (f'"lane": "{A}: x"', False),
    (f"stopped by {A}'s watch", False), ("the lead reads it", False),
    (f'LANES = ["{A}"]', False), (f'say("{A}", 1)', False), (f"hey {A}, mute", False), (f"the lanes vela, {A} talk", False),
    (f"{A}'s frame is shown", False), (f"open('{A}')", False),
])
def test_an_agent_named_as_the_one_who_did_it_is_refused(line, bad):
    assert bool(found("who", line)) is bad


def test_a_credit_split_over_a_line_break_is_refused():
    assert found("who", f"# free memory ({A}'s", "# measurement), plus margin") == [1]


@pytest.mark.parametrize("check", ["word", "number", "time", "who", "relative", "amount", "moment", "session"])
def test_a_check_that_lets_its_own_cases_pass_stops_the_run(check):
    tests = rc.checks(WORDS, KNOWN, HELD)
    rc.prove(tests, WORDS, KNOWN, HELD)
    with pytest.raises(rc.CannotRun, match=check):
        rc.prove({**tests, check: lambda _t: []}, WORDS, KNOWN, HELD)
    with pytest.raises(rc.CannotRun, match="clean"):
        rc.prove({**tests, check: lambda _t: [0]}, WORDS, KNOWN, HELD)


def test_code_is_the_same_when_only_comments_and_docstrings_differ():
    a = 'def f():\n    """old"""\n    return 1  # old\n'
    assert rc.code_of(a) == rc.code_of('def f():\n    """new\n    words"""\n    return 1\n')
    assert rc.code_of(a) != rc.code_of(a.replace("return 1", "return 2"))
    assert rc.code_of('x = "old"\n') != rc.code_of('x = "new"\n'), "a string that is no docstring is code"


def test_a_word_only_the_copy_may_not_hold_is_read_from_its_own_file(tmp_path):
    (tmp_path / "doc.md").write_text("EIN 27-1828182\n", encoding="utf-8")
    (tmp_path / "words.txt").write_text("quince\n", encoding="utf-8")
    (tmp_path / "documents.txt").write_text(f"{tmp_path.as_posix()}/doc.md\n", encoding="utf-8")
    assert rc.private(tmp_path)[0] == ["quince"]
    (tmp_path / "release-words.txt").write_text("medlar\n", encoding="utf-8")
    assert rc.private(tmp_path)[0] == ["quince", "medlar"]


# ---- the whole command, on a repository of its own ------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path, monkeypatch):
    """main as it was, the copy made from it (one word taken out), and main since (a line added)."""
    root = tmp_path / "repo"
    root.mkdir()
    secret = tmp_path / "private"
    secret.mkdir()
    (secret / "words.txt").write_text("# the list\nquince\n", encoding="utf-8")
    (tmp_path / "doc.md").write_text("EIN 27-1828182\n", encoding="utf-8")
    (secret / "documents.txt").write_text(f"{tmp_path.as_posix()}/doc.md\n", encoding="utf-8")
    monkeypatch.setattr(rc, "REPO", root)
    monkeypatch.setattr(rc, "real_values", lambda new, copy: [])        # (what this machine holds: test_private_scan.py)
    monkeypatch.setenv("COMMAND_BRIDGE_RELEASE_DIR", str(secret))
    (tmp_path / "gitconfig").write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)

    def g(*a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def commit(text, tag, test="def test_a():\n    assert 1\n"):
        (root / "a.py").write_text(text, encoding="utf-8")
        (root / "tests").mkdir(exist_ok=True)
        (root / "tests" / "test_a.py").write_text(test, encoding="utf-8")
        g("add", "-A")
        g("commit", "-qm", tag)
        g("tag", tag)

    g("init", "-q")
    commit("x = 1\n", "public")
    commit("# a quince\nx = 1\n\n\n\n\ny = 2\n", "was")
    commit("# a fruit\nx = 1\n\n\n\n\ny = 2\n", "copy")
    g("checkout", "-q", "was")
    commit("# a quince\nx = 1\n\n\n\n\ny = 2\nz = 3\n", "now")
    root_args = ["--public", "public", "--main", "now"]

    def build(*a):
        return rc.run(["build", "--was", "was", "--copy", "copy", *root_args, *a])
    return type("Repo", (), {"g": staticmethod(g), "commit": staticmethod(commit), "build": staticmethod(build),
                             "root": root, "secret": secret})


def test_the_same_main_gives_the_last_copy_again_to_the_byte(repo):
    out, code = rc.run(["build", "--was", "was", "--main", "was", "--copy", "copy", "--public", "public"])
    assert code == 0 and out["tree"] == repo.g("rev-parse", "copy^{tree}")


def test_the_last_copys_edits_are_carried_to_main_as_it_is_now(repo):
    out, code = repo.build()
    assert code == 0 and out["refused"] == []
    assert repo.g("show", out["tree"] + ":a.py").split("\n") == ["# a fruit", "x = 1", "", "", "", "", "y = 2", "z = 3"]
    assert out["code_changed"] == out["tests_changed"] == []


def test_a_line_main_has_changed_since_is_named_for_someone_to_look_at(repo):
    repo.g("checkout", "-q", "now")
    repo.commit("# a ripe quince\nx = 1\n\n\n\n\ny = 2\n", "later")
    out, code = rc.run(["build", "--was", "was", "--main", "later", "--copy", "copy", "--public", "public"])
    assert code == 1 and out["conflicts"] == ["a.py"] and out["tree"] is None


def test_a_word_that_comes_back_is_refused_by_file_and_line_and_never_shown(repo, capsys):
    repo.g("checkout", "-q", "now")
    repo.commit("# a quince\nx = 1\n\n\n\n\ny = 2\n# and a Quince more\n", "back")
    out, code = rc.run(["build", "--was", "was", "--main", "back", "--copy", "copy", "--public", "public"])
    assert code == 1 and out["refused"] == [{"check": "word", "file": "a.py", "line": 8}]
    assert "quince" not in (json.dumps(out) + "".join(capsys.readouterr())).lower()


def test_the_check_refuses_what_public_had_reworded_and_the_copy_brings_back(repo):
    """The whole command: main's old line wins a merge, and the answer names it. Red when `check` leaves `undone` out."""
    old, new = "# a line that says too much here", "# a line that says enough here"
    repo.g("checkout", "-q", "was")
    repo.commit(f"{old}\nx = 1\n", "main1")
    repo.commit(f"{new}\nx = 1\n", "public1")
    repo.commit(f"{old}\nx = 1\ny = 2\n", "copy1")
    out, code = rc.run(["check", "--copy", "copy1", "--public", "public1", "--was", "main1"])
    assert code == 1 and out["refused"] == [{"check": "undone", "file": "a.py", "line": 1}]
    assert rc.run(["check", "--copy", "copy1", "--public", "main1", "--was", "main1"])[1] == 0
    assert rc.run(["check", "--copy", "copy1", "--public", "public1", "--was", "nowhere"])[1] == 2
    assert "HEAD" in rc.run(["check", "--copy", "copy1", "--public", "public1", "--was", "HEAD"])[0]["error"]
    (repo.secret / "allow.txt").write_text("undone a.py\n", encoding="utf-8")
    assert rc.run(["check", "--copy", "copy1", "--public", "public1", "--was", "main1"])[1] == 0, "let pass by the list"


def test_the_amounts_of_the_money_list_are_read_and_a_list_with_none_is_no_list(repo, tmp_path):
    (tmp_path / "bills.md").write_text("paid $731 once, call (161) 803-3988\n", encoding="utf-8")
    (repo.secret / "money.txt").write_text(f"{tmp_path.as_posix()}/bills.md\n", encoding="utf-8")
    assert rc.private(repo.secret)[3] == {"731"}
    assert rc.private(repo.secret)[1] == {"271828182"}, "that list is read for its amounts only"
    repo.g("checkout", "-q", "copy")
    repo.commit("# it cost $731\n", "paid")
    out, code = rc.run(["check", "--copy", "paid", "--public", "public", "--was", "was"])
    assert code == 1 and out["refused"] == [{"check": "amount", "file": "a.py", "line": 1}] and out["amounts_known"] == 1
    (tmp_path / "bills.md").write_text("paid nothing\n", encoding="utf-8")
    assert rc.run(["check", "--copy", "paid", "--public", "public", "--was", "was"])[1] == 2


def test_a_test_changed_on_the_copys_side_is_listed(repo):
    repo.g("checkout", "-q", "copy")
    repo.commit("# a fruit\nx = 5\n\n\n\n\ny = 2\n", "copy2", test="def test_a():\n    assert 2\n")
    out, code = rc.run(["check", "--copy", "copy2", "--main", "was", "--public", "public", "--was", "was"])
    assert (code, out["code_changed"], out["tests_changed"]) == (0, ["a.py"], ["tests/test_a.py"])


def test_a_real_value_of_the_owners_stops_the_release(repo, monkeypatch):
    """The scan of what this machine holds is part of the answer. Mutation: leave it out of `check`, and this goes red."""
    asked = []
    hit = {"check": "machine", "file": "a.py", "line": 1}
    monkeypatch.setattr(rc, "real_values", lambda new, copy: asked.append((sorted(new), copy)) or [hit])
    out, code = rc.run(["check", "--copy", "copy", "--public", "public", "--was", "was"])
    assert code == 1 and out["refused"] == [hit] and len(asked) == 1 and asked[0][1] == "copy"
    assert [f for f in asked[0][0] if not f.startswith("commit ")] == ["a.py"] and len(asked[0][0]) == 3    # (and its two messages)


@pytest.mark.parametrize("gone", ["words.txt", "documents.txt"])
def test_without_the_private_list_it_refuses_to_run(repo, gone):
    (repo.secret / gone).unlink()
    out, code = repo.build()
    assert code == 2 and "private list" in out["error"]


def test_documents_with_no_number_in_them_are_no_list(repo, tmp_path):
    (tmp_path / "doc.md").write_text("nothing\n", encoding="utf-8")
    out, code = repo.build()
    assert code == 2 and "number" in out["error"]


def test_a_name_git_does_not_know_is_an_error_not_a_clean_copy(repo):
    out, code = rc.run(["check", "--copy", "nowhere", "--public", "public", "--was", "was"])
    assert code == 2 and "error" in out


@pytest.mark.parametrize("name", ["HEAD", "HEAD~1", "head", "@"])
def test_head_is_refused_as_it_is_this_scripts_own_checkout(repo, name):
    out, code = rc.run(["check", "--copy", name, "--public", "public", "--was", "was"])
    assert code == 2 and "HEAD" in out["error"]


def test_no_ref_and_no_file_moves(repo):
    before = repo.g("for-each-ref"), repo.g("status", "--porcelain"), repo.g("rev-parse", "HEAD")
    repo.build()
    assert (repo.g("for-each-ref"), repo.g("status", "--porcelain"), repo.g("rev-parse", "HEAD")) == before


def test_a_file_whose_name_has_an_accent_or_a_space_is_read(repo):
    repo.g("checkout", "-q", "copy")
    (repo.root / "caf\u00e9.md").write_text("a quince\n", encoding="utf-8")
    (repo.root / "two words.md").write_text("one\na quince\n", encoding="utf-8")
    repo.commit("# a fruit\n", "named")
    out, code = rc.run(["check", "--copy", "named", "--public", "public", "--was", "was"])
    assert code == 1 and [(r["file"], r["line"]) for r in out["refused"]] == [("caf\u00e9.md", 1), ("two words.md", 2)]


@pytest.mark.parametrize("key, value", [("core.quotepath", "true"), ("diff.noprefix", "true"),
                                        ("diff.mnemonicPrefix", "true"), ("diff.renames", "copies"),
                                        ("diff.interHunkContext", "9")])
def test_a_machines_git_settings_never_change_what_is_read(repo, key, value):
    want = rc.run(["check", "--copy", "was", "--public", "public", "--was", "was"])
    repo.g("config", key, value)
    assert rc.run(["check", "--copy", "was", "--public", "public", "--was", "was"]) == want
    assert want[1] == 1


def test_a_long_file_rewritten_at_its_top_is_counted_the_way_it_was_read(repo):
    """With context, git takes a line a file repeats often, a blank one, for noise and does not pair it; without, it
    does. Its count and the lines read came apart, and a whole file was called unread."""
    rest = [x for i in range(20) for x in ("", f"entry {i}")] + [f"more {i}" for i in range(300)]
    repo.g("checkout", "-q", "copy")
    for tag, top in (("long", ["old 0", "", *(f"old {i}" for i in range(1, 7))]), ("long2", [""])):
        (repo.root / "LOG.md").write_text("\n".join([*top, *rest]) + "\n", encoding="utf-8")
        repo.commit(f"# a fruit\nx = '{tag}'\n", tag)
    default = rc.counted(repo.g("diff", "--numstat", "-z", "long", "long2"))
    read = rc.added(repo.g("diff", "-U0", "long", "long2"))
    assert default["LOG.md"] != len(read.get("LOG.md", [])), "git no longer counts them apart, so this proves nothing"
    out, code = rc.run(["check", "--copy", "long2", "--public", "long", "--was", "long"])
    assert code == 0 and out["new_lines"] == 2


def test_a_copy_that_adds_nothing_is_no_copy(repo):
    out, code = rc.run(["check", "--copy", "public", "--public", "public", "--was", "was"])
    assert code == 2 and "nothing was checked" in out["error"]


def test_a_file_it_did_not_read_stops_the_run(repo, monkeypatch):
    monkeypatch.setattr(rc, "added", lambda diff, real=rc.added: {k: v for k, v in real(diff).items() if k != "a.py"}
                        or {"other.py": [(1, "x")]})
    out, code = rc.run(["check", "--copy", "copy", "--public", "public", "--was", "was"])
    assert code == 2 and "a.py" in out["error"]


def test_what_it_never_reads_is_said_on_every_answer(repo):
    repo.g("checkout", "-q", "copy")
    (repo.root / "pic.png").write_bytes(b"\0\1quince")
    vendored = repo.root / rc.VENDOR / "lib.js"
    vendored.parent.mkdir(parents=True)
    vendored.write_text("quince\n", encoding="utf-8")
    repo.commit("# a fruit\n", "more")
    out, code = rc.run(["check", "--copy", "more", "--public", "public", "--was", "was"])
    assert code == 0 and out["files_changed"] == 3 and out["files"] == 2
    assert out["not_read"]["binaries"] == ["pic.png"] and out["not_read"]["vendored"] == 1
    assert out["messages"] == 3 and not any("commit message" in x for x in out["not_read"]["never"])
    out, code = rc.run(["check", "--copy", "more^{tree}", "--public", "public", "--was", "was"])
    assert code == 0 and out["messages"] == 0 and any("commit message" in x for x in out["not_read"]["never"])


@pytest.mark.parametrize("line,check", [
    ("Claude-Session: https://claude.ai/code/session_01AbC", "session"), ("a quince in the message", "word"),
])
def test_a_commit_message_of_the_copy_is_read(repo, line, check):
    """A message ships with its commit, one under the copy's last commit too."""
    repo.g("checkout", "-q", "copy")
    repo.g("commit", "-q", "--allow-empty", "-m", f"A subject\n\nA body.\n{line}")
    sha = repo.g("rev-parse", "HEAD")
    repo.commit("# a fruit\nx = 1\n", "after")
    out, code = rc.run(["check", "--copy", "after", "--public", "public", "--was", "was"])
    assert code == 1 and out["refused"] == [{"check": check, "file": f"commit {sha[:12]}", "line": 4}]


def test_a_session_link_in_a_file_is_refused(repo):
    repo.g("checkout", "-q", "copy")
    repo.commit("# see https://claude.ai/code/session_01AbC\n", "linked")
    out, code = rc.run(["check", "--copy", "linked", "--public", "public", "--was", "was"])
    assert code == 1 and out["refused"] == [{"check": "session", "file": "a.py", "line": 1}]


def test_a_file_the_copy_takes_away_is_no_one_s_to_read(repo):
    repo.g("checkout", "-q", "public")
    (repo.root / "quince.py").write_text("x = 1\n", encoding="utf-8")
    repo.commit("x = 1\n", "public2")
    out, code = rc.run(["check", "--copy", "copy", "--public", "public2", "--was", "was"])
    assert code == 0 and out["files_changed"] == 1
