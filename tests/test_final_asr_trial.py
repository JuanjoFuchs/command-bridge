"""scripts/final_asr_trial.py: a Cohere-final trial read from the timing log and the turn records, with no server."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import final_asr_trial as t  # noqa: E402


def read(stage="final_read", **kw):
    return {"stage": stage, "wall": "2026-01-07T10:00:00.5-05:00", "engine": "cohere-nano", **kw}


def turn(id_, preview, final, parakeet, wall="2026-01-07T10:00:00-05:00"):
    return {"id": id_, "wall": wall, "text": "x", "readings": {"preview": preview, "final": final, "parakeet": parakeet}}


def test_waits_and_fallbacks_by_reason_never_count_a_fallback_as_a_wait():
    rows = [read(audio_s=15.0, waited_s=1.0), read(audio_s=3.0, waited_s=0.3),
            read(audio_s=30.0, waited_s=15.0, fallback="late"), read(audio_s=2.0, waited_s=0.0, fallback="loading"),
            read(audio_s=2.0, waited_s=0.1, fallback="late"), read(stage="turn_bracketed", brackets=1)]
    s, _ = t.summarize(rows, [])
    assert s["turns_read"] == 5 and s["cohere_wrote"] == 2
    assert s["fallbacks"] == {"late": 2, "loading": 1}
    assert s["waited_s"] == {"n": 2, "p50": 1.0, "p90": 1.0, "max": 1.0}
    assert set(s["waited_s_by_length"]) == {"0-5s", "10-20s"}


def test_the_words_cohere_changed_are_counted_and_a_same_reading_is_not_a_change():
    turns = [turn(7, "Add two spoons of sugar.", "Add two scoops of sugar.", "Add two spoons of sugar."),
             turn(9, "Um, soak nine beans overnight.", "soak 9 beans overnight", "Um, soak nine beans overnight."),  # number form, filler, case
             {"id": 10, "wall": "2026-01-07T10:05:00-05:00", "text": "parakeet only turn"}]
    s, detail = t.summarize([], turns)
    assert s["turns_with_both_readings"] == 2
    assert s["cohere_differs_from_live"] == 1 and s["cohere_differs_from_parakeet"] == 1
    (d,) = detail
    assert d["turn"] == 7 and {"a": "spoons", "b": "scoops"} in d["live_to_cohere"]


def test_the_window_and_the_words_file_and_no_words_on_stdout(tmp_path, capsys):
    sess = tmp_path
    with open(sess / "main.timing.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(read(audio_s=5.0, waited_s=0.5)) + "\n")
        fh.write(json.dumps({**read(audio_s=5.0, waited_s=9.0), "wall": "2026-01-06T10:00:00-05:00"}) + "\n")
        fh.write("{cut short\n")
    with open(sess / "main.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(turn(7, "two spoons", "two scoops", "two spoons")) + "\n")
    assert t.main(["--sessions", str(sess), "--since", "2026-01-07T00:00", "--words"]) == 0
    out = capsys.readouterr().out
    s = json.loads(out)
    assert s["turns_read"] == 1 and s["waited_s"]["max"] == 0.5, "the row before --since is left out"
    assert "spoons" not in out and "scoops" not in out, "his words never reach stdout"
    rows = [json.loads(line) for line in open(sess / "main.final-asr-trial.jsonl", encoding="utf-8")]
    assert rows[0]["turn"] == 7 and rows[0]["live_to_cohere"]
