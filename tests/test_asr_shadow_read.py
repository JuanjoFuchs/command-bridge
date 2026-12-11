"""scripts/asr_shadow_read.py: the day of shadow re-decodes, summarized. Light: made-up stamps and a temp log."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import asr_shadow_read as r  # noqa: E402


def s(turn, pieces, whole, ms=900, wall="2026-12-04T18:00:00-05:00"):
    return {"stage": "asr_shadow", "turn": turn, "pieces_words": pieces, "whole_words": whole, "decode_ms": ms,
            "wall": wall}


def test_found_lost_and_skipped_are_counted_apart():
    out = r.summarize([s(1, 10, 14), s(2, 8, 8), s(3, 9, 7, ms=1500),
                       {"stage": "asr_shadow", "turn": 4, "skipped": "busy"},
                       {"stage": "asr_shadow", "turn": 5, "skipped": "stall"}])
    assert out["turns"] == 5 and out["decoded"] == 3 and out["skipped"] == {"busy": 1, "stall": 1}
    assert out["found_words_on"] == 1 and out["words_found"] == 4 and out["lost_words_on"] == 1
    assert out["decode_ms_median"] == 900 and out["decode_ms_max"] == 1500
    assert [t["turn"] for t in out["found_turns"]] == [1]


def test_an_empty_window_says_so():
    out = r.summarize([])
    assert out["turns"] == 0 and out["decode_ms_median"] is None


def test_the_window_and_the_stage_filter(tmp_path):
    log = tmp_path / "main.timing.jsonl"
    log.write_text("\n".join(json.dumps(x) for x in [
        s(1, 1, 2, wall="2026-12-04T17:00:00-05:00"),
        s(2, 1, 2, wall="2026-12-04T19:00:00-05:00"),
        {"stage": "asr_piece_empty", "turn": 3, "wall": "2026-12-04T19:00:00-05:00"},
        s(4, 1, 2, wall="2026-12-05T19:00:00-05:00"),
    ]) + "\nnot json\n", encoding="utf-8")
    got = r.read_stamps(log, "2026-12-04T18:00", "2026-12-05T00:00")
    assert [x["turn"] for x in got] == [2]
