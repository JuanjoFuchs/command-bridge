"""Smoke test for scripts/voiceprint_window_review.py, the re-runnable review of the 10 s voiceprint window (vela,
"The review script will be rerun after a week of data, so move it from scratch into the repo scripts with
a smoke test"). Hand-written rows; values computed by hand."""
import importlib.util
import pathlib

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "voiceprint_window_review.py"
spec = importlib.util.spec_from_file_location("voiceprint_window_review", SCRIPT)
assert spec is not None and spec.loader is not None
review_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review_mod)

ROWS = [
    # before the change: one long turn on the phone (its length from the utterance_end before it), one short
    {"stage": "utterance_end", "wall": "2026-11-10T10:00:00-05:00", "audio_s": 14.0},
    {"stage": "voice_scored", "wall": "2026-11-10T10:00:01-05:00", "mic": "phone", "similarity": 0.80},
    {"stage": "voice_scored", "wall": "2026-11-10T10:05:00-05:00", "mic": "phone", "similarity": 0.40, "audio_s": 3.0},
    {"stage": "barge_in", "wall": "2026-11-10T10:06:00-05:00", "score": 0.6},
    # after: a long turn scored lower, a memory row, and a row outside both periods
    {"stage": "voice_scored", "wall": "2026-11-15T09:00:00-05:00", "mic": "phone", "similarity": 0.70,
     "audio_s": 22.0, "rss_mb": 1500.0},
    {"stage": "proc_memory", "wall": "2026-11-15T09:10:00-05:00", "rss_mb": 1700.0},
    {"stage": "voice_scored", "wall": "2026-12-30T09:00:00-05:00", "mic": "phone", "similarity": 0.1, "audio_s": 2.0},
    {"stage": "voice_scored", "wall": "2026-11-15T09:20:00-05:00", "mic": "phone", "similarity": "n/a"},
]


def test_the_review_splits_by_period_mic_and_length():
    got = review_mod.review(ROWS, "2026-11-13T18:14", 7)
    by = {(g["period"], g["mic"], g["turns"]): g for g in got["groups"]}
    assert by[("before", "phone", ">10s")]["mean"] == 0.8
    assert by[("after", "phone", ">10s")]["mean"] == 0.7
    assert by[("before", "phone", "<=10s")]["below_accept"] == 1.0
    assert ("after", "phone", "<=10s") not in by            # the row is outside both periods
    assert got["barges"]["before"] == {"n": 1, "mean": 0.6, "min": 0.6}
    assert got["memory_rss_mb"] == {"after": {"n": 2, "min": 1500.0, "max": 1700.0}}


def test_with_no_memory_rows_it_says_so():
    assert review_mod.review(ROWS[:4], "2026-11-13T18:14", 7)["memory_rss_mb"] is None
