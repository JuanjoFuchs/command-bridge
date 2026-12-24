"""scripts/second_pass_smoke.py: the second pass end to end on one kept turn. Here the model is a stand-in worker;
the start, the hand-over, the log and the stop are the server's own."""
import json
import pathlib
import sys
import wave

import pytest

from command_bridge import config, second_pass

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import second_pass_smoke as smoke  # noqa: E402

WORKER = """
import json, sys
print(json.dumps(%s), flush=True)
for line in sys.stdin:
    job = json.loads(line)
    print(json.dumps({"id": job["id"], "text": %r, "decode_s": 0.1}), flush=True)
"""


def _wav(path, seconds):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\0\0" * int(16000 * seconds))


@pytest.fixture
def kept(tmp_path, monkeypatch):
    for k in ("COMMAND_BRIDGE_DIR", "COMMAND_BRIDGE_ENV_FILE", "COMMAND_BRIDGE_SECOND_PASS",
              "COMMAND_BRIDGE_SECOND_PASS_PYTHON", "COMMAND_BRIDGE_SECOND_PASS_DEVICE"):
        monkeypatch.setenv(k, "")          # main() sets these itself; put back after the test
    folder = tmp_path / "main.turn-audio"
    folder.mkdir()
    for turn, secs in ((7, 3), (8, 1), (9, 40)):
        _wav(folder / f"{turn}.wav", secs)
    return folder


def _run(kept, tmp_path, monkeypatch, capsys, hello, heard):
    worker = tmp_path / "worker.py"
    worker.write_text(WORKER % (hello, heard), encoding="utf-8")
    monkeypatch.setattr(second_pass, "WORKER", str(worker))
    monkeypatch.setattr(config, "SECOND_PASS_STOP_S", 2.0)
    code = smoke.main(["--set", str(kept), "--python", sys.executable])
    text = capsys.readouterr().out
    return code, json.loads(text), text


def test_a_turn_goes_all_the_way_through_and_no_word_is_printed(kept, tmp_path, monkeypatch, capsys):
    before = sorted(p.name for p in kept.iterdir())
    code, out, text = _run(kept, tmp_path, monkeypatch, capsys, '{"ready": True}', "his own words")
    assert (code, out["ok"], out["turn"], out["heard_words"], out["worker_ended"]) == (0, True, 7, 3, True)
    assert out["loaded_mb"] > 0 and "own" not in text
    assert sorted(p.name for p in kept.iterdir()) == before, "only read"


def test_a_model_that_hears_nothing_fails(kept, tmp_path, monkeypatch, capsys):
    code, out, _ = _run(kept, tmp_path, monkeypatch, capsys, '{"ready": True}', "")
    assert code == 1 and not out["ok"]


def test_a_model_that_will_not_load_fails_and_says_why(kept, tmp_path, monkeypatch, capsys):
    code, out, _ = _run(kept, tmp_path, monkeypatch, capsys, '{"error": "no torch"}', "x")
    assert code == 1 and "no torch" in out["error"] and out["worker_ended"]


def test_a_process_the_worker_leaves_behind_is_not_an_ended_worker(kept, tmp_path, monkeypatch, capsys):
    """A venv's python on Windows is a launcher: it can go while the real one, with the model, lives on."""
    import psutil
    pid_file = tmp_path / "left.pid"
    hello = (f'(open({str(pid_file)!r}, "w").write(str(__import__("subprocess").Popen([sys.executable, "-c", '
             '"import time; time.sleep(60)"]).pid)), {"ready": True})[1]')
    try:
        code, out, _ = _run(kept, tmp_path, monkeypatch, capsys, hello, "his own words")
        assert code == 1 and out["worker_ended"] is False
    finally:
        left = psutil.Process(int(pid_file.read_text()))
        for p in (*left.children(recursive=True), left):
            p.kill()


def test_a_turn_that_is_not_kept_is_refused(kept):
    with pytest.raises(SystemExit, match="no such kept turn"):
        smoke.pick(str(kept), 99)
