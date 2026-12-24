"""One wait, gated on speech. `watch` is its only name — spec 007 removed the second.

The two commands this replaces were one job with two hard-coded schedules — `watch` backing off
30s->9min, `drain` collapsing 5/3/2 — and **both were clocks standing in for a signal the server
already publishes**. Choosing between them under time pressure is a decision an agent gets wrong;
it happened twice in the session that produced spec 005, costing a 30-second rung each time.

Every test here pins one of three things:

* **the gate** — the wait returns ONLY at a moment when he is not speaking, and the two speech
  signals are not interchangeable: `speech_active` (the server's segmenter, late and
  authoritative) may END the wait, while `user_speaking` (the client's microphone level, early and
  noisy, and it drops during gaps INSIDE a sentence) may only EXTEND it. Returning on the first
  `false` from either is the naive version and it cuts him off mid-sentence;
* **the collapse** — ONE implementation under ONE name. It was three names, then two kept "for a
  release", and the tests here pinned that the aliases could not drift. They now pin that the
  aliases are GONE and that a caller holding an old spelling is handed the new invocation rather
  than argparse's `invalid choice`;
* **the honest exits** — a ceiling, a dead server and a concurrent waiter are each reported as
  themselves and never as permission to speak.

Deliberately NOT here any more: the collapsing ladder, `--waits`, `--max-seconds` and
`_parse_waits`. They configured a schedule that no longer exists. See
specs/005-one-wait-gated-on-speech.md and specs/007-the-tool-enforces-the-loop.md.
"""
import argparse
import json
import sys
import threading
import time
import types

import pytest

import command_bridge.cli as cli
from command_bridge import config


@pytest.fixture(autouse=True)
def _isolated_streak(tmp_path, monkeypatch):
    """The backoff streak is persisted to disk, so without this the suite writes into the repo's
    real sessions/ directory — and one test's leftover streak changes the next test's ceiling."""
    monkeypatch.setattr(cli.config, "session_dir", lambda: str(tmp_path))


def _args(**kw):
    base = {"session": "s", "since": 5, "force": False, "timeout": 0.3, "all_turns": False}
    base.update(kw)
    return types.SimpleNamespace(**base)


def _quiet(**kw):
    """A status snapshot from a healthy server with nobody talking."""
    base = {"clients": 1, "capturing": True, "muted": False, "channel_open": True,
            "verbose": False, "watch_open": False, "user_speaking": False,
            "speech_active": False, "speech_pending": 0}
    base.update(kw)
    return base


def _turn(tid, text="hello"):
    return {"id": tid, "session": "s", "text": text, "addressed": True, "final": True}


class Fake:
    """A scripted `/status` timeline and a scripted turn log.

    `cmd_wait` reads `/status` twice before the loop — once for the concurrent-waiter guard and
    once for the control baseline — and then once per poll. So `statuses[0]` is the guard,
    `statuses[1]` is the baseline, and everything after is one per iteration. The LAST entry
    repeats forever, which is what lets a test say "and he is quiet from here on".

    `polls` and `timeouts` are the interesting record: asserting only on the RETURN value would
    pass for an implementation that waited thirty seconds before answering.
    """

    def __init__(self, statuses, turns_at=None):
        self.statuses = list(statuses)
        self.turns_at = dict(turns_at or {})
        self.polls = 0
        self.timeouts = []
        self.paths = []

    def request(self, session, path, payload=None):
        self.paths.append(path)
        if path != "/status":
            return {}
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    def watch(self, session, cursor, timeout=0.0, addressed_only=True,
              lane=None, default_lane=None):
        self.timeouts.append(round(timeout, 3))
        turns = self.turns_at.get(self.polls, [])
        self.polls += 1
        if turns:
            return turns, turns[-1]["id"]
        return [], cursor

    def install(self, monkeypatch):
        monkeypatch.setattr(cli, "_request", self.request)
        monkeypatch.setattr(cli.store, "watch", self.watch)
        return self


# ----------------------------------------------------------------- the gate


def test_it_returns_on_the_first_quiet_poll_with_no_rung(monkeypatch):
    """FR2/AC7. Nothing is added on top of the segmenter's own end-of-utterance delay.

    The old drain spent 5+3+2 seconds re-deriving a fact the speech signals already carry. Here a
    turn lands and he is quiet, so the wait hands it over on that same poll.
    """
    fake = Fake([_quiet()], turns_at={0: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert out["finished"] is True and out["reason"] == "turns"
    assert [t["id"] for t in out["turns"]] == [6]
    assert fake.polls == 1, "one poll — a rung here would be a ladder by another name"


def test_the_leading_signal_alone_may_not_end_the_wait(monkeypatch):
    """TC1/AC5. `user_speaking` is the CLIENT's microphone level with a 700 ms hangover, and it
    drops during gaps inside a sentence — so a return authorised by it going false is a return
    authorised by a breath. It may only ever extend."""
    fake = Fake(
        [_quiet(),                              # guard
         _quiet(user_speaking=True),            # baseline: he is talking
         _quiet(user_speaking=True),            # poll 1: still talking -> hold
         _quiet(user_speaking=True),            # poll 2: still talking -> hold
         _quiet()],                             # poll 3: quiet -> return
        turns_at={0: [_turn(6)]},
    ).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert fake.polls == 3, "it must not return while the client says he is talking"
    assert out["finished"] is True
    assert "user_speaking" not in out, "false is the default, and defaults are left out (spec 061)"


def test_the_lagging_signal_alone_also_holds_the_wait(monkeypatch):
    """TC1/AC6. `speech_active` is the server's segmenter — it goes false only after the full
    end-of-utterance silence AND the turn model agreeing he sounded finished. It is the
    authoritative one, and it holds the wait on its own too."""
    fake = Fake(
        [_quiet(), _quiet(speech_active=True), _quiet(speech_active=True), _quiet()],
        turns_at={0: [_turn(6)]},
    ).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert fake.polls == 2
    assert out["finished"] is True


def test_pending_transcription_holds_the_wait_though_both_signals_are_quiet(monkeypatch):
    """AC8, and it is the failure with no visible symptom.

    Between the segmenter closing an utterance and the turn reaching the log — 1-2 s, up to ~13 s
    on long dictation — both booleans read false while he has in fact just spoken and nobody has
    the words. Returning there is not interrupting him; it is answering without having heard him.
    """
    fake = Fake(
        [_quiet(), _quiet(speech_pending=1), _quiet(speech_pending=1), _quiet()],
        turns_at={0: [_turn(6)]},
    ).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert fake.polls == 2, "speech already spoken and not yet transcribed is still speech"
    assert out["finished"] is True


def test_a_muted_microphone_does_not_wedge_the_wait():
    """The prerequisite the whole gate rests on. Under a speaking-gated wait a signal that lies
    about muting does not merely mis-narrate — it HANGS the tunnel, because the wait never sees
    him stop. Fixed at the source on the server; this pins the CLI's own compatibility guard, for
    an older server that still reports the flag stuck true."""
    assert cli._still_talking({"muted": True, "speech_active": True}) is False
    assert cli._still_talking({"muted": True, "user_speaking": True}) is False
    assert cli._still_talking({"muted": False, "speech_active": True}) is True
    assert cli._still_talking({"muted": False, "user_speaking": True}) is True
    assert cli._still_talking({"muted": False, "speech_pending": 2}) is True
    assert cli._still_talking({"muted": False}) is None
    assert cli._still_talking(None) is None


def test_amplitude_false_gates_on_the_segmenter_not_the_microphone_level():
    """The pre-say gate (2026-09-04). `amplitude=False` drops `user_speaking` — the client's raw
    microphone LEVEL, which trips on any room sound — and keeps only the segmenter's judgement,
    so steady noise no longer holds a reply. On a CURRENT server both segmenter fields are present,
    so amplitude-only sound reads as not-talking."""
    live = {"user_speaking": True, "speech_active": False, "speech_pending": 0}
    assert cli._still_talking(live) is True, "default still counts the mic level"
    assert cli._still_talking(live, amplitude=False) is False, "the gate ignores it"
    assert cli._still_talking({"user_speaking": False, "speech_active": True, "speech_pending": 0},
                              amplitude=False) is True, "real segmented speech still holds"
    assert cli._still_talking({"user_speaking": False, "speech_active": False, "speech_pending": 3},
                              amplitude=False) is True, "speech still transcribing still holds"


def test_amplitude_false_falls_back_to_the_microphone_on_a_pre_segmenter_server():
    """NEVER GO BLIND. A server too old to publish `speech_active`/`speech_pending` would give the
    gate nothing, and reading that as quiet could let the pre-say talk over him. So when no
    segmenter signal exists at all, the gate falls back to amplitude — exactly the old behaviour.
    A current server always carries the segmenter fields, so the fallback never fires there."""
    assert cli._still_talking({"user_speaking": True}, amplitude=False) is True
    assert cli._still_talking({"user_speaking": False}, amplitude=False) is False
    assert cli._still_talking({}, amplitude=False) is None


def test_turns_arriving_do_not_end_the_wait_while_he_is_still_going(monkeypatch):
    """RULE_2: one thought arrives as several turns, and returning on the first answers the wrong
    question. Every round comes back, not just the last — nothing else will replay the earlier
    ones."""
    Fake(
        [_quiet(), _quiet(user_speaking=True), _quiet(user_speaking=True),
         _quiet(user_speaking=True), _quiet()],
        turns_at={0: [_turn(6)], 1: [_turn(7), _turn(8)]},
    ).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert [t["id"] for t in out["turns"]] == [6, 7, 8]
    assert len(out["turns"]) == 3
    assert out["cursor"] == 8, "the next call must resume from the cursor it was handed"


def test_it_polls_fast_while_holding_and_slowly_while_idle(monkeypatch):
    """NFR2. The 200 ms poll is a SAMPLING INTERVAL, not a rung: it does not grow, it does not
    depend on history, and it bounds the measurement error rather than the wait. Polling that fast
    through an eight-hour disconnected wait would be 144,000 requests, so idle keeps its 1 s."""
    fake = Fake([_quiet(), _quiet(user_speaking=True), _quiet(user_speaking=True), _quiet()],
                turns_at={0: [_turn(6)]}).install(monkeypatch)
    cli.cmd_watch(_args(timeout=30.0))
    assert all(t == cli.WATCH_POLL_SPEECH_S for t in fake.timeouts), fake.timeouts

    idle = Fake([_quiet()]).install(monkeypatch)
    cli.cmd_watch(_args(timeout=30.0))
    assert idle.timeouts[0] == cli.WATCH_POLL_IDLE_S


# --------------------------------------------------------------- honest exits


def test_the_ceiling_is_reported_as_itself(monkeypatch):
    """`finished: false` when he was STILL TALKING as time ran out. The ceiling exists so the
    command written to stop an agent interrupting cannot become the hang that stops it answering —
    but a wait that ended because the clock did is not the same fact as silence."""
    monkeypatch.setattr(cli, "WATCH_SPEECH_MAX_S", 0.05)
    Fake([_quiet(), _quiet(user_speaking=True)],
         turns_at={0: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=30.0))

    assert out["reason"] == "ceiling" and out["finished"] is False
    assert len(out["turns"]) == 1, "the turns it already collected must survive the ceiling"
    assert "NOT permission to reply" in out["next_why"]


def test_a_button_moving_comes_back_with_whatever_was_collected(monkeypatch):
    """Mute, the channel, the orb, a page arriving or dying. The old code returned the button
    INSTEAD of the turns; a button can move in the same wait that carried speech."""
    Fake([_quiet(), _quiet(), _quiet(muted=True)],
         turns_at={0: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert out["event"] == "control" and out["changed"] == {"muted": True}
    assert [t["id"] for t in out["turns"]] == [6], "the turns must not be dropped for a button"


def test_a_dead_server_is_never_permission_to_speak(monkeypatch):
    """THE ONE PLACE THE TWO OLD CONTRACTS DISAGREED, and the merge keeps both halves.

    `watch` returned quietly with exit 0, because a caller that treats a quiet tunnel as normal
    must not see a failure; `drain` failed loudly, because an empty payload from it read as "go
    ahead and speak". So: the exit code stays 0, and `finished` goes false — which is the field
    that actually gates the agent's mouth.
    """
    Fake([{"running": False, "error": "no server", "code": "no_server"}]).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert out["reason"] == "no_server" and out["finished"] is False
    assert out.get("running") is not False, "exit code 3 would break every existing watchdog"
    assert out["listening"] is False
    assert "command-bridge serve" in out["hint"]


def test_a_second_waiter_is_refused(monkeypatch):
    """Concurrent waits on one log race for the same turns, so one cursor silently falls behind.
    Refused rather than warned: the caller is normally a watchdog executing a rule, and a rule
    that returns a warning gets followed anyway."""
    Fake([_quiet(watch_open=True)]).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert out["error"] == "a wait is already open on this session"
    assert out["reason"] == "watch_open" and out["finished"] is False
    # `--force` is no longer advertised (retired 2026-10-01); a LANED watch takes over instead.
    assert "running wait has it" in out["hint"] and "next" not in out


def test_force_gets_through_the_refusal(monkeypatch):
    Fake([_quiet(watch_open=True), _quiet()],
         turns_at={0: [_turn(6)]}).install(monkeypatch)
    assert cli.cmd_watch(_args(force=True))["finished"] is True


def test_an_absent_speech_signal_is_admitted_not_assumed(monkeypatch):
    """ABSENT IS NOT FALSE. A server predating these fields cannot answer the question, and
    silently reading that as "he is quiet" would turn the gate into a no-op that always agrees
    with the agent — worse than not checking, because the payload would still say `finished`."""
    old = {"clients": 1, "capturing": True, "muted": False, "channel_open": True,
           "watch_open": False, "verbose": False}
    Fake([old], turns_at={0: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args())

    assert out["user_speaking"] is None
    assert "neither" in out["hint"] and "serve" in out["hint"]


# ------------------------------------------------------- the ladder that remains


def test_speech_resets_the_idle_backoff(monkeypatch):
    """The streak means "nothing has happened for a long time", and he just spoke."""
    Fake([_quiet()], turns_at={0: [_turn(6)]}).install(monkeypatch)
    cli._set_empty_streak("s", 4)
    cli.cmd_watch(_args())
    assert cli._empty_streak("s") == 0


def test_an_empty_foreground_return_leaves_the_wake_count_alone(monkeypatch):
    """A quiet return says he has finished, and only a detached hold counts toward the six wakes
    (4223129, magnus 2026-11-09; `test_a_detached_quiet_hold_counts_toward_the_six` is the other half)."""
    Fake([_quiet()]).install(monkeypatch)
    cli._set_empty_streak("s", 2)
    out = cli.cmd_watch(_args())

    assert out["reason"] == "quiet" and out["finished"] is True
    assert cli._empty_streak("s") == 2


# ------------------------------------------------------------ the collapse


def test_the_waiting_command_reaches_its_handler_through_main(monkeypatch, capsys):
    """THE TEST THAT WOULD HAVE CAUGHT THE OUTAGE.

    Renaming `cmd_watch` to `cmd_wait` left the dispatch table pointing at a name that no longer
    existed. The module still IMPORTED — the table is built inside `main()` — so every test in
    this suite passed while every real invocation raised NameError, and the scheduled watchdog
    firing `command-bridge watch` every minute erred each time.

    The gap was that nothing in the suite ever called `main()` with a real argv. This does.

    It used to loop over `("watch", "drain")` and assert both names reached the same function
    object. Spec 007 removed the second name outright, so there is one name to check and the
    identity half of the assertion has nothing left to compare — what replaced it is
    `test_the_retired_name_is_not_dispatchable_at_all` below, which pins the ABSENCE.
    """
    seen = set()
    monkeypatch.setattr(cli, "cmd_watch", lambda args: seen.add(args.cmd) or {})
    assert cli.main(["watch", "--session", "s", "--since", "1"]) == cli.EXIT_OK
    capsys.readouterr()

    assert seen == {"watch"}, "the waiting command must reach its implementation THROUGH main()"


def test_every_subcommand_the_parser_offers_has_a_handler(monkeypatch):
    """The general form of the same failure. A command that parses and then cannot dispatch is a
    KeyError at the moment of use, which no import check and no unit test would have seen."""
    parser = cli.build_parser()
    sub = next(a for a in parser._actions
               if isinstance(a, argparse._SubParsersAction))
    missing = []
    for name in sub.choices:
        try:
            cli.main([name, "--nonexistent-flag-to-abort-early"])
        except SystemExit:
            pass                      # argparse rejected the flag: the command exists and routes
        except KeyError:
            missing.append(name)
        except Exception:
            pass                      # anything else means it dispatched, which is the point
    assert not missing, f"parser offers commands `main` cannot dispatch: {missing}"


def test_the_canonical_watch_invocation_still_parses():
    """AC11. The loop re-arms with exactly this, and a caller holding it cannot be updated
    atomically with the code — so renaming the waiting command is a live-traffic migration."""
    args = cli.build_parser().parse_args(["watch", "--session", "dev", "--since", "3"])
    # `dev` is the retired default's name and still parses — as the session it became (spec 059).
    assert args.cmd == "watch" and args.session == config.DEFAULT_SESSION and args.since == 3


def test_the_wait_has_no_flag_that_changes_when_it_returns():
    """AC12/AC19/NFR1. `--timeout` bounds the IDLE heartbeat and is a fact about the caller's
    harness; nothing an agent can pass changes when the wait decides he has stopped talking.
    Adding one would recreate the defect being removed."""
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    flags = {o for a in sub.choices["watch"]._actions for o in a.option_strings}

    assert "--waits" not in flags and "--max-seconds" not in flags
    # `--lane` (spec 012) changes WHICH turns come back, never WHEN the wait returns. It is the
    # same kind of flag as `--all-turns`, which this set already allows for the same reason: both
    # filter the result, and neither touches the speech signals the return is gated on. The defect
    # this guard exists to prevent is a caller being able to tune the stopped-talking decision,
    # and no value of `--lane` reaches it.
    #
    # `--reply` (2026-09-14) is allowed for the same reason `--timeout` is: it does NOT touch the
    # speech signals — the STOPPED-TALKING decision (`talking_to_me`) is untouched, and it still
    # HOLDS while he is mid-sentence. It only declares a pre-say check so a QUIET watch resolves
    # immediately instead of backing off — the idle-heartbeat behaviour, the same lane `--timeout`
    # bounds, and exactly what the holds-inference already does when the tunnel can see it.
    # `--background` (2026-10-01) is the same kind again: it sets how long a QUIET wait may hold
    # (the caller is not blocking on it), never when the wait decides he stopped talking.
    # `--timeout` is still parsed, but only to return a `retired_flag` error.
    # `--context` (2026-10-06) adds a second thing worth returning for — context posted with
    # `brief` — and it is gated on the same `talking_to_me` as turns, so it never changes when the
    # wait decides he has stopped talking either.
    # `--idle` (spec 024, 2026-10-08) is the same kind as `--context`: one more thing worth
    # returning for — his silence after this lane's clip — checked only once he is NOT talking to
    # this lane, so it never touches the stopped-talking decision.
    # `--fleet` (spec 025, 2026-10-08) only decorates a return that already happened with the other
    # lanes' working/idle state; it never decides when the wait returns.
    # `--json` (spec 072) only chooses how the result is printed, after the wait is over.
    assert flags == {"-h", "--help", "--session", "--since", "--timeout", "--force",
                     "--json", "--all-turns", "--lane", "--reply", "--background", "--context", "--idle",
                     "--fleet"}


def test_the_retired_name_is_not_dispatchable_at_all(capsys):
    """AC15/AC17. The second waiting command is GONE, not deprecated and not aliased.

    REPLACES TWO TESTS THAT PINNED ITS SURVIVAL: one asserted the retired name still parsed
    `--waits 5,3,2` and reported them as ignored, the other that an unpassed flag was not
    reported. Both were correct while the alias was being kept "for one release" so invocations
    already in circulation would not crash — and that kindness is exactly what kept the hazard
    alive. The two names ran the same code, and the second one is what led an operating guide to
    write them up as two instruments with two waiting strategies and ship a wrong rule.

    What must survive is not the command but the MIGRATION: one failed call that names its own
    replacement, rather than argparse's `invalid choice` and a guess."""
    code = cli.main(["drain", "--session", "dev", "--since", "42"])
    err = capsys.readouterr().err
    payload = json.loads(err)

    assert code == cli.EXIT_USAGE, "a command that does not exist is a usage error"
    assert payload["code"] == "unknown_command"
    assert payload["replaced_by"] == "watch"
    # THE WHOLE POINT: the same call, respelled and runnable, not a list to choose from.
    assert payload["remedy"] == "command-bridge watch --since 42"
    assert "drain" not in payload["commands"]


def test_the_retired_flags_cannot_be_typed_on_the_waiting_command(capsys):
    """They only ever parsed on the command that is gone. Accepting them on `watch` now would be
    the ladder coming back under the surviving name."""
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(
            ["watch", "--session", "s", "--since", "5", "--waits", "5,3,2"])


# ------------------------------------------------------------- the contract


def test_describe_offers_exactly_one_waiting_command():
    """AC16. The contract is where an agent looks for what it may run, so a retired name surviving
    ANYWHERE in this payload — as a command, an alias, an `alias_of`, a `deprecated` note — reads
    as a command that still works.

    REPLACES the test that asserted the alias entry shared `watch`'s own string objects. That was
    a good answer to the wrong question: two entries that can never drift are still two entries,
    and the defect was never that the second description went stale. It was that a second name
    existed to be chosen."""
    cmds = cli.DESCRIBE["commands"]

    assert "wait" not in cmds, "the third name he rejected"
    assert "drain" not in cmds, "and the second one, which is what this spec removed"
    assert "watch" in cmds
    # Not just absent as a KEY — absent from the whole document, including any `alias_of` or
    # `deprecated` field that would name it while claiming to retire it.
    assert "drain" not in json.dumps(cli.DESCRIBE).lower()


def test_the_rules_no_longer_ask_an_agent_to_choose_a_command():
    """AC15. Four sections of the guide existed only to teach the watch/drain distinction, and the
    distinction is what agents got wrong. A tool that cannot be used wrongly beats a rule an agent
    has to remember."""
    assert "`watch`" in cli.DESCRIBE["RULE_1"]
    assert "ONE WAITING COMMAND" in cli.DESCRIBE["RULE_2"]
    assert "GATES SPEAKING, NOT STARTING" in cli.DESCRIBE["RULE_3"]
    for rule in ("RULE_1", "RULE_2", "RULE_3"):
        assert "command-bridge drain" not in cli.DESCRIBE[rule]


def test_the_loop_says_straight_after_the_work_with_no_pre_say_watch():
    """The loop an agent actually follows: `watch`, work, `say`, `watch`. The pre-say watch was
    retired by spec 028 — `say` refuses on its own — and describe kept teaching it after the hints
    stopped. JJ, on agents still running one: *"I thought that was no longer needed,
    and we had retired that."*"""
    lines = cli.DESCRIBE["the_loop"]
    work = next(i for i, ln in enumerate(lines) if "START THE WORK" in ln)
    say = next(i for i, ln in enumerate(lines) if "command-bridge say" in ln)
    waits = [i for i, ln in enumerate(lines) if "command-bridge watch" in ln]

    assert work < say
    assert not any(work < i < say for i in waits), "no watch between the work and the say"
    assert any(i < work for i in waits) and any(i > say for i in waits), "listen before and after"
    assert not any("command-bridge drain" in ln for ln in lines)


def test_describe_says_say_gates_itself_and_teaches_no_pre_say_watch():
    """Every place describe talks about waiting before speaking now says the same thing as the
    `next` hints: `say` refuses on its own, and its `remedy` is the wait. `--reply` still works —
    a refusal's remedy carries it — but it is not taught as a step."""
    d = cli.DESCRIBE
    watch = d["commands"]["watch"]
    for name, text in (("RULE_2", d["RULE_2"]), ("RULE_3", d["RULE_3"]),
                       ("watch.notes", watch["notes"]), ("watch --reply", watch["args"]["--reply"])):
        assert "remedy" in text, f"{name} must say the refusal's remedy is the wait"
        for stale in ("immediately before every `say`", "before you open your mouth",
                      "DECLARE a pre-say", "gating your mouth"):
            assert stale not in text, f"{name} still teaches the pre-say watch: {stale!r}"
    assert "YOU DO NOT ADD THIS YOURSELF" in watch["args"]["--reply"]


# AC14 retired with the watchdog (2026-09-17): it asserted the scheduled prompt taught the current
# `command-bridge watch --since` spelling and no retired name. The prompt is gone; the loop's own
# text carries that spelling and is covered by `test_the_loop_runs_the_same_command...` below.


# ------------------------------------ the pre-reply check must not have a ladder either


def _never_waits(monkeypatch) -> dict:
    """Record every way `cmd_watch` can spend time waiting, so "returns immediately" is checked by
    what the code DID, not by a stopwatch. A wall-clock bound (`elapsed < 0.1`) flaked under load
    (mizar, 2026-11-12: 2 sightings in 3 sweeps, all green alone): a busy machine slows the Python,
    not the wait. The waits are exactly three: the log read's `timeout` (`Fake.timeouts`), a pushed
    status stream (opened only for a blocking slice, and it waits up to 3 s for its first snapshot),
    and `time.sleep` (riding out a restart). The last two are counted here, and so is any
    `threading.Event.wait`, the other way a thread blocks on a timeout (a 0.2 s plant of it went red).

    Only the calling thread's waits and those of threads started after this goes in are booked. The
    patch is process-wide, so a thread already running (one an earlier test left behind) would
    otherwise book its own timeout here, and be held to a zero wait it never asked for. A wait made
    inside the threading module itself (Thread.start waiting for its thread to run) is let through
    too: cut to zero, start returns before the thread exists."""
    seen = {"sleeps": [], "streams": 0, "event_waits": []}
    already_running = set(threading.enumerate()) - {threading.current_thread()}

    def no_sleep(s):
        seen["sleeps"].append(s)

    def no_stream(session):
        seen["streams"] += 1
        return None

    real_wait = threading.Event.wait

    def no_event_wait(self, timeout=None):
        if threading.current_thread() in already_running:
            return real_wait(self, timeout)
        if sys._getframe(1).f_globals.get("__name__") == "threading":
            return real_wait(self, timeout)     # threading's own handshake (Thread.start waits for the thread to run)
        seen["event_waits"].append(timeout)
        return real_wait(self, 0)
    monkeypatch.setattr(cli.time, "sleep", no_sleep)
    monkeypatch.setattr(cli._StatusStream, "open", staticmethod(no_stream))
    monkeypatch.setattr(threading.Event, "wait", no_event_wait)
    return seen


NO_WAITS = {"sleeps": [], "streams": 0, "event_waits": []}


PRE_REPLY_WALL_BOUND_S = 1.0
"""A loose stopwatch BESIDE the counters, for a wait they cannot see: an Event.wait, a busy-wait on the
clock, a `from time import sleep` (mizar, 2026-11-12, all three green on the counters alone). It sits
ten times over the old 0.1 s that flaked, so a slow machine does not trip it and a real hold does."""


def _timed_watch(args):
    t0 = time.monotonic()
    out = cli.cmd_watch(args)
    return out, time.monotonic() - t0


def test_a_pre_reply_check_returns_immediately_when_he_is_quiet(monkeypatch):
    """THE CORRECTION. Removing the rungs from the SPEAKING path and leaving them on the SILENT
    path made the pause before every reply WORSE than the drain it replaced — 30 s against 10.5 s.

    Live, 2026-08-17: *"I don't like that this wait. If I say nothing, this waits for 30 seconds.
    That's slow."* And his original design statement is the acceptance test: *"the watch was going
    to hold if the client detected that I was sending audio. And if not, it was going to resolve
    immediately."*
    """
    fake = Fake([_quiet(agent_holds_turns=True)]).install(monkeypatch)
    waited = _never_waits(monkeypatch)
    out, elapsed = _timed_watch(_args(timeout=30.0))

    assert fake.timeouts == [0.0], "it must not even ask the log to block"
    assert waited == NO_WAITS, "a pre-reply check slept or waited on a stream or an event"
    assert elapsed < PRE_REPLY_WALL_BOUND_S, f"a pre-reply check held {elapsed:.2f}s"
    assert out["reason"] == "quiet" and out["finished"] is True


def test_a_pre_reply_check_holds_while_the_segmenter_hears_speech(monkeypatch):
    """Immediate means immediate ONLY when he is quiet. The whole point of checking before
    speaking is the case where he is not — and for a pre-reply check "not quiet" means the
    SEGMENTER hears speech (`speech_active`/`speech_pending`), not that the microphone caught a
    sound. The room-noise test below pins the other half."""
    fake = Fake([_quiet(agent_holds_turns=True),
                 _quiet(agent_holds_turns=True, speech_active=True),
                 _quiet(agent_holds_turns=True, speech_active=True),
                 _quiet(agent_holds_turns=True)]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=30.0))

    assert fake.polls >= 2, "it must hold while the segmenter hears him, however urgent the reply"
    assert fake.timeouts[1] == cli.WATCH_POLL_SPEECH_S
    assert out["finished"] is True


def test_a_pre_reply_check_ignores_room_noise(monkeypatch):
    """The fix, 2026-09-04. `user_speaking` is the client's raw MICROPHONE LEVEL — it trips on a
    fan, a door, someone else talking. A pre-reply check that held on it made him *"sit here
    waiting for the agent to say whatever it needs to say"* while the room was noisy but he was
    silent. So the pre-reply gate drops amplitude and trusts the segmenter; barge-in (his
    voiceprint alone) covers the sub-second the segmenter may lag behind him. Amplitude with NO
    segmented speech now resolves as instantly as silence does.

    Every OTHER watch keeps amplitude — `test_the_leading_signal_alone_may_not_end_the_wait` is a
    plain (not holding-a-reply) watch and still holds on `user_speaking`, unchanged."""
    fake = Fake([_quiet(agent_holds_turns=True, user_speaking=True)]).install(monkeypatch)
    waited = _never_waits(monkeypatch)
    out, elapsed = _timed_watch(_args(timeout=30.0))

    assert fake.timeouts == [0.0], "it takes the same fast path as silence — no blocking poll"
    assert waited == NO_WAITS, "amplitude-only noise must not delay a held reply"
    assert elapsed < PRE_REPLY_WALL_BOUND_S, f"room noise held a reply {elapsed:.2f}s"
    assert out["reason"] == "quiet" and out["finished"] is True
    assert out["user_speaking"] is True, "the noise is still REPORTED honestly, just not held on"


def test_a_thread_from_before_the_check_is_not_the_checks_wait(monkeypatch):
    """The room-noise test failed under load with a 5.0 s wait in `event_waits`, though the watch it
    ran waits on no event. The recorder patches `threading.Event.wait` for the whole process, so a
    thread an earlier test left running, waking on its own 5 s timeout, was booked as the watch's
    wait. The order is forced here: that thread is parked before the recorder goes in and released
    during the watch, so this is red on the old recorder every run, never only on a busy machine."""
    gate, other, done = threading.Event(), threading.Event(), threading.Event()
    other.set()   # its wait returns at once whether or not the recorder lets it through

    def left_running():
        gate.wait()
        other.wait(5.0)
        done.set()
    t = threading.Thread(target=left_running, daemon=True)
    t.start()

    fake = Fake([_quiet(agent_holds_turns=True, user_speaking=True)]).install(monkeypatch)
    waited = _never_waits(monkeypatch)
    gate.set()
    t.join(10)
    assert done.is_set(), "the thread from before the check finished its wait"
    out = cli.cmd_watch(_args(timeout=30.0))

    assert waited == NO_WAITS, "another thread's wait was booked as the watch's"
    assert out["reason"] == "quiet" and out["finished"] is True
    assert fake.timeouts == [0.0]


def test_a_thread_the_check_starts_still_counts(monkeypatch):
    """The other half: only threads that were already running are let through. A wait on the
    calling thread, or on a thread started after the recorder went in, is still booked."""
    waited = _never_waits(monkeypatch)
    threading.Event().wait(0.3)
    t = threading.Thread(target=lambda: threading.Event().wait(0.2), daemon=True)
    t.start()
    t.join(10)
    assert waited["event_waits"] == [0.3, 0.2]


def test_a_pre_reply_check_resolves_immediately_when_he_speaks_on_another_lane(monkeypatch):
    """JJ's rule: *"a pre-say watch should resolve immediately unless I am speaking on
    that same lane."* magnus holds a reply and the segmenter hears speech — but the LIVE lane is
    kepler, so it is not speech to magnus. magnus must take the instant fast path, not wait it out.
    Before the fix the fast path gated on the SESSION-WIDE speech signal, so his talking to another
    agent kept every off-lane agent's pre-say check from resolving promptly."""
    st = _quiet(lane="kepler", speech_active=True, lane_holds_turns={"magnus": True})
    fake = Fake([st]).install(monkeypatch)
    waited = _never_waits(monkeypatch)
    out, elapsed = _timed_watch(_args(lane="magnus", timeout=30.0))

    assert fake.timeouts == [0.0], "it takes the instant fast path, not a blocking poll"
    assert waited == NO_WAITS, "a pre-say off-lane, while he talks elsewhere, must not wait"
    assert elapsed < PRE_REPLY_WALL_BOUND_S, f"his talking elsewhere held a pre-say {elapsed:.2f}s"
    assert out["reason"] == "quiet" and out["finished"] is True


def test_a_pre_reply_check_still_holds_while_he_speaks_on_my_lane(monkeypatch):
    """The other half of the same rule: magnus holds a reply and the live lane IS magnus with
    segmented speech — that is speech TO me, so I hold and do not interrupt until he stops."""
    on_mine = _quiet(lane="magnus", speech_active=True, lane_holds_turns={"magnus": True})
    quiet_after = _quiet(lane="magnus", lane_holds_turns={"magnus": True})
    fake = Fake([on_mine, on_mine, on_mine, quiet_after]).install(monkeypatch)
    out = cli.cmd_watch(_args(lane="magnus", timeout=30.0))

    assert fake.polls >= 2, "it must hold while he is speaking on MY lane"
    assert fake.timeouts[0] == cli.WATCH_POLL_SPEECH_S
    assert out["finished"] is True


def test_listening_still_blocks_rather_than_spinning(monkeypatch):
    """The other half, and why this cannot simply always return immediately. An agent with
    nothing in hand is required by RULE_1 to sit in a blocking call; an instant empty return would
    make that loop a hot spin, burning a turn per iteration.

    The distinction is DERIVED from whether the agent holds unanswered turns — never a flag, which
    is a decision an agent makes wrong under time pressure."""
    fake = Fake([_quiet(agent_holds_turns=False)]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=0.4))

    assert fake.timeouts[0] > 0, "listening BLOCKS on the log; it must not poll with timeout 0"
    assert out["reason"] == "quiet"
    assert cli._empty_streak("s") == 0, "a foreground quiet return does not count toward the six wakes"


def test_an_empty_check_ends_the_batch_so_the_next_call_blocks(monkeypatch):
    """Without this the instant-return mode latches on for an agent that consumed turns and then
    never replied. The agent asked "anything more before I speak?", the answer was no, and the
    check is done — exactly the drain loop, where turns arriving keep it going and the first empty
    round ends it."""
    fake = Fake([_quiet(agent_holds_turns=True)]).install(monkeypatch)
    cli.cmd_watch(_args(timeout=30.0))

    closes = [p for p in fake.paths if p == "/watching"]
    assert len(closes) >= 2, "it announces itself on the way in and on the way out"


def test_a_check_that_found_turns_does_not_end_the_batch(monkeypatch):
    """"Fold them in and wait again" has to stay fast. Turns arriving mean he is still going, so
    the batch continues and the next check is instant too."""
    sent = []
    fake = Fake([_quiet(agent_holds_turns=True)], turns_at={0: [_turn(6)]})
    fake.install(monkeypatch)
    real = fake.request

    def spy(session, path, payload=None):
        if path == "/watching":
            sent.append(payload)
        return real(session, path, payload)

    monkeypatch.setattr(cli, "_request", spy)
    out = cli.cmd_watch(_args(timeout=30.0))

    assert len(out["turns"]) == 1
    closed = {k: v for k, v in sent[-1].items() if k != "watch_id"}   # the id is per-call (2026-10-01)
    assert closed == {"open": False, "empty": False}, (
        "turns came back, so the agent is still holding a reply and the next check stays instant"
    )


# ------------------- what `say` does about turns the wait never picked up
#
# THESE NOW PIN A COMPATIBILITY PATH, NOT THE DESIGN. Under spec 007 a live server REFUSES rather
# than speaking and reporting afterwards, so `unread_count > 0` beside a queued clip can only come
# back from a server that predates the refusal — and one is always running somewhere, because the
# CLI is reloaded from disk on every invocation while a server keeps the code it started with.
# The branch is kept for exactly that caller, so it is kept tested. The refusal itself is pinned
# in tests/test_say_refusal.py.


def _say(monkeypatch, **server_says):
    payload = {"queued": True, "id": "clip-1", "seconds": 1.0, "held_for": 0.9,
               "held_for_speech": False, "delivered": True, "reason": None,
               "unread": [], "unread_count": 0, "cursor": 7}
    payload.update(server_says)
    monkeypatch.setattr(cli, "_request", lambda *a, **k: dict(payload))
    return cli.cmd_say(types.SimpleNamespace(session="dev", text="hi", voice=None, now=False))


def test_speaking_hands_back_what_was_never_read(monkeypatch):
    """His own proposal, 2026-08-17: *"the say command resolves, it should include in its response
    whatever I said that wasn't drained before."*

    **This makes the tunnel's central rule structural instead of remembered.** "No speech may be
    pending when you speak" used to depend on an agent choosing to run the wait first — a
    discipline, violated repeatedly in live sessions. Now the act of speaking hands back what was
    missed, so at worst the agent finds out immediately afterwards instead of never."""
    out = _say(monkeypatch, unread=[_turn(6, "and one more thing")], unread_count=1)

    assert "READ THE 1 TURN(S) IN `unread` NOW" in out["next_why"]
    assert "stale" in out["next_why"], "the reply that just went out may answer a question he left"
    assert out["next"] == "command-bridge watch --since 7", "resume exactly where the log is"


def test_it_separates_a_race_from_a_skipped_check(monkeypatch):
    """`held_for` tells the two apart and they call for different reflection. Non-zero means he
    carried on talking WHILE this was composed — a race. Zero means the turns were already sitting
    there before it started — the check was skipped."""
    race = _say(monkeypatch, unread=[_turn(6)], unread_count=1, held_for=3.4,
                held_for_speech=True)
    skipped = _say(monkeypatch, unread=[_turn(6)], unread_count=1, held_for=0.9,
                   held_for_speech=False)

    assert "STILL TALKING" in race["next_why"]
    assert "3.4" in race["next_why"]
    assert "check before speaking was skipped" in skipped["next_why"]


def test_unread_outranks_every_other_branch(monkeypatch):
    """The other branches are about the fate of the CLIP. This one is about the agent having
    spoken without knowing what it was answering, which is the worse fact."""
    out = _say(monkeypatch, unread=[_turn(6)], unread_count=1, delivered=False,
               reason="no_client")

    assert "READ THE 1 TURN(S)" in out["next_why"]


def test_a_fire_and_forget_say_carries_them_too(monkeypatch):
    """`--now` is exactly the path an agent takes when it is in a hurry, which is when it skips
    the check — so it is the path that most needs this. The server samples `unread` before
    synthesis for that reason."""
    out = _say(monkeypatch, unread=[_turn(6)], unread_count=1, **{"async": True})

    assert "READ THE 1 TURN(S)" in out["next_why"]


def test_a_clean_reply_says_so_without_raising_the_alarm(monkeypatch):
    """A warning that fires on every reply is one nobody reads."""
    out = _say(monkeypatch)

    assert "next_why" not in out, "a clean reply has nothing to explain"
    assert out["next"] == "command-bridge watch --since 7"


def test_describe_documents_the_new_fields():
    """`describe` is the tie-break, so a field an agent is told to branch on has to be in it.

    THE TWO ASSERTIONS THIS DROPPED WERE ABOUT A WARNING THAT NO LONGER EXISTS. They required
    `unread` to explain why IGNORING it was safe, and `unread_count` to be the field to branch on
    before any other — both correct while `say` spoke first and reported afterwards. Under spec
    007 there is nothing to ignore and nothing to branch on: a non-empty unread set is refused
    rather than returned beside a clip, so the branch is the `code` on a failed call."""
    returns = cli.DESCRIBE["commands"]["say"]["returns"]

    for field in ("unread", "unread_count", "cursor"):
        assert field in returns, f"`say` returns {field} and describe does not mention it"
    assert "REFUSAL" in returns, "the refusal is the fact an agent most needs from this command"
    assert "NOT the cursor to use after a refusal" in returns["cursor"], (
        "the two cursors are the trap: resuming from the head of the log recovers nothing"
    )


def test_the_grace_pass_is_not_reported_as_him_talking(monkeypatch):
    """A PRE-EXISTING DEFECT, found by running a real `say` against a live server.

    The hold loop always spends SPEAK_GRACE_S re-checking before it commits, so `held_for` comes
    back at ~0.9 s on a completely clean reply — and every branch downstream tested `held_for > 0`.
    The result was that "he kept talking while you composed this, go and read what he said" fired
    on EVERY SINGLE REPLY. A warning that always fires is one nobody reads, which is the same
    defect class as a health check that can never be emptied.
    """
    clean = _say(monkeypatch, held_for=0.9, held_for_speech=False)
    real = _say(monkeypatch, held_for=0.9, held_for_speech=True)

    assert "next_why" not in clean, "0.9s of grace is not evidence of anything"
    assert "held_for" not in clean and "held_for_speech" not in clean
    assert "still speaking" in real["next_why"], "but an observed hold still raises the alarm"
    assert real["held_for_speech"] is True and real["held_for"] == 0.9


def test_describe_says_which_field_to_branch_on():
    text = cli.DESCRIBE["commands"]["say"]["returns"]["held_for_speech"]

    assert "never on `held_for > 0`" in text, "name the trap, not just the replacement"


# ---------------------------------------- the orb is asymmetric (JJ)


def test_neither_the_orb_going_off_nor_coming_on_wakes_with_nothing_to_resay(monkeypatch):
    """🔴 **JJ:** *"why would they resolve when I tap the orb [off]? the watch should
    just move to the bigger ceiling when the orb is off"* — and since 2026-11-11 (*"yes, let's go
    with both"*) the orb coming back ON does not wake it either, unless this watch holds something
    he must hear again (the tests below). The change rides back in `changed` on the next exit.

    Timeline: baseline ON, then OFF, then ON — the wait runs on to its ceiling.

    Mutation: delete the `channel_open` suppression branch and this goes red — the off wakes it on
    poll one.
    """
    on = _quiet()
    off = _quiet(channel_open=False, capturing=False)
    #      guard baseline poll0 poll1
    fake = Fake([on, on, off, on]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2))

    assert fake.polls > 2, "the orb coming back on ended a wait with nothing to re-say"
    assert out["reason"] == "quiet"
    assert out["event"] == "control" and out["changed"] == {"channel_open": True, "capturing": True}


def test_a_mute_and_the_orb_ride_back_together(monkeypatch):
    """Both reported on the one exit: the mute and the orb, neither of which ended the wait."""
    on = _quiet()
    muted = _quiet(muted=True)
    off = _quiet(muted=True, channel_open=False, capturing=False)
    back = _quiet(muted=True)
    Fake([on, on, muted, off, back]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2))

    assert out["reason"] == "quiet"
    assert out["changed"] == {"muted": True, "channel_open": True, "capturing": True}


def test_the_orb_coming_on_rides_back_with_his_next_turn(monkeypatch):
    on = _quiet()
    off = _quiet(channel_open=False, capturing=False)
    fake = Fake([on, on, off, on], turns_at={4: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2))

    assert fake.polls == 5 and out["reason"] == "turns"
    assert out["event"] == "control" and out["changed"] == {"channel_open": True, "capturing": True}


def test_a_page_arriving_does_not_wake_on_its_own(monkeypatch):
    gone = _quiet(clients=0, capturing=False)
    fake = Fake([gone, gone, gone, _quiet()]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2))

    assert fake.polls > 2 and out["reason"] == "quiet"
    assert out["changed"].get("clients") is True


def _orb_back_with(monkeypatch, played=None, expired=None):
    """Baseline OFF, then ON; the on-transition's `/watching` re-pop hands over `played`/`expired`."""
    on = _quiet()
    off = _quiet(channel_open=False, capturing=False)
    fake = Fake([off, off, off, on])
    calls = {"watching": 0}

    def request(session, path, payload=None):
        if path == "/watching":
            calls["watching"] += 1
            if calls["watching"] >= 2 and payload and payload.get("open"):
                return {**({"played": played} if played else {}),
                        **({"expired": expired} if expired else {})}
            return {}
        return fake.request(session, path, payload)

    monkeypatch.setattr(cli, "_request", request)
    monkeypatch.setattr(cli.store, "watch", fake.watch)
    return fake


def test_the_orb_coming_on_with_a_cut_clip_still_wakes(monkeypatch):
    """He turned the orb off part-way through a clip: the agent must re-say the rest, so this wakes."""
    cut = [{"clip": "c1", "played_at": 1.0, "cut": "channel_off", "heard_s": 1.2,
            "duration_s": 6.0, "text": "the rest of it"}]
    fake = _orb_back_with(monkeypatch, played=cut)
    out = cli.cmd_watch(_args(timeout=2))

    assert out["reason"] == "control" and fake.polls == 2
    assert out["played"][0]["cut"] == "channel_off"


def test_the_orb_coming_on_with_only_heard_clips_does_not_wake(monkeypatch):
    heard = [{"clip": "c1", "played_at": 1.0}]
    fake = _orb_back_with(monkeypatch, played=heard)
    out = cli.cmd_watch(_args(timeout=2))

    assert fake.polls > 2 and out["reason"] == "quiet"
    assert [p["clip"] for p in out["played"]] == ["c1"], "the receipt rides back all the same"


def test_the_orb_coming_on_does_not_wake_an_off_lane_watch(monkeypatch):
    """🔴 **JJ:** *"when I switch the orb off and on again, the watches for offlane agents
    resolve. But I thought … that shouldn't happen."* The orb coming ON means he is back to the LIVE
    lane; an agent he is not talking to can only re-arm. Its held clips already wait as a hand.

    Same timeline as the test above, but the watch belongs to `magnus` while he is on `kepler`, with
    a short explicit ceiling: the on must be swallowed, so the watch ends at its ceiling, not on a
    `control` wake."""
    on = _quiet(lane="kepler", lanes=["magnus", "kepler"])
    off = _quiet(channel_open=False, capturing=False, lane="kepler", lanes=["magnus", "kepler"])
    Fake([on, on, off, on]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2, lane="magnus"))

    assert "changed" not in out, "the orb coming on was reported to an agent he is not talking to"


def test_mute_does_not_wake_an_off_lane_watch(monkeypatch):
    """JJ: "the active agent should be aware that I either muted or toggled the orb … The
    situation is with the offline agents." Any control change wakes only the live lane's agent."""
    on = _quiet(lane="kepler", lanes=["magnus", "kepler"])
    muted = _quiet(muted=True, lane="kepler", lanes=["magnus", "kepler"])
    Fake([on, on, muted]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2, lane="magnus"))
    assert "changed" not in out, "a mute was reported to an agent he is not talking to"


def test_a_mute_on_the_live_lane_rides_back_with_the_next_turn(monkeypatch):
    """2026-10-07: a control event ended magnus's watch twice in one evening, and re-arming took
    about 50 s, so his next turn sat unread for a minute. The live lane still hears about the mute,
    on the wake that carries something."""
    on = _quiet(lane="magnus", lanes=["magnus", "kepler"])
    muted = _quiet(muted=True, lane="magnus", lanes=["magnus", "kepler"])
    fake = Fake([on, on, muted], turns_at={3: [_turn(6)]}).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=5, lane="magnus"))

    assert out["reason"] == "turns" and [t["id"] for t in out["turns"]] == [6]
    assert fake.polls == 4, "the mute ended the wait before his turn arrived"
    assert out["event"] == "control" and out["changed"] == {"muted": True}


def test_a_mute_and_unmute_report_where_the_button_ended(monkeypatch):
    """A button that moved twice in one wait is reported at its last position, once."""
    on = _quiet(lane="magnus", lanes=["magnus", "kepler"])
    muted = _quiet(muted=True, lane="magnus", lanes=["magnus", "kepler"])
    Fake([on, on, muted, on]).install(monkeypatch)
    out = cli.cmd_watch(_args(timeout=2, lane="magnus"))

    assert out["reason"] == "quiet" and out["changed"] == {"muted": False}


def test_the_orb_coming_on_surfaces_expired_replies_on_this_watch_once(monkeypatch):
    """🔴 **JJ:** *"it should highlight the turns that have already timed out. I have to
    switch back for a SECOND watch to resolve and then tell them their turn's expired."*

    `expired` (spec 021) is popped only at a watch OPEN, so a watch already open when the orb comes
    back never carries it. The on-transition re-pops it into this watch, exactly once.

    Mutation: drop the `expired` re-pop from the orb-on branch and this goes red — the reply is
    lost silently until the next watch.
    """
    on = _quiet()
    off = _quiet(channel_open=False, capturing=False)
    fake = Fake([off, off, off, on])           # baseline OFF, hold OFF, then ON
    calls = {"watching": 0}

    def request(session, path, payload=None):
        if path == "/watching":
            calls["watching"] += 1
            # the ARM open (call 1) reports nothing; the on-transition re-pop (call 2) reports the
            # clip that expired while he was away.
            if calls["watching"] >= 2 and payload and payload.get("open"):
                return {"expired": [{"text": "lost reply", "clip": "c1", "waited_s": 5.0}]}
            return {}
        return fake.request(session, path, payload)

    monkeypatch.setattr(cli, "_request", request)
    monkeypatch.setattr(cli.store, "watch", fake.watch)
    out = cli.cmd_watch(_args(timeout=2))

    # An expired reply is something to re-say, so his coming back still wakes this, at once.
    assert out["reason"] == "control" and fake.polls == 2
    assert [e["text"] for e in (out.get("expired") or [])] == ["lost reply"], out.get("expired")


# ------------------------------------------- --reply: a declared pre-say check (JJ)


def test_reply_forces_the_fast_resolve_without_an_unread_turn(monkeypatch):
    """🔴 **JJ:** a report-only pre-say watch sat ~80s because it held no unread turn,
    so it read as a LISTEN and backed off. `--reply` declares "I am about to speak" — the case the
    tunnel cannot infer (a proactive report, or a follow-up clip after the batch was answered) — and
    forces the same instant fast-path as holding a reply.

    Here nothing is held (no `lane_holds_turns`, no turns) and he is quiet, which without the flag is
    a listen. With `--reply` it resolves on the first poll.

    Mutation: drop the `if args.reply: holding_reply = True` line and this spins to the ceiling
    instead (polls >> 1).
    """
    fake = Fake([_quiet()]).install(monkeypatch)      # quiet forever, nothing held
    out = cli.cmd_watch(_args(reply=True, timeout=None))

    assert out["reason"] == "quiet"
    assert fake.polls == 1, "a --reply pre-say check resolves on the first quiet poll — no backoff"


def test_reply_still_holds_while_he_is_talking_to_me(monkeypatch):
    """The gate is unchanged: `--reply` resolves the instant he is not talking to me, but while he
    IS mid-sentence it still HOLDS — it never talks over him. Talking on poll 0, quiet on poll 1, so
    it resolves on poll 1, not poll 0."""
    talking = _quiet(speech_active=True, user_speaking=True)
    fake = Fake([_quiet(), _quiet(), talking, _quiet()]).install(monkeypatch)
    out = cli.cmd_watch(_args(reply=True, timeout=None))

    assert out["reason"] == "quiet"
    assert fake.polls == 2, "it held through the poll where he was talking, then resolved when quiet"
