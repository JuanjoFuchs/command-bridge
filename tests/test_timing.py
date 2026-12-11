"""The timing log — the instrument that replaces guessing about latency.

It exists because "why is this slow" was answered by hand twice in one live session, from clip
IDs and wall-clocks, and the intuition was wrong both times in the same direction: the owner blamed
Tailscale, and the network was under 0.1 s while the AGENT spent 39 s and 60 s. A breakdown that
only measured the tool would have confirmed the wrong hypothesis, which is why `consumed ->
say_requested` is a named stage rather than an unlabelled gap.
"""
import json

import pytest

from command_bridge import timing


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return "t"


def _write(session, rows):
    """Write events with explicit monotonic values, so durations are asserted not measured."""
    import command_bridge.config as config

    with open(timing.path(session), "w", encoding="utf-8") as fh:
        for stage, mono, extra in rows:
            rec = {"stage": stage, "mono": mono, "wall": "2026-07-31T19:00:00.000-04:00"}
            rec.update(extra or {})
            fh.write(json.dumps(rec) + "\n")
    assert config  # the fixture's COMMAND_BRIDGE_DIR is what put the file here


# ------------------------------------------------------------------- writing


def test_stamp_writes_both_clocks(session):
    timing.stamp(session, "utterance_end", audio_s=3.2)

    events = timing.read(session)
    assert len(events) == 1
    assert events[0]["stage"] == "utterance_end"
    assert events[0]["audio_s"] == 3.2
    # Deltas come from mono; wall exists only so a human can correlate with the turn log.
    assert isinstance(events[0]["mono"], float)
    assert "T" in events[0]["wall"]


def test_stamping_never_raises_even_when_the_directory_is_impossible(monkeypatch, tmp_path):
    """An instrument that can take down the thing it measures is worse than no instrument."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "file-not-a-dir"))
    (tmp_path / "file-not-a-dir").write_text("in the way", encoding="utf-8")

    timing.stamp("t", "utterance_end")   # must not raise


def test_a_corrupt_line_is_skipped_not_fatal(session):
    timing.stamp(session, "utterance_end")
    with open(timing.path(session), "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    timing.stamp(session, "transcribed")

    assert [e["stage"] for e in timing.read(session)] == ["utterance_end", "transcribed"]


# ------------------------------------------------------------------ reporting


def test_the_report_attributes_time_to_the_right_stage(session):
    _write(session, [
        ("utterance_end", 100.0, {"audio_s": 4.0}),
        ("transcribed",   100.3, {"chars": 40}),
        ("turn_logged",   100.4, {"turn": 7}),
        ("consumed",      100.5, {"cursor": 7}),
        ("say_requested", 130.5, {"chars": 60}),   # 30s of AGENT
        ("synthesized",   130.9, {}),
        ("spoken",        131.0, {}),
    ])

    report = timing.report(session)
    ex = report["exchanges"][0]

    assert ex["turn"] == 7
    assert ex["total_s"] == 31.0
    assert ex["slowest"] == {"from": "consumed", "to": "say_requested", "seconds": 30.0}
    assert report["worst_step"] == "consumed -> say_requested"


def test_the_agent_stage_is_named_so_it_cannot_hide(session):
    """The whole point: the tool's stages were fast and visible, the agent's was slow and had no
    name, so every discussion of latency blamed the visible thing."""
    _write(session, [
        ("utterance_end", 0.0, {}), ("consumed", 0.2, {}), ("say_requested", 40.0, {}),
    ])

    assert "consumed -> say_requested" in timing.report(session)["by_step"][0]["step"]
    assert "AGENT" in timing.report(session)["note"]


def test_exchanges_split_on_each_new_utterance(session):
    _write(session, [
        ("utterance_end", 0.0, {"audio_s": 1.0}), ("transcribed", 0.5, {}),
        ("utterance_end", 10.0, {"audio_s": 2.0}), ("transcribed", 10.4, {}),
    ])

    report = timing.report(session)
    assert len(report["exchanges"]) == 2
    assert [round(e["total_s"], 1) for e in report["exchanges"]] == [0.5, 0.4]


# ---- overlapping turns (found on dd322b7, vela) ----------------------------------------------------------------
# With the turn queue, two sentences with a short pause overlap: the second closes while the first is still being
# transcribed. Cut at each utterance_end, her log read as an empty 0.01 s exchange, then "turn 1" holding both turns'
# steps, and turn 2's wait never showed. Each turn's stamps now carry the id it was given at its close (`utt`).

MIZAR_INTERLEAVED = [            # her scratch tdir/main.timing.jsonl, with the ids the server now stamps
    ("utterance_end", 1000.0, {"socket": "s1", "utt": 1}),
    ("turn_started", 1000.01, {"waited_ms": 10, "utt": 1}),
    ("utterance_end", 1001.0, {"socket": "s1", "utt": 2}),
    ("transcribed", 1001.5, {"utt": 1}),
    ("turn_logged", 1001.6, {"turn": 1, "text": "first", "utt": 1}),
    ("turn_started", 1001.6, {"waited_ms": 600, "utt": 2}),
    ("transcribed", 1002.1, {"utt": 2}),
    ("turn_logged", 1002.2, {"turn": 2, "text": "second", "utt": 2}),
]


def test_overlapping_turns_are_each_their_own_exchange(session):
    _write(session, MIZAR_INTERLEAVED)
    first, second = timing.report(session)["exchanges"]
    assert (first["turn"], first["text"], second["turn"], second["text"]) == (1, "first", 2, "second")
    assert [(s["to"], s["seconds"]) for s in first["steps"]] == [
        ("turn_started", 0.01), ("transcribed", 1.49), ("turn_logged", 0.1)]
    assert [(s["to"], s["seconds"]) for s in second["steps"]] == [
        ("turn_started", 0.6), ("transcribed", 0.5), ("turn_logged", 0.1)], "turn 2's wait in the queue is its own step"
    assert first["total_s"] == 1.6 and second["total_s"] == 1.2


def test_a_reply_stage_with_no_id_joins_the_turn_last_logged(session):
    """consumed / say_requested / spoken come from the agent's side and carry no turn id: they answer the turn the
    agent read, which is the one logged last, even when another utterance has already closed."""
    _write(session, MIZAR_INTERLEAVED[:5] + [("consumed", 1001.7, {})] + MIZAR_INTERLEAVED[5:]
           + [("consumed", 1002.3, {}), ("say_requested", 1004.0, {})])
    first, second = timing.report(session)["exchanges"]
    assert [s["to"] for s in first["steps"]][-1] == "consumed"
    assert [s["to"] for s in second["steps"]][-2:] == ["consumed", "say_requested"]


def test_a_log_with_no_ids_keeps_cutting_at_each_utterance_end(session):
    """Logs written before the ids still read as they always did."""
    _write(session, [(stage, mono, {k: v for k, v in extra.items() if k != "utt"})
                     for stage, mono, extra in MIZAR_INTERLEAVED])
    assert len(timing.report(session)["exchanges"]) == 2


def test_a_stamp_inside_a_turn_carries_its_id(session):
    token = timing.CURRENT_UTT.set(7)
    try:
        timing.stamp(session, "transcribed", chars=3)
    finally:
        timing.CURRENT_UTT.reset(token)
    timing.stamp(session, "consumed")
    a, b = timing.read(session)
    assert a["utt"] == 7 and "utt" not in b


# ---- across a restart (found on 29d1a9f, vela) -----------------------------------------------------------------
# The turn counter starts again in each server process, while the timing file appends across restarts: "utt 1" before
# and after a restart merged into one 200 s exchange with a false slowest step.

MIZAR_TWO_BOOTS = [              # her scratch tdir3/main.timing.jsonl
    ("utterance_end", 1000.0, {"utt": 1}),
    ("transcribed", 1000.5, {"utt": 1}),
    ("turn_logged", 1000.6, {"utt": 1, "turn": 1, "text": "before restart"}),
    ("server_start", 1100.0, {}),
    ("utterance_end", 1200.0, {"utt": 1}),
    ("transcribed", 1200.4, {"utt": 1}),
    ("turn_logged", 1200.5, {"utt": 1, "turn": 2, "text": "after restart"}),
]


def test_a_restart_never_joins_two_turns_with_the_same_id(session):
    _write(session, MIZAR_TWO_BOOTS)
    before, after = timing.report(session)["exchanges"]
    assert (before["text"], before["total_s"]) == ("before restart", 0.6)
    assert (after["text"], after["total_s"]) == ("after restart", 0.5)


def test_a_change_of_server_process_is_a_boundary_too(session):
    """The SERVER stamps `server_boot` on every event it writes, so a restart is seen even with no server_start line."""
    rows = [(s, m, {**x, "server_boot": "a" if m < 1100 else "b"}) for s, m, x in MIZAR_TWO_BOOTS if s != "server_start"]
    _write(session, rows + [("consumed", 1300.0, {"server_boot": "c"})])
    exchanges = timing.report(session)["exchanges"]
    assert [e["total_s"] for e in exchanges] == [0.6, 0.5], "a reply stage from a later server joins neither"


MIZAR_CLI_INSIDE_A_TURN = [      # her scratch tdir4: a CLI process (`say` refused) writes into the turn
    ("utterance_end", 1000.0, {"utt": "a1b2-6900.1", "boot": "a1b2-6900"}),
    ("turn_started", 1000.01, {"utt": "a1b2-6900.1", "boot": "a1b2-6900"}),
    ("say_refused", 1000.2, {"boot": "c3d4-6901", "by": "cli", "code": "user_speaking"}),
    ("transcribed", 1000.5, {"utt": "a1b2-6900.1", "boot": "a1b2-6900"}),
    ("turn_logged", 1000.6, {"utt": "a1b2-6900.1", "boot": "a1b2-6900", "turn": 1, "text": "first"}),
    ("consumed", 1000.8, {"boot": "a1b2-6900"}),
    ("say_requested", 1003.0, {"boot": "a1b2-6900"}),
]


def test_a_cli_stamp_inside_a_turn_neither_cuts_it_nor_is_dropped(session):
    """found on 99b9267 (vela): `live trust` and the `say` fallback stamp from the CLI's own process. Only the
    server's process marks a run, so the turn stays one exchange (a CLI stamp with no id joins the latest turn)."""
    _write(session, MIZAR_CLI_INSIDE_A_TURN)
    (only,) = timing.report(session)["exchanges"]
    assert [s["to"] for s in only["steps"]] == ["turn_started", "say_refused", "transcribed", "turn_logged",
                                               "consumed", "say_requested"], only["steps"]


def test_only_a_server_process_names_itself_on_its_stamps(session, monkeypatch):
    monkeypatch.setattr(timing, "SERVER_BOOT", None)
    timing.stamp(session, "say_refused")                 # a CLI process
    monkeypatch.setattr(timing, "SERVER_BOOT", timing.BOOT)
    timing.stamp(session, "consumed")                    # the server, after `run` marked it
    cli, srv = timing.read(session)
    assert "server_boot" not in cli and srv["server_boot"] == timing.BOOT


def test_the_server_marks_its_process_before_it_serves():
    import inspect

    from command_bridge import server
    src = inspect.getsource(server.run)
    assert src.index("timing.mark_server()") < src.index("build_app("), "stamps made while building the app count too"


def test_turn_ids_never_repeat_across_server_processes(monkeypatch):
    monkeypatch.setattr(timing, "BOOT", "other")
    assert timing.turn_id(1) == "other.1"


def test_a_turn_the_agent_did_not_answer_has_no_reply_stages(session):
    """Staying silent is correct behaviour (guide Rule 3), not a missing measurement."""
    _write(session, [("utterance_end", 0.0, {}), ("transcribed", 0.3, {}),
                     ("turn_logged", 0.4, {"turn": 1, "addressed": False})])

    ex = timing.report(session)["exchanges"][0]
    assert [s["to"] for s in ex["steps"]] == ["transcribed", "turn_logged"]


def test_aggregates_rank_by_total_not_by_worst_single_case(session):
    """One slow exchange is anecdote; the same step topping every exchange is the thing to fix."""
    _write(session, [
        ("utterance_end", 0.0, {}), ("transcribed", 9.0, {}),      # one 9s outlier
        ("utterance_end", 20.0, {}), ("consumed", 20.1, {}), ("say_requested", 26.0, {}),
        ("utterance_end", 40.0, {}), ("consumed", 40.1, {}), ("say_requested", 46.0, {}),
    ])

    top = timing.report(session)["by_step"][0]
    assert top["step"] == "consumed -> say_requested"
    assert top["count"] == 2 and top["total_s"] == 11.8


def test_an_empty_log_reports_cleanly_rather_than_erroring(session):
    report = timing.report(session)
    assert report["exchanges"] == [] and "no timing recorded" in report["note"]
