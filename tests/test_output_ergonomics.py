"""Spec 061 — every result carries only what the agent's next action needs. AC1-AC4.

Measured on what the CLI actually PRINTS (`main`, compact JSON, keys ordered), against a scripted
two-lane server: no server is started and the session directory is the test's own.

The 10-27 audit is the reason each of these exists. Agents read every `watch`/`say`/`status` into
context, most of it was prose they had already seen, so they cut the output short — and a cut hid a
refused `say` while JJ asked "can you hear me?" twice. Budgets (AC1) keep the prose from creeping
back; AC2 makes `next` worth following; AC3/AC4 make a refusal impossible to miss.
"""
import json
import shlex

import pytest

import command_bridge.cli as cli
from command_bridge import config

LANES = ["magnus", "atlas"]
CURSOR = 16177
SHORT_TURN = {"id": CURSOR + 1, "session": "main", "t_start": 623.78, "t_end": 626.12,
              "text": "Hey Magnus, can you hear me?", "addressed": True, "reason": "wake",
              "final": True, "wall": "2026-10-27T10:53:56-04:00", "lane": "magnus"}

# The internal maps `status --debug` keeps: the default must not grow with them.
_BIG = {f"lane_map_{i}": dict.fromkeys(LANES, i) for i in range(40)}


def _status(**kw):
    s = {"running": True, "session": "main", "active_session": "main", "clients": 1,
         "capturing": True, "channel_open": True, "muted": False, "verbose": True,
         "lanes": list(LANES), "lane": "magnus", "default_lane": "magnus", "watching_lanes": [],
         "lane_watch_ids": {}, "user_speaking": False, "speech_active": False,
         "speech_pending": 0, "agent_state": "idle", "last_error": None, "liaisons": {},
         "teams": {}, "last_turn_id": CURSOR, "consumed_cursor": CURSOR, "pid": 4242,
         "url": "http://127.0.0.1:8765/?token=t", "phone": {"ready": True,
                                                         "reachable_from": "the internet"},
         **_BIG}
    s.update(kw)
    return s


def _canvas_status():
    frames = [{"id": f"frame-{i}", "kind": "markdown", "file": f"frame-{i}.md",
               "wall_of_text": "this frame is 242 words of mostly prose — the canvas is for "
                               "SHOWING, not text. " * 3,
               "min_font_px": None, "readable": None, "fit_scale": None} for i in range(40)]
    return {"session": "main", "live_lane": "magnus", "clients": 1,
            "lanes": dict.fromkeys(LANES, frames), "folder": "C:/sessions/main.canvas/magnus",
            "shown": {}}


class Server:
    """A scripted server that answers the paths the CLI asks for, and refuses a laneless `say` on
    this two-lane session exactly as the real `handle_say` does."""

    def __init__(self, say_result=None):
        self.say_result = say_result
        self.status = _status()

    def __call__(self, session, path, payload=None):
        if path == "/status":
            return dict(self.status)
        if path.startswith("/canvas/status"):
            return _canvas_status()
        if path == "/say":
            if not (payload or {}).get("lane"):
                return {"error": "refusing to speak without a lane", "code": "no_lane",
                        "remedy": 'command-bridge say --lane <yours> "…"', "lanes": LANES}
            return dict(self.say_result or {"queued": True, "async": True, "unread": [],
                                            "unread_count": 0, "cursor": CURSOR})
        return {}


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))
    srv = Server()
    monkeypatch.setattr(cli, "_request", srv)
    monkeypatch.setattr(cli, "read_runtime", lambda s: None)      # no push stream, no pid file
    monkeypatch.setattr(cli.store, "watch", lambda *a, **k: ([], a[1] if len(a) > 1 else CURSOR))
    return srv


def run(capsys, *argv):
    """The CLI as an agent runs it: (printed text, parsed result). A watch prints plain lines (spec 072), so the budgets
    here measure those, and its result is the one the renderer was given."""
    given, render = [], cli.watch_text.render
    cli.watch_text.render = lambda result: given.append(json.loads(json.dumps(result))) or render(result)
    try:
        cli.main(list(argv))
    finally:
        cli.watch_text.render = render
    out = capsys.readouterr().out.strip()
    return out, given[-1] if given else json.loads(out)


def _hand_over(monkeypatch, turns):
    handed = {"done": False}

    def log(sess, cursor, timeout=0.0, addressed_only=True, lane=None, default_lane=None):
        if not handed["done"]:
            handed["done"] = True
            return list(turns), turns[-1]["id"]
        return [], cursor
    monkeypatch.setattr(cli.store, "watch", log)


def _unread_refusal(lane="magnus"):
    return {"spoke": False,
            "error": "refusing to speak: he said 1 thing(s) you have not read. Nothing was "
                     "synthesized and nothing was queued — he did not hear this.",
            "code": config.UNREAD_REFUSAL_CODE,
            "remedy": f"command-bridge watch --session main --lane {lane} --since {CURSOR}",
            "unread": [dict(SHORT_TURN)], "unread_count": 1, "since": CURSOR,
            "last_turn_id": CURSOR + 1, "refusal_repeat": 0, "marked_read": True,
            "cursor": CURSOR + 1}


# ------------------------------------------------------------------------- AC1: the budgets
#
# Measured in the STEADY STATE — the second call of a branch in a session. The first carries the
# branch's `next_why` (and a state's first `hint`) once, by design; it is the repeats that ran to
# thousands a week, and those are what the budget holds.

# (`now`, the time on every result, is 17 characters; only the say line had no room for it.)
BUDGETS = {"watch_quiet": 150, "watch_one_turn": 250, "say_ok": 137, "say_refused": 400,
           "status_default": 800}


def test_ac1_watch_quiet(server, capsys):
    argv = ("watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")
    run(capsys, *argv)
    text, out = run(capsys, *argv)
    assert out["reason"] == "quiet"
    assert len(text) <= BUDGETS["watch_quiet"], f"{len(text)}: {text}"


def test_ac1_watch_with_one_short_turn(server, capsys, monkeypatch):
    argv = ("watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")
    _hand_over(monkeypatch, [dict(SHORT_TURN)])
    run(capsys, *argv)
    _hand_over(monkeypatch, [dict(SHORT_TURN)])
    text, out = run(capsys, *argv)
    assert out["turns"] == [{"id": CURSOR + 1, "text": "Hey Magnus, can you hear me?",
                             "at": "10:53:56"}]
    assert len(text) <= BUDGETS["watch_one_turn"], f"{len(text)}: {text}"


def test_ac1_say_ok(server, capsys):
    argv = ("say", "--lane", "magnus", "--now", "on it")
    run(capsys, *argv)
    text, out = run(capsys, *argv)
    assert out["spoke"] == "queued"
    assert len(text) <= BUDGETS["say_ok"], f"{len(text)}: {text}"


def test_ac1_say_refused(server, capsys):
    server.say_result = _unread_refusal()
    argv = ("say", "--lane", "magnus", "--now", "on it")
    run(capsys, *argv)
    text, out = run(capsys, *argv)
    assert out["spoke"] is False and out["code"] == config.UNREAD_REFUSAL_CODE
    assert len(text) <= BUDGETS["say_refused"], f"{len(text)}: {text}"


def test_ac1_status_default(server, capsys):
    text, out = run(capsys, "status")
    assert out["url"] and out["phone"]["ready"] is True and out["canvas"]["folder"]
    assert len(text) <= BUDGETS["status_default"], f"{len(text)}: {text}"
    # and everything is still reachable behind its flag
    assert len(run(capsys, "status", "--debug")[0]) > 10 * BUDGETS["status_default"]
    frames = run(capsys, "status", "--canvas")[1]["canvas"]["frames"]
    assert frames[0] == {"id": "frame-0", "problem": "wall_of_text: 242 words"}


# ------------------------------------------------------- AC2: every `next`, run verbatim, is accepted

def _collect_nexts(server, capsys, monkeypatch):
    """Every `next` this suite can make the CLI emit on a two-lane session, by lane-scoped calls."""
    seen = []
    clip = {"queued": True, "id": "clip-1", "held_for": 0.9, "held_for_speech": False,
            "delivered": True, "reason": None, "unread": [], "unread_count": 0, "cursor": CURSOR}
    say_results = [
        {"queued": True, "async": True, "unread": [], "unread_count": 0, "cursor": CURSOR},
        dict(clip),
        {**clip, "held_for": 3.4, "held_for_speech": True},
        {**clip, "delivered": False, "reason": "no_client"},
        {**clip, "delivered": False, "held_off_lane": True, "reason": "off_lane"},
        {**clip, "queued": False, "delivered": False, "dropped": "newer_turn", "reason": "dropped"},
        {**clip, "unread": [dict(SHORT_TURN)], "unread_count": 1},
        _unread_refusal(),
    ]
    for result in say_results:
        server.say_result = result
        seen.append(run(capsys, "say", "--lane", "magnus", "hi")[1])
    statuses = [_status(), _status(clients=0), _status(channel_open=False),
                _status(capturing=False), _status(muted=True), _status(verbose=False)]
    for st in statuses:
        server.status = st
        seen.append(run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")[1])
        seen.append(run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply",
                        "--context")[1])
        _hand_over(monkeypatch, [dict(SHORT_TURN)])
        seen.append(run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")[1])
        monkeypatch.setattr(cli.store, "watch", lambda *a, **k: ([], a[1]))
    server.status = _status()
    return [r["next"] for r in seen if r.get("next")]


def test_ac2_every_next_run_verbatim_is_accepted(server, capsys, monkeypatch):
    nexts = _collect_nexts(server, capsys, monkeypatch)
    assert len(nexts) >= 15, nexts
    server.say_result = None
    refused = []
    for command in nexts:
        assert "<" not in command and "`" not in command, command
        argv = shlex.split(command)
        assert argv[0] == "command-bridge", command
        if argv[1] == "watch":
            argv.append("--reply")        # answer at once; the flag changes WHEN, never whether
        _, out = run(capsys, *argv[1:])
        if out.get("code") == "no_lane":
            refused.append(command)
    assert not refused, f"`next` that a two-lane session refuses: {refused}"


def test_ac2_a_watch_with_context_keeps_it(server, capsys):
    out = run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply", "--context")[1]
    # No --since: a lane's watch re-arms with the bare line (vela 2026-11-13).
    assert out["next"] == "command-bridge watch --lane magnus --context"


# ----------------------------------------------------- AC3: a refused, discarded `say` is reported

def test_ac3_a_refused_say_shows_up_in_the_next_watch(server, capsys):
    server.say_result = _unread_refusal()
    cli.main(["say", "--lane", "magnus", "--now", "can you hear me"])
    capsys.readouterr()                                     # the agent piped it to Out-Null

    out = run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")[1]
    assert [u["code"] for u in out["unspoken"]] == [config.UNREAD_REFUSAL_CODE]
    assert len(out["unspoken"][0]["at"]) == 8               # HH:MM:SS
    again = run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")[1]
    assert "unspoken" not in again, "reported once"


def test_ac3_it_is_reported_to_its_own_lane_only(server, capsys):
    server.say_result = _unread_refusal("atlas")
    cli.main(["say", "--lane", "atlas", "--now", "hello"])
    capsys.readouterr()

    mine = run(capsys, "watch", "--lane", "magnus", "--since", str(CURSOR), "--reply")[1]
    theirs = run(capsys, "watch", "--lane", "atlas", "--since", str(CURSOR), "--reply")[1]
    assert "unspoken" not in mine and theirs["unspoken"][0]["code"] == config.UNREAD_REFUSAL_CODE


# ------------------------------------------- AC4: a refusal cut at 120 chars keeps code + remedy

@pytest.mark.parametrize("refusal", [
    _unread_refusal(),
    {"spoke": False, "error": "refusing to speak: he is speaking to you right now. Nothing was "
                              "synthesized or queued — he did not hear this.",
     "code": config.SPEAKING_REFUSAL_CODE, "since": CURSOR, "partial": "and another thing",
     "remedy": f"command-bridge watch --session main --lane magnus --since {CURSOR} --reply",
     "live_lane": "magnus"},
    {"spoke": False, "error": "liaison mode: magnus speaks to him through vega. Nothing was "
                              "synthesized or queued.",
     "code": "liaison_mode", "liaison": "vega", "liaisons": ["vega"], "lane": "magnus",
     "remedy": 'command-bridge brief --session main --lane vega "[from magnus] …"',
     "hint": "Write what he needs to know and brief vega."},
], ids=["unread_turns", "user_speaking", "liaison_mode"])
def test_ac4_a_refusal_cut_to_120_chars_keeps_code_and_remedy(server, capsys, refusal):
    server.say_result = refusal
    text, out = run(capsys, "say", "--lane", "magnus", "hi")
    cut = text[:120]
    assert f'"code":"{out["code"]}"' in cut, cut
    assert '"remedy":"command-bridge ' in cut, cut
    assert list(out)[:3] == ["spoke", "code", "remedy"]
    assert list(out)[-1] in ("error", "hint", "next_why")


def test_the_liaison_refusal_is_not_called_clean(server, capsys):
    """FR10: it used to fall through to the success branch — "this one was clean" and `<cursor>`."""
    server.say_result = {"spoke": False, "error": "liaison mode", "code": "liaison_mode",
                         "remedy": 'command-bridge brief --session main --lane vega "[from magnus] …"'}
    text, out = run(capsys, "say", "--lane", "magnus", "hi")
    assert "clean" not in text and "<" not in text and "next" not in out
