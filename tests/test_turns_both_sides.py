"""`turns` lists his turns AND the lane's own spoken clips, in wall-clock order (magnus for JJ).

JJ: "what you say back to me, together with what I said to you ... closes a loop, of what I requested
versus what was stated back" · "that can help ground you truly into the state of things." An agent rereads `turns`
at startup and after a compaction, and his words alone hid what it had told him. The clips come from the said log
through the same reader `/history` uses. No server: both logs are written to the isolated session dir.
"""
import json
import types

import command_bridge.cli as cli
from command_bridge import server, store

S = "both"


def _turn(i, text, wall, lane="procyon", addressed=True):
    rec = {"id": i, "session": S, "text": text, "lane": lane, "addressed": addressed, "final": True,
           "reason": "wake", "wall": wall}
    with open(store.log_path(S), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _clip(cid, text, wall, lane="procyon"):
    with open(store.said_path(S), "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": cid, "lane": lane, "text": text, "wall": wall}) + "\n")


def _args(**kw):
    base = {"session": S, "limit": 0, "lane": "procyon", "full": False, "all_turns": False}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _conversation():
    _turn(1, "hey procyon, fix the turns", "2026-11-24T10:58:04-05:00")
    _clip("c1", "On it.", "2026-11-24T10:58:09-05:00")
    _clip("m1", "Magnus here.", "2026-11-24T10:58:10-05:00", lane="magnus")
    _turn(2, "hey magnus, status", "2026-11-24T10:58:11-05:00", lane="magnus")
    _turn(3, "and add a test", "2026-11-24T10:59:00-05:00")
    _clip("c2", "Turns fixed.", "2026-11-24T11:05:00-05:00")


def test_his_turns_and_my_clips_interleave_in_time_order_marked_with_who_spoke():
    _conversation()
    rows = cli.cmd_turns(_args())["turns"]
    assert [(r["from"], r["text"]) for r in rows] == [
        ("him", "hey procyon, fix the turns"), ("procyon", "On it."),
        ("him", "and add a test"), ("procyon", "Turns fixed.")]
    assert rows[1]["clip"] == "c1" and rows[1]["at"] == "10:58:09" and "id" not in rows[1]
    assert rows[0]["id"] == 1


def test_another_lanes_clips_stay_out_and_lane_all_shows_them():
    _conversation()
    assert "Magnus here." not in [r["text"] for r in cli.cmd_turns(_args())["turns"]]
    both = cli.cmd_turns(_args(lane="all"))["turns"]
    assert [r["from"] for r in both] == ["him", "procyon", "magnus", "him", "him", "procyon"]


def test_limit_counts_his_turns_and_keeps_every_clip_from_that_window_on():
    _conversation()
    rows = cli.cmd_turns(_args(limit=1))["turns"]
    assert [r["text"] for r in rows] == ["and add a test", "Turns fixed."]


def test_order_is_by_the_real_moment_across_a_utc_offset_change():
    # The DST change: 10:30-04:00 is 14:30Z, before 09:45-05:00 (14:45Z). String order puts "09:45" first.
    _turn(1, "first", "2026-11-01T10:30:00-04:00")
    _clip("c1", "second", "2026-11-01T09:45:00-05:00")
    assert [r["text"] for r in cli.cmd_turns(_args())["turns"]] == ["first", "second"]


def test_a_resent_clip_is_listed_once():
    _turn(1, "hi", "2026-11-24T10:00:00-05:00")
    _clip("c1", "hello", "2026-11-24T10:00:02-05:00")
    _clip("c1", "hello", "2026-11-24T10:00:40-05:00")
    assert [r["text"] for r in cli.cmd_turns(_args())["turns"]] == ["hi", "hello"]


def test_full_keeps_the_raw_records_with_who_spoke():
    _conversation()
    out = cli.cmd_turns(_args(full=True))
    assert [r["from"] for r in out["turns"]] == ["him", "procyon", "him", "procyon"]
    assert out["turns"][1]["wall"] == "2026-11-24T10:58:09-05:00" and out["count"] == 4
    assert out["turns"][1]["clip"] == "c1" and "id" not in out["turns"][1]     # never a cursor, raw view too


def test_a_laneless_read_of_a_one_lane_log_leaves_another_lanes_clips_out():
    _turn(1, "hey procyon", "2026-11-24T10:00:00-05:00")
    _clip("c1", "mine", "2026-11-24T10:00:02-05:00")
    _clip("m1", "magnus, never addressed here", "2026-11-24T10:00:03-05:00", lane="magnus")
    assert [r["text"] for r in cli.cmd_turns(_args(lane=None))["turns"]] == ["hey procyon", "mine"]


def test_history_reads_the_same_clips_through_the_same_reader():
    _conversation()
    rows = server.transcript_history(S)
    assert [r["text"] for r in rows if r["from"] == "agent"] == ["On it.", "Magnus here.", "Turns fixed."]


def test_no_said_log_is_just_his_turns():
    _turn(1, "only me", "2026-11-24T10:00:00-05:00")
    assert [r["from"] for r in cli.cmd_turns(_args())["turns"]] == ["him"]
