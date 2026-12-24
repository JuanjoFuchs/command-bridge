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


def t(i, text, t0, t1, wall="2001-04-01T12:00:00"):
    return {"id": i, "text": text, "t_start": t0, "t_end": t1, "wall": wall}


def test_a_turn_the_next_one_carries_on_closed_mid_thought():
    turns = [t(1, "The rope on the left", 0, 5), t(2, "is too short for this boat.", 6, 9),
             t(3, "Cut a new piece.", 10, 11), t(4, "Boil the kettle.", 12, 13)]
    assert tc.mid_thought(turns) == [1]


def test_a_carry_on_needs_to_come_soon_and_on_the_same_run():
    assert tc.mid_thought([t(1, "The kettle", 0, 1), t(2, "is on the shelf", 1 + tc.GAP_S + 0.5, 9)]) == []
    assert tc.mid_thought([t(1, "The kettle", 500, 501), t(2, "is on the shelf", 3, 4)]) == [], "clock restarted"
    assert tc.mid_thought([t(1, "The kettle", 0, 1), t(2, "I put the shelf up", 2, 4)]) == [], "I is a start"


def test_a_bare_filler_turn_closed_mid_thought():
    assert tc.mid_thought([t(1, "Um.", 0, 1), t(2, "Mm-hmm", 20, 21), t(3, "Um, go.", 40, 41)]) == [1, 2]


def test_per_day_counts_the_waits_stamped_and_says_when_none_were():
    turns = [t(1, "The kettle", 0, 1, "2001-04-02T10:00:00"), t(2, "is on the shelf", 2, 3, "2001-04-02T10:00:03"),
             t(3, "Ship it.", 0, 1, "2001-04-03T10:00:00")]
    closes = [{"stage": "utterance_end", "wall": "2001-04-03T10:00:01", "trailing_silence_ms": 1000},
              {"stage": "utterance_end", "wall": "2001-04-03T10:01:00", "trailing_silence_ms": 2000},
              {"stage": "turn_logged", "wall": "2001-04-02T10:00:01", "end_reason": "model-early"},
              {"stage": "utterance_end", "wall": "2001-04-02T10:00:01"}]
    days = tc.per_day(turns, closes)
    assert days["2001-04-02"]["mid_thought"] == 1 and days["2001-04-02"]["wait_ms"] == "not stamped"
    assert days["2001-04-02"]["end_reason"] == {"model-early": 1}
    assert days["2001-04-03"]["wait_ms"] == {"n": 2, "median": 1500.0, "p90": 2000}


def _end(utt, mono, audio_s, run="r1"):
    return {"stage": "utterance_end", "utt": utt, "mono": mono, "audio_s": audio_s, "server_boot": run,
            "wall": "2001-03-14T09:00:00"}


def _logged(turn, utt, parts=1, run="r1"):
    return {"stage": "turn_logged", "utt": utt, "turn": turn, "parts": parts, "server_boot": run,
            "wall": "2001-03-14T09:00:00", "end_reason": "model-complete"}


def test_the_gap_is_read_on_the_wall_clock_not_the_buffer_clock(tmp_path, capsys):
    """"The lid stays on." closed, he was quiet for 6 s, then "so the steam...". The turn log's
    buffer clock says the next turn began at once: it leaves the quiet out. Within --gap 2 it is no cut."""
    (tmp_path / "main.jsonl").write_text("\n".join(json.dumps(d) for d in [
        t(1, "The lid stays on.", 20.0, 30.0, "2001-03-14T09:00:00"),
        t(2, "so the steam cooks the rice.", 30.0, 42.0, "2001-03-14T09:00:18")]) + "\n",
        encoding="utf-8")
    (tmp_path / "main.timing.jsonl").write_text("\n".join(json.dumps(d) for d in [
        _end("u1", 500.0, 10.0), _logged(1, "u1"), _end("u2", 518.0, 12.0), _logged(2, "u2")]) + "\n",
        encoding="utf-8")
    assert tc.main(["--sessions", str(tmp_path), "--gap", "2"]) == 0
    assert json.loads(capsys.readouterr().out)["days"]["2001-03-14"]["mid_thought_ids"] == []
    assert tc.main(["--sessions", str(tmp_path), "--gap", "10"]) == 0
    assert json.loads(capsys.readouterr().out)["days"]["2001-03-14"]["mid_thought_ids"] == [1]


def test_a_joined_turn_runs_from_its_first_part_to_its_last_and_is_counted():
    records = [_end("u1", 100.0, 4.0), {"stage": "turn_held", "utt": "u1", "parts": 1, "server_boot": "r1"},
               _end("u2", 110.0, 3.0), {"stage": "turn_held", "utt": "u2", "parts": 2, "server_boot": "r1"},
               _end("u3", 120.0, 2.0), _logged(7, "u3", parts=3), _end("u4", 125.0, 1.0), _logged(8, "u4")]
    assert tc.wall_clock(records) == {7: (96.0, 120.0, "r1"), 8: (124.0, 125.0, "r1")}
    assert tc.per_day([], records)["2001-03-14"]["joined"] == 1


def test_turns_on_different_server_runs_never_carry_on():
    a, b = t(1, "The kettle", 10, 11), t(2, "is on the shelf", 12, 13)
    assert tc.mid_thought([{**a, "run": "r1"}, {**b, "run": "r2"}]) == []
    assert tc.mid_thought([{**a, "run": "r1"}, {**b, "run": "r1"}]) == [1]


def test_main_reads_the_session_logs(tmp_path, capsys):
    (tmp_path / "main.jsonl").write_text("\n".join(json.dumps(d) for d in [
        {"id": 1, "text": "The kettle", "t_start": 0, "t_end": 1, "wall": "2001-04-01T10:00:00"},
        {"id": 2, "text": "is on the shelf", "t_start": 2, "t_end": 3, "wall": "2001-04-01T10:00:03"}]) + "\n",
        encoding="utf-8")
    (tmp_path / "main.timing.jsonl").write_text(json.dumps({"stage": "utterance_end", "wall": "2001-04-01T10:00:01",
                                                            "trailing_silence_ms": 1000}) + "\n", encoding="utf-8")
    assert tc.main(["--sessions", str(tmp_path)]) == 0
    day = json.loads(capsys.readouterr().out)["days"]["2001-04-01"]
    assert day["mid_thought_ids"] == [1] and day["wait_ms"]["median"] == 1000


def _three_turns(tmp_path):
    """Made-up turns: two on one day (morning and afternoon) and one the next; no timing lines needed for counting."""
    (tmp_path / "main.jsonl").write_text("\n".join(json.dumps(d) for d in [
        {"id": 1, "text": "Morning.", "t_start": 0, "t_end": 1, "wall": "2001-03-14T09:00:00-05:00"},
        {"id": 2, "text": "Afternoon.", "t_start": 0, "t_end": 1, "wall": "2001-03-14T15:00:00-05:00"},
        {"id": 3, "text": "Next day.", "t_start": 0, "t_end": 1, "wall": "2001-03-15T10:00:00-05:00"}]) + "\n",
        encoding="utf-8")
    (tmp_path / "main.timing.jsonl").write_text("", encoding="utf-8")


def _turns(capsys) -> dict:
    return {day: v["turns"] for day, v in json.loads(capsys.readouterr().out)["days"].items()}


def test_since_takes_a_time_so_a_day_splits_at_a_moment(tmp_path, capsys):
    """The before and after split at a moment in the day, written either way."""
    _three_turns(tmp_path)
    for since in ("2001-03-14T10:30", "2001-03-14 10:30"):
        assert tc.main(["--sessions", str(tmp_path), "--since", since]) == 0
        assert _turns(capsys) == {"2001-03-14": 1, "2001-03-15": 1}, since


def test_since_a_bare_date_starts_at_that_days_start(tmp_path, capsys):
    """Only `--until` moves a bare date (to the next day's start); a bare `--since` date is that day's own start, so
    the whole of that day is in."""
    _three_turns(tmp_path)
    assert tc.main(["--sessions", str(tmp_path), "--since", "2001-03-14"]) == 0
    assert _turns(capsys) == {"2001-03-14": 2, "2001-03-15": 1}


def test_until_a_date_takes_that_whole_day(tmp_path, capsys):
    """A bare `--until` date compared as text dropped that whole day (every time that day sorts after the bare date)."""
    _three_turns(tmp_path)
    assert tc.main(["--sessions", str(tmp_path), "--until", "2001-03-14"]) == 0
    assert _turns(capsys) == {"2001-03-14": 2}
    assert tc.main(["--sessions", str(tmp_path), "--until", "2001-03-14T12:00"]) == 0
    assert _turns(capsys) == {"2001-03-14": 1}


def test_a_window_without_leading_zeros_means_the_same_moment(tmp_path, capsys):
    """`2001-03-4` parsed as March 4 but was compared as written, so it sorted after `2001-03-14` and silently dropped
    days; `10:5` the same within a day. What is compared is what was parsed."""
    _three_turns(tmp_path)
    assert tc.main(["--sessions", str(tmp_path), "--since", "2001-03-4"]) == 0
    assert _turns(capsys) == {"2001-03-14": 2, "2001-03-15": 1}
    assert tc.main(["--sessions", str(tmp_path), "--since", "2001-03-14 10:5"]) == 0
    assert _turns(capsys) == {"2001-03-14": 1, "2001-03-15": 1}
    assert tc.main(["--sessions", str(tmp_path), "--until", "2001-03-14T9:1"]) == 0
    assert _turns(capsys) == {"2001-03-14": 1}


def test_a_split_counts_each_turn_exactly_once(tmp_path, capsys):
    """One half-open window, from --since up to but not including --until: a turn inside the split minute, or exactly
    at the split, belongs to after. Both ends inclusive counted the turn in the split minute on both sides."""
    (tmp_path / "main.jsonl").write_text("\n".join(json.dumps(d) for d in [
        {"id": 1, "text": "Before.", "t_start": 0, "t_end": 1, "wall": "2001-03-14T10:20:00-05:00"},
        {"id": 2, "text": "In the minute.", "t_start": 0, "t_end": 1, "wall": "2001-03-14T10:30:20-05:00"},
        {"id": 3, "text": "After.", "t_start": 0, "t_end": 1, "wall": "2001-03-14T11:40:00-05:00"}]) + "\n",
        encoding="utf-8")
    (tmp_path / "main.timing.jsonl").write_text("", encoding="utf-8")
    assert tc.main(["--sessions", str(tmp_path), "--until", "2001-03-14T10:30"]) == 0
    before = _turns(capsys)
    assert tc.main(["--sessions", str(tmp_path), "--since", "2001-03-14T10:30"]) == 0
    after = _turns(capsys)
    assert (before, after) == ({"2001-03-14": 1}, {"2001-03-14": 2})
    assert tc.main(["--sessions", str(tmp_path), "--until", "2001-03-14T10:30:20"]) == 0
    assert _turns(capsys) == {"2001-03-14": 1}, "a turn exactly at --until belongs to after"


def test_a_window_that_is_not_a_date_or_time_is_refused_not_guessed(tmp_path, capsys):
    _three_turns(tmp_path)
    for bad in ("12/11", "yesterday", "2001-03-14T25:00"):
        assert tc.main(["--sessions", str(tmp_path), "--since", bad]) == 2, bad
        assert "since" in json.loads(capsys.readouterr().out)["error"]
