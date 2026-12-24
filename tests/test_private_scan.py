"""scripts/private_scan.py: a commit's new lines against the owner's real values. Every value here is made up, the "real"
ones too: they are handed to the checks as if this machine held them."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import private_scan as ps  # noqa: E402
import release_copy as rc  # noqa: E402

SAID = "Put the green chairs by the door before lunch."
OLD = "203.0.113.77"
MAC, SIX = "02:00:5e:10:00:01", "2001:db8::a:b"
HAVE = ps.Real(words=["quince", "Plum Orchard"], addresses=frozenset({"203.0.113.9", MAC, SIX, "network 2d00:1:2:3::"}), names=frozenset({"plum-laptop", "wlx9z"}),
               hashes=frozenset({hashlib.sha256(OLD.encode()).hexdigest()}), said=frozenset(ps.runs(SAID)))
DIGEST = "ab" * 32


def found(*lines: str, name: str = "tests/test_x.py") -> list[tuple[int, str]]:
    return ps.hits(name, list(enumerate(lines, 1)), HAVE)


@pytest.mark.parametrize("line, check", [
    ('    ("At 5 p.m. Quince calls.", 1),', "word"),                    # a family name
    ('PRODUCT = "plum orchard"', "word"),                               # an employer's product
    ('IP = "203.0.113.9"', "machine"),                                  # this machine's address
    (f'IP = "{OLD}"', "machine"),                                       # one it had before
    ('MAC = "02-00-5E-10-00-01"', "machine"),                            # its adapter's number, either way it is written
    ('MAC = "02005e100001"', "machine"), ('MAC = "0200.5E10.0001"', "machine"),
    ('URL = "https://[2001:DB8:0:0::a:b]:8765"', "machine"),            # its IPv6, long or short
    ('IP = "2d00:1:2:3:aa::1/64"', "machine"),                          # another machine of the owner's home network
    ('LINK = link("wlx9z")', "machine"),                                # its adapter
    ('HOST = "Plum-Laptop"', "machine"),
    ('    t(1, "put the green chairs by the door", 0, 1, "2001-02-03T04:05:06"),', "spoken"),
    (f'ADDRESSES = {{"{DIGEST}"}}', "hash"),
    (f'ADDRESSES = {{"{DIGEST.upper()}"}}', "hash"),
])
def test_each_kind_of_real_value_is_refused(line, check):
    assert found("x = 1", line) == [(2, check)]


@pytest.mark.parametrize("line", [
    'IP = "203.0.113.10"', 'MAC = "02:00:5e:10:00:02"', 'IP = "2001:db8::a:c"', 'IP = "2d00:1:2:4::1"', 'EVERY = x[::2]', 'IP = "1203.0.113.9"', 'VERSION = "203.0.113.9.1"', 'LINK = "wlx9z2"',
    'SAID = "put the green chairs"', 'def test_put_the_green_chairs_by_the_door():', 'WORD = "quinces"', f'SHA = "{DIGEST}"', 'PAINT = "the address of the shop"',
])
def test_a_made_up_value_of_the_same_shape_passes(line):
    assert found(line) == []


def test_what_a_digest_is_of_is_read_a_few_lines_around_it():
    assert found("# the laptop's Wi-Fi and VPN values", "", f'A = ["{DIGEST}",', f'     "{DIGEST}"]') == [(3, "hash"), (4, "hash")]
    assert found("# the Wi-Fi", *[""] * ps.NEAR, f'A = "{DIGEST}"') == []


@pytest.mark.parametrize("lines", [
    ['    "put the green "', '    "chairs by the door",'],
    ["    'put the green ' +", "    'chairs by the door'"],
    ['    f"put the green "  \\', '    f"chairs by the door"'],
    ['    "so: "', '    "put the green chairs by the door"'],
])
def test_a_sentence_split_over_joined_strings_is_read_whole(lines):
    assert [c for _, c in found("A = (", *lines, ")")] == ["spoken"]


@pytest.mark.parametrize("name", ["web/x.js", "command_bridge/x.py", "android/X.kt"])
def test_joining_two_strings_loses_no_letter_of_the_second(name):
    """Outside tests/ it takes all seven words. The last one ends in a letter that can also stand before a quote."""
    lines = ['a = ("put the green " +', '     "chairs by the door")']
    assert [c for _, c in found(*lines, name=name)] == ["spoken"]


@pytest.mark.parametrize("quotes", ['"""', "'''"])
def test_a_sentence_split_over_the_lines_of_one_string_is_read_whole(quotes):
    lines = [f"A = {quotes}so he said: put the green", "  chairs by the door", f"and left{quotes}"]
    assert ps.hits("tests/test_x.py", list(enumerate(lines, 1)), HAVE) == [(1, "spoken")]
    assert ps.hits("tests/test_x.py", [(1, 'A = "put the green"'), (2, 'B = "chairs by the door"')], HAVE) == []
    doc = ["def f():", f"    {quotes}JJ: put the green", f"    chairs by the door{quotes}"]
    assert ps.hits("scripts/x.py", list(enumerate(doc, 1)), HAVE) == [], "a docstring may quote him"


@pytest.mark.parametrize("name, lines", [
    ("web/x.js", ["const a = `so: put the green", "  chairs by the door", "  and left`;"]),
    ("web/x.js", ["const r = /[`'\"]/, a = `${n ? `one` : ''} put the green", "chairs by the door`;"]),
    ("web/x.html", ["<p>it's `</p><script>", "// it's a `", "f(`put the green", "chairs by the door`)", "</script>"]),
    ("ops/x.yml", ["say: |", "  put the green", "  chairs by the door"]),
    ("ops/x.yaml", ["- say: >-   # folded", "    put the green", "", "    chairs by the door"]),
    ("ops/x.yml", ["say: put the green", "  chairs by the door"]),
    ("ops/x.yml", ['say: "put the green', '  chairs by the door"']),
    ("x.toml", ['say = """put the green', 'chairs by the door"""']),
    ("x.toml", ["say = \'\'\'", "put the green", "chairs by the door\'\'\'"]),
    ("android/X.kt", ['val s = """put the green', '    chairs by the door"""']),
    ("web/x.html", ["<p>so: put the green", "   chairs by the door</p>"]),
    ("web/x.html", ["<script>f('<p>')</script>", "<p>1 < 2, it's put the green", "", "chairs by the door"]),
    ("web/x.html", ['<a title="put the green', 'chairs by the door">x</a>']),
    ("web/x.tsx", ["const a = <p>put the green", "  chairs by the door</p>;"]),
    ("web/x.tsx", ['const a = <a title="put the green', '  chairs by the door">x</a>;']),
    ("web/x.jsx", ["<p>{n} put the green", "  chairs by the door {m}</p>"]),
    ("web/x.tsx", ["f(`put the green", "chairs by the door`)"]),
    ("web/x.mts", ["f(`put the green", "chairs by the door`)"]),
    ("web/x.js", ["f('put the green \\", "  chairs by the door')"]),
    ("web/x.js", ["const g = () => /`/, h = `put the green", "chairs by the door`"]),
    ("web/x.js", ["function f() { return /`/ }", "g(`put the green", "chairs by the door`)"]),
    ("x.cfg", ["say = put the green", "  chairs by the door"]),
    ("x.ini", ["[a]", "say =", "  put the green", "  chairs by the door"]),
])
def test_a_sentence_split_over_the_lines_of_one_string_is_read_whole_in_other_languages(name, lines):
    for whole in (None, "\n".join(lines)):
        assert [c for _, c in ps.hits(name, list(enumerate(lines, 1)), HAVE, whole=whole)] == ["spoken"], whole


@pytest.mark.parametrize("name, lines", [
    ("web/x.js", ["f(`put the green`);", "chairs(by.the.door);"]),
    ("web/x.js", ["put(the.green)  // `", "chairs(by.the.door)"]),
    ("web/x.js", ["const a = `${put(the, green,", "chairs, by, the, door)}`;"]),
    ("ops/x.yml", ["  a: put the green", "  chairs: by the door"]),
    ("ops/x.yml", ["- put the green", "- chairs by the door"]),
    ("ops/x.yml", ["a: |", "  put the green", "chairs: by the door"]),
    ("x.toml", ['a = "put the green"', 'chairs = "by the door"']),
    ("x.toml", ['a = """put the green"""', 'chairs = """by the door"""']),
    ("web/x.html", ["<td>put the green</td>", "<td>chairs by the door</td>"]),
    ("web/x.html", ["<p>put the green", "<!-- it said -->", "chairs by the door</p>"]),
    ("web/x.html", ["<style>put the green", "chairs by the door</style>"]),
    ("web/x.tsx", ["const f = (a) => put(the.green)", "chairs(by.the.door) < 3"]),
    ("web/x.tsx", ['<a title="put the green"', '   name="chairs by the door"/>']),
    ("web/x.tsx", ["<li>put the green</li>", "<li>chairs by the door</li>"]),
    ("web/x.js", ["return put / the / green  // `", "chairs(by.the.door)"]),
    ("x.cfg", ["a = put the green", "chairs = by the door"]),
    ("x.cfg", ["  a = put the green", "  chairs = by the door"]),
])
def test_two_values_one_under_the_other_are_no_sentence_in_other_languages(name, lines):
    assert ps.hits(name, list(enumerate(lines, 1)), HAVE, whole="\n".join(lines)) == []


@pytest.mark.parametrize("name", ["web/x.tsx", "web/x.jsx", "web/x.mts", "web/x.cts"])
def test_his_sentence_in_every_kind_of_javascript_file_is_refused_but_in_a_comment(name):
    assert [c for _, c in found(f'f("{SAID}")', name=name)] == ["spoken"]
    assert found(f"f()  // {SAID}", name=name) == []


def test_a_comment_in_a_config_file_may_quote_him():
    assert found(f"# {SAID}", name="ops/x.yml") == []


def test_every_source_that_is_not_here_is_named(tmp_path, monkeypatch):
    """A check that ran on half its sources and said nothing reads as a clean pass."""
    monkeypatch.setattr(ps, "turn_logs", lambda: [])
    monkeypatch.setattr(ps, "quoted_in", lambda globs: {"a b c d e"} if globs else set())
    assert len(ps.real(tmp_path / "none").missing) == 3, "no private list at all is one line, each log another"
    for name in ("words.txt", "quotes.txt", "home-network.txt"):
        (tmp_path / name).write_text("address 0\n", encoding="utf-8")
    assert [m.split(",")[0] for m in ps.real(tmp_path).missing] == ["spoken", "turn"], "his notes don't stand in for the logs"
    monkeypatch.setattr(ps, "turn_logs", lambda: [tmp_path])
    monkeypatch.setattr(ps, "said_in", lambda d: {"a b c d e"})
    assert [m.split(",")[0] for m in ps.real(tmp_path).missing] == ["turn"], "a turn log with no timing log beside it"
    monkeypatch.setattr(ps, "measured_in", lambda d: (set(), {("33.66", "88.3")}))
    assert ps.real(tmp_path).missing == ()
    for check, name in (("word", "words.txt"), ("spoken", "quotes.txt"), ("machine", "home-network.txt")):
        (tmp_path / name).unlink()
        assert any(m.startswith(check) for m in ps.real(tmp_path).missing), check


def test_two_strings_that_are_not_joined_are_no_sentence():
    assert found("A = (", '    "put the green",', '    "chairs by the door",', ")") == []
    assert ps.hits("tests/test_x.py", [(1, 'A = ("put the green "'), (3, '     "chairs by the door")')], HAVE) == []


@pytest.mark.parametrize("name", ["scripts/x.py", "command_bridge/x.py", "web/x.js", "corrections.json", "hotwords.txt",
                                  "ops/x.yml", "x.toml"])
def test_his_sentence_as_data_is_refused_outside_tests_too(name):
    assert found(f'A = "{SAID}"', name=name) == [(1, "spoken")]


def test_outside_tests_five_words_shared_by_chance_are_no_sentence_of_his():
    six, seven = "put the green chairs by the", "put the green chairs by the door"
    assert found(f'A = "{six}"') == [(1, "spoken")] and found(f'A = "{six}"', name="scripts/x.py") == []
    assert found(f'A = "{seven}"', name="scripts/x.py") == [(1, "spoken")]


def test_outside_tests_a_string_that_names_him_first_may_quote_him():
    assert found('N = ("the rule (JJ: "', f'     "{SAID}")', name="command_bridge/cli.py") == []
    assert found("# JJ", *["x = 1"] * ps.CREDIT, f'A = "{SAID}"', name="command_bridge/cli.py") == [(5, "spoken")]
    assert found("# JJ", f'A = "{SAID}"') == [(2, "spoken")], "a test's data is never a quote"


def test_a_comment_may_quote_him_and_so_may_a_document():
    assert found(f'# he said "{SAID}"') == [] and found(f'NOTE = "{SAID}"', name="specs/1.md") == []


def test_a_vendored_file_is_read_for_private_words_only():
    name = rc.VENDOR + "x-1.0/lib.js"
    lines = [(1, f'a = "{SAID}"; b = "203.0.113.9"'), (2, 'c = "plum pie"'), (3, 'd = "plum-orchard"'), (4, 'e = "a Quince"')]
    assert ps.hits(name, lines, HAVE) == [(3, "word"), (4, "word")]
    assert ps.hits(name, lines, HAVE, skip=("word",)) == []
    assert ps.hits(name, lines, HAVE._replace(allow=frozenset({("word", name)}))) == []


def test_the_private_folder_lets_one_check_pass_in_one_file():
    have = HAVE._replace(allow=frozenset({("word", "tests/test_x.py")}))
    line = [(1, 'A = "quince 203.0.113.9"')]
    assert ps.hits("tests/test_x.py", line, have) == [(1, "machine")]
    assert ps.hits("tests/test_y.py", line, have) == [(1, "machine"), (1, "word")]


def test_this_machines_own_address_is_known(monkeypatch):
    out = json.dumps([{"ifname": "lo", "address": "00:00:00:00:00:00", "addr_info": [{"local": "127.0.0.1"}, {"local": "::1"}]},
                      {"ifname": "wlx9z", "address": MAC, "addr_info": [{"local": "203.0.113.9"}, {"local": "2d00:1:2:3::9"}]},
                      {"ifname": "docker0", "addr_info": []}])
    monkeypatch.setattr(ps.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    monkeypatch.setattr(ps.socket, "gethostname", lambda: "Plum-Laptop")
    assert ps.this_machine() == ({"203.0.113.9", MAC, "2d00:1:2:3::9", "network 2d00:1:2:3::"}, {"wlx9z", "plum-laptop"})


def test_without_the_ip_command_the_system_is_asked(monkeypatch):
    monkeypatch.setattr(ps.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(ps.socket, "getaddrinfo", lambda *a: [(0, 0, 0, "", ("203.0.113.9", 0)), (0, 0, 0, "", ("fe80::9%3", 0))])
    monkeypatch.setattr(ps.uuid, "getnode", lambda: 0x02005E100001)
    assert ps.this_machine()[0] == {"203.0.113.9", "fe80::9", MAC}
    monkeypatch.setattr(ps.uuid, "getnode", lambda: 0x01005E100001)      # a random number, as the system says
    assert ps.this_machine()[0] == {"203.0.113.9", "fe80::9"}


# ---- a turn of his used as test data --------------------------------------------------------------------------------

@pytest.fixture
def his_turn(tmp_path):
    """Made-up logs: a turn of 20 s logged at 03:04:05, its reading in at 03:04:06, and an agent's clip."""
    wall = "2001-02-03T03:04:0"
    (tmp_path / "main.jsonl").write_text(json.dumps(
        {"id": 1, "text": SAID, "t_start": 10.0, "t_end": 30.0, "wall": f"{wall}5-05:00"}) + "\n[1]\n{cut\n", encoding="utf-8")
    rows = [{"stage": "final_read", "wall": f"{wall}6-05:00", "audio_s": 88.264, "waited_s": 33.66, "mono": 55.55},
            {"stage": "final_read", "audio_s": 16.5, "waited_s": 33.66},
            {"stage": "voice_scored", "wall": f"{wall}7.2-05:00", "audio_s": 14.2, "similarity": 0.5, "voice_needed": 0.62},
            {"stage": "synthesized", "wall": f"{wall}8.2-05:00", "audio_s": 11.85, "start_s": 2.46}, {"stage": "x", "wall": "soon"}]
    (tmp_path / "main.timing.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    (tmp_path / "main.commands.jsonl").write_text(json.dumps({"t_start": 0, "wall": f"{wall}9-05:00"}) + "\n", encoding="utf-8")
    times, pairs = ps.measured_in(tmp_path)
    return HAVE._replace(times=frozenset(times), pairs=frozenset(pairs))


@pytest.mark.parametrize("line", [
    'W = "2026-01-07T03:04:05-05:00"',                                  # its time under another date
    'W = "2026-01-07T03:04:06.5-05:00"', "# heard at 03:04:06",         # when its reading came, in a comment too
    "`03:03:45 for 20s`",                                               # when he began
    "read(audio_s=88.3, waited_s=33.66)", "| 33.66 | 88.264 |",             # its length, rounded or whole, beside its wait
])
@pytest.mark.parametrize("name", ["tests/test_x.py", "specs/1.md"])
def test_a_turn_of_his_is_refused_whatever_date_it_is_given(his_turn, line, name):
    assert ps.hits(name, [(1, line)], his_turn) == [(1, "turn")]


@pytest.mark.parametrize("line", [
    'W = "2026-01-07T10:00:00-05:00"', "03:04:09", "03:04:07", "13:04:05:01", "03:04",      # no time of a turn of his
    "read(audio_s=88.3, waited_s=44.4)", "audio_s=88.3", "waited_s=33.66", "33.66, 55.55",        # no two that were together
    "14.2 at 0.5", "14.20 at 0.50",                                                           # neither is exact
    "11.85 after 2.46", "v33.66.1 88.3",                                                       # an agent's clip; a version
    "14.2 needs 0.62", "10:00:16.5 33.66",                                                   # a setting; a clock's seconds
])
def test_a_made_up_turn_passes(his_turn, line):
    assert ps.hits("tests/test_x.py", [(1, line)], his_turn) == []


def test_a_time_on_the_minute_is_never_his():
    assert ps.hits("tests/test_x.py", [(1, "10:00:00")], HAVE._replace(times=frozenset({"10:00:00"}))) == []


def test_a_time_his_notes_quote_him_at_is_his_too(tmp_path):
    (tmp_path / "n.md").write_text('He said, 03:04:05: *"Paint it."*\nBuilt, 03:04:06: "done".\n', encoding="utf-8")
    assert ps.times_quoted_in([f"{tmp_path.as_posix()}/*.md"]) == {"03:04:05"}


# ---- the whole command, on a repository, a private folder and a turn log of its own ----------------------------------

@pytest.fixture
def repo(tmp_path, monkeypatch):
    root, secret, logs = tmp_path / "repo", tmp_path / "private", tmp_path / "sessions"
    for d in (root / "tests", secret, logs):
        d.mkdir(parents=True)
    (secret / "words.txt").write_text("quince\n", encoding="utf-8")
    (logs / "main.jsonl").write_text(json.dumps({"id": 1, "text": SAID, "t_start": 0}) + "\n{cut\n", encoding="utf-8")
    (logs / "main.timing.jsonl").write_text(json.dumps({"text": "never a turn of his at all", "t_start": 0}) + "\n", encoding="utf-8")
    monkeypatch.setattr(rc, "REPO", root)
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(logs))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setattr(ps, "this_machine", lambda: ({"203.0.113.9"}, set()))
    monkeypatch.setenv("COMMAND_BRIDGE_RELEASE_DIR", str(secret))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "none"))
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)

    def g(*a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=root, check=True, capture_output=True)

    def write(text):
        (root / "tests" / "test_a.py").write_text(text, encoding="utf-8")
        g("add", "-A")
    g("init", "-q")
    write('A = "a quince"\n')
    g("commit", "-qm", "one")
    return type("Repo", (), {"g": staticmethod(g), "write": staticmethod(write), "secret": secret, "logs": logs})


def test_only_the_lines_a_commit_adds_are_read_and_never_shown(repo, capsys):
    repo.write('A = "a quince"\nB = 1\n')
    assert ps.main(["--staged"]) == 0
    repo.write(f'A = "a quince"\nB = "Quince"\nC = "203.0.113.9"\nD = "{SAID}"\nE = "never a turn of his at all"\n')
    assert ps.main(["--staged"]) == 1
    err = capsys.readouterr().err
    refused = [x.split(": ")[1] for x in err.splitlines() if x.startswith("tests/")]
    assert refused == ["word", "machine", "spoken"] and "3 line(s)" in err
    assert "quince" not in err.lower() and "chairs" not in err and "203.0" not in err
    repo.g("commit", "-qm", "two")
    assert ps.main(["--staged"]) == 0 and ps.main(["--against", "HEAD~1"]) == 1


def test_a_source_that_is_not_here_is_said_not_passed_over(repo, capsys):
    (repo.secret / "words.txt").unlink()
    (repo.logs / "main.jsonl").unlink()
    repo.write('A = "a quince"\nB = "203.0.113.9"\n')
    assert ps.main(["--staged"]) == 1
    err = capsys.readouterr().err
    assert "not checked: word" in err and "not checked: spoken" in err and "test_a.py:2: machine" in err


def test_from_a_worktree_the_installed_servers_log_is_read(repo, monkeypatch, tmp_path):
    installed = tmp_path / "share" / "command-bridge" / "sessions"
    installed.mkdir(parents=True)
    (repo.logs / "main.jsonl").rename(installed / "main.jsonl")
    monkeypatch.delenv("COMMAND_BRIDGE_DIR")
    repo.write(f'A = "a quince"\nB = "{SAID}"\n')
    assert ps.main(["--staged"]) == 1


def test_a_line_added_to_a_docstring_is_no_test_data(repo):
    repo.write('"""One.\n\nTwo."""\nA = 1\n')
    repo.g("commit", "-qm", "doc")
    repo.write(f'"""One.\n\nHe said: {SAID}\nTwo."""\nA = 1\n')
    assert ps.main(["--staged"]) == 0


def test_what_the_owners_notes_quote_is_his_too(repo, tmp_path):
    (tmp_path / "note.md").write_text('He asked, 03:04:05: *"Paint the back wall blue on Sunday"* and ran "make the red door open now".\n', encoding="utf-8")
    (repo.secret / "quotes.txt").write_text(f"{tmp_path.as_posix()}/*.md\n", encoding="utf-8")
    repo.write('A = "a quince"\nB = "paint the back wall blue"\n')
    assert ps.main(["--staged"]) == 1
    repo.write('A = "a quince"\nB = "2026-01-07T03:04:05"\n')
    assert ps.main(["--staged"]) == 1, "and so is when they say he said it"
    repo.write('A = "a quince"\nB = "he asked paint the back"\nC = "make the red door open"\n')
    assert ps.main(["--staged"]) == 0, "only what the notes mark as his words is his"


def test_a_revision_git_does_not_know_is_no_clean_answer(repo):
    assert ps.main(["--against", "nowhere"]) == 2


def test_the_commit_hook_runs_it():
    hook = (Path(__file__).resolve().parents[1] / ".githooks" / "pre-commit").read_text(encoding="utf-8")
    assert "private_scan.py --staged || exit 1" in hook


def test_the_release_check_refuses_the_same_values(monkeypatch):
    monkeypatch.setattr(ps, "real", lambda *a: HAVE)
    got = rc.real_values({"scripts/public_scan.py": [(4, 'A = "quince 203.0.113.9"')]}, "HEAD")
    assert got == [{"check": "machine", "file": "scripts/public_scan.py", "line": 4}], "`word` is release_copy's own check"
