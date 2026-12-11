"""Each addressed turn can keep its audio, so his corrections of a mishearing can be scored later.

lyra, building the Parakeet v3 test set (JJ: "why aren't we using version three, though?"):
his corrections are the best real-world test cases, a mishearing plus what he meant (11-09: "I said Antares"),
but every one was in a session WAV a restart had overwritten. magnus backlogged it (12:16:58); vela,
2026-11-13: build it DUMB (no correction detector), default OFF, since keeping his voice past a restart is
a privacy call for magnus and JJ.

When COMMAND_BRIDGE_KEEP_TURN_AUDIO=1, an ADDRESSED turn's audio is written to
sessions/<session>.turn-audio/<turn id>.wav (the file name is the link to the turn, so the published turn
schema is unchanged), newest TURN_AUDIO_KEEP and none older than TURN_AUDIO_DAYS. Speech not addressed to
an agent (someone else in the room) is never kept. Through the REAL `_emit`, as test_empty_audio_kept.py.
"""
import asyncio
import os
import time
import wave

import numpy as np
import pytest

from command_bridge import config, server, store, voiceprint


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", raising=False)
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    return st


def _emit(state, text, seconds=2.0):
    state.recognizer.transcribe = lambda _samples: text
    samples = (0.05 * np.sin(np.arange(int(config.TARGET_SR * seconds)) / 9)).astype(np.float32)

    async def go():
        await server._emit(state, (samples, 10.0, 10.0 + seconds), asyncio.get_running_loop())
    asyncio.run(go())


def _dir():
    return os.path.join(config.session_dir(), "t.turn-audio")


def _kept():
    return sorted(os.listdir(_dir())) if os.path.isdir(_dir()) else []


def test_on_by_default_an_addressed_turn_is_kept(state):
    """His ruling: keep the last days by default, and revisit how much it grows."""
    _emit(state, "hey claude carry on")
    assert store.read_turns("t")[-1]["addressed"] is True
    assert config.keep_turn_audio() is True
    assert _kept() == [f"{store.read_turns('t')[-1]['id']}.wav"]


def test_switched_off_nothing_is_kept(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "0")
    _emit(state, "hey claude carry on")
    assert _kept() == []


def _old(name, age_days):
    os.makedirs(_dir(), exist_ok=True)
    p = os.path.join(_dir(), name)
    open(p, "wb").close()
    t = time.time() - age_days * 86400
    os.utime(p, (t, t))


def test_the_store_rolls_fourteen_days_and_a_busy_day_is_not_cut_by_a_count(state):
    """About 400 of his turns a day: a count of 300 would keep less than one day, so days are the rule."""
    assert config.TURN_AUDIO_DAYS == 14
    _old("1.wav", 15)
    _old("2.wav", 13.5)
    for i in range(500):
        _old(f"{100 + i}.wav", 0.5)
    _emit(state, "hey claude carry on")
    files = _kept()
    assert "1.wav" not in files and "2.wav" in files
    assert len(files) == 1 + 500 + 1


def test_the_fourteen_days_cut_falls_between_13_9_and_14_1_days(state):
    _old("young.wav", 13.9)
    _old("old.wav", 14.1)
    server._turn_audio_upkeep(prune=True)
    assert _kept() == ["young.wav"]


def test_a_store_is_pruned_past_its_days_with_no_turn_to_trigger_it(state):
    """Deleted after the days even when no turn comes: the upkeep prunes every session's store, his and a guest's."""
    _old("1.wav", 15)
    _old("2.wav", 2)
    other = os.path.join(config.session_dir(), "demo.turn-audio")
    os.makedirs(other)
    open(os.path.join(other, "9.wav"), "wb").close()
    t = time.time() - 20 * 86400
    os.utime(os.path.join(other, "9.wav"), (t, t))
    assert server._turn_audio_upkeep(prune=True) == 2
    assert _kept() == ["2.wav"] and os.listdir(other) == []


def test_between_prunes_the_upkeep_leaves_a_kept_store_alone(state):
    _old("1.wav", 15)
    assert server._turn_audio_upkeep(prune=False) == 0
    assert _kept() == ["1.wav"]


def test_switched_off_the_upkeep_deletes_every_store_whole(state, monkeypatch):
    """Off means none of his voice stays on disk, not only that no new clip is written."""
    _old("1.wav", 0.1)
    _old("2.wav", 3)
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "0")
    assert server._turn_audio_upkeep(prune=False) == 2
    assert not os.path.exists(_dir())


def test_config_set_off_reaches_a_running_server_without_a_restart(state, monkeypatch, tmp_path):
    """The setting is read from the settings file live: `config set ... 0` writes the file, the server's next keep
    and its next upkeep see it, and the store goes. The process env still wins when the process set it."""
    env_file = tmp_path / "live.env"
    monkeypatch.setenv("COMMAND_BRIDGE_ENV_FILE", str(env_file))
    env_file.write_text("COMMAND_BRIDGE_KEEP_TURN_AUDIO=1\n", encoding="utf-8")
    _emit(state, "hey claude carry on")
    assert len(_kept()) == 1
    env_file.write_text("COMMAND_BRIDGE_KEEP_TURN_AUDIO=0\n", encoding="utf-8")   # what `config set` does
    assert config.keep_turn_audio() is False
    _emit(state, "hey claude and another")
    assert len(_kept()) == 1, "a turn after the flip is not kept"
    server._turn_audio_upkeep(prune=False)
    assert not os.path.exists(_dir())
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")                      # the process said so: it wins
    assert config.keep_turn_audio() is True


def test_the_upkeep_runs_at_start_through_the_startup_hook_and_again_on_its_clock(state, monkeypatch):
    calls = []
    monkeypatch.setattr(server, "_turn_audio_upkeep", lambda prune: calls.append(prune) or 0)
    monkeypatch.setattr(config, "TURN_AUDIO_UPKEEP_S", 0.01)
    monkeypatch.setattr(config, "TURN_AUDIO_PRUNE_S", 3600.0)
    app = {"state": state}

    async def go():
        await server._start_turn_audio_upkeep(app)
        for _ in range(200):
            if len(calls) >= 3:
                break
            await asyncio.sleep(0.01)
        await server._stop_turn_audio_upkeep(app)
    asyncio.run(go())
    assert calls[0] is True, "the first pass, at start, prunes"
    assert len(calls) >= 3 and not any(calls[1:]), "then every tick, pruning again only once TURN_AUDIO_PRUNE_S passes"
    src = open(server.__file__, encoding="utf-8").read()
    assert "app.on_startup.append(_start_turn_audio_upkeep)" in src
    assert "app.on_cleanup.append(_stop_turn_audio_upkeep)" in src


@pytest.fixture
def voiced(state, monkeypatch, tmp_path):
    """A voiceprint that scores: the embedder and the gallery's matcher stood in for, as test_enroll_after_veto."""
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    model = tmp_path / "titanet.onnx"
    model.write_bytes(b"x")
    state.embedder.model_path = str(model)
    monkeypatch.setattr(state.embedder, "embed", lambda _s: np.ones(192, dtype=np.float32))

    def score(value):
        monkeypatch.setattr(voiceprint, "match_profile", lambda _e: (config.owner_name(), float(value), "phone"))
    return score


def test_a_stranger_saying_a_wake_phrase_is_addressed_but_never_kept(state, voiced):
    """A wake phrase wins attention for anyone; it does not make the voice his."""
    voiced(0.04)
    _emit(state, "hey magnus are you there")
    assert store.read_turns("t")[-1]["addressed"] is True
    assert _kept() == []


def test_his_scored_wake_phrase_is_kept(state, voiced):
    voiced(0.8)
    _emit(state, "hey magnus are you there")
    assert _kept() == [f"{store.read_turns('t')[-1]['id']}.wav"]


def test_a_short_unscored_guest_turn_is_addressed_but_never_kept(state, monkeypatch):
    """Guest mode (spec 042) admits an unknown voice on a guest lane, tagged: it is a guest's, not his. Short and
    unscored (no voiceprint here), the case where the voice rule alone would keep it: the guest tag must not."""
    assert not state.embedder.available, "unscored: the voice rule would let it through"
    monkeypatch.setattr(server.guest, "admit", lambda addressed, reason, lane, lanes: (True, "guest", "guest"))
    _emit(state, "hey claude I wish for diamonds", seconds=0.7)
    turn = store.read_turns("t")[-1]
    assert turn["addressed"] is True and turn.get("speaker") == "guest"
    assert _kept() == []


def test_status_reports_the_store_through_status_itself(state, monkeypatch):
    """Through cmd_status and its summary, not the helper alone: the key must survive the summary's filter."""
    from command_bridge import cli
    _old("1.wav", 1)
    monkeypatch.setattr(cli, "_request", lambda *a, **k: {"url": "http://x", "pid": 1})
    args = __import__("argparse").Namespace(session="t", debug=False, lane=None)
    out = cli.cmd_status(args)
    assert out["turn_audio"]["files"] == 1 and out["turn_audio"]["on"] is True


def test_status_carries_the_store_size(state):
    os.makedirs(_dir(), exist_ok=True)
    with open(os.path.join(_dir(), "1.wav"), "wb") as f:
        f.write(bytes(2_000_000))
    t = time.time() - 86400
    os.utime(os.path.join(_dir(), "1.wav"), (t, t))
    got = __import__("command_bridge.cli", fromlist=["cli"])._turn_audio_size("t")
    assert got["on"] is True and got["files"] == 1 and got["days"] == 14
    assert abs(got["mb"] - 2.0) < 0.1 and got["oldest_days"] >= 0.9


def test_on_an_addressed_turn_keeps_its_audio_under_its_turn_id(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    _emit(state, "hey claude carry on", seconds=2.5)
    turn = store.read_turns("t")[-1]
    assert _kept() == [f"{turn['id']}.wav"]
    with wave.open(os.path.join(_dir(), f"{turn['id']}.wav")) as w:
        assert w.getframerate() == config.TARGET_SR and w.getnchannels() == 1
        assert abs(w.getnframes() / w.getframerate() - 2.5) < 0.01
    assert set(turn) <= {"id", "session", "t_start", "t_end", "text", "addressed", "reason", "final", "wall",
                         "lane", "source", "speaker", "near"}, "the published turn schema is unchanged"


def test_speech_not_addressed_to_an_agent_is_never_kept(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    _emit(state, "carry on then")
    assert store.read_turns("t")[-1]["addressed"] is False
    assert _kept() == []


def test_the_ceiling_keeps_the_newest_and_nothing_older_than_its_days(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")
    monkeypatch.setattr(config, "TURN_AUDIO_KEEP", 3)
    os.makedirs(_dir())
    for i, age_days in enumerate([30, 1, 1, 1]):
        p = os.path.join(_dir(), f"{900 + i}.wav")
        open(p, "wb").close()
        t = time.time() - age_days * 86400 + i
        os.utime(p, (t, t))
    _emit(state, "hey claude carry on")
    files = _kept()
    assert len(files) == 3 and "900.wav" not in files and "901.wav" not in files
    assert f"{store.read_turns('t')[-1]['id']}.wav" in files


def test_a_failed_write_never_breaks_the_turn(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "1")

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(server.wave, "open", boom)
    _emit(state, "hey claude carry on")
    assert store.read_turns("t")[-1]["text"].endswith("carry on")


def test_the_setting_is_documented():
    assert "COMMAND_BRIDGE_KEEP_TURN_AUDIO" in {s["key"] for s in config.SETTINGS}
    env = open(os.path.join(os.path.dirname(config.__file__), "..", ".env.example"), encoding="utf-8").read()
    assert "COMMAND_BRIDGE_KEEP_TURN_AUDIO=" in env
