"""scripts/asr_panel.py: several engines over the same kept turns, judged against the live text. Made-up turns and
stand-in engines only: no model loads, nothing of his."""
import json
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import asr_panel  # noqa: E402

NAMES = {"vela", "forgetmenot"}


def row(turn, live, **engines):
    return asr_panel.panel_row(turn, "2026-01-05T10:00:00-0500", live,
                               {e: {"text": t, "latency_s": 1.0, "dur": 3.0} for e, t in engines.items()}, NAMES)


def test_a_difference_of_fillers_or_form_is_not_judged_and_a_changed_word_is():
    r = row(1, "um figs don't float", a="figs do not float", b="figs don't gloat")
    assert r["engines"]["a"]["class"] == "no_meaning_change" and r["engines"]["b"]["class"] == "everyday"
    assert r["judge"] is True
    same = row(2, "Chop it.", a="Chop it", b="chop it")
    assert same["judge"] is False and same["engines"]["a"]["diff"] == []


def test_a_changed_name_is_a_name_whichever_side_holds_it():
    r = row(3, "a cellar full of apples", a="vela full of apples")
    assert r["engines"]["a"]["class"] == "name"
    r = row(4, "water the forgetmenot", a="water the forget me nut")
    assert r["engines"]["a"]["class"] == "name"


def test_the_yardstick_is_the_live_text_not_another_engine():
    # both engines agree with each other and differ from live: each is scored against live
    r = row(5, "olives need salt", a="olives need malt", b="olives need malt")
    assert [r["engines"][e]["diff"] for e in "ab"] == [[{"op": "replace", "parakeet": "salt", "cohere": "malt"}]] * 2


def test_score_counts_fixes_and_breaks_per_engine_and_class():
    rows = [row(10, "olives need malt", a="olives need salt", b="olives need malt"),     # a fixes everyday
            row(11, "row with vela", a="row with a yeller", b="row with vela"),                      # a breaks a name
            row(12, "dry the spoon", a="dry the spool", b="dry the moon"),  # both wrong / b cannot tell
            row(13, "fine", a="fine", b="fine"),                                   # nothing to judge
            row(14, "stir the soup", a="stir the soap")]                          # unjudged
    verdicts = {"10": {"right": ["a"], "why": "salt is right"}, "11": {"right": ["live", "b"]},
                "12": {"right": []}, "14": None}
    verdicts = {k: v for k, v in verdicts.items() if v is not None}
    got = asr_panel.score(rows, verdicts)
    t = got["table"]
    assert t["a"]["everyday"]["fixes"] == 1 and t["a"]["name"]["breaks"] == 1
    assert t["a"]["everyday"]["both_wrong"] == 1 and t["b"]["everyday"]["both_wrong"] == 1
    assert t["a"]["everyday"]["unjudged"] == 1
    assert got["net"] == {"a": 0, "b": 0} and got["to_judge"] == 4


def test_both_readings_right_is_its_own_count_never_cannot_tell():
    rows = [row(30, "the pan has a lid", a="a lid the pan has"), row(31, "olives need malt", a="olives need salt")]
    got = asr_panel.score(rows, {"30": {"right": ["live", "a"]}, "31": {"cannot_tell": True}})["table"]["a"]["everyday"]
    assert got["both_right"] == 1 and got["cannot_tell"] == 1 and got["fixes"] == got["breaks"] == 0


def test_score_refuses_a_verdict_it_cannot_read():
    rows = [row(20, "olives need malt", a="olives need salt")]
    with pytest.raises(ValueError):
        asr_panel.score(rows, {"20": {"why": "no reading named"}})
    with pytest.raises(ValueError):
        asr_panel.score(rows, {"20": {"right": ["c"]}})
    assert asr_panel.score(rows, {"20": {"cannot_tell": True}})["table"]["a"]["everyday"]["cannot_tell"] == 1


def test_speed_is_measured_against_the_two_second_cap():
    rows = [asr_panel.panel_row(i, None, "x", {"a": {"text": "x", "latency_s": s, "dur": 5}}, NAMES)
            for i, s in enumerate([0.5, 1.9, 2.0, 2.1, 8.0])]
    sp = asr_panel.score(rows, {})["speed"]["a"]
    assert sp["within_cap"] == 3 and sp["max_s"] == 8.0 and sp["decoded"] == 5


def write_wav(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * int(16000 * seconds))


@pytest.fixture
def sessions(tmp_path):
    d = tmp_path / "sessions"
    (d / "main.turn-audio").mkdir(parents=True)
    for turn, s in ((100, 1.0), (101, 2.0), (102, 3.0), (200, 4.0)):
        write_wav(d / "main.turn-audio" / f"{turn}.wav", s)
    shadow = [{"turn": 100, "wall": "2026-01-05T10:00:00-0500", "today": "olives need malt", "final": "olives need malt"},
              {"turn": 101, "wall": "2026-01-05T10:01:00-0500", "today": "chop it", "final": "chop it"},
              {"turn": 103, "wall": "2026-01-05T10:02:00-0500", "today": "no audio kept", "final": "x"}]
    (d / "main.second-pass.jsonl").write_text("".join(json.dumps(r) + "\n" for r in shadow), encoding="utf-8")
    turns = [{"id": 100, "wall": "2026-01-05T10:00:00-0500", "text": "olives need silt", "lane": "vela"},  # before its brackets
             {"id": 200, "wall": "2026-01-05T11:00:00-0500", "text": "la sopa ya está fría", "lane": "vela"}]
    (d / "main.jsonl").write_text("".join(json.dumps(r) + "\n" for r in turns), encoding="utf-8")
    (d / "main.lanes.json").write_text(json.dumps({"vela": {}}), encoding="utf-8")
    return d


def stand_in(texts_by_seconds, loads):
    """An engine that hears by the clip's length, and counts its loads."""
    def load(_provider):
        loads.append(1)
        return lambda x: texts_by_seconds[round(x.size / 16000)]
    return load


def test_run_decodes_the_shadow_turns_and_the_named_ones_and_saves_in_the_session_folder(sessions):
    loads = []
    make = {"a": stand_in({1: "olives need salt", 2: "chop it", 4: "la sopa ya esta fria"}, loads),
            "b": stand_in({1: "olives need malt", 2: "shop it", 4: "la ropa ya esta fria"}, loads)}
    out = asr_panel.run(sessions, "main", ["a", "b"], [200], True, "cpu", 0, make, sessions)
    assert out["turns"] == 3 and out["missing_audio"] == [103]
    assert Path(out["out"]).parent == sessions / "main.asr-ab" and Path(out["out"]).name.startswith("versus.")
    rows = {r["turn"]: r for r in map(json.loads, Path(out["out"]).read_text(encoding="utf-8").splitlines())}
    assert rows[100]["live"] == "olives need malt" and rows[100]["engines"]["a"]["class"] == "everyday"
    assert rows[200]["live"] == "la sopa ya está fría" and rows[200]["spanish"] is True
    assert all(r["wall"] for r in rows.values())                       # every row expires with his audio
    assert len(loads) == 2
    again = asr_panel.run(sessions, "main", ["a", "b"], [200], True, "cpu", 0, make, sessions)
    assert again["turns"] == 3 and len(loads) == 2                     # a rerun decodes nothing it already has


def test_the_names_come_from_the_checkout_that_holds_the_sessions_folder(sessions):
    """No names_root: the hotword names are read beside the sessions folder named, so a run from a worktree still
    knows his names and a misheard one is judged as a name."""
    (sessions.parent / "hotwords-names.txt").write_text("Forgetmenot\n", encoding="utf-8")
    shadow = [json.loads(x) for x in (sessions / "main.second-pass.jsonl").read_text(encoding="utf-8").splitlines()]
    shadow[1]["today"] = "water the forgetmenot"
    (sessions / "main.second-pass.jsonl").write_text("".join(json.dumps(r) + "\n" for r in shadow), encoding="utf-8")
    make = {"a": stand_in({1: "olives need malt", 2: "water the four get menu"}, [])}
    out = asr_panel.run(sessions, "main", ["a"], [], True, "cpu", 0, make)
    rows = {r["turn"]: r for r in map(json.loads, Path(out["out"]).read_text(encoding="utf-8").splitlines())}
    assert rows[101]["engines"]["a"]["class"] == "name"


def test_a_limit_decodes_only_the_first_turns(sessions):
    heard = []

    def load(_provider):
        return lambda x: heard.append(round(x.size / 16000)) or "x"
    out = asr_panel.run(sessions, "main", ["a"], [200], True, "cpu", 1, {"a": load}, sessions)
    assert out["turns"] == 1 and set(heard) == {1}, "the warm-up and the one turn, both turn 100's clip"


def test_run_refuses_the_gpu_which_holds_his_live_voice(sessions):
    loads = []
    with pytest.raises(SystemExit, match="CPU only"):
        asr_panel.run(sessions, "main", ["a"], [], True, "cuda", 0, {"a": stand_in({1: "x"}, loads)}, sessions)
    assert loads == []
    with pytest.raises(SystemExit):
        asr_panel.main(["run", "--sessions", str(sessions), "--provider", "cuda"])


def test_run_refuses_an_unknown_engine(sessions):
    with pytest.raises(SystemExit):
        asr_panel.run(sessions, "main", ["nope"], [], True, "cpu", 0, {"a": stand_in({}, [])})
