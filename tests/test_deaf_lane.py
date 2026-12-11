"""A deaf lane: briefs waiting and no watch. Its lead is told; an idle pane with nothing typed gets one line.

The input-box reading is checked on the screens scripts/herdr/pane-input.ps1 measured on the live panes.
"""
from command_bridge import deaf

E = "\x1b"
SUGGESTION = f"❯\xa0{E}[0m{E}[2mcopy it into both frames now{E}[0m"
TYPED = f"{E}[0m{E}[38;2;153;153;153m❯\xa0{E}[0mzz probe typed"
EMPTY = f"❯\xa0{E}[0m{E}[38;2;153;153;153m          "
CODEX = f"{E}[1m›{E}[0m {E}[0m{E}[2mAsk Codex to do anything{E}[0m"
BORDER = "─" * 40


def _screen(prompt_line, above="some output\nmore output"):
    return f"{above}\n{BORDER}\n{prompt_line}\n{BORDER}\n  ? for shortcuts"


def test_the_dim_suggestion_is_not_typed():
    r = deaf.split_pane_input(_screen(SUGGESTION))
    assert r == {"found": True, "typed": "", "suggestion": "copy it into both frames now", "glyph": "❯"}


def test_text_in_the_default_colour_is_typed():
    r = deaf.split_pane_input(_screen(TYPED))
    assert r["found"] and r["typed"] == "zz probe typed" and r["suggestion"] == ""


def test_an_empty_box_holds_nothing():
    assert deaf.split_pane_input(_screen(EMPTY)) == {"found": True, "typed": "", "suggestion": "", "glyph": "❯"}


def test_codex_placeholder_is_a_suggestion():
    r = deaf.split_pane_input(_screen(CODEX))
    assert r["typed"] == "" and r["suggestion"] == "Ask Codex to do anything"


def test_the_transcript_screen_has_no_input_box():
    assert deaf.split_pane_input("Showing detailed transcript\nline\nline")["found"] is False


def test_the_last_prompt_line_is_the_box_and_wrapped_typing_rejoins():
    screen = f"❯ an old echoed prompt\nreply\n{BORDER}\n{E}[0m❯\xa0{E}[0mfirst half of a long\n  typed line\n{BORDER}"
    r = deaf.split_pane_input(screen)
    assert r["typed"] == "first half of a long typed line"


# ---- who is deaf, told once, nudged only at an empty prompt

import datetime as _dt  # noqa: E402

NOW = 1_800_000_000.0


def _at(secs_ago):
    return _dt.datetime.fromtimestamp(NOW - secs_ago).astimezone().isoformat(timespec="seconds")


def test_deaf_is_briefs_waiting_past_the_limit_with_no_watch():
    briefs = {"mizar": [{"text": "a", "at": _at(300)}, {"text": "b", "at": _at(10)}],
              "vela": [{"text": "c", "at": _at(300)}],           # watching
              "regulus": [{"text": "d", "at": _at(60)}],         # not long enough yet
              "deneb": []}
    got = deaf.deaf_lanes(briefs, {"vela"}, NOW)
    assert list(got) == ["mizar"] and got["mizar"]["n"] == 2 and got["mizar"]["oldest"] == NOW - 300


def test_a_lead_is_told_once_per_episode_and_a_new_episode_tells_again():
    tr = deaf.Tracker()
    d = deaf.deaf_lanes({"mizar": [{"at": _at(300)}]}, set(), NOW)
    first = deaf.alerts(tr, d, lambda lane: "vela", NOW, {"mizar": "wE:p9"})
    assert [(a["kind"], a["lane"], a["lead"], a["briefs"], a["pane"]) for a in first] == \
        [("lane_deaf", "mizar", "vela", 1, "wE:p9")]
    assert first[0]["text"] == "deaf: mizar, 1 brief(s) unread for 5m" and first[0]["wake"] is True
    assert deaf.alerts(tr, d, lambda lane: "vela", NOW + 60) == []
    tr.forget({})                                              # it heard them: the episode ends
    d2 = deaf.deaf_lanes({"mizar": [{"at": _at(200)}]}, set(), NOW)
    assert len(deaf.alerts(tr, d2, lambda lane: "vela", NOW)) == 1


def test_a_lane_with_no_lead_gets_no_alert():
    tr = deaf.Tracker()
    d = deaf.deaf_lanes({"magnus": [{"at": _at(300)}]}, set(), NOW)
    assert deaf.alerts(tr, d, lambda lane: None, NOW) == []


def test_the_nudge_line_names_the_count_the_time_and_the_command_not_the_briefs():
    line = deaf.nudge_line("mizar", 3, NOW - 300)
    assert line.startswith("[from command-bridge] 3 brief(s) waiting for you since ")
    assert line.endswith("command-bridge watch --lane mizar --context --background")
    assert "\n" not in line


def test_a_nudge_only_at_an_empty_prompt_of_an_idle_pane():
    empty = deaf.split_pane_input(_screen(EMPTY))
    suggestion = deaf.split_pane_input(_screen(SUGGESTION))
    typed = deaf.split_pane_input(_screen(TYPED))
    transcript = deaf.split_pane_input("Showing detailed transcript\nx")
    assert deaf.may_nudge("idle", empty) and deaf.may_nudge("idle", suggestion), "a suggestion is not typing"
    assert not deaf.may_nudge("idle", typed), "never over something typed"
    assert not deaf.may_nudge("idle", transcript), "no prompt line: a typed line would drop"
    assert not deaf.may_nudge("working", empty) and not deaf.may_nudge(None, empty)
    assert not deaf.may_nudge("idle", deaf.split_pane_input(_screen(CODEX))), "a Codex pane: its relay holds the watch"


# ---- the server's pass: herdr stubbed, made-up lanes and briefs only

import asyncio  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402
from typing import Any, cast  # noqa: E402

import pytest  # noqa: E402

from command_bridge import fleet, server  # noqa: E402

LANES = ["vela", "mizar"]


class _Herdr:
    """Stands in for fleet._herdr_run: answers a pane read with `screen`, records every call."""

    def __init__(self, screen):
        self.screen, self.calls = screen, []

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["pane", "read"]:
            return self.screen
        return ""

    def sent(self):
        return [c for c in self.calls if c[:2] in (["pane", "send-text"], ["pane", "send-keys"])]


@pytest.fixture
def st(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    for k in ("COMMAND_BRIDGE_DEAF_S", "COMMAND_BRIDGE_DEAF_ALERT", "COMMAND_BRIDGE_DEAF_NUDGE"):
        monkeypatch.delenv(k, raising=False)
    s = server.TunnelState("t", token=None, gate_enabled=False)
    s.teams = {"vela": ["mizar"]}
    s.liaisons = {}
    return s


def _brief(st, lane, secs_ago):
    at = _dt.datetime.fromtimestamp(time.time() - secs_ago).astimezone().isoformat(timespec="seconds")
    st.lane_briefs.setdefault(lane, []).append({"text": "made-up brief", "at": at})


def _check(st, inputs):
    asyncio.run(server._deaf_check(st, LANES, inputs, _Loop()))


class _Loop:
    async def run_in_executor(self, _ex, fn, *args):
        return fn(*args)


def _idle(pane="wX:p1", state="idle"):
    return {"mizar": {"state": state, "pane": pane}}


def test_a_deaf_worker_is_told_to_its_lead_once_and_nudged_once_at_an_empty_prompt(st, monkeypatch):
    h = _Herdr(_screen(SUGGESTION))
    monkeypatch.setattr(fleet, "_herdr_run", h)
    _brief(st, "mizar", 300)
    _check(st, _idle())
    q = st.lane_alerts.get("vela") or []
    assert [(a["kind"], a["lane"], a["briefs"]) for a in q] == [("lane_deaf", "mizar", 1)]
    assert st.snapshot()["lane_alerts_urgent"] == {"vela": 1}, "a deaf lane wakes its lead"
    sent = h.sent()
    assert sent[0][:3] == ["pane", "send-text", "wX:p1"] and "watch --lane mizar" in sent[0][3]
    assert "made-up brief" not in sent[0][3], "the count and the command, never the brief"
    assert sent[1] == ["pane", "send-keys", "wX:p1", "enter"]
    _check(st, _idle())                                            # the same episode: nothing again
    assert len(st.lane_alerts["vela"]) == 1 and len(h.sent()) == 2
    got = _take(st, "vela")                                        # still deaf: delivered
    assert [a["kind"] for a in got["alerts"]] == ["lane_deaf"] and got["dropped"] == 0


def _take(st, lane):
    class _Req:
        app = {"state": st}
        remote, query, headers = "127.0.0.1", {}, {}

        async def json(self):
            return {"lane": lane}

    return json.loads(cast(bytes, asyncio.run(server.handle_alerts_take(cast(Any, _Req()))).body))


def test_never_typed_over_typing_nor_into_a_turn_and_never_before_the_limit(st, monkeypatch):
    h = _Herdr(_screen(TYPED))
    monkeypatch.setattr(fleet, "_herdr_run", h)
    _brief(st, "mizar", 60)
    _check(st, _idle())
    assert h.calls == [] and not st.lane_alerts, "60 s is not deaf yet"
    st.lane_briefs.clear()
    _brief(st, "mizar", 300)
    _check(st, _idle())
    assert h.sent() == [], "something typed in the box"
    _check(st, _idle(state="working"))
    assert h.sent() == [] and len(h.calls) == 1, "a turn running: the screen is not even read"
    h.screen = _screen(EMPTY)                                      # the box emptied: the nudge goes now
    _check(st, _idle())
    assert len(h.sent()) == 2


def test_a_watching_lane_is_not_deaf_and_an_isolated_run_types_nothing(st, monkeypatch):
    calls = []
    monkeypatch.setattr(fleet, "_herdr_run", lambda args: calls.append(args))   # no herdr: every call None
    _brief(st, "mizar", 300)
    st.watching_lanes.add("mizar")
    _check(st, _idle())
    assert not st.lane_alerts and calls == []
    st.watching_lanes.clear()
    _check(st, _idle())
    assert [c[:2] for c in calls] == [["pane", "read"]], "read failed: nothing sent"
    assert st.deaf_tracker.nudged == set(), "not marked: the next pass tries again"


def test_a_deaf_alert_is_dropped_at_take_once_the_lane_hears(st, monkeypatch):
    monkeypatch.setattr(fleet, "_herdr_run", _Herdr(_screen(EMPTY)))
    _brief(st, "mizar", 300)
    _check(st, _idle())
    st.lane_briefs.clear()                                         # its watch took them
    _check(st, _idle())
    got = _take(st, "vela")
    assert got["alerts"] == [] and got["dropped"] == 1


def test_each_half_turns_off(st, monkeypatch):
    h = _Herdr(_screen(EMPTY))
    monkeypatch.setattr(fleet, "_herdr_run", h)
    monkeypatch.setenv("COMMAND_BRIDGE_DEAF_ALERT", "0")
    monkeypatch.setenv("COMMAND_BRIDGE_DEAF_NUDGE", "0")
    _brief(st, "mizar", 300)
    _check(st, _idle())
    assert not st.lane_alerts and h.calls == []
