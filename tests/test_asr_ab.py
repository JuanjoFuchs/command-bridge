"""scripts/asr_ab.py: recognizer builds compared on recorded turns, word error and latency side by side.

Made-up WAVs and a fake decoder only: no model, no GPU, no server, nothing of his.
"""
import importlib.util
import json
import os
import wave

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("asr_ab", os.path.join(ROOT, "scripts", "asr_ab.py"))
assert _spec and _spec.loader
ab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ab)

def PLAIN(s):
    return s.lower().replace(",", "").replace(".", "")


def _wav(path, seconds, tone):
    x = (0.3 * np.sin(np.arange(int(seconds * 16000)) * 2 * np.pi * tone / 16000)).astype(np.float32)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes((x * 32767).astype("<i2").tobytes())


@pytest.fixture
def clipset(tmp_path):
    (tmp_path / "audio").mkdir()
    rows = [{"id": "a", "set": "regular", "dur": 1.0}, {"id": "b", "set": "regular", "dur": 2.0},
            {"id": "h", "set": "hard", "dur": 1.0}]
    (tmp_path / "manifest.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    for r, tone in zip(rows, (300, 500, 700), strict=False):
        _wav(tmp_path / "audio" / f"{r['id']}.wav", r["dur"], tone)
    ref = [{"id": "a", "text": "hey magnus"}, {"id": "b", "text": "stop the poller now"},
           {"id": "h", "text": "commit it"}]
    (tmp_path / "ref.jsonl").write_text("\n".join(json.dumps(r) for r in ref) + "\n", encoding="utf-8")
    return tmp_path


def test_edits_is_word_level_levenshtein():
    assert ab.edits("a b c".split(), "a x c".split()) == 1
    assert ab.edits("a b".split(), []) == 2
    assert ab.edits([], "a".split()) == 1


def test_wer_is_corpus_level_not_a_mean_of_clips():
    ref = {"a": {"text": "one"}, "b": {"text": "one two three four five six seven eight nine"}}
    hyp = {"a": {"text": ""}, "b": {"text": "one two three four five six seven eight nine"}}
    assert ab.wer(ref, hyp, ["a", "b"], PLAIN) == (10.0, 10)      # 1 edit of 10 words, not (100% + 0%) / 2


def test_wer_divides_by_the_reference_words_so_extra_words_can_pass_100():
    """A recognizer that hallucinates words is worse than one that says nothing; dividing by the longer side hides it."""
    assert ab.wer({"a": {"text": "one"}}, {"a": {"text": "one two three"}}, ["a"], PLAIN) == (200.0, 1)


def test_score_splits_regular_and_hard_counts_empty_hard_and_latency():
    manifest = {"a": {"set": "regular", "dur": 1.0}, "h": {"set": "hard", "dur": 1.0}}
    ref = {"a": {"text": "hey magnus"}, "h": {"text": "commit it"}}
    hyp = {"a": {"text": "Hey, Magnus.", "latency_s": 0.1}, "h": {"text": "", "latency_s": 0.3}}
    s = ab.score(manifest, ref, hyp, PLAIN)
    assert (s["wer_all"], s["wer_regular"], s["wer_hard"]) == (50.0, 0.0, 100.0)
    assert (s["hard_empty"], s["hard_clips"]) == (1, 1)
    assert (s["latency_ms_p50"], s["latency_ms_max"], s["rtf"]) == (300, 300, 0.2)


def test_compare_runs_each_engine_scores_it_and_writes_its_rows(clipset):
    answers = {300: "hey magnus", 500: "stop the poller", 700: "commit it"}

    def fake(_provider):
        def decode(x):
            f = int(round(np.argmax(np.abs(np.fft.rfft(x))) * 16000 / x.size / 100) * 100)
            return answers[f]
        return decode
    gpu = iter([100, 150, 150, 160])
    out = ab.compare(["good", "deaf"], str(clipset), str(clipset / "ref.jsonl"), str(clipset / "out"), "cpu", 0,
                     make={"good": fake, "deaf": lambda p: (lambda x: "")}, gpu=lambda: next(gpu))
    good, deaf = out["engines"]
    assert good["engine"] == "good" and good["clips"] == 3 and good["gpu_delta_mib"] == 50
    assert good["wer_regular"] == pytest.approx(100 / 6, abs=0.01)   # "now" missed: 1 of 6 regular words
    assert good["wer_hard"] == 0.0 and good["hard_empty"] == 0
    assert deaf["wer_all"] == 100.0 and deaf["hard_empty"] == 1 and deaf["gpu_delta_mib"] == 10
    rows = [json.loads(line) for line in (clipset / "out" / "good.cpu.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {r["id"] for r in rows} == {"a", "b", "h"} and all("latency_s" in r for r in rows)
    assert out["normalizer"] in ("whisper_english", "lowercase_no_punctuation")


def test_the_warm_up_is_not_scored(clipset):
    manifest, audio = ab.load_set(str(clipset))
    calls = []
    hyp = ab.run(manifest, audio, lambda x: calls.append(1) or "x")
    assert len(calls) == len(audio) + 1 and len(hyp) == len(audio)


def test_an_unknown_engine_is_refused_by_name(clipset):
    with pytest.raises(SystemExit, match="unknown engine nope"):
        ab.compare(["nope"], str(clipset), str(clipset / "ref.jsonl"), None, "cpu", 0)


def test_a_missing_model_says_it_is_not_downloaded(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_MODELS_DIR", str(tmp_path))
    pytest.importorskip("sherpa_onnx")
    with pytest.raises(SystemExit, match="not downloaded"):
        ab.parakeet("fp16", "cpu")


@pytest.fixture
def turns(tmp_path):
    """A session folder with kept turn audio, as the server writes it: <sessions>/main.turn-audio/<turn id>.wav."""
    d = tmp_path / "sessions" / "main.turn-audio"
    d.mkdir(parents=True)
    for tid, secs in (("10", 1.0), ("9", 0.5), ("102", 2.0)):
        _wav(d / f"{tid}.wav", secs, 400)
    return d


def test_a_turn_audio_folder_is_read_in_place_by_turn_id(turns):
    manifest, audio = ab.load_set(str(turns))
    assert list(audio) == ["9", "10", "102"], "in turn order, numerically"
    assert manifest["102"] == {"id": "102", "set": "regular", "dur": 2.0}
    assert sorted(os.listdir(turns)) == ["10.wav", "102.wav", "9.wav"], "nothing written or moved"


def test_its_results_go_beside_it_in_the_session_folder(turns):
    assert ab.work_dir(str(turns)) == os.path.join(str(turns.parent), "main.asr-ab")


def test_nothing_from_his_turns_is_written_outside_the_session_folder(turns, tmp_path):
    with pytest.raises(SystemExit, match="outside"):
        ab.check_inside(str(turns), str(tmp_path / "elsewhere" / "ref.jsonl"))
    with pytest.raises(SystemExit, match="outside"):
        ab.compare(["x"], str(turns), str(tmp_path / "r.jsonl"), str(tmp_path / "out"), "cpu", 0,
                   make={"x": lambda p: (lambda x: "")})
    ab.check_inside(str(turns), ab.work_dir(str(turns)) + "/ref_turbo.jsonl")     # inside: fine
    ab.check_inside(str(tmp_path / "anyset"), str(tmp_path / "x.jsonl"))          # a non-turn set: no rule


def test_ref_writes_one_line_per_clip_and_resumes(turns):
    _, audio = ab.load_set(str(turns))
    out = os.path.join(ab.work_dir(str(turns)), "ref_turbo.jsonl")
    calls = []
    assert ab.build_ref(dict(list(audio.items())[:2]), out, lambda x: calls.append(1) or " hey  magnus ") == {
        "written": 2, "skipped": 0}
    assert ab.build_ref(audio, out, lambda x: calls.append(1) or "stop") == {"written": 1, "skipped": 2}
    rows = [json.loads(line) for line in open(out, encoding="utf-8")]
    assert [r["id"] for r in rows] == ["9", "10", "102"] and rows[0]["text"] == "hey magnus" and len(calls) == 3


def test_main_ref_refuses_an_out_path_outside_before_loading_any_model(turns, tmp_path):
    with pytest.raises(SystemExit, match="outside"):
        ab.main(["ref", "--set", str(turns), "--out", str(tmp_path / "ref.jsonl")])


def test_the_engines_are_the_three_parakeet_builds():
    assert set(ab.ENGINES) == {"parakeet-fp32", "parakeet-fp16", "parakeet-int8"}
