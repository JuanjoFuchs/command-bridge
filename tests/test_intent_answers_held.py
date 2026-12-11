"""`say --intent --answers` holds its answers for the lane's next result clip instead of refusing.

An "about to" clip answers nothing yet, so it must not close an item; but refusing the pair cost the lead a re-say
each time while he waited (seven times in one day). So the server keeps the ids on the lane and the lane's next clip
that is not an intent carries them, closing them only when he has heard that result clip through.
"""
from __future__ import annotations

from command_bridge import owed
from tests.test_owed_server import _clip, ask, owed_now, receipt, say, state  # noqa: F401  (state is a fixture)


def test_an_intent_with_answers_is_accepted_and_closes_nothing(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    status, out = say(state, "On it, checking now.", answers="t7", intent=True)
    assert status == 200 and out["answers_held"] == ["t7"], out
    assert [(i["id"], i["state"]) for i in owed_now(state)] == [("t7", "open")]
    assert not [r for r in owed.load("t") if r["k"] == "said"], "the intent clip is recorded as answering nothing"


def test_the_next_result_clip_carries_the_held_answers(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    say(state, "On it, checking now.", answers="t7", intent=True)
    status, out = say(state, "Checked: it is done.")
    assert status == 200 and out["owed"]["answer_pending"] == 1, out
    clip = _clip(state)
    assert [(i["id"], i["state"], i.get("clip")) for i in owed_now(state)] == [("t7", "pending", clip)]
    receipt(state, clip)
    assert owed_now(state) == []


def _pending_ids(st):
    return sorted(i["id"] for i in owed_now(st) if i["state"] == "pending")


def test_a_second_intent_adds_to_the_hold(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    ask(state, 8)
    say(state, "On it.", answers="t7", intent=True)
    status, out = say(state, "Still on it.", answers="t8,t7", intent=True)
    assert out["answers_held"] == ["t7", "t8"], out
    say(state, "Both done.")
    assert _pending_ids(state) == ["t7", "t8"]


def test_the_result_clip_keeps_its_own_answers_too(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    ask(state, 8)
    say(state, "On it.", answers="t7", intent=True)
    status, out = say(state, "Both done.", answers="t8")
    assert status == 200 and out["owed"]["answer_pending"] == 2, out
    assert _pending_ids(state) == ["t7", "t8"]


def test_the_hold_is_spent_by_one_result_clip(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    say(state, "On it.", answers="t7", intent=True)
    say(state, "Done.")
    receipt(state, _clip(state))
    status, out = say(state, "Unrelated.")
    assert "answers_unknown" not in out and "answers_held" not in out, "a later clip carries nothing it was not given"


def test_a_refused_result_clip_keeps_the_hold(state):  # noqa: F811  (the imported fixture)
    ask(state, 7)
    say(state, "On it.", answers="t7", intent=True)
    state.lane_awaiting_read["magnus"] = 5
    from command_bridge import store
    store.append_turn(session="t", text="hold on", t_start=0, t_end=1, addressed=True, lane="magnus", stamp_lane=True)
    status, _ = say(state, "Done.")
    assert status == 428, "refused: he said something the lane had not read"
    status, out = say(state, "Done.")             # the refusal handed his words over, so the retry goes
    assert status == 200 and out["owed"]["answer_pending"] == 1, out


def test_a_bad_id_on_an_intent_is_still_refused(state):  # noqa: F811  (the imported fixture)
    status, out = say(state, "On it.", answers="t7,x9", intent=True)
    assert status == 400 and "x9" in out["error"]
