"""He is never left hanging: a lead's watch wakes with `bring_next` when he is present and quiet after its clip and
something is still owed to him, and a clip that closes items while others stay owed says which is next.

JJ: "I feel like if I don't ask you what's next, you leave me hanging." · "I think there should be tooling around
this." The automatic lead idle stopped waking on its own after one lead had 662 empty wakes in 7 days; it wakes again
only when there is something to bring, so a silence with nothing owed still never wakes.
"""
from __future__ import annotations

from command_bridge import alerts, cli, owed
from tests.test_liaison_alerts import TURN, AlertFake, _args, _isolated, _lead_status  # noqa: F401  (fixture)
from tests.test_owed_server import _clip, ask, receipt, say, state  # noqa: F401  (fixture)
from tests.test_watch_idle import NOW

PLAYED = {"magnus": {"clip": "clip-a", "played_at": NOW - 70}}


def _brief(n=1, sender="dexter"):
    for _ in range(n):
        owed.record_brief("s", "magnus", sender)


def test_a_silence_with_something_owed_wakes_with_the_oldest_open_item(monkeypatch):
    _brief(2)
    fake = AlertFake([_lead_status(lane_last_played=PLAYED)], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 1, "the silence with something owed did not wake the lead"
    assert out["reason"] == "alert", out
    bring = [a for a in out["alerts"] if a["kind"] == "bring_next"]
    assert len(bring) == 1 and bring[0]["item"] == "b1" and bring[0]["owed"] == 2, bring
    assert out["idle_since"] == {"idle_s": 70.0, "anchor_clip": "clip-a"}
    assert ("/idle/fired", {"clip": "clip-a", "lane": "magnus"}) in fake.posts, "the silence must not wake twice"


def test_a_silence_with_nothing_owed_never_wakes(monkeypatch):
    """No empty wakes: an automatic idle with nothing to bring rides the next exit, as before."""
    fake = AlertFake([_lead_status(lane_last_played=PLAYED)], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4 and out["reason"] == "turns", out
    assert not [a for a in out.get("alerts") or [] if a["kind"] == "bring_next"]


def test_an_item_a_clip_is_already_carrying_is_not_brought(monkeypatch):
    """His question answered by a clip he has not heard yet is pending, not open: bringing it again would repeat."""
    owed.record("s", "question", lane="magnus", turn=7)
    owed.record("s", "said", clip="clip-x", lane="magnus", answers=["t7"])
    fake = AlertFake([_lead_status(lane_last_played=PLAYED)], turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4 and out["reason"] == "turns", out


def test_a_silence_already_reported_does_not_bring_again(monkeypatch):
    _brief()
    fake = AlertFake([_lead_status(lane_last_played=PLAYED, lane_idle_fired={"magnus": "clip-a"})],
                     turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4 and out["reason"] == "turns"


def test_he_is_not_here_so_nothing_is_brought(monkeypatch):
    _brief()
    fake = AlertFake([_lead_status(lane_last_played=PLAYED, channel_open=False)],
                     turns_at={3: [TURN]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2.0))
    assert fake.polls == 4 and out["reason"] == "turns"


def test_bring_next_is_a_kind_that_wakes():
    assert "bring_next" in alerts.KINDS and alerts.wakes({"kind": "bring_next"})


# ---- the say side: a clip that closes items while others stay owed ------------------------------------------------

def test_a_closing_clip_with_more_owed_names_the_next(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    ask(state, 8)
    status, out = say(state, "Yes, it is done.", answers="t7")
    assert status == 200 and out["next_not_named"]["item"] == "t8", out


def test_a_closing_clip_with_nothing_else_owed_carries_no_warning(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    status, out = say(state, "Yes, it is done.", answers="t7")
    assert status == 200 and "next_not_named" not in out, out


def test_a_clip_that_closes_nothing_carries_no_warning(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    status, out = say(state, "Still checking.")
    assert status == 200 and "next_not_named" not in out, out
