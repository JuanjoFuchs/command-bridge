"""scripts/asr_live_final.py: the last preview he saw, paired with the turn's final text. Made-up records only."""
import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("asr_live_final", os.path.join(ROOT, "scripts", "asr_live_final.py"))
assert _spec and _spec.loader
lf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lf)


def partial(utt, text, at="2026-12-09T11:30:00"):
    return {"stage": "asr_partial", "utt": utt, "text": text, "audio_s": 1.0, "wall": at}


def logged(utt, turn, text, at="2026-12-09T11:30:05"):
    return {"stage": "turn_logged", "utt": utt, "turn": turn, "text": text, "wall": at}


def test_the_last_preview_is_paired_with_the_final():
    rows = lf.pair([partial("u1", "who"), partial("u1", "who leads who builds"),
                    logged("u1", 10, "Olates were billed with checks.")])
    assert len(rows) == 1
    r = rows[0]
    assert (r["turn"], r["preview"], r["previews"], r["kind"]) == (10, "who leads who builds", 2, "differs")


def test_a_preview_joins_its_turn_through_utterance_end_by_the_segmenter_id():
    """Live, a preview has no `utt` yet: it carries `buf_utt`, which utterance_end maps to the turn's `utt`. The same
    segmenter id after a restart (another server_boot) is another utterance."""
    recs = [{"stage": "asr_partial", "server_boot": "b1", "buf_utt": 5, "text": "who leads"},
            {"stage": "asr_partial", "server_boot": "b2", "buf_utt": 5, "text": "other boot"},
            {"stage": "utterance_end", "server_boot": "b1", "buf_utt": 5, "utt": "b1.7"},
            logged("b1.7", 10, "Olates were")]
    rows = lf.pair(recs)
    assert [(r["turn"], r["preview"], r["previews"]) for r in rows] == [(10, "who leads", 1)]


def test_the_final_comes_whole_from_the_turn_log_not_the_stamps_80_characters(tmp_path):
    long = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen"
    log = tmp_path / "main.jsonl"
    log.write_text(json.dumps({"id": 10, "text": "corrected", "raw_text": long}) + "\n", encoding="utf-8")
    finals = lf.read_finals(str(log))
    assert finals == {10: long}
    rows = lf.pair([partial("u1", long), logged("u1", 10, long[:80])], finals=finals)
    assert rows[0]["final"] == long and rows[0]["kind"] == "same"


def test_a_preview_cut_mid_word_is_the_final_heard_longer():
    """The preview stops where the audio did: its last word can be the start of the final's word in that slot."""
    assert lf.kind("I want to buil", "I want to build it") == "final_longer"
    assert lf.kind("I want to buil", "I want to build") == "final_longer"
    assert lf.kind("I want to bill", "I want to build it") == "differs"
    assert lf.kind("I wan to build", "I want to build it") == "differs", "only the LAST word may be cut"


def test_number_forms_are_the_same_words():
    pytest.importorskip("transformers")
    assert lf.kind("meet at two PM", "Meet at 2 pm.") == "same"
    assert lf.kind("twenty five", "25 files") == "final_longer"


def test_okay_and_ok_are_one_word():
    assert lf.kind("okay, approved", "OK. Approved.") == "same"


def _log(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    log = sessions / "main.timing.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in [partial("u1", "a"), logged("u1", 10, "a")]) + "\n",
                   encoding="utf-8")
    return log


def test_the_summary_names_the_normalizer_that_ran(tmp_path, capsys):
    pytest.importorskip("transformers")
    assert lf.main(["--log", str(_log(tmp_path))]) == 0
    assert json.loads(capsys.readouterr().out)["normalizer"] == "whisper_english"


def test_without_the_normalizer_it_refuses_unless_plain_is_asked(tmp_path, capsys, monkeypatch):
    """Silently falling back would count number forms and fillers as his words changing."""
    monkeypatch.setattr(lf, "_NORMALIZE", False)
    log = _log(tmp_path)
    assert lf.main(["--log", str(log)]) == 2
    assert "--plain" in json.loads(capsys.readouterr().out)["error"]
    assert lf.main(["--log", str(log), "--plain"]) == 0
    assert json.loads(capsys.readouterr().out)["normalizer"] == "plain"


def test_kinds_same_final_longer_differs():
    assert lf.kind("Stop the poller", "stop the poller.") == "same"
    assert lf.kind("stop the", "Stop the poller.") == "final_longer"
    assert lf.kind("who leads", "Olates were") == "differs"
    assert lf.kind("", "anything") == "differs"


def test_a_turn_with_no_preview_has_no_row_and_utterances_do_not_mix():
    rows = lf.pair([partial("u1", "one"), logged("u2", 11, "two"), logged("u1", 10, "one")])
    assert [r["turn"] for r in rows] == [10]


def test_cohere_and_the_kept_audio_join_by_turn(tmp_path):
    (tmp_path / "10.wav").write_bytes(b"x")
    rows = lf.pair([partial("u1", "a"), logged("u1", 10, "a"), partial("u2", "b"), logged("u2", 11, "b")],
                   {10: "A."}, str(tmp_path))
    assert rows[0]["cohere"] == "A." and rows[0]["audio"].endswith("10.wav")
    assert "cohere" not in rows[1] and "audio" not in rows[1]


def test_summarize_counts_each_kind():
    rows = [{"kind": "same"}, {"kind": "differs"}, {"kind": "final_longer"}, {"kind": "differs"}]
    s = lf.summarize(rows)
    assert (s["turns"], s["same"], s["final_longer"], s["differs"], s["differs_pct"]) == (4, 1, 1, 2, 50.0)


def test_main_writes_rows_inside_the_session_folder_and_refuses_outside(tmp_path, capsys):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    log = sessions / "main.timing.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in [partial("u1", "a b"), logged("u1", 10, "a c")]) + "\n",
                   encoding="utf-8")
    assert lf.main(["--log", str(log), "--plain"]) == 0          # --plain: the folder rule, in any venv
    out = json.loads(capsys.readouterr().out)
    assert out["differs"] == 1 and os.path.exists(out["out"]) and str(sessions) in out["out"]
    assert lf.main(["--log", str(log), "--plain", "--out", str(tmp_path / "elsewhere.jsonl")]) == 2
    assert not (tmp_path / "elsewhere.jsonl").exists()


def test_the_window_bounds_by_wall_time(tmp_path):
    log = tmp_path / "t.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in [partial("u1", "a", "2026-12-09T10:00"),
                                                     logged("u1", 1, "a", "2026-12-09T10:00:01"),
                                                     partial("u2", "b", "2026-12-09T12:00"),
                                                     logged("u2", 2, "b", "2026-12-09T12:00:01")]) + "\n",
                   encoding="utf-8")
    assert [r["turn"] for r in lf.pair(lf.read_records(log, "2026-12-09T11:00", None))] == [2]
