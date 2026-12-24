"""scripts/public_scan.py, the pattern scan for text about to be published: each check refuses its made-up case and passes clean text, and a hit is named by place and
check, never by the text it matched, so the output can't publish it.

Every secret-shaped string here is put together at run time, so this file holds no hit of its own.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCAN = ROOT / "scripts" / "public_scan.py"


def scan(tmp_path, text: str, how: str = "--text") -> tuple[int, str]:
    f = tmp_path / "prose.md"
    f.write_text(text, encoding="utf-8")
    r = subprocess.run([sys.executable, str(SCAN), how, str(f)], capture_output=True, text=True, encoding="utf-8",
                       timeout=60)
    return r.returncode, r.stderr + r.stdout


CASES = {   # check: (a line holding it, the part a hit must never repeat)
    "email": ("seeds from gardener@pondside.io arrived", "gardener@pondside.io"),
    "path": ("it lives in C:\\Users\\gardener\\seeds", "Users\\gardener"),
    "host": ("reach it at kettle.pond.ts.net", "kettle.pond"),
    "ip": ("a kettle answers on 10.20.30.40 today", "10.20.30.40"),
    "key": ("token sk-ant-" + "a" * 40, "a" * 40),
    "session": ("see claude.ai/code/session_abc123", "abc123"),
    "vault": ("as the note [[Soup recipes]] says", "Soup recipes"),
    "who": ("vela ruled the soup too thin", "vela"),   # who-when: format
}


@pytest.mark.parametrize("check", sorted(CASES))
def test_each_check_refuses_its_case_and_names_it_by_place_and_check_only(tmp_path, check):
    line, secret = CASES[check]
    code, out = scan(tmp_path, "A first line.\n" + line + "\n")
    assert code == 1, out
    assert f"line 2: {check}" in out, out
    assert secret not in out, "the hit never repeats what it matched"


def test_clean_prose_passes(tmp_path):
    code, out = scan(tmp_path, "The server reads each turn on 127.0.0.1 and writes it to example.com's docs.\n"
                               "A build at 12:30 ran in 4.5 s.\n")
    assert code == 0, out


@pytest.mark.parametrize("line, bad", [
    ("allow 100.64.0.0/10 and 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16", False), ("the emulator's 10.0.2.2 included", False),
    ("Tailscale's 100.100.100.100 does", False), ("Chrome/130.0.0.0 Safari/537.36", False),
    ("allow 10.20.30.0/24", True), ("allow 192.168.0.0/24", True), ("at 10.0.2.2:8765", True), ("at 10.0.0.0", True),
    ("allow 100.64.0.0/80", True), ("allow 10.0.0.0/80", True),        # a block's start with another length is no known block
    ("Chrome/130.0.0.0 at 10.20.30.40", True), ("host/10.20.30.40", True),
])
def test_an_address_that_is_everybodys_passes_and_one_machines_does_not(tmp_path, line, bad):
    code, out = scan(tmp_path, line + "\n")
    assert code == int(bad) and ("line 1: ip" in out) is bad, out


def test_with_no_cast_a_time_or_an_act_alone_is_no_agent(tmp_path, monkeypatch):
    """A repository with no cast and no team list: `(?:)`, an empty name pattern, matched every time and act on every
    line. The team list comes from who_when_check.py here."""
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import public_scan
        monkeypatch.setattr(public_scan, "cast", lambda: [])
        monkeypatch.setattr(public_scan, "TEAM_ONLY", [])
        pats = public_scan.who_patterns(True)
        assert not any(p.search("measured at 12:30, and it ruled the queue") for p in pats)
        assert any(p.search("the team's rule") for p in pats)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_this_repository_names_its_agents_from_its_own_team_list():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import public_scan
        import who_when_check
        assert set(who_when_check.TEAM) <= set(public_scan.cast())
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_a_commit_message_with_a_session_trailer_is_refused(tmp_path):
    """Why the scan is a release step here and never this repository's own hook: its commits carry that trailer."""
    code, out = scan(tmp_path, "Subject\n\nBody.\n\nClaude-Session: x\n", how="--message")
    assert code == 1 and "session" in out, out


# ---- the six checks the cases above don't reach: each pinned, red first

def _scan_module():
    sys.path.insert(0, str(ROOT / "scripts"))
    import public_scan
    return public_scan


def test_profile_a_claude_code_profile_folder_by_its_own_name():
    ps = _scan_module()
    assert "profile" in ps.line_checks("its logs are under .claude-garden/projects")
    assert "profile" not in ps.line_checks("settings live in .claude/settings.json"), "the plain one is everyone's"


def test_prompt_a_recorded_prompt_in_a_message():
    ps = _scan_module()
    assert (3, "prompt") in ps.prose_hits("A subject\n\nPrompt: boil the rice\n")
    assert not [h for h in ps.prose_hits("A subject\n\nThe prompt was clear.\n") if h[1] == "prompt"]


def test_dated_his_words_with_a_date_or_a_time_on_any_line_of_a_file():
    ps = _scan_module()
    assert (1, "dated") in ps.file_hits("command_bridge/x.py", b'MSG = "(JJ 02-03: the rule)"\n')
    assert not [h for h in ps.file_hits("command_bridge/x.py", b'MSG = "(JJ: the rule)"\n') if h[1] == "dated"]


def _png(*chunks: bytes) -> bytes:
    import struct
    import zlib
    out = b"\x89PNG\r\n\x1a\n"
    for kind in (b"IHDR", *chunks, b"IEND"):
        body = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0) if kind == b"IHDR" else (b"Comment\x00made on a laptop"
                                                                                    if kind == b"tEXt" else b"")
        out += struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
    return out


def test_metadata_an_image_carrying_text_chunks_and_any_video():
    ps = _scan_module()
    assert (0, "metadata") in ps.file_hits("docs/shot.png", _png(b"tEXt"))
    assert not ps.file_hits("docs/shot.png", _png())
    assert (0, "metadata") in ps.file_hits("docs/demo.mp4", b"\x00\x00\x00\x18ftypmp42")


def test_fixture_a_real_sessions_record_by_its_name_or_its_lines():
    ps = _scan_module()
    assert ps.recorded("tests/fixtures/0b5c1e2a-1234-4cde-8f00-123456789abc.json", "{}")
    assert ps.recorded("tests/fixtures/t.jsonl", '{"sessionId": "s", "type": "user"}\n')
    assert ps.recorded("tests/fixtures/t.jsonl", '{"session_id": "s", "type": "user"}\n'), "this repository's own key"
    assert ps.recorded("tests/fixtures/t.jsonl", '{"lane": "magnus", "text": "hello"}\n')
    assert not ps.recorded("tests/fixtures/t.jsonl", '{"id": 1, "text": "made up"}\n')
    assert (0, "fixture") in ps.file_hits("tests/fixtures/t.jsonl", b'{"session_id": "s", "type": "user"}\n')
    assert not [h for h in ps.file_hits("tests/fixtures/t.jsonl", b'{"id": 1}\n') if h[1] == "fixture"]


def test_quote_his_real_words_as_a_tests_data_but_never_in_its_comments():
    ps = _scan_module()
    shipped = {"water the beans twice a week"}
    data = b'CASE = "water the beans twice"\n# he said "water the beans twice"\n'
    hits = ps.file_hits("tests/test_x.py", data, shipped=shipped)
    assert (1, "quote") in hits and (2, "quote") not in hits
    assert not [h for h in ps.file_hits("tests/test_x.py", b'CASE = "three spoons of sugar"\n', shipped=shipped)
                if h[1] == "quote"]


def _real_network() -> dict[str, set[str]]:
    """Values from the private list, which is never here. A checkout without one skips."""
    folder = os.environ.get("COMMAND_BRIDGE_RELEASE_DIR") or os.path.expanduser("~/.command-bridge-release")
    out: dict[str, set[str]] = {"address": set(), "phrase": set()}
    try:
        rows = (pathlib.Path(folder) / "home-network.txt").read_text(encoding="utf-8").splitlines()
    except OSError:
        pytest.skip("no private list on this machine")
    for kind, _, sha in (r.partition(" ") for r in rows if r.strip() and not r.startswith("#")):
        out[kind].add(sha.strip())
    assert out["address"] and out["phrase"], "the private list names nothing to look for"
    return out


def _sha(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()


def test_no_tracked_file_holds_his_real_home_network_values():
    """Every address in every tracked text file, and every three-word run, against the real values' hashes."""
    import re
    names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True).stdout.split("\0")
    real = _real_network()
    quad = re.compile(r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?![\d.])")
    found = []
    for name in (n for n in names if n):
        try:
            text = (ROOT / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if any(_sha(a) in real["address"] for a in quad.findall(text)):
            found.append(f"{name}: an address")
        words = re.findall(r"[a-z0-9]+", text.lower())
        if any(_sha(" ".join(words[i:i + 3])) in real["phrase"] for i in range(len(words) - 2)):
            found.append(f"{name}: a name")
    assert not found, found


def _left(ps, name: str, text: str) -> list[str]:
    return ps.scan_files([name], lambda n: text.encode(), ps.allowed())


def _unlisted(ps) -> str:
    """A home address that no row of the list clears."""
    listed = ps.ALLOW.read_text(encoding="utf-8").split()
    return next(a for a in (f"192.168.{n}.{n}" for n in range(1, 255)) if a not in listed)


def test_every_address_in_the_tests_is_a_made_up_one_on_the_list():
    """They must be private (RFC 1918: the home listener takes no other), so a documentation range can't stand in. The
    list itself is read too: it names them."""
    ps = _scan_module()
    names = [n for n in ps.git("ls-files", "-z", "tests", "android", "scripts").split("\0") if n]
    found = [f"{name}:{n}" for name in names if (ROOT / name).suffix in (".py", ".kt", ".kts", ".xml", ".json", ".txt")
             for n, line in enumerate((ROOT / name).read_text(encoding="utf-8").splitlines(), 1)
             if set(ps.addresses(line)) - ps.cleared_texts(name)]
    assert not found, found
    assert _left(ps, "scripts/public-scan-allow.txt", f"# not {_unlisted(ps)}\n") == ["scripts/public-scan-allow.txt:1: ip"]


@pytest.mark.parametrize("name", ["tests/test_home_network.py", "android/app/src/test/java/dev/commandbridge/companion/NetTest.kt"])
def test_a_new_address_in_a_file_that_holds_made_up_ones_is_refused(name):
    ps = _scan_module()
    known, new = "192.168.1.42", _unlisted(ps)
    assert _left(ps, name, f'A = "{known}"\n') == []
    assert _left(ps, name, f'A = "{known}"\nB = "{known}", "{new}"\n') == [f"{name}:2: ip"]
    assert _left(ps, "command_bridge/x.py", f'A = "{known}"\n') == ["command_bridge/x.py:1: ip"], "made up for the tests only"


def test_an_icon_sets_numbers_are_no_address_and_its_other_checks_stay():
    ps = _scan_module()
    name, home = "command_bridge/web/vendor/iconify-x-1/icons.json", "/home/gardener"
    assert _left(ps, name, '{"body": "M2.7.6.1 0"}\n') == []
    assert _left(ps, name, '{"body": "' + home + '"}\n') == [f"{name}:1: path"]
