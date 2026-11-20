"""`lane add`'s `next` starts the new lane's first watch at the head of the log, never `--since -1`.

mizar, via vela 2026-11-13 20:43: `--since -1` on a RE-ADDED name replays every turn the old lane ever had
(magnus has 11,582). A new agent owes nothing from before its lane existed, so its first watch starts at
`last_turn_id` as it is at the moment of the add, on the lane just added (the reply's `lane` is the LIVE one).
"""
import argparse

import pytest

from command_bridge import cli, store


def _add(monkeypatch, name="rigel"):
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: {"lane": "magnus",
                                                                       "lanes": ["magnus", name]})
    return cli.cmd_lane(argparse.Namespace(session="main", lane_action="add", name=name))


def test_a_re_added_lane_starts_at_the_head_not_a_replay(tmp_sessions, monkeypatch):
    for i in range(3):
        store.append_turn("main", f"old turn {i}", 0.0, 1.0, addressed=True, lane="rigel", stamp_lane=True)
    head = store.last_turn_id("main")
    out = _add(monkeypatch)
    assert out["next"] == f"command-bridge watch --lane rigel --since {head}"
    assert "--since -1" not in out["next"]


def test_an_empty_log_starts_at_minus_one_which_is_its_head(tmp_sessions, monkeypatch):
    assert _add(monkeypatch)["next"] == "command-bridge watch --lane rigel --since -1"


def test_the_next_names_the_lane_just_added_not_the_live_one(tmp_sessions, monkeypatch):
    assert "--lane rigel" in _add(monkeypatch)["next"]


@pytest.mark.parametrize("action, name", [("list", None), ("remove", "rigel"), ("switch", "magnus")])
def test_list_remove_and_switch_re_arm_the_live_lane_bare(tmp_sessions, monkeypatch, action, name):
    """vela 20:46: they handed back `watch --lane <live> --since -1`, a full replay of the live lane (usually
    magnus, 11,582 turns). The bare re-arm resumes from the lane's delivered cursor, like every other."""
    monkeypatch.setattr(cli, "_request", lambda s, p, payload=None: {"lane": "magnus", "lanes": ["magnus"]})
    out = cli.cmd_lane(argparse.Namespace(session="main", lane_action=action, name=name))
    assert out["next"] == "command-bridge watch --lane magnus"
