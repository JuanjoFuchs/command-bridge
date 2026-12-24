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
    ref = [{"id": "a", "text": "hey magnus"}, {"id": "b", "text": "rain fell all night"},
           {"id": "h", "text": "more salt"}]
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
    ref = {"a": {"text": "hey magnus"}, "h": {"text": "more salt"}}
    hyp = {"a": {"text": "Hey, Magnus.", "latency_s": 0.1}, "h": {"text": "", "latency_s": 0.3}}
    s = ab.score(manifest, ref, hyp, PLAIN)
    assert (s["wer_all"], s["wer_regular"], s["wer_hard"]) == (50.0, 0.0, 100.0)
    assert (s["hard_empty"], s["hard_clips"]) == (1, 1)
    assert (s["latency_ms_p50"], s["latency_ms_max"], s["rtf"]) == (300, 300, 0.2)


def test_compare_runs_each_engine_scores_it_and_writes_its_rows(clipset):
    answers = {300: "hey magnus", 500: "rain fell all", 700: "more salt"}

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


def test_the_engines_are_the_three_v2_builds_v3_and_cohere_in_each_size_and_language():
    cohere = {f"cohere-{s}-{lang}" for s in ("nano", "2b") for lang in ("en", "es", "zh", "auto")}
    assert set(ab.ENGINES) == {"parakeet-fp32", "parakeet-fp16", "parakeet-int8", "parakeet-v3-int8"} | cohere


def test_a_cohere_engine_loads_with_the_hub_offline_so_nothing_of_his_reaches_the_network(monkeypatch):
    """Stand-in torch and transformers record the environment at each from_pretrained: the hub must already be
    offline, for the processor and the model alike, so a load never fetches anything while his audio is in hand."""
    import sys
    import types
    seen = []

    class Loader:
        @staticmethod
        def from_pretrained(name, **kw):
            seen.append((name, os.environ.get("HF_HUB_OFFLINE")))
            return types.SimpleNamespace(to=lambda *a, **k: types.SimpleNamespace(eval=lambda: object()))
    torch = types.SimpleNamespace(set_num_threads=lambda n: None, float32="f32", bfloat16="bf16",
                                  inference_mode=lambda: None)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "transformers", types.SimpleNamespace(
        AutoProcessor=Loader, AutoModelForSpeechSeq2Seq=Loader))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    ab.ENGINES["cohere-nano-es"]("cpu")
    assert seen == [(ab.COHERE_MODELS["nano"], "1")] * 2


def test_v3_loads_from_its_own_folder_and_says_where_to_get_it(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_MODELS_DIR", str(tmp_path))
    pytest.importorskip("sherpa_onnx")
    with pytest.raises(SystemExit, match="sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8.tar.bz2"):
        ab.ENGINES["parakeet-v3-int8"]("cpu")
    assert ab.parakeet_dir_name("int8") == "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8", "v2 stays the default"


# ---- versus: v2 against v3 on his kept turns -------------------------------------------------------------------

def test_a_filler_or_a_second_spelling_is_a_change_but_not_a_meaning_change():
    ch = ab.word_changes("um rain fell overnight", "rain fell overnight", PLAIN)
    assert ch == [{"op": "delete", "base": "um", "new": ""}] and ab.meaning_changes(ch) == []
    ch = ab.word_changes("all right go", "alright go", PLAIN)
    assert ch and ab.meaning_changes(ch) == []
    ch = ab.word_changes("okay go", "ok go", PLAIN)
    assert ab.meaning_changes(ch) == []


def test_a_different_word_is_a_meaning_change():
    ch = ab.word_changes("rain fell overnight", "rain smell overnight", PLAIN)
    assert ab.meaning_changes(ch) == [{"op": "replace", "base": "fell", "new": "smell"}]
    assert ab.meaning_changes(ab.word_changes("rake leaves", "rake leeks now", PLAIN)), "an added word counts too"


@pytest.mark.parametrize("text,likely", [
    ("La sopa está muy caliente hoy", True),
    ("bueno pues vamos a ver", True),
    ("que hay de nuevo", True),                  # no accent, but every word is common Spanish
    ("Rain fell again overnight", False),
    ("No, me neither", False),                   # "no" and "me" are English too, so they do not count
    ("de la", False),                            # under three words and no Spanish letter: too little to call
    ("¿Sí?", True),                              # one word, but a Spanish letter
])
def test_a_turn_looks_spanish_by_its_words_or_its_letters(text, likely):
    assert ab.looks_spanish(text) is likely


def test_the_spanish_score_is_the_share_of_common_spanish_words():
    assert ab.spanish_score("hay más para hacer") == 1.0
    assert ab.spanish_score("hay a small boat") == 0.25
    assert ab.spanish_score("") == 0.0


def test_a_versus_row_carries_both_builds_the_live_text_and_cohere():
    row = ab.versus_row(7, {"text": "rain fell overnight", "latency_s": 0.2, "dur": 1.5},
                        {"text": "rain smell overnight", "latency_s": 0.3, "dur": 1.5},
                        {"text": "Rain fell overnight.", "wall": "w"}, {"cohere": "rain fell overnight"}, PLAIN)
    assert (row["turn"], row["live"], row["cohere"], row["wall"]) == (7, "Rain fell overnight.", "rain fell overnight", "w")
    assert row["edits_vs_base"] == 1 and row["base_words"] == 3
    assert row["meaning_changes"] == [{"op": "replace", "base": "fell", "new": "smell"}]
    assert row["spanish"] == {"base": 0.0, "new": 0.0, "likely": False}
    assert (row["live_words"], row["base_edits_vs_live"], row["new_edits_vs_live"]) == (3, 0, 1)
    none = ab.versus_row(1, {"text": "x"}, {"text": "x"}, None, None, PLAIN)
    assert none["live"] is None and none["cohere"] is None and none["changes"] == []
    assert none["base_edits_vs_live"] is None and none["new_edits_vs_live"] is None


def test_the_summary_scores_both_builds_against_the_live_text_and_says_why():
    rows = [ab.versus_row(1, {"text": "rain fell overnight"}, {"text": "rain smell overnight"},
                          {"text": "rain fell overnight"}, None, PLAIN),
            ab.versus_row(2, {"text": "hey magnus"}, {"text": "hey magnus"}, None, None, PLAIN)]
    s = ab.versus_summary(rows, "v2", "v3")
    assert (s["base_change_vs_live_pct"], s["new_change_vs_live_pct"]) == (0.0, 33.33)
    assert (s["live_words"], s["turns_with_live_text"]) == (3, 1), "a turn with no live text is left out of it"
    assert "fp32" in s["yardstick"] and "new_change_vs_live_pct" in s["yardstick"]
    assert "first pass" in s["spanish_limit"]


def test_a_limit_reads_only_the_turns_it_will_decode(turns, monkeypatch):
    sessions = _his_session(turns)
    read = []
    real = ab.read_wav
    monkeypatch.setattr(ab, "read_wav", lambda p: read.append(os.path.basename(p)) or real(p))
    ab.versus(str(turns), "a", "b", str(sessions / "v.jsonl"), "cpu", 0, 1, None, None,
              make={"a": lambda p: (lambda x: "x"), "b": lambda p: (lambda x: "x")})
    assert read == ["9.wav"]


def _his_session(turns_dir):
    """The turn log and the Cohere shadow log the server and cohere_shadow.py keep beside the kept audio."""
    sessions = turns_dir.parent
    (sessions / "main.jsonl").write_text("\n".join(json.dumps(r) for r in (
        {"id": 9, "text": "hey magnus", "wall": "t9"}, {"id": 10, "text": "rain fell overnight", "wall": "t10"},
        {"id": 102, "text": "la sopa", "wall": "t102"})) + "\n", encoding="utf-8")
    (sessions / "cohere-shadow.jsonl").write_text(json.dumps({"turn": 10, "cohere": "rain fell over eight"}) + "\n",
                                                  encoding="utf-8")
    return sessions


def test_versus_decodes_both_builds_on_the_same_turns_and_writes_one_line_each(turns):
    sessions = _his_session(turns)
    out = sessions / "parakeet-v3-shadow.jsonl"
    by_len = {0.5: "hey magnus", 1.0: "rain fell overnight", 2.0: "a soap as a tray"}
    v3 = {0.5: "hey magnus", 1.0: "rain smell overnight", 2.0: "la sopa está muy caliente"}
    loaded = []

    def build(answers, name):
        def make(_provider):
            loaded.append(name)
            return lambda x: answers[round(x.size / 16000, 1)]
        return make
    s = ab.versus(str(turns), "v2", "v3", str(out), "cpu", 0, 0, str(sessions / "main.jsonl"),
                  str(sessions / "cohere-shadow.jsonl"), make={"v2": build(by_len, "v2"), "v3": build(v3, "v3")})
    assert loaded == ["v2", "v3"], "one build at a time, base first"
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["turn"] for r in rows] == [9, 10, 102]
    assert rows[1]["live"] == "rain fell overnight" and rows[1]["cohere"] == "rain fell over eight"
    assert rows[2]["spanish"]["likely"] is True and rows[0]["changes"] == []
    assert (s["turns"], s["turns_changed"], s["turns_meaning_changed"]) == (3, 2, 2)
    assert s["spanish_turns"] == [102] and s["meaning_changed_turns"] == [10, 102]


def test_versus_resumes_and_adds_only_new_turns(turns):
    sessions = _his_session(turns)
    out = sessions / "parakeet-v3-shadow.jsonl"
    same = {"a": lambda p: (lambda x: "hey"), "b": lambda p: (lambda x: "hey")}
    first = ab.versus(str(turns), "a", "b", str(out), "cpu", 0, 2, None, None, make=same)
    assert first["new_this_run"] == 2
    second = ab.versus(str(turns), "a", "b", str(out), "cpu", 0, 0, None, None, make=same)
    assert (second["new_this_run"], second["skipped_done"], second["turns"]) == (1, 2, 3)
    assert len(out.read_text(encoding="utf-8").splitlines()) == 3


def test_a_stopped_versus_redoes_only_the_clip_it_was_on(turns):
    """Stopped while the second build was on its second clip: nothing the first build heard is heard again."""
    sessions = _his_session(turns)
    out = sessions / "v.jsonl"
    heard: list = []

    def build(name, stop_at=None):
        def make(_provider):
            heard.append(f"{name} loaded")

            def decode(x):
                secs = round(x.size / 16000, 1)
                if secs == stop_at:
                    raise KeyboardInterrupt
                heard.append((name, secs))
                return f"{name} {secs}"
            return decode
        return make
    with pytest.raises(KeyboardInterrupt):
        ab.versus(str(turns), "a", "b", str(out), "cpu", 0, 0, None, None, make={"a": build("a"), "b": build("b", 1.0)})
    saved = sessions / "main.asr-ab" / "versus.b.cpu.jsonl"
    with open(saved, "a", encoding="utf-8") as fh:
        fh.write('{"id": "10", "te')                              # and killed half way through a line
    heard.clear()
    s = ab.versus(str(turns), "a", "b", str(out), "cpu", 0, 0, None, None, make={"a": build("a"), "b": build("b")})
    assert heard == ["b loaded", ("b", 1.0), ("b", 1.0), ("b", 2.0)], "a is not loaded; b warms up and goes on"
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [(r["turn"], r["base"], r["new"]) for r in rows] == [(9, "a 0.5", "b 0.5"), (10, "a 1.0", "b 1.0"),
                                                               (102, "a 2.0", "b 2.0")] and s["turns"] == 3


def test_every_line_of_his_words_is_dated_by_when_he_said_them(turns):
    """The server expires these rows by `wall`, as it does his audio: a replay run late must not make old words new."""
    from datetime import datetime
    sessions = _his_session(turns)
    spoken = 1_760_000_000
    for f in turns.iterdir():
        os.utime(f, (spoken, spoken))
    (sessions / "main.jsonl").write_text(json.dumps({"id": 10, "text": "x", "wall": "2026-01-02T03:04:05-05:00"}) + "\n",
                                         encoding="utf-8")
    out = sessions / "v.jsonl"
    ab.versus(str(turns), "a", "b", str(out), "cpu", 0, 0, str(sessions / "main.jsonl"), None,
              make={"a": lambda p: (lambda x: "x"), "b": lambda p: (lambda x: "x")})

    def dated(path):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return {int(r.get("turn", r.get("id"))): datetime.strptime(r["wall"], "%Y-%m-%dT%H:%M:%S%z") for r in rows}
    logged = datetime.fromisoformat("2026-01-02T03:04:05-05:00")
    got = dated(out)
    assert got[10] == logged, "the turn log's own date"
    assert got[9].timestamp() == got[102].timestamp() == spoken, "a turn the log no longer has: its audio's"
    for e in ("a", "b"):
        assert {d.timestamp() for d in dated(sessions / "main.asr-ab" / f"versus.{e}.cpu.jsonl").values()} == {spoken}


def test_versus_since_turn_skips_older_turns(turns):
    sessions = _his_session(turns)
    s = ab.versus(str(turns), "a", "b", str(sessions / "v.jsonl"), "cpu", 9, 0, None, None,
                  make={"a": lambda p: (lambda x: "x"), "b": lambda p: (lambda x: "x")})
    assert s["new_this_run"] == 2


def test_versus_writes_nothing_outside_the_session_folder(turns, tmp_path):
    with pytest.raises(SystemExit, match="outside"):
        ab.versus(str(turns), "a", "b", str(tmp_path / "elsewhere.jsonl"), "cpu", 0, 0, None, None,
                  make={"a": lambda p: (lambda x: ""), "b": lambda p: (lambda x: "")})


def test_main_versus_takes_no_output_name_so_its_rows_always_expire(turns, capsys):
    """The server expires the one name it knows; a file under any other would keep his words for good."""
    with pytest.raises(SystemExit):
        ab.main(["versus", "--set", str(turns), "--out", str(turns.parent / "mine.jsonl")])
    assert "--out" in capsys.readouterr().err


def test_main_versus_refuses_a_set_that_is_not_his_kept_turns(tmp_path):
    with pytest.raises(SystemExit, match="turn-audio"):
        ab.main(["versus", "--set", str(tmp_path / "some-set")])


# ---- replay -----------------------------------------------------------------------------------------------------------

def test_lead_in_adds_silence_in_front_up_to_the_lead_asked_for():
    x = np.ones(1600, dtype=np.float32)
    y = ab.lead_in(x, 0.5)
    assert y.size == 1600 + int(0.3 * 16000), "the kept audio already carries 0.2 s, so 0.3 s more"
    assert not y[: int(0.3 * 16000)].any() and (y[int(0.3 * 16000):] == 1).all()
    assert ab.lead_in(x, 0.2) is x and ab.lead_in(x, 0.1) is x


def _fake_parakeet(seen):
    def parakeet(prec, provider, version="v2", hotwords=None):
        seen.append((prec, provider, hotwords is not None))
        tag = "beam" if hotwords is not None else "greedy"
        return lambda x: f"{tag} {x.size}"
    return parakeet


def test_replay_decodes_each_named_turn_three_ways_in_the_order_named(turns, monkeypatch):
    seen = []
    monkeypatch.setattr(ab, "parakeet", _fake_parakeet(seen))
    out_path = str(turns.parent / "main.asr-ab" / "replay.jsonl")
    out = ab.replay(str(turns), ["102", "9", "404"], 0.5, "fp32", "cpu", out_path, with_beam=True)
    assert [r["turn"] for r in out["rows"]] == ["102", "9", "404"]
    nine = out["rows"][1]
    assert nine == {"turn": "9", "as_is": "greedy 8000", "lead": f"greedy {8000 + 4800}", "beam": "beam 8000"}
    assert out["rows"][2] == {"turn": "404", "missing": True} and out["missing"] == 1
    assert seen == [("fp32", "cpu", False), ("fp32", "cpu", True)], "one model per build, fp32 on the cpu"
    with open(out_path, encoding="utf-8") as f:
        assert [json.loads(line)["turn"] for line in f] == ["102", "9", "404"]


def test_replay_without_beam_loads_one_model(turns, monkeypatch):
    seen = []
    monkeypatch.setattr(ab, "parakeet", _fake_parakeet(seen))
    out = ab.replay(str(turns), ["10"], 0.5, "fp32", "cpu", str(turns.parent / "main.asr-ab" / "r.jsonl"), False)
    assert "beam" not in out["rows"][0] and len(seen) == 1


def test_replay_writes_nothing_outside_the_session_folder_and_loads_nothing_first(turns, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(ab, "parakeet", _fake_parakeet(seen))
    with pytest.raises(SystemExit, match="outside"):
        ab.replay(str(turns), ["10"], 0.5, "fp32", "cpu", str(tmp_path / "elsewhere.jsonl"), True)
    assert seen == []


def test_main_replay_refuses_a_set_that_is_not_his_kept_turns(tmp_path):
    with pytest.raises(SystemExit, match="turn-audio"):
        ab.main(["replay", "--set", str(tmp_path / "some-set"), "--turns", "1"])
