"""scripts/second_pass_read.py: a shadow day of the second pass as numbers. Made-up rows only."""
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("second_pass_read", os.path.join(ROOT, "scripts", "second_pass_read.py"))
assert _spec and _spec.loader
sr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sr)


def _row(turn, preview: str | None = "stop it", final="stop it", second="stop it", took=1.0, **kw):
    return {"turn": turn, "wall": f"2026-01-0{turn}T10:00:00", "audio_s": 3.0, "preview": preview, "final": final,
            "recorded": final, "final_s": 0.4, "second": second, "decode_s": took - 0.2, "close_to_second_s": took,
            "in_time": took <= 2.0, "would": final, "brackets_added": 0, "guard": None, **kw}


def test_the_share_in_time_counts_a_turn_it_never_read_as_missed():
    rows = [_row(1), _row(2, took=3.0), {"turn": 3, "wall": "2026-01-03T10:00:00", "error": "backlog"}, _row(4)]
    s = sr.summary(rows)
    assert (s["turns"], s["read"], s["in_time"], s["in_time_pct"]) == (4, 3, 2, 50.0)
    assert s["not_read"] == {"backlog": 1} and s["close_to_second_s"]["max"] == 3.0


def test_a_turn_held_to_be_joined_is_in_no_time_and_no_share():
    rows = [_row(1), _row(2, took=3.0), _row(3, took=9.0, held=True, second="stop that"),
            {"turn": 4, "wall": "2026-01-04T10:00:00", "error": "backlog", "held": True}]
    s = sr.summary(rows)
    assert (s["turns"], s["read"], s["held"], s["in_time"], s["in_time_pct"]) == (4, 3, 2, 1, 50.0)
    assert s["close_to_second_s"]["max"] == 3.0 and s["by_length"]["0-5 s"]["turns"] == 2
    assert s["second_heard_other_words"] == 1, "its words still count"
    assert sr.summary([_row(1, held=True)])["in_time_pct"] is None


def test_times_are_split_by_how_long_he_spoke():
    s = sr.summary([_row(1), _row(2, took=5.0, audio_s=12.0), _row(3, took=9.0, audio_s=30.0)])
    assert {k: (v["turns"], v["in_time"]) for k, v in s["by_length"].items()} == {
        "0-5 s": (1, 1), "10-20 s": (1, 0), "20+ s": (1, 0)}


def test_each_pass_is_counted_by_the_words_it_heard_differently():
    s = sr.summary([
        _row(1, second="Stop it."),                                     # punctuation and case: the same words
        _row(2, final="stop that"),                                     # parakeet's final alone
        _row(3, second="stop that", brackets_added=1),                  # the second pass alone
        _row(4, second="", guard="blank"),
    ])
    assert (s["final_heard_other_words"], s["second_heard_other_words"], s["second_added_a_reading"]) == (1, 1, 1)
    assert s["guards"] == {"blank": 1} and s["to_judge"] == 2


def test_with_no_preview_the_second_pass_is_measured_against_the_final():
    s = sr.summary([_row(1, preview=None, second="stop that")])
    assert s["second_heard_other_words"] == 1 and s["to_judge"] == 1


def test_the_sheet_holds_only_turns_whose_readings_differ():
    (one,) = sr.sheet([_row(1), _row(2, second="stop that"), {"turn": 3, "error": "backlog"}])
    assert one["turn"] == 2 and one["second"] == "stop that" and one["said"] == one["verdict"] == ""


def _log(folder, rows):
    folder.mkdir()
    (folder / "main.second-pass.jsonl").write_text(
        "\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return folder


def test_a_window_reads_its_days_and_the_latest_row_of_a_turn(tmp_path):
    log = _log(tmp_path / "s", [_row(1), _row(2, took=9.0), _row(2), _row(3), '{"turn": 4, "se'])
    rows = sr.read(str(log / "main.second-pass.jsonl"), "2026-01-02", "2026-01-03")
    assert [(r["turn"], r["close_to_second_s"]) for r in rows] == [(2, 1.0)]


def test_the_numbers_printed_carry_none_of_his_words(tmp_path, capsys):
    log = _log(tmp_path / "s", [_row(1, second="a private thing", brackets_added=1)])
    assert sr.main(["--sessions", str(log), "--sheet"]) == 0
    assert "private" not in capsys.readouterr().out
    assert "private" in (log / "main.second-pass-sheet.jsonl").read_text(encoding="utf-8")


def test_the_sheet_takes_no_name_so_the_pruning_always_finds_it(tmp_path):
    log = _log(tmp_path / "s", [_row(1, second="stop that")])
    with pytest.raises(SystemExit):
        sr.main(["--sessions", str(log), "--sheet", str(log / "mine.jsonl")])
    assert [p.name for p in log.iterdir()] == ["main.second-pass.jsonl"]


def test_a_sheet_being_judged_is_not_overwritten(tmp_path):
    log = _log(tmp_path / "s", [_row(1, second="stop that")])
    sheet = log / "main.second-pass-sheet.jsonl"
    sheet.write_text('{"turn": 1, "said": "stop that"}\n', encoding="utf-8")
    with pytest.raises(SystemExit, match="being judged"):
        sr.main(["--sessions", str(log), "--sheet"])
    assert "stop that" in sheet.read_text(encoding="utf-8")


def test_a_session_the_shadow_never_ran_for_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="has not run"):
        sr.main(["--sessions", str(tmp_path)])
