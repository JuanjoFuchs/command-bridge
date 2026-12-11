"""A lead can close its owed queue in bulk, and `bring_next` never brings an item from before the lead's session.

A lead's queue held about 790 briefs and 43 questions, mostly two or three days old and already handled in sessions
that ended, so `bring_next` kept asking it to bring a three-day-old brief while he was ruling on today's work. Items
close only by an act of the lead (spec 069), so the act is one call: preview what is older than a cut-off, then confirm
with a reason, which the ledger keeps with the count.
"""
from __future__ import annotations

import argparse
import json
import shlex

import pytest

from command_bridge import cli, fleet, owed

L = "magnus"
T0 = 1000.0


def base(at=T0):
    return {"k": "baseline", "lane": L, "frames": {}, "at": at}


def brief(n, at, lane=L):
    return {"k": "brief", "id": n, "lane": lane, "from": "worker", "at": at}


def ids(items):
    return [i["id"] for i in items]


# ---- the count -------------------------------------------------------------------------------------------------------

def test_a_close_drops_every_item_older_than_its_cut_off_and_keeps_the_rest():
    recs = [base(), brief(1, T0 + 1), {"k": "question", "lane": L, "turn": 7, "at": T0 + 2}, brief(2, T0 + 50)]
    recs.append({"k": "closed", "lane": L, "before": T0 + 10, "n": 2, "reason": "handled last session", "at": T0 + 60})
    assert ids(owed.count(recs, L, {"late": T0 + 5}, T0 + 100)) == ["b2"]


def test_a_close_on_another_lane_closes_nothing_here():
    recs = [base(), brief(1, T0 + 1),
            {"k": "closed", "lane": "vela", "before": T0 + 10, "n": 1, "reason": "x", "at": T0 + 20}]
    assert ids(owed.count(recs, L, {}, T0 + 100)) == ["b1"]


def test_two_closes_on_one_lane_the_later_cut_off_wins_in_either_order():
    """The larger cut-off holds whichever close was recorded last: not the smaller one, not merely the newest record."""
    early = {"k": "closed", "lane": L, "before": T0 + 10, "n": 1, "reason": "x", "at": T0 + 40}
    late = {"k": "closed", "lane": L, "before": T0 + 20, "n": 2, "reason": "y", "at": T0 + 41}
    for closes in ([early, late], [late, {**early, "at": T0 + 42}]):
        recs = [base(), brief(1, T0 + 5), brief(2, T0 + 15), brief(3, T0 + 30), *closes]
        assert ids(owed.count(recs, L, {}, T0 + 100)) == ["b3"], closes


def question(turn, at):
    return {"k": "question", "lane": L, "turn": turn, "at": at}


def test_a_close_of_some_kinds_leaves_his_questions_open():
    """A lead clears what its past sessions handled, briefs and frames, and keeps every question he asked."""
    recs = [base(), brief(1, T0 + 1), question(7, T0 + 2),
            {"k": "shown", "lane": L, "frame": "edited", "at": T0 + 3},
            {"k": "closed", "lane": L, "before": T0 + 10, "kinds": ["brief", "frame"], "n": 3, "reason": "x",
             "at": T0 + 20}]
    got = owed.count(recs, L, {"new": T0 + 4, "edited": T0 + 5}, T0 + 100)
    assert ids(got) == ["t7"], "frame and changed are both 'frame'; the question stays"


def test_each_kind_takes_the_latest_cut_off_that_covers_it():
    recs = [base(), brief(1, T0 + 15), question(7, T0 + 15),
            {"k": "closed", "lane": L, "before": T0 + 20, "kinds": ["brief"], "n": 1, "reason": "x", "at": T0 + 30},
            {"k": "closed", "lane": L, "before": T0 + 10, "n": 0, "reason": "y", "at": T0 + 31}]
    assert ids(owed.count(recs, L, {}, T0 + 100)) == ["t7"]


def test_a_frame_edited_after_the_close_is_owed_again():
    recs = [base(), {"k": "closed", "lane": L, "before": T0 + 10, "n": 1, "reason": "x", "at": T0 + 20}]
    assert ids(owed.count(recs, L, {"plan": T0 + 5}, T0 + 100)) == []
    assert ids(owed.count(recs, L, {"plan": T0 + 30}, T0 + 100)) == ["plan"]


# ---- on disk: bring_next and the CLI ---------------------------------------------------------------------------------

@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    owed._cache.clear()
    (tmp_path / "s.canvas" / L).mkdir(parents=True)
    return tmp_path


def _seed(at_old, at_new):
    owed.record("s", "baseline", lane=L, frames={}, at=at_old - 10)
    owed.record("s", "brief", id=1, lane=L, at=at_old, **{"from": "atlas"})
    owed.record("s", "brief", id=2, lane=L, at=at_new, **{"from": "atlas"})


def test_bring_next_skips_what_came_before_the_lead_session(sessions, monkeypatch):
    import time
    now = time.time()
    _seed(now - 3 * 86400, now - 60)
    monkeypatch.setattr(fleet, "lane_session_start", lambda lanes, registry=None: {L: now - 3600})
    got = cli._bring_next("s", L)
    assert got and got["item"] == "b2" and got["owed"] == 1, got


def test_bring_next_still_brings_his_question_from_before_the_session_but_not_a_brief(sessions, monkeypatch):
    """His question never ages out: bring_next skips old briefs and frames only."""
    import time
    now = time.time()
    owed.record("s", "baseline", lane=L, frames={}, at=now - 4 * 86400)
    owed.record("s", "brief", id=1, lane=L, at=now - 3 * 86400, **{"from": "atlas"})
    owed.record("s", "question", lane=L, turn=7, at=now - 2 * 86400)
    monkeypatch.setattr(fleet, "lane_session_start", lambda lanes, registry=None: {L: now - 3600})
    got = cli._bring_next("s", L)
    assert got and got["item"] == "t7" and got["owed"] == 1, got


def test_bring_next_with_no_session_start_known_brings_the_oldest(sessions, monkeypatch):
    import time
    now = time.time()
    _seed(now - 3 * 86400, now - 60)
    monkeypatch.setattr(fleet, "lane_session_start", lambda lanes, registry=None: {})
    assert cli._bring_next("s", L)["item"] == "b1"


def _args(**kw):
    a = {"session": "s", "lane": L, "close_older_than": None, "close_before_session": False, "before": None,
         "reason": None, "confirm": False, "kind": None}
    a.update(kw)
    return argparse.Namespace(**a)


def _confirm_from(preview, **kw):
    """Run the preview's own `next`, as a lead does, through the real parser: its --before, --reason and --kind."""
    words = shlex.split(preview["next"])
    assert words[:2] == ["command-bridge", "owed"] and "--confirm" in words
    args = cli.build_parser().parse_args(words[1:] + ["--session", "s"])
    return cli.cmd_owed(args)


def test_a_close_by_kind_previews_and_closes_only_those_kinds(sessions):
    import time
    now = time.time()
    owed.record("s", "baseline", lane=L, frames={}, at=now - 86400)
    owed.record("s", "brief", id=1, lane=L, at=now - 7 * 3600, **{"from": "atlas"})
    owed.record("s", "question", lane=L, turn=7, at=now - 7 * 3600)
    prev = cli.cmd_owed(_args(close_older_than=6, kind=["brief", "frame"], reason="handled"))
    assert prev["would_close"] == 1 and [i["id"] for i in prev["items"]] == ["b1"] and prev["kinds"] == ["brief", "frame"]
    assert prev["would_keep"] == 1
    done = _confirm_from(prev)
    assert done["closed"] is True and done["n"] == 1 and done["kinds"] == ["brief", "frame"]
    assert [i["id"] for i in cli.cmd_owed(_args())["owed"]] == ["t7"]


def test_the_kind_flag_takes_only_the_three_kinds():
    p = cli.build_parser()
    assert p.parse_args(["owed", "--lane", L, "--kind", "brief", "--kind", "question"]).kind == ["brief", "question"]
    with pytest.raises(SystemExit):
        p.parse_args(["owed", "--lane", L, "--kind", "changed"])


def test_owed_lists_the_queue(sessions):
    import time
    _seed(time.time() - 86400, time.time() - 60)
    out = cli.cmd_owed(_args())
    assert [i["id"] for i in out["owed"]] == ["b1", "b2"] and out["count"] == 2


def test_a_close_previews_first_and_records_only_on_confirm(sessions):
    import time
    _seed(time.time() - 86400, time.time() - 60)
    prev = cli.cmd_owed(_args(close_older_than=6, reason="handled in past sessions"))
    assert prev["closed"] is False and prev["would_close"] == 1 and [i["id"] for i in prev["items"]] == ["b1"]
    assert "--confirm" in prev["next"]
    assert not [r for r in owed.load("s") if r["k"] == "closed"], "a preview must not close anything"

    done = _confirm_from(prev)
    assert done["closed"] is True and done["n"] == 1
    rec = [r for r in owed.load("s") if r["k"] == "closed"]
    assert len(rec) == 1 and rec[0]["n"] == 1 and rec[0]["reason"] == "handled in past sessions"
    assert [i["id"] for i in cli.cmd_owed(_args())["owed"]] == ["b2"]


def test_a_confirm_closes_exactly_what_the_preview_showed_however_long_after(sessions, monkeypatch):
    """The preview fixes its cut-off as a time, and its next carries it: an item that ages past "6 hours" between
    the preview and the confirm is not closed unseen, and the recorded n is the previewed count."""
    import time
    now = time.time()
    owed.record("s", "baseline", lane=L, frames={}, at=now - 86400)
    owed.record("s", "brief", id=1, lane=L, at=now - 7 * 3600, **{"from": "atlas"})
    owed.record("s", "brief", id=2, lane=L, at=now - 5.9 * 3600, **{"from": "atlas"})
    prev = cli.cmd_owed(_args(close_older_than=6, reason="handled"))
    assert prev["would_close"] == 1 and abs(prev["before"] - (now - 6 * 3600)) < 5
    monkeypatch.setattr(cli.time, "time", lambda: now + 3600)          # the lead reads the list for an hour
    done = _confirm_from(prev)
    assert done["n"] == prev["would_close"] == 1
    assert [r["n"] for r in owed.load("s") if r["k"] == "closed"] == [1]
    assert [i["id"] for i in cli.cmd_owed(_args())["owed"]] == ["b2"]


def test_a_confirm_without_the_previewed_cut_off_is_refused(sessions):
    """A confirm that worked its cut-off out again could close a different set from the one the lead read."""
    out = cli.cmd_owed(_args(close_older_than=6, reason="x", confirm=True))
    assert out["code"] == "preview_first" and "--confirm" not in out["remedy"]
    assert not [r for r in owed.load("s") if r["k"] == "closed"]


def test_a_close_needs_a_reason(sessions):
    out = cli.cmd_owed(_args(close_older_than=6, confirm=True))
    assert out["code"] == "invalid_input" and "--reason" in out["remedy"]


def test_close_before_session_uses_the_lead_session_start(sessions, monkeypatch):
    import time
    now = time.time()
    _seed(now - 3 * 86400, now - 60)
    monkeypatch.setattr(fleet, "lane_session_start", lambda lanes, registry=None: {L: now - 3600})
    prev = cli.cmd_owed(_args(close_before_session=True, reason="past sessions"))
    assert abs(prev["before"] - (now - 3600)) < 0.001
    out = _confirm_from(prev)
    assert out["closed"] is True and out["n"] == 1
    assert [i["id"] for i in cli.cmd_owed(_args())["owed"]] == ["b2"]


def test_close_before_session_with_no_known_start_refuses(sessions, monkeypatch):
    monkeypatch.setattr(fleet, "lane_session_start", lambda lanes, registry=None: {})
    out = cli.cmd_owed(_args(close_before_session=True, reason="x"))
    assert out["code"] == "no_session_start" and "--close-older-than" in out["remedy"]


def test_describe_documents_owed():
    cmds = cli.DESCRIBE["commands"]
    assert "owed" in cmds and "--close-older-than" in json.dumps(cmds["owed"])
    assert "--kind" in cmds["owed"]["args"]
