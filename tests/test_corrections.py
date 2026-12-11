"""Post-ASR corrections: his measured mishearings, fixed in the final transcript, never blindly.

vela, 2026-11-15 14:30, from mizar's scoring: beam plus hotwords inserted names he never said on his real turns
("Claude Code Claude Code ...", "Genie Codex" x5), so greedy stays on and his measured mishearings get a correction
map instead. Rules: each entry is context-bound (never a blind replace), measured against his logged turns for false
hits before it goes in, and the raw text is kept beside the corrected one. vela 14:32: "Measure" is address only
(a turn start followed by a comma), because "Measure the latency ..." is an order he could give.

MUST-FIX lines are the mishearings mizar scored on his read script; MUST-NOT-TOUCH lines are ordinary English that
shares a word with an entry. The shipped corrections.json is what is tested, so an entry edit that breaks either
side goes red here.
"""
import json
import pathlib

import pytest

from command_bridge import corrections

UP = ["magnus", "mizar", "altair", "mira", "genie", "vela", "procyon"]


@pytest.fixture
def entries():
    return corrections.load(str(pathlib.Path(corrections.__file__).resolve().parents[1] / "corrections.json"))


@pytest.mark.parametrize("heard,want", [
    ("Measure, are you there?", "Mizar, are you there?"),
    ("Hey Measure, run the check.", "Hey Mizar, run the check."),
    ("Open Herder and split the pane.", "Open Herdr and split the pane."),
    ("Herder, list the panes.", "Herdr, list the panes."),
    ("Alter, what's the status?", "Altair, what's the status?"),   # directional since 3ed7420: altar is Alcor
    ("Myra, take the next one.", "Mira, take the next one."),
    ("Jeannie can you help Sam?", "Genie can you help Sam?"),
    ("Is that Fabel 5.2 or Opus?", "Is that Fable 5.2 or Opus?"),
    ("Use the Fabel model for it.", "Use the Fable model for it."),
    ("It's on the sea dry, in the downloads.", "It's on the C drive, in the downloads."),
    ("Send it on team's chat.", "Send it on Teams chat."),
    ("Do I have any team's messages?", "Do I have any Teams messages?"),   # the read script's own line (mizar)
    ("I run Cloudcode for that.", "I run Claude Code for that."),
])
def test_his_measured_mishearings_are_fixed(entries, heard, want):
    text, ids = corrections.apply(heard, entries, up=UP)
    assert text == want
    assert ids, "the entry that fired is named"


@pytest.mark.parametrize("said", [
    "Measure the latency before you change it.",        # vela 14:32: an order, not mizar
    "Let's measure, then decide.",                       # a comma, but not at the turn start
    "My grandfather was a goat herder.",                 # herder is an English word
    "Don't alter the schema, alter the test.",           # alter, the verb
    "The altar in the church.",
    "That's the team's decision.",                       # the possessive he really means
    "We'll sail the sea dry if we have to.",             # 'the' alone is not 'on the' (run 1 caught it)
    "The herder moved the goats.",                       # 'the' alone does not license Herdr either
    "The tower of Babel.",                               # no digit or 'model' after it
    "Jeannie called me yesterday.",                      # only when genie is up? still a start: see below
])
def test_ordinary_english_is_left_alone(entries, said):
    up = [n for n in UP if n != "genie"] if said.startswith("Jeannie") else UP
    text, ids = corrections.apply(said, entries, up=up)
    assert text == said and ids == []


def test_altar_and_alter_go_each_to_their_own_agent(entries):
    """mizar on acceea3: one entry mapping both spellings sent 'Alter, ...' meant for Altair to Alcor whenever Alcor
    was the one up. Directional as measured: altar is Alcor, alter is Altair, each only with its own agent up."""
    assert corrections.apply("Altar, status?", entries, up=["alcor", "altair"])[0] == "Alcor, status?"
    assert corrections.apply("Alter, status?", entries, up=["alcor", "altair"])[0] == "Altair, status?"
    assert corrections.apply("Alter, status?", entries, up=["alcor"])[0] == "Alter, status?", \
        "alter never becomes Alcor"
    assert corrections.apply("Altar, status?", entries, up=["altair"])[0] == "Altar, status?", \
        "altar never becomes Altair"
    assert corrections.apply("Measure, status?", entries, up=["magnus"])[0] == "Measure, status?", \
        "a name correction to an agent that is not up is not made"


@pytest.mark.parametrize("said", [
    "My team's meeting is at three.",          # mizar on acceea3: a determiner before it is the possessive
    "Our team's chat is quiet.",
    "The team's call went long.",
    "The tower of Babel model of language.",   # Babel dropped from the fable entry
])
def test_mizar_s_false_hits_stay_as_said(entries, said):
    assert corrections.apply(said, entries, up=UP) == (said, [])


def test_a_worker_under_a_lead_counts_as_up(monkeypatch, tmp_path):
    """mizar on acceea3: 'up' was his page's lanes, and a worker under a lead (mizar today) has none, so the Mizar
    entry could never fire. An agent pane herdr reports live counts too."""
    from command_bridge import fleet, server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"mizar": "w1:p2"}, 5.0))
    up, age = server._live_agents(st)
    assert "mizar" in up and age == 5.0


def test_a_stale_registration_for_a_dead_pane_is_not_up(monkeypatch, tmp_path):
    """mizar on 3ed7420: nothing prunes the 396 registry files, so 'registered' read 29 agents as up, running or not,
    and 'Myra said she would call' became Mira. Only a pane herdr lists live counts."""
    from command_bridge import fleet, server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    monkeypatch.setattr(fleet, "_load_registry", lambda: [{"lane": "mira", "pane": "w9:p9"}])   # registered, dead
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"magnus": "w1:p1"}, 5.0))
    up, _ = server._live_agents(st)
    assert "mira" not in up
    ents = corrections.load(str(pathlib.Path(corrections.__file__).resolve().parents[1] / "corrections.json"))
    said = "Myra said she would call."
    assert corrections.apply(said, ents, up=up) == (said, [])


def test_a_hung_herdr_adds_no_delay_to_his_turn(monkeypatch):
    """mizar on f4b88ef: _emit awaited the pane lookup before routing, so a slow or failing herdr added up to 2 s to
    EVERY turn. A turn reads the cache only; herdr is never called on the turn's path."""
    import time as _t

    from command_bridge import fleet, server
    called = []
    monkeypatch.setattr(fleet, "_herdr_run", lambda args: called.append(args) or _t.sleep(5) or None)
    st = server.TunnelState("t", token=None)
    t0 = _t.monotonic()
    server._live_agents(st)
    assert _t.monotonic() - t0 < 0.5 and called == [], "the turn never starts or waits on herdr"


def test_a_failed_refresh_is_recorded_and_keeps_the_last_good_list(monkeypatch):
    import time as _t

    from command_bridge import fleet
    monkeypatch.setattr(fleet, "_PANES_SEEN", {"at": 0.0, "panes": {}, "tried_at": 0.0, "ok": None})
    monkeypatch.setattr(fleet, "_herdr_run", lambda args:
                        '{"result": {"panes": [{"agent": "claude", "label": "mizar", "pane_id": "w1:p2"}]}}')
    fleet.herdr_panes()
    good_at = fleet._PANES_SEEN["at"]
    monkeypatch.setattr(fleet, "_herdr_run", lambda args: None)         # herdr down
    fleet.herdr_panes()
    assert fleet._PANES_SEEN["ok"] is False and fleet._PANES_SEEN["tried_at"] >= good_at
    panes, age = fleet.cached_agent_panes()
    assert panes == {"mizar": "w1:p2"} and age is not None and age < 5, "the last good list, with its real age"
    fleet._PANES_SEEN["at"] = _t.time() - 200
    later = fleet.cached_agent_panes()[1]
    assert later is not None and later > 190, "its age grows while herdr stays down: the stamp says stale"


def test_a_pane_list_stale_past_ten_minutes_counts_no_pane_as_up(monkeypatch, tmp_path):
    """vela 17:19 (mizar): with herdr down, the last good list kept counting closed panes as up. Fail closed: past
    PANES_DROP_S no pane counts; a fresher list still does."""
    from command_bridge import config, fleet, server
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"alcor": "w1:p2"}, config.PANES_DROP_S + 1))
    up, age = server._live_agents(st)
    assert "alcor" not in up and age == config.PANES_DROP_S + 1
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"alcor": "w1:p2"}, 120.0))
    assert "alcor" in server._live_agents(st)[0], "stale enough to stamp, not yet to drop"
    assert config.PANES_DROP_S == 600.0


def test_a_dropped_list_keeps_his_words_stamps_what_it_withheld_and_still_applies_the_rest(monkeypatch, tmp_path):
    import asyncio

    import numpy as np

    from command_bridge import config, fleet, server, store
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({"alcor": "w1:p2"}, config.PANES_DROP_S + 60))
    got = []
    real_stamp = server.timing.stamp
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((stage, kw))
                        or real_stamp(session, stage, **kw))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-voiceprint.onnx")
    st.recognizer.transcribe = lambda _s: "Altar, did Cloudcode update?"

    async def go():
        await server._emit(st, (np.zeros(16000, dtype=np.float32), 0.0, 1.5), asyncio.get_running_loop())

    asyncio.run(go())
    turn = store.read_turns("t")[-1]
    assert turn["text"].startswith("Altar,"), "his word stays: the only proof Alcor is up is a list 11 minutes old"
    assert "Claude Code" in turn["text"] and turn["corrected"] == ["claude-code"], "a non-lane entry still applies"
    withheld = [kw for stage, kw in got if stage == "correction_withheld"]
    assert withheld and withheld[0]["ids"] == ["alcor"] and withheld[0]["panes_age_s"] > config.PANES_DROP_S


def test_punctuation_and_case_around_the_match_are_kept(entries):
    assert corrections.apply("OK. Cloudcode, then Cloudcode!", entries, up=UP)[0] == "OK. Claude Code, then Claude Code!"


def test_a_file_with_a_bad_entry_refuses_it_and_keeps_the_rest(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"entries": [
        {"id": "ok", "from": ["cloudcode"], "to": ["Claude Code"], "where": ["anywhere"]},
        {"id": "bad-where", "from": ["x"], "to": ["Y"], "where": ["regex:.*"]},
        {"id": "two-to-no-lane", "from": ["x"], "to": ["A", "B"], "where": ["anywhere"]},
        {"id": "no-from", "to": ["Y"], "where": ["anywhere"]},
    ]}), encoding="utf-8")
    got = corrections.load(str(p))
    assert [e.id for e in got] == ["ok"]
    assert len(corrections.load_errors(str(p))) == 3


def test_a_missing_or_broken_file_corrects_nothing(tmp_path):
    assert corrections.load(str(tmp_path / "none.json")) == []
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert corrections.load(str(tmp_path / "bad.json")) == []


def test_an_edit_to_the_file_is_read_without_a_restart(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"entries": []}), encoding="utf-8")
    assert corrections.cached(str(p)) == []
    import os
    import time
    p.write_text(json.dumps({"entries": [{"id": "cc", "from": ["cloudcode"], "to": ["Claude Code"],
                                          "where": ["anywhere"]}]}), encoding="utf-8")
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert [e.id for e in corrections.cached(str(p))] == ["cc"]


# --- through the server: before the wake gate and routing, raw kept --------------------------------------

def test_the_turn_keeps_the_raw_text_and_names_the_entry(monkeypatch, tmp_path):
    import asyncio

    import numpy as np

    from command_bridge import fleet, server, store
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setattr(fleet, "cached_agent_panes", lambda: ({}, None))   # never the real herdr from a test
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-voiceprint.onnx")
    st.recognizer.transcribe = lambda _s: "Hey claude, I run Cloudcode for that."

    async def go():
        await server._emit(st, (np.zeros(16000, dtype=np.float32), 0.0, 1.5), asyncio.get_running_loop())

    asyncio.run(go())
    turn = store.read_turns("t")[-1]
    assert "Claude Code" in turn["text"] and "Cloudcode" not in turn["text"]
    assert turn["raw"] == "Hey claude, I run Cloudcode for that."
    assert turn["corrected"] == ["claude-code"]


def test_an_uncorrected_turn_carries_neither_field(monkeypatch, tmp_path):
    from command_bridge import store
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    t = store.append_turn("t", "plain words", 0, 1, True)
    assert "raw" not in t and "corrected" not in t


def test_the_correction_runs_before_routing_and_the_wake_gate():
    """Ordering is the whole point: a corrected name must route and wake like a heard one (vela 14:32)."""
    import inspect

    from command_bridge import server
    src = inspect.getsource(server._emit_turn)              # the turn's body; `_emit` sets its timing id around it
    at = src.index("corrections.apply(")
    assert at < src.index("state.wake.evaluate(")
    assert at < src.index("lanes_mod.resolve(")


def test_the_check_reports_every_change_per_entry(monkeypatch, tmp_path):
    from command_bridge import cli, store
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    store.append_turn("main", "Measure, are you there?", 0, 1, True)
    store.append_turn("main", "Measure the latency first.", 1, 2, True)
    store.append_turn("main", "I run Cloudcode daily.", 2, 3, True)
    out = tmp_path / "changes.jsonl"
    rep = cli.corrections_check("main", str(out), up=UP)
    assert rep["turns"] == 3 and rep["changed"] == 2
    assert rep["entries"] == {"mizar": 1, "claude-code": 1}
    lines = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert {x["raw"] for x in lines} == {"Measure, are you there?", "I run Cloudcode daily."}
