"""`next` is the runnable command; its rationale goes out once. Spec 061 FR3 (superseding spec 011's).

**The field is load-bearing.** On 2026-08-19 `next` named the exact command to run at a moment the
agent's own reasoning was wrong, and following it was the only thing that worked. Spec 011 then cut
the rationale on a REPEAT — the same branch as the command's previous call — and the 10-27 audit
measured why that was not enough: a conversation alternates turns -> quiet -> turns, so 4,558 of
4,676 long forms in a week were text the session had already received. And the command itself was
not runnable on a multi-lane session: it dropped `--lane`, so 6,243 of 6,509 lane-scoped `say`
results handed back a `watch` that `no_lane` refuses.

So: `next` is the command and nothing else, with `--session` (off the default), `--lane` and the
listening flags filled in. Its rationale is `next_why`, sent once per session, lane and branch.

🔴 EVERY TEST IN THIS FILE ISOLATES THE SESSION DIRECTORY. The memo is persisted in the session dir,
which on a developer machine is the LIVE session's.
"""
import json
import shlex
import types

import pytest

import command_bridge.cli as cli
from command_bridge import config

SESSION = "s"
CURSOR = 1354


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """No test here reads or writes the real sessions/ directory. See the module docstring."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))


# --------------------------------------------------------------------------- the states

def _live(**kw):
    """A `/status` snapshot from a healthy server with nobody talking."""
    base = {"clients": 1, "capturing": True, "muted": False, "channel_open": True,
            "verbose": False, "running": True, "watch_open": False,
            "user_speaking": False, "speech_active": False, "speech_pending": 0}
    base.update(kw)
    return base


def _turn(tid=CURSOR, text="hello"):
    return {"id": tid, "session": SESSION, "text": text, "addressed": True, "final": True}


# Every branch `_next_branch` can select, as (id, turns, live).
WATCH_BRANCHES = [
    ("no_server", [], None),
    ("no_clients", [], _live(clients=0)),
    ("channel_closed", [], _live(channel_open=False)),
    ("orb_off", [], _live(capturing=False)),
    ("muted", [], _live(muted=True)),
    ("turns", [_turn()], _live()),
    ("quiet", [], _live()),
]

# And every branch `cmd_say`'s next-builder can select, as (id, what the server returned, --now).
_CLIP = {"queued": True, "id": "clip-1", "seconds": 1.0, "held_for": 0.9,
         "held_for_speech": False, "delivered": True, "reason": None,
         "unread": [], "unread_count": 0, "cursor": CURSOR, "running": True}

SAY_BRANCHES = [
    ("refused", {"error": "refusing", "code": cli.config.UNREAD_REFUSAL_CODE, "spoke": False,
                 "remedy": f"command-bridge watch --session {SESSION} --since {CURSOR - 1}",
                 "unread": [{"id": CURSOR, "text": "wait"}], "unread_count": 1,
                 "since": CURSOR - 1, "last_turn_id": CURSOR}, False),
    ("refused_read", {"error": "refusing", "code": cli.config.UNREAD_REFUSAL_CODE, "spoke": False,
                      "remedy": f"command-bridge watch --session {SESSION} --since {CURSOR - 1}",
                      "unread": [{"id": CURSOR, "text": "wait"}], "unread_count": 1,
                      "since": CURSOR - 1, "marked_read": True, "cursor": CURSOR}, False),
    ("unread_race", {**_CLIP, "unread_count": 1, "held_for": 3.4, "held_for_speech": True}, False),
    ("unread_skipped", {**_CLIP, "unread_count": 1}, False),
    ("async", {**_CLIP, "async": True}, True),
    ("undelivered", {**_CLIP, "delivered": False, "reason": "no_client"}, False),
    ("held_speech", {**_CLIP, "held_for": 3.4, "held_for_speech": True}, False),
    ("held_off_lane", {**_CLIP, "delivered": False, "held_off_lane": True, "reason": "off_lane"},
     False),
    ("dropped", {**_CLIP, "queued": False, "delivered": False, "dropped": "newer_turn",
                 "reason": "dropped"}, False),
    ("clean", dict(_CLIP), False),
]


# --------------------------------------------------------------------------- the drivers

def _say(monkeypatch, server_says, now=False, session=SESSION, lane=None):
    """One `say`, against a server that returns exactly `server_says`. No server is contacted."""
    monkeypatch.setattr(cli, "_request", lambda *a, **k: dict(server_says))
    return cli.cmd_say(types.SimpleNamespace(
        session=session, text="hi", voice=None, now=now, lane=lane))


def _watch(monkeypatch, live, turns=(), session=SESSION, lane=None, **flags):
    """One `watch`, against a scripted `/status` and a scripted log. No server is contacted."""
    monkeypatch.setattr(cli, "_request",
                        lambda s, path, payload=None: dict(live) if path == "/status" else {})
    handed = {"done": False}

    def log(sess, cursor, timeout=0.0, addressed_only=True, lane=None, default_lane=None):
        if turns and not handed["done"]:
            handed["done"] = True
            return list(turns), turns[-1]["id"]
        return [], cursor

    monkeypatch.setattr(cli.store, "watch", log)
    return cli.cmd_watch(types.SimpleNamespace(
        session=session, since=CURSOR - 1, timeout=0.0, force=False, all_turns=False, lane=lane,
        **flags))


# ----------------------------------------------------------------- the rationale goes out once

def test_the_first_call_carries_the_rationale_and_the_second_does_not(monkeypatch):
    first = _say(monkeypatch, {**_CLIP, "async": True}, now=True)
    second = _say(monkeypatch, {**_CLIP, "async": True}, now=True)

    assert "fire-and-forget" in first["next_why"]
    assert "next_why" not in second
    assert first["next"] == second["next"] == f"command-bridge watch --session {SESSION} --since {CURSOR}"


def test_the_memo_is_keyed_by_session_lane_and_branch_not_by_the_previous_call(monkeypatch):
    """THE CASE SPEC 011'S RULE GOT WRONG: turns -> quiet -> turns. The previous-call rule saw the
    branch change twice and re-sent the full rationale the second time."""
    w1 = _watch(monkeypatch, _live(), turns=[_turn()])
    w2 = _watch(monkeypatch, _live())
    w3 = _watch(monkeypatch, _live(), turns=[_turn()])

    assert "next_why" in w1
    assert "next_why" not in w2, "the quiet branch has nothing to explain"
    assert "next_why" not in w3, "turns again, in the same session: already said"


def test_another_lane_is_another_agent_and_hears_it_once_too(monkeypatch):
    mine = _watch(monkeypatch, _live(), turns=[_turn()], lane="magnus")
    theirs = _watch(monkeypatch, _live(), turns=[_turn()], lane="atlas")

    assert "next_why" in mine and "next_why" in theirs


def test_a_branch_that_moved_gets_its_own_rationale(monkeypatch):
    _watch(monkeypatch, _live(), turns=[_turn()])
    moved = _watch(monkeypatch, _live(muted=True))

    assert "muted" in moved["next_why"]


def test_the_rationale_is_due_again_after_the_resend_window(monkeypatch):
    """A session outlives the agent on a lane; the next one has not read it."""
    _say(monkeypatch, {**_CLIP, "async": True}, now=True)
    state = cli._session_state(SESSION)
    aged = {k: v - config.NEXT_WHY_RESEND_S - 1 for k, v in state["next_why_sent"].items()}
    cli._update_session_state(SESSION, next_why_sent=aged)

    assert "next_why" in _say(monkeypatch, {**_CLIP, "async": True}, now=True)


# --------------------------------------------------- `next` is the command, and it is runnable

def _parses(command: str):
    argv = shlex.split(command)
    assert argv[0] == "command-bridge", command
    return cli.build_parser().parse_args(argv[1:])


def test_every_next_is_a_bare_command_that_parses(monkeypatch):
    """No prose, no backticks, no `<placeholder>`: it parses as a real invocation."""
    offenders = []
    for branch, turns, live in WATCH_BRANCHES:
        got, cmd, _why = cli._next_branch(turns, live, CURSOR,
                                          types.SimpleNamespace(session=SESSION, lane="magnus"))
        assert got == branch
        if "<" in cmd or "`" in cmd:
            offenders.append(f"watch/{branch}: {cmd!r}")
        args = _parses(cmd)
        if args.cmd in ("watch", "say") and args.lane != "magnus":
            offenders.append(f"watch/{branch}: lost --lane in {cmd!r}")
    for branch, server_says, now in SAY_BRANCHES:
        out = _say(monkeypatch, server_says, now=now, lane="magnus")
        for field in ("next", "remedy"):
            cmd = out.get(field)
            if not cmd:
                continue
            if "<" in cmd or "`" in cmd:
                offenders.append(f"say/{branch}/{field}: {cmd!r}")
            if field == "next" and _parses(cmd).lane != "magnus":
                offenders.append(f"say/{branch}: lost --lane in {cmd!r}")
    assert not offenders, "\n  ".join([""] + offenders)


def test_a_watch_keeps_its_own_listening_flags(monkeypatch):
    """The audit: 624 `watch --context` results returned a `next` without `--context`."""
    out = _watch(monkeypatch, _live(), lane="vega", context=True, background=True, idle=None,
                 fleet=True)

    # No --since: a lane's watch re-arms with the bare line (vela 2026-11-13).
    assert out["next"] == (f"command-bridge watch --session {SESSION} --lane vega "
                           "--context --fleet --background")


def test_a_say_reuses_the_flags_of_its_lanes_last_watch_but_never_background(monkeypatch):
    _watch(monkeypatch, _live(), lane="vega", context=True, background=True)
    said = _say(monkeypatch, {**_CLIP, "async": True}, now=True, lane="vega")

    assert said["next"] == f"command-bridge watch --session {SESSION} --lane vega --since {CURSOR} --context"


def test_the_default_session_needs_no_flag(monkeypatch):
    said = _say(monkeypatch, {**_CLIP, "async": True}, now=True, session=config.DEFAULT_SESSION,
                lane="magnus")

    assert said["next"] == f"command-bridge watch --lane magnus --since {CURSOR}"


def test_a_refusal_carries_its_remedy_and_no_duplicate_next(monkeypatch):
    out = _say(monkeypatch, SAY_BRANCHES[0][1])

    assert out["remedy"].startswith("command-bridge watch") and "next" not in out


def test_the_two_exception_payloads(monkeypatch):
    """`watch_open` has nothing to run, so no `next` at all; the speech `ceiling` is an event, so its
    warning rides every time."""
    monkeypatch.setattr(cli, "_request",
                        lambda s, path, payload=None: _live(watch_open=True)
                        if path == "/status" else {})
    busy = cli.cmd_watch(types.SimpleNamespace(
        session=SESSION, since=CURSOR, timeout=0.0, force=False, all_turns=False))
    assert busy["reason"] == "watch_open" and "next" not in busy
    assert "running wait has it" in busy["hint"]

    monkeypatch.setattr(cli, "WATCH_SPEECH_MAX_S", 0.0)
    monkeypatch.setattr(cli, "_request",
                        lambda s, path, payload=None: _live(watch_open=False, speech_active=True)
                        if path == "/status" else {})
    monkeypatch.setattr(cli.store, "watch", lambda *a, **k: ([], CURSOR))
    for _ in range(2):
        ceiling = cli.cmd_watch(types.SimpleNamespace(
            session=SESSION, since=CURSOR, timeout=0.0, force=False, all_turns=False))
        assert ceiling["reason"] == "ceiling"
        assert ceiling["next"] == f"command-bridge watch --session {SESSION} --since {CURSOR}"
        assert "NOT permission to reply" in ceiling["next_why"]


# --------------------------------------------------------- the shared file (spec 011 AC20 / TC5)

def test_writing_the_why_memo_preserves_the_backoff_streak():
    cli._set_empty_streak(SESSION, 7)
    assert cli._why_due(SESSION, "watch::quiet")

    assert cli._empty_streak(SESSION) == 7
    assert not cli._why_due(SESSION, "watch::quiet")


def test_writing_the_backoff_streak_preserves_the_why_memo():
    assert cli._why_due(SESSION, "say::clean")
    cli._set_empty_streak(SESSION, 3)

    assert not cli._why_due(SESSION, "say::clean")
    assert cli._empty_streak(SESSION) == 3


def test_a_garbled_file_still_reads_as_no_state(tmp_path):
    (tmp_path / f"{SESSION}.watch.json").write_text("{not json", encoding="utf-8")

    assert cli._empty_streak(SESSION) == 0
    assert cli._why_due(SESSION, "watch::quiet")


def test_no_payload_carries_the_retired_marker(monkeypatch):
    for branch, server_says, now in SAY_BRANCHES:
        for _ in range(2):
            assert "next_repeated" not in json.dumps(_say(monkeypatch, server_says, now=now)), branch


def test_describe_documents_next_and_next_why():
    for command in ("watch", "say"):
        returns = cli.DESCRIBE["commands"][command]["returns"]
        assert "next_why" in returns and "next_repeated" not in returns
        assert "verbatim" in returns["next"]


def test_the_session_flag_is_back_on_describe_with_the_omit_it_rule():
    """`--session` was dropped from the agent surface on 2026-09-04 (one session only). Spec 059 FR5
    puts it BACK — one server now holds several sessions — and every command that takes it says the
    same rule: omit it unless told to work in another session; no flag means the default session."""
    out = cli.cmd_describe(types.SimpleNamespace(session="dev"))
    carrying = {n: s["args"]["--session"] for n, s in out["commands"].items()
                if isinstance(s, dict) and isinstance(s.get("args"), dict) and "--session" in s["args"]}
    assert "watch" in carrying and "say" in carrying and "session" in carrying
    for name, text in carrying.items():
        if name == "serve":
            continue
        assert "OMIT IT unless you were told to work in another session" in text, name
        assert config.DEFAULT_SESSION in text, name
    assert "session" in out["sessions"] and "lane" in out["sessions"]
    assert cli.build_parser().parse_args(["watch", "--session", "other", "--since", "1"]).session == "other"
    assert cli.build_parser().parse_args(["watch", "--since", "1"]).session == config.DEFAULT_SESSION
