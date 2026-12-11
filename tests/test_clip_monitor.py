"""The clip-queue monitor reads the timing log and names every place it breaks one of JJ's eight rules.

Each rule the log can see has a history that breaks it and one that keeps it, so every check has been seen to fire.
The two the log can't see say so rather than passing.
"""
import datetime

from command_bridge import clip_monitor

T0 = datetime.datetime(2026, 12, 1, 10, 0, 0).astimezone()


def _at(s: float) -> str:
    return (T0 + datetime.timedelta(seconds=s)).isoformat()


def rec(s: float, stage: str, boot: str = "b1", **kw) -> dict:
    return {"stage": stage, "wall": _at(s), "server_boot": boot, **kw}


def cid(n: int) -> str:
    """Ids carry the moment they were said: clip-<epoch ms>-<counter>."""
    return f"clip-{int(T0.timestamp() * 1000) + n * 1000}-{n}"


def sent(s, n, lane="magnus", boot="b1"):
    return rec(s, "clip_sent", boot, id=cid(n), lane=lane, to=[{"client": "page"}], streamed=True)


def played(s, n, lane="magnus", boot="b1", **kw):
    return rec(s, "played", boot, clip=cid(n), lane=lane, **kw)


def tail(s):
    """Something far later, so nothing above counts as still in play."""
    return rec(s, "say_requested", lane="magnus")


def rules(records):
    return clip_monitor.check(records)["rules"]


def test_a_clip_sent_and_then_heard_breaks_nothing():
    r = rules([sent(0, 1), played(5, 1), sent(10, 2), played(15, 2), tail(5000)])
    assert all(v["violations"] == 0 for v in r.values()), r


def test_a_sent_clip_with_no_receipt_and_no_return_was_lost():
    """The shape found live twice: sent just after a barge-in, then nothing, ever."""
    r = rules([rec(0, "barge_in", lane="magnus"), sent(1, 1), sent(30, 2), played(35, 2), tail(5000)])
    lost = r["1_every_clip_ends"]
    assert lost["violations"] == 1 and lost["examples"][0]["id"] == cid(1) and lost["examples"][0]["last"] == "clip_sent"


def test_a_clip_still_in_play_at_the_end_of_the_log_is_not_lost():
    r = rules([sent(0, 1), rec(5, "say_requested")])
    assert r["1_every_clip_ends"]["violations"] == 0


def test_a_clip_dropped_with_a_reason_or_taken_back_has_ended():
    r = rules([sent(0, 9), played(2, 9),
               rec(5, "lane_held_flushed", ids=[cid(1)], lane="magnus"), rec(6, "clip_dropped", clip=cid(1), why="x"),
               rec(7, "lane_held_flushed", ids=[cid(2)], lane="magnus"), rec(8, "clip_retracted", clips=[cid(2)]),
               tail(5000)])
    assert r["1_every_clip_ends"]["violations"] == 0


def test_a_clip_left_unfinished_just_before_a_restart_is_the_restarts():
    r = rules([sent(0, 1), rec(60, "say_requested", boot="b2"), tail(5000)])
    assert r["2_nothing_lost_across_restart_barge_switch_reconnect"]["violations"] == 1
    assert r["1_every_clip_ends"]["violations"] == 0


def test_a_clip_sent_again_after_a_receipt_said_it_played_was_heard_twice():
    r = rules([sent(0, 1), played(5, 1), rec(6, "clip_unheard", id=cid(1), lane="magnus"), sent(8, 1), played(12, 1),
               tail(5000)])
    assert r["3_no_clip_plays_twice"]["violations"] == 1


def test_a_clip_he_cut_off_and_heard_again_is_not_heard_twice():
    """A barge's receipt says `cut`: he stopped it, so the replay is the first full hearing."""
    r = rules([sent(0, 1), played(1, 1, cut="barge_in", heard_s=0.3), sent(8, 1), played(12, 1), tail(5000)])
    assert r["3_no_clip_plays_twice"]["violations"] == 0


def test_a_later_clip_finishing_before_an_earlier_one_was_on_air_with_it():
    r = rules([sent(0, 1), sent(1, 2), played(4, 2), played(9, 1), tail(5000)])
    on_air = r["4_one_clip_on_air"]
    assert on_air["violations"] == 1 and on_air["examples"][0]["finished_first"] == cid(2)


def test_live_clips_queued_on_the_page_and_finished_in_turn_are_fine():
    r = rules([sent(0, 1), sent(1, 2), played(4, 1), played(9, 2), tail(5000)])
    assert r["4_one_clip_on_air"]["violations"] == 0


def test_a_later_clip_sent_while_an_earlier_one_waits_on_the_hold_breaks_the_order():
    r = rules([rec(0, "lane_held", clip=cid(1), lane="magnus"), sent(2, 2), played(4, 2),
               rec(5, "lane_held_flushed", ids=[cid(1)], lane="magnus"), sent(5, 1), played(9, 1), tail(5000)])
    order = r["5_in_the_order_said"]
    assert order["violations"] == 1 and order["examples"][0]["said_first"] == cid(1)


def test_a_held_clip_taken_back_before_the_later_one_went_does_not_count():
    r = rules([rec(0, "lane_held", clip=cid(1), lane="magnus"), rec(1, "clip_retracted", clips=[cid(1)]),
               sent(2, 2), played(4, 2), tail(5000)])
    assert r["5_in_the_order_said"]["violations"] == 0


def test_an_unheard_clip_with_nothing_after_it_was_never_reported_back():
    r = rules([sent(0, 1), rec(20, "clip_unheard", id=cid(1), lane="magnus"), tail(5000)])
    assert r["8_unheard_reported_back"]["violations"] == 1


def test_an_unheard_clip_sent_again_was_reported_back():
    r = rules([sent(0, 1), rec(20, "clip_unheard", id=cid(1), lane="magnus"),
               rec(30, "lane_held_flushed", ids=[cid(1)], lane="magnus"), sent(30, 1), played(35, 1), tail(5000)])
    assert r["8_unheard_reported_back"]["violations"] == 0


def test_the_rules_the_log_cannot_see_say_so_instead_of_passing():
    r = rules([sent(0, 1), played(5, 1), tail(5000)])
    for key in ("6_none_while_he_talks", "7_heard_means_a_receipt"):
        assert r[key]["checked"] is False and r[key]["why"]


def test_a_log_from_before_the_send_records_says_it_has_nothing_to_check():
    out = clip_monitor.check([played(0, 1)])
    assert out["rules"] == {} and "predates" in out["note"]
