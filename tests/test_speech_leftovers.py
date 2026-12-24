"""scripts/speech_leftovers.py: what the normaliser still leaves for the engine, ranked from what agents said.

A made-up command log only: no model, no server, nothing of his.
"""
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("speech_leftovers", os.path.join(ROOT, "scripts", "speech_leftovers.py"))
assert _spec and _spec.loader
sl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sl)


def _log(folder, rows):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "main.commands.jsonl").write_text(
        "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _say(*argv):
    """A say as the command log records it: argv as the repr of a list."""
    return {"verb": "say", "lane": "x", "argv": repr(["say", *argv])}


# ---------------------------------------------------------------------------------------- say_text

def test_the_spoken_text_is_the_positional_not_a_flag_or_its_value():
    long_lane = "a-lane-name-longer-than-the-text"
    assert sl.say_text(repr(["say", "--lane", long_lane, "--now", "Hi."])) == "Hi."
    for flag in ("--answers", "--replaces", "--wait-max", "--show", "--seen", "--voice", "--session"):
        assert sl.say_text(repr(["say", flag, "a-value-longer-than-the-text", "Hi."])) == "Hi.", flag


def test_a_stdin_say_has_no_text_in_the_log():
    assert sl.say_text(repr(["say", "--lane", "x", "-"])) is None


def test_a_log_line_that_is_not_a_list_has_no_text():
    assert sl.say_text("not a list") is None
    assert sl.say_text(["say"]) is None


# ------------------------------------------------------------------------------------------- clips

def test_clips_are_every_distinct_say_across_the_logs(tmp_path):
    _log(tmp_path, [_say("--lane", "x", "One."), _say("--lane", "y", "One."), _say("Two."),
                    {"verb": "watch", "argv": repr(["watch", "Three."])}, "{not json"])
    assert sl.clips(str(tmp_path)) == ["One.", "Two."]


def test_a_folder_with_no_command_log_is_refused_not_read_as_clean(tmp_path):
    with pytest.raises(SystemExit, match="no \\*.commands.jsonl"):
        sl.clips(str(tmp_path))


# -------------------------------------------------------------------------------------------- scan

@pytest.mark.parametrize("cls,hit,clean", [
    ("slash", "Look under spoons/forks first.", "Read and write now."),
    ("underscore", "Set CODEX_HOME first.", "Set the home first."),
    ("unit", "It runs at 4K now.", "It runs at four thousand now."),
    ("letters+digits", "Where F2 landed.", "Where it landed."),
    ("ampersand", "Read the T&C first.", "Read the terms first."),
    ("plus", "Proved in TLA+ already.", "Proved already."),
    ("at", "Write to garden@pond today.", "Write to them today."),
    ("abbreviation", "Row from the Q.T. dock.", "Row from the dock."),
])
def test_each_class_finds_its_shape_and_not_plain_words(cls, hit, clean):
    rows = {r["class"]: r for r in sl.scan([hit, clean], 3)}
    assert rows[cls]["clips"] == 1, rows[cls]
    assert len(rows[cls]["examples"]) == 1


def test_a_unit_letter_followed_by_a_hyphen_is_an_acronym_not_a_unit():
    rows = {r["class"]: r for r in sl.scan(["Some 40 K-L-M jars."], 3)}
    assert rows["unit"]["clips"] == 0


def test_a_point_mark_is_never_counted_because_say_never_speaks_it():
    rows = {r["class"]: r for r in sl.scan(["Look here [point:A1] and [point:#p2] there."], 3)}
    assert rows["letters+digits"]["clips"] == 0 and rows["hash"]["clips"] == 0


def test_the_scan_reads_the_normalised_text():
    """A term the branch already rewrites is not a leftover: 250 ms is said as milliseconds."""
    rows = {r["class"]: r for r in sl.scan(["It took 250ms."], 3)}
    assert rows["letters+digits"]["clips"] == 0


# ------------------------------------------------------------------------------------- the note and main

def test_the_note_never_lands_outside_the_sessions_folder(tmp_path):
    _log(tmp_path / "sessions", [_say("Hi.")])
    with pytest.raises(SystemExit, match="outside"):
        sl.main(["--sessions", str(tmp_path / "sessions"), "--out", str(tmp_path / "elsewhere.md")])
    assert not (tmp_path / "elsewhere.md").exists()


def test_main_writes_the_ranked_note_inside_the_sessions_folder(tmp_path, capsys):
    sessions = tmp_path / "sessions"
    _log(sessions, [_say("Moved to a/b now."), _say("Plain words.")])
    out = sessions / "note.md"
    assert sl.main(["--sessions", str(sessions), "--out", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["clips"] == 2
    assert "## slash: 1 clips" in out.read_text(encoding="utf-8")


def test_the_default_sessions_folder_is_the_live_checkouts():
    """From a worktree, git's common directory leads to the main checkout, whose sessions folder holds his clips."""
    got = sl.live_sessions()
    assert os.path.basename(got) == "sessions"
    assert os.path.isdir(os.path.join(os.path.dirname(got), ".git")), "the main checkout, not a worktree's parent"
