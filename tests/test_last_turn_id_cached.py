"""`store.last_turn_id` is a lookup, not a pass over every turn.

Every status and watch asks for it, and a day's log is ~20,000 turns: a profile of the running server put about 4% of
its busy samples in the max() over the whole list. The parse cache now keeps the largest id as turns are appended.
"""
import json

from command_bridge import store


def _row(i):
    return json.dumps({"id": i, "session": "dev", "text": f"turn {i}", "addressed": True, "final": True}) + "\n"


def test_it_follows_appends_and_answers_minus_one_for_none(tmp_path):
    base = str(tmp_path)
    assert store.last_turn_id("dev", base) == -1
    (tmp_path / "dev.jsonl").write_text(_row(0) + _row(5) + _row(3), encoding="utf-8")
    assert store.last_turn_id("dev", base) == 5, "the largest id, not the last line's"
    with open(tmp_path / "dev.jsonl", "a", encoding="utf-8") as fh:
        fh.write(_row(9))
    assert store.last_turn_id("dev", base) == 9


def test_a_complete_final_line_without_its_newline_counts(tmp_path):
    (tmp_path / "dev.jsonl").write_text(_row(1) + _row(7).rstrip("\n"), encoding="utf-8")
    assert store.last_turn_id("dev", str(tmp_path)) == 7


def test_a_rewritten_log_starts_over(tmp_path):
    p = tmp_path / "dev.jsonl"
    p.write_text(_row(40) + _row(41), encoding="utf-8")
    assert store.last_turn_id("dev", str(tmp_path)) == 41
    p.write_text(_row(2), encoding="utf-8")
    assert store.last_turn_id("dev", str(tmp_path)) == 2


def test_it_never_walks_the_turns_it_already_has(tmp_path, monkeypatch):
    base = str(tmp_path)
    (tmp_path / "dev.jsonl").write_text("".join(_row(i) for i in range(500)), encoding="utf-8")
    assert store.last_turn_id("dev", base) == 499
    calls = []
    real = store._turn_id
    monkeypatch.setattr(store, "_turn_id", lambda t: calls.append(1) or real(t))
    with open(tmp_path / "dev.jsonl", "a", encoding="utf-8") as fh:
        fh.write(_row(500))
    assert store.last_turn_id("dev", base) == 500
    assert store.last_turn_id("dev", base) == 500
    assert len(calls) == 1, "only the one new turn is looked at"


def test_read_turns_is_unchanged(tmp_path):
    (tmp_path / "dev.jsonl").write_text(_row(0) + _row(1) + _row(2)[:12], encoding="utf-8")
    assert [t["id"] for t in store.read_turns("dev", str(tmp_path))] == [0, 1]
