"""Agent names come into the hotword list from the roster, but only the ones measured as misheard.

procyon's read of the turn log, 2026-11-14 (vela): what parakeet loses is proper nouns, agent names among them
(Antares 1 right / 3 wrong, Mizar 3/3 since 11-01). vela, 13:40: "hotwords built from the roster names ...
regenerated when the roster changes"; 13:42, on the shape: "roster names as candidates, biased only once
measured misheard and fixed by the boost; default include = the names that failed in the logs".

Why not every roster name: hotwords.txt's own measured history (2026-08-31) — boosting a name already heard
right ("Claude") made short turns come back "Claude Claude Claude". So `hotwords-names.txt` is the measured
include list; a name in it is biased only while it is on the roster; every other roster name is a candidate.
"""
import os
import time

import numpy as np
import pytest

from command_bridge import asr, config

NL = "\n"


@pytest.fixture
def files(tmp_path, monkeypatch):
    roster = tmp_path / "roster.json"
    roster.write_text('{"agents": {"magnus": {}, "antares": {}, "mizar": {}, "orion": {}}}', encoding="utf-8")
    curated = tmp_path / "hotwords.txt"
    curated.write_text(NL.join(["# measured", "Codex", "Grok", ""]), encoding="utf-8")
    names = tmp_path / "hotwords-names.txt"
    names.write_text(NL.join(["# names measured as misheard", "antares", "mizar", "cygnus", ""]), encoding="utf-8")
    monkeypatch.setenv("COMMAND_BRIDGE_ROSTER", str(roster))
    monkeypatch.setenv("COMMAND_BRIDGE_HOTWORDS_FILE", str(curated))
    monkeypatch.setenv("COMMAND_BRIDGE_HOTWORD_NAMES_FILE", str(names))
    return roster, curated, names


def _touch_later(p, lines):
    """Write `p` and date it strictly after its last write, as an edit made later is. The cache is keyed on mtimes,
    so two writes in one tick of the clock (a Windows runner's is coarse) would read as no change at all."""
    before = p.stat().st_mtime_ns if p.exists() else 0
    p.write_text(NL.join(lines + [""]), encoding="utf-8")
    t = max(time.time_ns() + 5_000_000_000, before + 1_000_000_000)
    os.utime(p, ns=(t, t))


def test_a_measured_name_on_the_roster_is_biased_as_its_name(files):
    assert config.hotword_names() == ["Antares", "Mizar"]          # cygnus is not on the roster
    assert config.hotword_phrases().split(NL) == ["Codex", "Grok", "Antares", "Mizar"]


def test_a_name_heard_right_is_a_candidate_never_biased(files):
    assert config.hotword_candidates() == ["magnus", "orion"]
    assert "Magnus" not in config.hotword_phrases()


def test_the_list_follows_the_roster_without_a_restart(files):
    roster, _, _ = files
    before = config.hotword_phrases()
    _touch_later(roster, ['{"agents": {"magnus": {}, "mizar": {}}}'])    # antares left
    after = config.hotword_phrases()
    assert "Antares" in before and "Antares" not in after and "Mizar" in after


def test_a_name_also_in_the_curated_list_is_not_doubled(files):
    _, curated, _ = files
    _touch_later(curated, ["Codex", "mizar"])
    assert config.hotword_phrases().split(NL) == ["Codex", "mizar", "Antares"]


def test_the_shipped_include_list_is_the_two_that_failed_in_the_logs():
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(config.__file__))), "hotwords-names.txt")
    names = [ln.strip() for ln in open(path, encoding="utf-8") if ln.strip() and not ln.startswith("#")]
    assert names == ["antares", "mizar"]


class _Stream:
    result = type("R", (), {"text": "ok"})()

    def accept_waveform(self, *_a):
        pass


class _Model:
    def __init__(self):
        self.got = []

    def create_stream(self, hotwords=None):
        self.got.append(hotwords)
        return _Stream()

    def decode_stream(self, _s):
        pass


def _recognizer(monkeypatch, biased):
    r = asr.Recognizer.__new__(asr.Recognizer)
    r._model, r._biased = _Model(), biased
    monkeypatch.setattr(r, "_ensure_parakeet", lambda: r._model, raising=False)
    return r


def _final(r):
    r._transcribe_parakeet(np.zeros(1600, dtype=np.float32), final=True)


def test_biasing_takes_the_current_list_on_each_final_decode(files, monkeypatch):
    """The phrases ride each FINAL stream (never the preview), so a roster change reaches the next turn."""
    roster, _, _ = files
    r = _recognizer(monkeypatch, True)
    _final(r)
    _touch_later(roster, ['{"agents": {"mizar": {}}}'])
    _final(r)
    r._transcribe_parakeet(np.zeros(1600, dtype=np.float32), final=False)
    assert r._model.got[0].split(NL) == ["Codex", "Grok", "Antares", "Mizar"]
    assert r._model.got[1].split(NL) == ["Codex", "Grok", "Mizar"]
    assert r._model.got[2] is None                                    # the preview: no hotwords


def test_a_list_that_goes_empty_stops_biasing_it_never_falls_back(files, monkeypatch):
    """mizar, 2026-11-14, on f035922: the old `phrases or <start list>` kept removed names biased."""
    _, curated, names = files
    r = _recognizer(monkeypatch, True)
    _final(r)
    _touch_later(curated, ["# nothing measured"])
    _touch_later(names, ["# nothing measured"])
    _final(r)
    assert r._model.got[0] and r._model.got[1] is None               # a plain stream, not the old list


def test_a_list_empty_at_start_starts_biasing_once_it_has_phrases(files, monkeypatch):
    """...and biasing that was 'off' because the list started empty never came on."""
    _, curated, names = files
    _touch_later(curated, ["# none yet"])
    _touch_later(names, ["# none yet"])
    r = _recognizer(monkeypatch, True)
    _final(r)
    _touch_later(names, ["mizar"])
    _final(r)
    assert r._model.got == [None, "Mizar"]


def test_with_biasing_off_the_final_decode_stays_plain(files, monkeypatch):
    r = _recognizer(monkeypatch, False)                # greedy forced, or no bpe.vocab
    _final(r)
    assert r._model.got == [None]


def test_biasing_is_on_from_bpe_vocab_alone_whatever_the_lists_hold(files, tmp_path, monkeypatch):
    model = tmp_path / "model"
    model.mkdir()
    monkeypatch.setattr(config, "parakeet_dir", lambda: str(model))
    assert config.parakeet_biasing() is None                          # no bpe.vocab: off
    (model / "bpe.vocab").write_text("x", encoding="utf-8")
    _, curated, names = files
    _touch_later(curated, ["# empty"])
    _touch_later(names, ["# empty"])
    got = config.parakeet_biasing()
    assert got and got["bpe_vocab"].endswith("bpe.vocab") and got["score"] == config.hotwords_score()


def test_a_roster_name_with_hotword_syntax_is_refused(files):
    """mizar's residual: sherpa reads ':' (a per-phrase score) and '/' in a hotword line; a roster key carrying
    either must not reach the decoder as syntax."""
    roster, _, names = files
    _touch_later(roster, ['{"agents": {"mizar": {}, "evil:9.0": {}, "a/b": {}}}'])
    _touch_later(names, ["mizar", "evil:9.0", "a/b"])
    assert config.hotword_names() == ["Mizar"]


def test_the_names_file_is_a_registered_setting():
    assert "COMMAND_BRIDGE_HOTWORD_NAMES_FILE" in {s["key"] for s in config.SETTINGS}
