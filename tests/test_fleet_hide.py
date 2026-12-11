"""Spec 045: hide repo boxes from the fleet view on request.

JJ, voice, before a public demo: "just a way to ask you to clean the ribbon, say which
boxes to remove. Just that." The liaison hides named repos through the CLI; the server drops them
from the page's fleet payload; the list persists in the session dir.
"""
import json
import os

from command_bridge import cli, fleet, server
from tests.gatherer_path import use_board
from tests.test_cli_surface import run as _run_cli


def run(argv, capsys) -> tuple[int, dict, str]:
    code, out, err = _run_cli(argv, capsys)
    assert isinstance(out, dict), err                             # every fleet result is a JSON object
    return code, out, err


def _board():
    def f(repo, in_repo=True):
        return {"read": 1, "edit": 0, "write": 0, "t": 1.0, "repo": repo, "in_repo": in_repo,
                "dirty": False}
    return {"server_epoch": 1.0, "window_hours": 24, "lanes": [
        {"lane": "magnus", "pane": "p1", "harness": "claude-code", "registered": True,
         "activity": {"last_activity_epoch": 10.0, "files": {
             "D:/w/acme-billing/a.py": f("acme-billing"),
             "D:/w/command-bridge/b.py": f("command-bridge"),
             "C:/tmp/x.txt": f(None, in_repo=False)}}},
        {"lane": "rigel", "pane": "p2", "harness": "claude-code", "registered": True,
         "activity": {"last_activity_epoch": 9.0, "files": {
             "D:/w/acme-billing/c.py": f("acme-billing"),
             "D:/w/notes/d.md": f("notes")}}},
    ]}


def _fake_board(monkeypatch, source="fleet"):
    """The board as given, or (TNI spec 005 AC7) made from it by the gatherer path."""
    use_board(monkeypatch, _board(), source)


def test_hide_list_unhide_round_trip_persists(tmp_sessions, monkeypatch, capsys, board_source):
    _fake_board(monkeypatch, board_source)
    code, out, _ = run(["fleet", "hide", "ACME-billing", "notes"], capsys)
    assert code == 0
    assert out["added"] == ["acme-billing", "notes"]     # the box's spelling, not the typed one
    assert "unknown" not in out

    # on disk, beside the session state, so a reload or a restart keeps it
    path = os.path.join(tmp_sessions, ".agent-fleet", "hidden.json")
    assert json.load(open(path, encoding="utf-8"))["repos"] == ["acme-billing", "notes"]

    code, out, _ = run(["fleet", "hidden"], capsys)
    assert code == 0 and out["hidden"] == ["acme-billing", "notes"]

    code, out, _ = run(["fleet", "hide", "acme-billing"], capsys)   # a repeat is a no-op
    assert code == 0 and out["added"] == [] and out["hidden"] == ["acme-billing", "notes"]

    code, out, _ = run(["fleet", "unhide", "Notes", "nope"], capsys)
    assert code == 0
    assert out["removed"] == ["notes"] and out["hidden"] == ["acme-billing"]
    assert out["not_hidden"] == ["nope"]

    code, out, _ = run(["fleet", "unhide", "--all"], capsys)
    assert code == 0 and out["hidden"] == [] and out["removed"] == ["acme-billing"]
    assert fleet.load_hidden() == []


def test_unknown_names_are_reported_and_never_stored(tmp_sessions, monkeypatch, capsys, board_source):
    _fake_board(monkeypatch, board_source)
    code, out, _ = run(["fleet", "hide", "command-bridge", "acme billing"], capsys)
    assert code == 0                                              # partial: one real box hidden
    assert out["added"] == ["command-bridge"] and out["unknown"] == ["acme billing"]
    assert "acme-billing" in out["known"]
    assert fleet.load_hidden() == ["command-bridge"]

    code, out, _ = run(["fleet", "hide", "north-oregon"], capsys)  # nothing matched: a failure
    assert code == 2
    assert out["code"] == "unknown_repo" and out["error"] and "fleet hide" in out["remedy"]
    assert fleet.load_hidden() == ["command-bridge"]


def test_unhide_with_no_names_and_no_all_is_bad_input(tmp_sessions, capsys):
    code, out, _ = run(["fleet", "unhide"], capsys)
    assert code == 2 and out["code"] == "invalid_input" and "--all" in out["remedy"]


def test_bare_fleet_still_reports_every_repo(tmp_sessions, monkeypatch, capsys, board_source):
    _fake_board(monkeypatch, board_source)
    fleet.hide_repos(["acme-billing"], fleet.known_repos(_board()))
    # The gatherer's totals are its 24 h and nothing else: it refuses `--hours 3` (TNI spec 005 stage 2, named in
    # test_fleet_from_gatherer.test_another_window_is_refused_never_relabelled), so it is asked for its own window.
    code, out, _ = run(["fleet", "--hours", "3" if board_source == "fleet" else "24"], capsys)
    assert code == 0 and out["hidden"] == ["acme-billing"]
    assert "D:/w/acme-billing/a.py" in out["lanes"][0]["activity"]["files"]


def test_the_page_payload_drops_hidden_repos_case_insensitively(tmp_sessions, monkeypatch, board_source):
    _fake_board(monkeypatch, board_source)
    monkeypatch.setattr(server, "_canvas_frame_lanes", lambda session=None: set())
    before = server._fleet_activity()["lanes"]
    assert "D:/w/acme-billing/c.py" in before["rigel"]["files"]

    fleet.hide_repos(["Acme-Billing"], fleet.known_repos(_board()))
    lanes = server._fleet_activity()["lanes"]               # re-read from disk: no restart
    assert set(lanes["magnus"]["files"]) == {"D:/w/command-bridge/b.py", "C:/tmp/x.txt"}
    assert set(lanes["rigel"]["files"]) == {"D:/w/notes/d.md"}
    assert lanes["rigel"]["files_touched"] == 1

    # the filter itself compares case-insensitively, whatever spelling was stored
    assert fleet.filter_hidden(before, ["NOTES"])["rigel"]["files"] == {
        "D:/w/acme-billing/c.py": before["rigel"]["files"]["D:/w/acme-billing/c.py"]}

    fleet.unhide_repos([], everything=True)
    assert "D:/w/acme-billing/c.py" in server._fleet_activity()["lanes"]["rigel"]["files"]


def test_a_corrupt_hidden_file_hides_nothing(tmp_sessions):
    os.makedirs(os.path.dirname(fleet.hidden_path()), exist_ok=True)
    with open(fleet.hidden_path(), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    assert fleet.load_hidden() == []


def test_describe_lists_the_new_verbs():
    args = cli.DESCRIBE["commands"]["fleet"]["args"]
    for verb in ("hide", "unhide", "hidden"):
        assert verb in args
