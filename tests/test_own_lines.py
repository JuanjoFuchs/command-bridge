"""The idle alert's "uncommitted" counts a dirty file only while it still holds lines the worker itself wrote.

A shared note a worker edited and committed, then dirtied by others, read as that worker's uncommitted work: a worker
editing shared project notes showed 4 "uncommitted" with none of its own lines left. Run on a scratch git repo and a
made-up session log; nothing here reads a real log.
"""
import json
import subprocess

import pytest

from command_bridge import alerts, own_lines

CTX = "a context line that was already in the note"


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    note = root / "shared note.md"
    note.write_text(f"# Shared\n{CTX}\nthe old ending of the note\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    own_lines._CACHE.clear()
    own_lines._ADDED.clear()
    return root, note, tmp_path / "session.jsonl"


def _log(path, *calls):
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "user", "message": {"content": "no tool here"}}) + "\n")
        for name, inp in calls:
            fh.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}) + "\n")


def _edit_ending(note, log, new="the worker's own new ending, long enough"):
    """The worker's Edit, carrying a context line in both texts as an Edit usually does."""
    note.write_text(note.read_text(encoding="utf-8").replace("the old ending of the note", new), encoding="utf-8")
    _log(log, ("Edit", {"file_path": str(note), "old_string": f"{CTX}\nthe old ending of the note",
                        "new_string": f"{CTX}\n{new}"}))


def _act(*paths):
    return {"files": {str(p): {"edit": 1, "in_repo": True, "dirty": True} for p in paths}}


def _count(act, log):
    own_lines._CACHE.clear()
    return alerts.uncommitted(own_lines.mark("w", act, str(log)))


def test_its_own_uncommitted_line_counts(repo):
    _, note, log = repo
    _edit_ending(note, log)
    assert _count(_act(note), log) == 1


def test_a_shared_note_dirty_with_only_others_lines_does_not_count(repo):
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")              # its line, committed
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    assert _count(_act(note), log) == 0


def test_the_context_lines_of_an_edit_are_not_its_own(repo):
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")
    with open(note, "a", encoding="utf-8") as fh:
        fh.write(f"{CTX}\n")                                      # someone else repeats the context line lower down
    assert _count(_act(note), log) == 0


def test_a_missing_log_falls_back_to_dirty(repo):
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    assert _count(_act(note), log.with_name("gone.jsonl")) == 1
    assert own_lines.mark("w", _act(note), None) == _act(note)


def test_work_done_between_two_idle_episodes_on_the_same_dirty_note_counts(repo):
    """The reviewer's case: idle on a shared note dirty with others' lines (0), back to work on that note, a new line
    left uncommitted, idle again: the dirty set is the same, and the count must be 1, not the cached 0."""
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    own_lines._CACHE.clear()
    assert alerts.uncommitted(own_lines.mark("w", _act(note), str(log))) == 0
    text = note.read_text(encoding="utf-8")
    note.write_text(text + "a second line of the worker's, not committed\n", encoding="utf-8")
    _log(log, ("Edit", {"file_path": str(note), "old_string": "another agent's addition to the shared note",
                        "new_string": "another agent's addition to the shared note\n"
                                      "a second line of the worker's, not committed"}))
    assert alerts.uncommitted(own_lines.mark("w", _act(note), str(log))) == 1


def test_a_log_unreadable_once_is_read_when_it_can_be(repo):
    """A failed read is not remembered as "no lines of its own": the next tick tries the log again."""
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    later = log.with_name("later.jsonl")
    own_lines._CACHE.clear()
    assert alerts.uncommitted(own_lines.mark("w", _act(note), str(later))) == 1
    later.write_bytes(log.read_bytes())
    assert alerts.uncommitted(own_lines.mark("w", _act(note), str(later))) == 0


def test_a_file_whose_lines_were_all_short_falls_back_to_dirty(repo):
    root, note, log = repo
    _log(log, ("Edit", {"file_path": str(note), "old_string": "x", "new_string": "}\n---\n"}))
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    assert _count(_act(note), log) == 1


def test_a_new_file_it_wrote_counts_whole(repo):
    root, _, log = repo
    new = root / "new note.md"
    body = "# New\na line the worker wrote into a new file\n"
    new.write_text(body, encoding="utf-8")
    _log(log, ("Write", {"file_path": str(new), "content": body}))
    assert _count(_act(new), log) == 1


def test_the_log_is_read_once_while_the_dirty_set_holds(repo, monkeypatch):
    _, note, log = repo
    _edit_ending(note, log)
    reads = []
    real = own_lines.hashes_from_log
    monkeypatch.setattr(own_lines, "hashes_from_log", lambda *a: reads.append(1) or real(*a))
    own_lines._CACHE.clear()
    for _ in range(3):
        own_lines.mark("w", _act(note), str(log))
    assert len(reads) == 1


@pytest.mark.parametrize("activity, marked", [("idle", True), ("working", False)])
def test_the_server_marks_an_idle_workers_files_from_its_own_registered_log(repo, monkeypatch, activity, marked):
    import json as _json

    from command_bridge import agent_state, fleet, server
    root, note, log = repo
    _edit_ending(note, log)
    _git(root, "commit", "-qam", "the worker's edit")
    with open(note, "a", encoding="utf-8") as fh:
        fh.write("another agent's addition to the shared note\n")
    doc = {"t": 1e12, "agents": [{"lane": "zeta", "up": True, "activity": activity, "since": 1, "jobs": []}]}
    p = root.parent / "agents.json"
    p.write_text(_json.dumps(doc), encoding="utf-8")
    monkeypatch.setattr(agent_state, "path", lambda: p)
    monkeypatch.setattr(agent_state, "read", lambda file=None, now=None: {"doc": doc})
    monkeypatch.setattr(fleet, "lane_progress_judged", lambda lanes, registry=None: {
        "zeta": {"at": 7.0, "log": str(log), "pane": "", "session": "z", "registered_at": "r", "registrations": 1}})
    monkeypatch.setattr(fleet, "herdr_panes", lambda: {})
    monkeypatch.setattr(server, "_fleet_activity", lambda session=None, period_s=0.0: {"lanes": {"zeta": _act(note)}})
    monkeypatch.setattr(server, "_resume_points", lambda workers, session: {})
    own_lines._CACHE.clear()
    own_lines._CACHE["zeta"] = (("an earlier idle episode",), {})
    row = server._liaison_alert_inputs(["zeta"], ["zeta"], now=8.0)["zeta"]
    f = row["activity"]["files"][str(note)]
    assert ("own_dirty" in f) is marked
    assert alerts.uncommitted(row["activity"]) == (0 if marked else 1)
    assert ("zeta" in own_lines._CACHE) is marked, "a worker back at work keeps no cached lines"


def test_only_hashes_are_held_never_the_text(repo):
    _, note, log = repo
    _edit_ending(note, log)
    own_lines._CACHE.clear()
    own_lines.mark("w", _act(note), str(log))
    held = repr(own_lines._CACHE)
    assert "own new ending" not in held and CTX not in held
