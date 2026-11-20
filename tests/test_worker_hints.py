"""A worker under a lead is never told to `say` (cli `_worker_hint`, `_context_why`, `_next_branch`).

In liaison mode only a lead speaks to him; a worker's `say` is refused (`liaison_mode`) and its channel is
`brief --lane <lead>`. But the watch told every agent the same thing: on a brief, "if it answers something he
is waiting on, `say` it now"; with nobody connected, "say so in text"; with the orb off, "anything you say is
queued"; off-lane, "SAY IT NOW". procyon, a worker, got the first three on 2026-11-10. A hint an agent
cannot follow is worse than none: it picks it, gets refused, and works out the channel the hint should have
named. These pin the worker wording to its lead and leave a lead's wording as it was.
"""
from types import SimpleNamespace

import pytest

from command_bridge import cli

WORKER = {"liaisons": {"vela": []}, "clients": 1, "channel_open": True, "capturing": True, "lane": "magnus"}
TEAM = {"liaisons": {"magnus": []}, "teams": {"vela": ["procyon"]}, "clients": 1, "channel_open": True,
        "capturing": True, "lane": "magnus"}


def _args(lane="procyon"):
    return SimpleNamespace(session="main", lane=lane, context=True, background=True)


def test_a_worker_is_told_its_lead():
    assert cli._worker_lead(WORKER, "procyon") == "vela"
    assert cli._worker_lead(TEAM, "procyon") == "vela"          # a team's worker briefs its team lead
    assert cli._worker_lead(WORKER, "vela") is None             # the lead itself speaks
    assert cli._worker_lead({"liaisons": {}}, "procyon") is None


@pytest.mark.parametrize("state", ["no_clients", "channel_closed", "orb_off", "off_lane"])
def test_every_state_hint_tells_a_worker_to_brief_its_lead_and_never_say(state):
    text = cli._worker_hint(WORKER, "procyon", state)
    assert text and "brief --lane vela" in text
    assert "`say`" not in text.replace("never `say`", "")


@pytest.mark.parametrize("state", ["no_clients", "channel_closed", "orb_off", "off_lane"])
def test_a_lead_keeps_its_own_hint(state):
    assert cli._worker_hint(WORKER, "vela", state) is None
    assert cli._worker_hint({"liaisons": {}}, "procyon", state) is None


def test_a_brief_tells_a_worker_to_brief_back_not_to_say():
    why = cli._context_why(WORKER, "procyon")
    assert "brief --lane vela" in why and "`say` it now" not in why
    assert "`say` it now" in cli._context_why(WORKER, "vela")   # the lead's wording is unchanged


def test_with_nobody_connected_a_lead_is_told_its_say_is_held_not_to_write_in_the_terminal():
    """A voice session writes nothing in the terminal, and that rule's named failure is the status written
    while he is away or disconnected, which reaches nobody. A clip said to nobody is held and plays when a
    page connects (`undelivered`, server `_speak`), so that is the advice."""
    lead = dict(WORKER, clients=0)
    _branch, _cmd, why = cli._next_branch([], lead, 5, _args("vela"))
    hint = cli._no_page_hint()
    for text in (why, hint):
        assert "in text" not in text.lower()
        assert "held" in text.lower() and "connects" in text


@pytest.mark.parametrize("live", [
    dict(WORKER, clients=0),
    dict(WORKER, channel_open=False),
    dict(WORKER, capturing=False),
])
def test_the_next_branch_why_for_a_worker_names_its_lead(live):
    branch, _cmd, why = cli._next_branch([], live, 5, _args())
    assert branch in ("no_clients", "channel_closed", "orb_off")
    assert "brief --lane vela" in why and "say so in text" not in why and "what you say is queued" not in why
