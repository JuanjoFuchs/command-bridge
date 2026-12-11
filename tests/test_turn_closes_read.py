"""scripts/turn_closes.py: per day, the turns that closed mid-thought and the wait from his last speech to the close.
Made-up logs only."""
import importlib.util
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("turn_closes", os.path.join(ROOT, "scripts", "turn_closes.py"))
assert _spec and _spec.loader
tc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tc)


def t(i, text, t0, t1, wall="2026-12-09T12:00:00"):
    return {"id": i, "text": text, "t_start": t0, "t_end": t1, "wall": wall}


def test_a_turn_the_next_one_carries_on_closed_mid_thought():
    turns = [t(1, "But I also think. Tinker job as operators.", 0, 5), t(2, "is to pull the LLM towards us.", 6, 9),
             t(3, "Find another one.", 10, 11), t(4, "Just keep that one.", 12, 13)]
    assert tc.mid_thought(turns) == [1]


def test_a_carry_on_needs_to_come_soon_and_on_the_same_run():
    assert tc.mid_thought([t(1, "On number five", 0, 1), t(2, "is the one", 1 + tc.GAP_S + 0.5, 9)]) == []
    assert tc.mid_thought([t(1, "On number five", 500, 501), t(2, "is the one", 3, 4)]) == [], "clock restarted"
    assert tc.mid_thought([t(1, "On number five", 0, 1), t(2, "I mean the one", 2, 4)]) == [], "I is a start"


def test_a_bare_filler_turn_closed_mid_thought():
    assert tc.mid_thought([t(1, "Um.", 0, 1), t(2, "Mm-hmm", 20, 21), t(3, "Um, go.", 40, 41)]) == [1, 2]


def test_per_day_counts_the_waits_stamped_and_says_when_none_were():
    turns = [t(1, "On number five", 0, 1, "2026-12-08T10:00:00"), t(2, "is the one", 2, 3, "2026-12-08T10:00:03"),
             t(3, "Ship it.", 0, 1, "2026-12-10T10:00:00")]
    closes = [{"stage": "utterance_end", "wall": "2026-12-10T10:00:01", "trailing_silence_ms": 1300},
              {"stage": "utterance_end", "wall": "2026-12-10T10:01:01", "trailing_silence_ms": 1500},
              {"stage": "turn_logged", "wall": "2026-12-08T10:00:01", "end_reason": "model-early"},
              {"stage": "utterance_end", "wall": "2026-12-08T10:00:01"}]
    days = tc.per_day(turns, closes)
    assert days["2026-12-08"]["mid_thought"] == 1 and days["2026-12-08"]["wait_ms"] == "not stamped"
    assert days["2026-12-08"]["end_reason"] == {"model-early": 1}
    assert days["2026-12-10"]["wait_ms"] == {"n": 2, "median": 1400.0, "p90": 1500}


def test_main_reads_the_session_logs(tmp_path, capsys):
    (tmp_path / "main.jsonl").write_text("\n".join(json.dumps(d) for d in [
        {"id": 1, "text": "On number five", "t_start": 0, "t_end": 1, "wall": "2026-12-09T10:00:00"},
        {"id": 2, "text": "is the one", "t_start": 2, "t_end": 3, "wall": "2026-12-09T10:00:03"}]) + "\n",
        encoding="utf-8")
    (tmp_path / "main.timing.jsonl").write_text(json.dumps({"stage": "utterance_end", "wall": "2026-12-09T10:00:01",
                                                            "trailing_silence_ms": 1250}) + "\n", encoding="utf-8")
    assert tc.main(["--sessions", str(tmp_path)]) == 0
    day = json.loads(capsys.readouterr().out)["days"]["2026-12-09"]
    assert day["mid_thought_ids"] == [1] and day["wait_ms"]["median"] == 1250
