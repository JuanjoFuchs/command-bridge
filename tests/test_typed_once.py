"""A line he typed lands as ONE turn, however many times his page sends it while it waits for the answer.

One typed line from the Android app over tailscale became four turns: the first ack was slow, the box still read
"Sending…" with his words in it, and three more sends reached the server together. Three parts:
  the server answers an identical line from the same socket inside TYPED_DUPLICATE_S with the FIRST turn's ack, logs
  it as a dropped duplicate, and makes no new turn; a different line, another socket, or the same line later still
  goes through, since he may really say the same thing twice;
  the page holds its send button while "Sending…" and releases it on the answer or the confirm timeout, so his text
  is never lost;
  the typed turn's log line carries the page's ref and the page's send time, so the next case can be read.

Drives the real `_on_control`; no server, no browser, no model.
"""
import asyncio
import json
import pathlib
import re

import pytest

from command_bridge import config, server, timing

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")


class _Sock:
    def __init__(self):
        self.sent = []

    async def send_json(self, obj):
        self.sent.append(obj)

    def of(self, kind):
        return [m for m in self.sent if m.get("type") == kind]


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.muted = False
    st.channel_open = True
    st.liaisons = {}
    return st


@pytest.fixture
def stamps(monkeypatch):
    got = []
    monkeypatch.setattr(timing, "stamp", lambda session, stage, **f: got.append({"stage": stage, **f}))
    return got


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(server.time, "time", lambda: now[0])
    return now


def _send(state, ws, text, ref, sent_at=None):
    msg = {"type": "typed", "text": text, "ref": ref, **({"sent_at": sent_at} if sent_at is not None else {})}
    asyncio.run(server._on_control(state, json.dumps(msg), ws))  # type: ignore[arg-type]


def _page(state):
    ws = _Sock()
    state.clients.add(ws)
    state.client_net[ws] = {"path": "this_machine", "front": None}
    return ws


def _turns(stamps):
    return [s for s in stamps if s["stage"] == "turn_logged"]


def test_the_same_line_again_from_the_same_page_is_answered_with_the_first_turn(state, stamps, clock):
    ws = _page(state)
    _send(state, ws, "I am on the phone", "1")
    clock[0] += 3.75
    for ref in ("2", "3", "4"):
        _send(state, ws, "I am on the phone", ref)
    assert len(_turns(stamps)) == 1, "four sends of one line are one turn"
    acks = ws.of("typed_ack")
    assert [a["ref"] for a in acks] == ["1", "2", "3", "4"], "every send is answered, each with its own ref"
    assert len({a["id"] for a in acks}) == 1 and all(a.get("duplicate") for a in acks[1:])
    dropped = [s for s in stamps if s["stage"] == "typed_duplicate"]
    assert len(dropped) == 3 and all(d["turn"] == acks[0]["id"] for d in dropped)
    assert all("text" not in d for d in dropped), "his words stay out of the duplicate's log line"
    assert len([m for m in ws.sent if m.get("type") == "turn"]) == 1, "pages are told of one turn"


def test_a_different_line_or_another_page_or_later_still_goes_through(state, stamps, clock):
    a, b = _page(state), _page(state)
    _send(state, a, "yes", "1")
    _send(state, a, "no", "2")                       # a different line
    _send(state, b, "yes", "1")                      # another page
    clock[0] += config.TYPED_DUPLICATE_S + 0.1
    _send(state, a, "yes", "3")                      # the same line, later: he said it again
    assert len(_turns(stamps)) == 4


def test_the_window_is_the_pages_own_wait_for_an_answer():
    """Inside it the page still shows "Sending…" with his words, so a second send is the same line resent; past it the
    page says "Not confirmed. Send again?", and a send after that is his choice to send again."""
    m = re.search(r"const TYPED_CONFIRM_MS = (\d+);", PAGE)
    assert m, "the page's confirm wait is a named constant"
    ms = int(m.group(1))
    assert config.TYPED_DUPLICATE_S == ms / 1000


def test_the_typed_turn_logs_the_pages_ref_and_send_time(state, stamps, clock):
    ws = _page(state)
    _send(state, ws, "hello", "7", sent_at=1796860434000)
    t = _turns(stamps)[0]
    assert (t["ref"], t["sent_at"]) == ("7", 1796860434000)


def test_a_send_time_that_is_not_a_number_is_left_out(state, stamps, clock):
    ws = _page(state)
    _send(state, ws, "hello", "7", sent_at="soon")
    assert "sent_at" not in _turns(stamps)[0]


# ---- the page ---------------------------------------------------------------------------------------------------------

def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def test_the_send_button_is_held_while_sending_and_released_on_the_answer_or_the_timeout():
    send, reply = _fn("sendTypedLine"), _fn("onTypedReply")
    assert "holdTypedSend(true)" in send, "held as the line goes"
    assert "holdTypedSend(false)" in reply, "released on the server's answer"
    timeout = send[send.index("typedTimer = setTimeout"):]
    assert "holdTypedSend(false)" in timeout, "released when no answer comes, so his text can be sent again"
    hold = _fn("holdTypedSend")
    assert "$typesend.disabled" in hold and "aria-busy" in hold


def test_a_submit_while_held_sends_nothing():
    """Guarded on the hold, not on the line being unanswered: after the timeout the line is still unanswered (a late
    answer still lands) and he must be able to send it again."""
    send = _fn("sendTypedLine")
    assert send.index("if (typedHeld) return;") < send.index("SH.sendTyped"), \
        "a second Enter while Sending is not a second send"
    assert "typedHeld = on" in _fn("holdTypedSend")


def test_the_page_sends_its_own_send_time():
    shell = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
    body = shell[shell.index("function sendTyped("):]
    body = body[:body.index("\n  }\n")]
    assert "sent_at: Date.now()" in body
