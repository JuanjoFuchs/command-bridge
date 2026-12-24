"""The second pass in shadow (second_pass.py): another recognizer reads each of his turns again beside parakeet, and
only a log line comes of it. His turn, and what his agents get, stay exactly as they are.

No model: the worker is a stand-in script, the turn end is the real `_emit`.
"""
import asyncio
import contextlib
import json
import os
import sys
import time

import numpy as np
import pytest

from command_bridge import config, second_pass, server, store

# ------------------------------------------------------------------------------------- the reading and its guards


def test_readings_that_agree_change_nothing():
    r = second_pass.reading("butter melts slowly", "Butter melts slowly.", "Butter melts slowly.")
    assert (r["today"], r["would"], r["guard"], r["brackets_added"]) == ("butter melts slowly", "butter melts slowly", None, 0)


def test_words_only_the_second_pass_heard_go_in_a_bracket():
    r = second_pass.reading("button melts slowly today", "button melts slowly today", "butter melts slowly today")
    assert r["would"] == "button [or: butter] melts slowly today" and r["brackets_added"] == 1


def test_parakeets_own_second_reading_stays_beside_the_new_one():
    """Both stay: the final's bracket is words parakeet heard, and the second pass never takes them away."""
    r = second_pass.reading("move the door first", "move the oar first", "move the floor first")
    assert r["today"] == "move the door [or: oar] first"
    assert r["would"] == "move the door [or: oar] [or: floor] first"


def test_the_same_reading_twice_is_one_bracket():
    r = second_pass.reading("move the door first", "move the oar first", "move the oar first")
    assert r["would"] == "move the door [or: oar] first" and r["brackets_added"] == 0


@pytest.mark.parametrize("heard", [None, "", "  ", "...", "."])
def test_a_second_pass_that_hears_nothing_never_blanks_his_turn(heard):
    r = second_pass.reading("Hmm.", "Hmm.", heard)
    assert r["would"] == "Hmm." and r["guard"] == "blank"


def test_words_it_missed_stay_in_the_turn():
    """Parakeet heard the quiet end and the second pass did not."""
    r = second_pass.reading("butter melts slowly in cold weather", "butter melts slowly in cold weather", "butter melts slowly")
    assert r["would"].startswith("butter melts slowly in cold weather")


def test_a_word_it_would_replace_outright_is_refused():
    """The bracket form takes a longer word at the end as one the preview cut short; parakeet's word was whole."""
    r = second_pass.reading("peel the pear", "peel the pear", "peel the pearl")
    assert r["would"] == "peel the pear" and r["guard"] == "dropped"


def test_with_no_preview_the_final_is_the_turn():
    r = second_pass.reading(None, "button melts slowly", "butter melts slowly")
    assert r["today"] == "button melts slowly" and r["would"] == "button [or: butter] melts slowly"


# ------------------------------------------------------------------------------------------------------ the worker

FAKE = """
import json, sys, time
mode = sys.argv[1]
if mode == "noload":
    print(json.dumps({"error": "no model"}), flush=True); sys.exit(1)
print("library chatter on stdout", flush=True)
print(json.dumps({"ready": True, "load_s": 0.1, "device": "cpu"}), flush=True)
for line in sys.stdin:
    job = json.loads(line)
    if mode == "die":
        sys.exit(3)
    if mode == "slow":
        time.sleep(30)
    if mode == "bad" and job["id"] == 1:
        print(json.dumps({"id": 1, "error": "cannot decode"}), flush=True); continue
    print(json.dumps({"id": job["id"], "text": "butter melts slowly", "decode_s": 0.2}), flush=True)
"""


def _job(turn, **kw):
    return second_pass.Job(turn=turn, wav=f"{turn}.wav", closed_at=time.monotonic(), preview="button melts slowly",
                           final="button melts slowly", recorded="button melts slowly", final_s=0.3, **kw)


def _drive(tmp_path, mode, jobs, until, queue=8):
    """Run a SecondPass on the stand-in worker until `until(it)` or 15 s, then stop it. Returns (it, rows, fails)."""
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE, encoding="utf-8")
    rows, fails = [], []

    async def go():
        it = second_pass.SecondPass([sys.executable, str(script), mode], log=rows.append, fail=fails.append,
                                    queue=queue)
        it.start()
        for j in jobs:
            it.submit(j)
        end = time.monotonic() + 15
        while not until(it, rows, fails) and time.monotonic() < end:
            await asyncio.sleep(0.02)
        t0 = time.monotonic()
        await it.stop()
        it.stop_s = time.monotonic() - t0
        return it
    return asyncio.run(go()), rows, fails


def test_a_turn_is_read_and_logged_with_every_reading(tmp_path):
    it, rows, fails = _drive(tmp_path, "ok", [_job(7)], lambda i, r, f: r)
    assert fails == [] and len(rows) == 1
    row = rows[0]
    assert (row["turn"], row["preview"], row["final"], row["recorded"]) == (7, *["button melts slowly"] * 3)
    assert row["second"] == "butter melts slowly" and row["would"] == "button [or: butter] melts slowly"
    assert row["decode_s"] == 0.2 and row["final_s"] == 0.3
    assert row["in_time"] is True and row["close_to_second_s"] >= 0


def test_a_turn_held_to_be_joined_says_so(tmp_path):
    _, rows, _ = _drive(tmp_path, "ok", [_job(7), _job(8, held=True)], lambda i, r, f: len(r) == 2)
    assert [r.get("held") for r in sorted(rows, key=lambda r: r["turn"])] == [None, True]


def test_past_the_cap_is_marked_late(tmp_path):
    job = _job(7)
    job.closed_at -= config.SECOND_PASS_CAP_S + 1
    _, rows, _ = _drive(tmp_path, "ok", [job], lambda i, r, f: r)
    assert rows[0]["in_time"] is False


def test_a_turn_it_cannot_decode_is_logged_and_the_next_is_read(tmp_path):
    _, rows, fails = _drive(tmp_path, "bad", [_job(1), _job(2)], lambda i, r, f: len(r) == 2)
    assert rows[0]["error"] == "cannot decode" and rows[1]["second"] == "butter melts slowly" and fails == []


@pytest.mark.parametrize("mode", ["noload", "die"])
def test_a_worker_that_fails_turns_the_shadow_off_and_says_so(tmp_path, mode):
    it, rows, fails = _drive(tmp_path, mode, [_job(1)], lambda i, r, f: f)
    assert len(fails) == 1 and it.off
    it.submit(_job(2))                          # after it is off: dropped, never an error
    assert [r for r in rows if "second" in r] == []


def test_a_backlog_drops_the_turn_and_says_so(tmp_path):
    _, rows, _ = _drive(tmp_path, "slow", [_job(i) for i in range(1, 6)],
                        lambda i, r, f: any(x.get("error") == "backlog" for x in r), queue=2)
    assert any(r["error"] == "backlog" for r in rows)


def test_stopping_the_server_never_waits_for_a_decode(tmp_path):
    it, _, _ = _drive(tmp_path, "slow", [_job(1)], lambda i, r, f: i.ready)
    assert it.stop_s < config.SECOND_PASS_STOP_S + 3 and it.proc.returncode is not None


# ------------------------------------------------------------------------------------------------ his turn's path

@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.delenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", raising=False)
    st = server.TunnelState("t", token=None)
    st.consumed_cursor = -1
    st.embedder.model_path = str(tmp_path / "no-such-voiceprint.onnx")
    return st


def _emit(state, text, seconds=2.0):
    state.recognizer.transcribe = lambda _samples: text
    samples = (0.05 * np.sin(np.arange(int(config.TARGET_SR * seconds)) / 9)).astype(np.float32)

    async def go():
        await server._emit(state, (samples, 10.0, 10.0 + seconds), asyncio.get_running_loop())
    asyncio.run(go())
    return store.read_turns("t")[-1]


class Listener:
    def __init__(self, boom=False):
        self.jobs, self.boom = [], boom

    def submit(self, job):
        self.jobs.append(job)
        if self.boom:
            raise RuntimeError("shadow broke")


def test_his_kept_turn_is_handed_over_after_it_is_logged(state):
    state.hub.second_pass = Listener()
    turn = _emit(state, "hey claude carry on")
    (job,) = state.hub.second_pass.jobs
    assert job.turn == turn["id"] and os.path.isfile(job.wav) and job.recorded == turn["text"]
    assert job.final and job.final_s >= 0


def test_the_turn_is_the_same_with_the_shadow_on_and_off(state):
    off = _emit(state, "hey claude carry on")
    state.hub.second_pass = Listener()
    on = _emit(state, "hey claude carry on")
    same = ("text", "addressed", "reason", "lane", "readings")
    assert {k: off.get(k) for k in same} == {k: on.get(k) for k in same}


def test_speech_not_for_an_agent_is_never_handed_over(state):
    state.hub.second_pass = Listener()
    assert _emit(state, "what is for dinner")["addressed"] is False
    assert state.hub.second_pass.jobs == []


def test_no_kept_audio_no_second_reading(state, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", "0")
    state.hub.second_pass = Listener()
    _emit(state, "hey claude carry on")
    assert state.hub.second_pass.jobs == []


def test_a_shadow_that_breaks_never_costs_him_the_turn(state):
    state.hub.second_pass = Listener(boom=True)
    assert _emit(state, "hey claude carry on")["addressed"] is True
    assert "shadow broke" in state.errors["second_pass"]


# ----------------------------------------------------------------------------------------------------- the setting

def test_off_by_default_and_anything_unknown_is_off(monkeypatch):
    monkeypatch.delenv("COMMAND_BRIDGE_SECOND_PASS", raising=False)
    assert config.second_pass() == "off"
    for value, want in (("shadow", "shadow"), ("SHADOW", "shadow"), ("off", "off"), ("live", "off"), ("1", "off")):
        monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS", value)
        assert config.second_pass() == want, value


@pytest.mark.parametrize("mode,port,started", [("shadow", 8799, True), ("off", 8799, False), ("shadow", None, False)])
def test_it_starts_only_in_shadow_on_a_real_serve(monkeypatch, state, mode, port, started):
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS", mode)
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS_PYTHON", sys.executable)
    begun = []
    monkeypatch.setattr(second_pass.SecondPass, "start", lambda self: begun.append(self.argv))
    asyncio.run(server._start_second_pass({"port": port, "state": state}))
    assert bool(begun) is started
    assert (state.hub.second_pass is not None) is started


def test_shadow_with_no_python_named_says_so_and_stays_off(monkeypatch, state):
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS", "shadow")
    monkeypatch.setenv("COMMAND_BRIDGE_SECOND_PASS_PYTHON", "")
    asyncio.run(server._start_second_pass({"port": 8799, "state": state}))
    assert state.hub.second_pass is None and "SECOND_PASS_PYTHON" in state.errors["second_pass"]


def test_the_log_is_in_the_session_folder(state):
    server._second_pass_log("t", {"turn": 1, "second": "sí"})
    path = os.path.join(config.session_dir(), "t.second-pass.jsonl")
    with open(path, encoding="utf-8") as fh:
        assert json.loads(fh.read())["second"] == "sí"


# ------------------------------------------------------------------------------------------- the worker file itself

TORCH = """
float32 = bfloat16 = "dtype"
def set_num_threads(n): pass
class inference_mode:
    def __enter__(self): return self
    def __exit__(self, *a): return False
"""
TRANSFORMERS = """
print("a library's own print")
import os, time
def stay(where):
    if os.environ.get("STAY_IN") == where:
        with open(os.environ["PID_FILE"] + ".part", "w") as fh: fh.write(str(os.getpid()))
        os.replace(os.environ["PID_FILE"] + ".part", os.environ["PID_FILE"])
        time.sleep(60)
class Inputs(dict):
    def to(self, *a, **k): return self
class Proc:
    def apply_transcription_request(self, x, **kw): return Inputs(kw)
    def decode(self, out, **kw): return [" heard " + str(out) + " "]
class Model:
    dtype = "dtype"
    device = "cpu"                     # the worker moves its inputs to the model's own device and dtype
    def to(self, d): return self
    def eval(self): return self
    def generate(self, **kw): stay("decode"); return kw.get("language")
class AutoProcessor:
    from_pretrained = staticmethod(lambda name: Proc())
class AutoModelForSpeechSeq2Seq:
    from_pretrained = staticmethod(lambda name, **kw: stay("load") or Model())
"""


def _stubs(tmp_path):
    (tmp_path / "torch.py").write_text(TORCH, encoding="utf-8")
    (tmp_path / "transformers.py").write_text(TRANSFORMERS, encoding="utf-8")
    return {**os.environ, "PYTHONPATH": str(tmp_path)}


def _worker(tmp_path, jobs):
    """The real worker file, on stand-ins for torch and transformers: its lines, as the server reads them. Its input
    stays open until it has answered, as the server's does."""
    import subprocess

    import psutil
    proc = subprocess.Popen([sys.executable, second_pass.WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, env=_stubs(tmp_path))
    assert proc.stdin and proc.stdout
    try:
        rows = [json.loads(proc.stdout.readline())]
        for j in jobs:
            proc.stdin.write(json.dumps(j) + "\n")
            proc.stdin.flush()
            rows.append(json.loads(proc.stdout.readline()))
        proc.stdin.close()
        assert proc.wait(10) == 0
    finally:
        if proc.poll() is None:                 # still there: it and what a venv's launcher started, never left behind
            for p in [*psutil.Process(proc.pid).children(recursive=True), psutil.Process(proc.pid)]:
                p.kill()
        proc.stdout.close()
        proc.wait(10)
    return rows


def test_the_worker_says_english_and_outlives_a_clip_it_cannot_read(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    good = server._keep_audio("w", "turn-audio", "1", np.zeros(config.TARGET_SR, dtype=np.float32), 9, 9)
    rows = _worker(tmp_path, [{"id": 1, "wav": str(tmp_path / "missing.wav")}, {"id": 2, "wav": good}])
    assert rows[0]["ready"] is True, "its first line; a library's print never reaches the server"
    assert rows[1]["id"] == 1 and "error" in rows[1]
    assert (rows[2]["id"], rows[2]["text"]) == (2, "heard en") and rows[2]["decode_s"] >= 0


SERVER = """
import os, subprocess, sys, time
open(sys.argv[2], "w").write(str(os.getpid()))
w = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True)
w.stdin.write(sys.argv[3] + "\\n"); w.stdin.flush()
time.sleep(60)
"""


@pytest.mark.parametrize("where", ["load", "decode"])
def test_a_server_killed_outright_takes_its_worker_with_it(tmp_path, monkeypatch, where):
    """Killed, the server closes nothing by itself: the worker has to see its input end while the model is busy."""
    import signal
    import subprocess

    import psutil
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    wav = server._keep_audio("w", "turn-audio", "1", np.zeros(config.TARGET_SR, dtype=np.float32), 9, 9)
    pid_file, srv_file = tmp_path / "worker.pid", tmp_path / "server.pid"
    env = {**_stubs(tmp_path), "STAY_IN": where, "PID_FILE": str(pid_file)}
    held = subprocess.Popen([sys.executable, "-c", SERVER, second_pass.WORKER, str(srv_file),
                             json.dumps({"id": 1, "wav": wav})], env=env)
    worker = None
    try:
        end = time.monotonic() + 20
        while not pid_file.exists() and time.monotonic() < end:
            time.sleep(0.05)
        worker = psutil.Process(int(pid_file.read_text()))
        os.kill(int(srv_file.read_text()), signal.SIGTERM)          # the server itself, not a venv's launcher
        worker.wait(timeout=5)                                       # raises while it is still running
    finally:
        if worker is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                worker.kill()
        held.kill()                              # a launcher that has already ended is no error here
        held.wait(10)


def test_a_row_is_never_written_on_the_servers_loop(tmp_path):
    """A slow disk must not hold his audio: the read turn's row and the backlog's are both written off the loop."""
    import threading
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE, encoding="utf-8")
    wrote: dict = {}

    async def go():
        here = threading.get_ident()
        it = second_pass.SecondPass([sys.executable, str(script), "ok"], fail=lambda why: None, queue=1,
                                    log=lambda r: wrote.update({r.get("error") or "read": threading.get_ident()}))
        it.start()
        it.submit(_job(1))
        it.submit(_job(2))                     # the queue holds one: this is the backlog
        end = time.monotonic() + 15
        while len(wrote) < 2 and time.monotonic() < end:
            await asyncio.sleep(0.02)
        await it.stop()
        return here
    loop_thread = asyncio.run(go())
    assert set(wrote) == {"read", "backlog"} and loop_thread not in wrote.values()


def test_a_row_that_cannot_be_written_is_said_and_the_shadow_goes_on(tmp_path):
    def full(_row):
        raise OSError("disk full")
    script = tmp_path / "fake_worker.py"
    script.write_text(FAKE, encoding="utf-8")
    fails: list = []

    async def go():
        it = second_pass.SecondPass([sys.executable, str(script), "ok"], fail=fails.append, log=full)
        it.start()
        it.submit(_job(1))
        end = time.monotonic() + 15
        while not fails and time.monotonic() < end:
            await asyncio.sleep(0.02)
        off = it.off
        await it.stop()
        return off
    assert asyncio.run(go()) is False and "disk full" in fails[0]


# -------------------------------------------------------------------------- his words in the log expire with his audio

def _aged(days, **kw):
    when = time.localtime(time.time() - days * 86400)
    return {"turn": int(days * 10), "wall": time.strftime("%Y-%m-%dT%H:%M:%S%z", when), "second": "his words", **kw}


@pytest.fixture
def logs(monkeypatch, tmp_path):
    """A shadow log and a judge sheet of two sessions, each with a row inside the days and one past them."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    paths = [tmp_path / f"{s}.{kind}.jsonl" for s in ("main", "demo") for kind in ("second-pass", "second-pass-sheet")]
    for p in paths:
        rows = [_aged(config.TURN_AUDIO_DAYS + 0.1), _aged(config.TURN_AUDIO_DAYS - 0.1, said="what he said")]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return paths


def _turns(path):
    return [json.loads(line)["turn"] for line in path.read_text(encoding="utf-8").splitlines()]


KEPT = [int((config.TURN_AUDIO_DAYS - 0.1) * 10)]


@pytest.mark.parametrize("keep_audio", ["1", "0"])
def test_rows_past_the_days_go_on_the_audio_pruning(logs, monkeypatch, keep_audio):
    """Whether or not his audio is still being kept: the words are his either way."""
    monkeypatch.setenv("COMMAND_BRIDGE_KEEP_TURN_AUDIO", keep_audio)
    server._turn_audio_upkeep(prune=True)
    assert [_turns(p) for p in logs] == [KEPT] * 4
    assert json.loads(logs[1].read_text(encoding="utf-8"))["said"] == "what he said", "a judged row is kept whole"


def test_a_pass_that_is_not_a_pruning_leaves_them(logs):
    before = [p.read_bytes() for p in logs]
    server._turn_audio_upkeep(prune=False)
    assert [p.read_bytes() for p in logs] == before


def test_a_file_with_nothing_left_is_removed(logs):
    logs[0].write_text(json.dumps(_aged(30)) + "\n", encoding="utf-8")
    server._turn_audio_upkeep(prune=True)
    assert not logs[0].exists()


OLD, NEW = config.TURN_AUDIO_DAYS + 0.1, config.TURN_AUDIO_DAYS - 0.1
TYPO = '{"turn": 99, "wall": "2026-', '{"turn": 99, "said": "his verdict, with a typo}'


def _lines(path, *lines):
    path.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize("typo", TYPO)
def test_a_line_that_cannot_be_dated_goes_with_the_row_before_it(logs, typo):
    """A hand-edited sheet with a typo keeps its verdict as long as its neighbour; it never outlives it either."""
    _lines(logs[1], _aged(OLD), typo, _aged(NEW))
    _lines(logs[3], _aged(OLD), _aged(NEW), typo)
    server._turn_audio_upkeep(prune=True)
    assert logs[1].read_text(encoding="utf-8").count("99") == 0 and len(logs[1].read_text().splitlines()) == 1
    assert logs[3].read_text(encoding="utf-8").splitlines()[-1] == typo


def test_with_no_row_before_it_it_goes_with_the_one_after(logs):
    _lines(logs[1], TYPO[1], _aged(NEW))
    _lines(logs[3], TYPO[1], _aged(OLD), _aged(NEW))
    server._turn_audio_upkeep(prune=True)
    assert logs[1].read_text(encoding="utf-8").splitlines()[0] == TYPO[1]
    assert _turns(logs[3]) == KEPT


@pytest.mark.parametrize("days,stays", [(OLD, False), (NEW, True)])
def test_with_no_dated_row_at_all_it_goes_by_the_files_own_age(logs, days, stays):
    _lines(logs[1], TYPO[1])
    when = time.time() - days * 86400
    os.utime(logs[1], (when, when))
    server._turn_audio_upkeep(prune=True)
    assert logs[1].exists() is stays


def test_what_is_kept_is_kept_to_the_byte(logs):
    """Hand-edited: Windows line ends, a letter that is not UTF-8, no line end on the last row."""
    new = json.dumps(_aged(NEW)).encode()
    logs[1].write_bytes(json.dumps(_aged(OLD)).encode() + b"\r\n" + new + b"\r\n" + b'{"said": "caf\xe9"}')
    server._turn_audio_upkeep(prune=True)
    assert logs[1].read_bytes() == new + b"\r\n" + b'{"said": "caf\xe9"}'


def test_how_many_rows_went_is_stamped_by_session(logs, monkeypatch):
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((session, stage, kw)))
    server._turn_audio_upkeep(prune=True)
    server._turn_audio_upkeep(prune=True)                          # nothing left to go: nothing said
    pruned = sorted((s, kw["file"], kw["rows"]) for s, stage, kw in got if stage == "second_pass_pruned")
    assert pruned == [(s, f, 1) for s in ("demo", "main") for f in ("log", "sheet")]


def test_a_sheet_saved_while_pruning_keeps_what_was_saved(logs, monkeypatch):
    """Someone saves the sheet between the prune's read and its write: theirs stands, and the next prune tries again."""
    _lines(logs[1], _aged(OLD), _aged(NEW, said="this sheet alone"))
    saved = json.dumps(_aged(NEW, said="just saved")) + "\n"
    real = second_pass._kept

    def slow(lines, *a):
        out = real(lines, *a)
        if b"this sheet alone" in b"".join(lines):
            logs[1].write_text(saved, encoding="utf-8")
        return out
    monkeypatch.setattr(second_pass, "_kept", slow)
    server._turn_audio_upkeep(prune=True)
    assert logs[1].read_text(encoding="utf-8") == saved
    assert not [p for p in logs[1].parent.iterdir() if "tmp" in p.name]


def test_a_sheet_held_open_loses_nothing_and_leaves_no_copy_behind(logs, monkeypatch):
    """Windows refuses to replace a file someone has open. The others are still pruned, and it is said."""
    real, said, before = os.replace, [], logs[1].read_bytes()

    def replace(src, dst):
        if dst == str(logs[1]):
            raise PermissionError("open elsewhere")
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: said.append((session, stage)))
    server._turn_audio_upkeep(prune=True)
    assert logs[1].read_bytes() == before and ("main", "second_pass_prune_failed") in said
    assert not [p for p in logs[1].parent.iterdir() if "tmp" in p.name]
    assert [_turns(logs[k]) for k in (0, 2, 3)] == [KEPT] * 3


def test_a_copy_a_killed_server_left_behind_is_swept_and_no_one_elses_is(logs):
    """An editor's safe save is a `.tmp` of its own, and may be the only copy of a verdict at that moment."""
    left = logs[0].with_name("gone.second-pass.jsonl.prune-tmp")     # its log has no rows to prune, or is not there
    theirs = logs[1].with_name(logs[1].name + ".tmp")
    for f in (left, theirs):
        f.write_text(json.dumps(_aged(OLD)), encoding="utf-8")
    server._turn_audio_upkeep(prune=True)
    assert not left.exists() and theirs.exists()


@pytest.mark.parametrize("days,stays", [(NEW, True), (OLD, False)])
def test_a_row_with_a_typo_still_goes_by_its_own_date_when_that_can_be_read(logs, days, stays):
    typo = json.dumps(_aged(days, verdict="second")).replace('"second"}', '"second}')
    with pytest.raises(ValueError):
        json.loads(typo)
    _lines(logs[1], _aged(NEW if days == OLD else OLD), typo, _aged(NEW))
    server._turn_audio_upkeep(prune=True)
    assert (typo in logs[1].read_text(encoding="utf-8")) is stays


def test_the_v3_replays_rows_expire_too_and_nothing_else_in_its_folder(tmp_path, monkeypatch):
    """Its output, and what it saves as it goes. The folder also holds earlier results of his, which stay."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    folder = tmp_path / "main.asr-ab"
    (folder / "empty").mkdir(parents=True)
    ours = [tmp_path / "parakeet-v3-shadow.jsonl", folder / "versus.parakeet-v3-int8.cpu.jsonl"]
    his = [folder / "live-final.jsonl", folder / "cohere-worksheet.jsonl", folder / "versus-notes.json",
           folder / "versus.notes.txt", folder / "versus.x.cpu.jsonl.bak",
           folder / "cohere-shadow.jsonl", folder / "empty" / "versus.x.cpu.jsonl"]
    for f in (*ours, *his):
        f.write_text("\n" + "\n".join(json.dumps(_aged(d)) for d in (OLD, NEW)) + "\n", encoding="utf-8")
    before, got = [f.read_bytes() for f in his], []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((session, stage, kw)))
    server._turn_audio_upkeep(prune=True)
    assert [_turns(f) for f in ours] == [KEPT] * 2 and [f.read_bytes() for f in his] == before
    assert [(s, kw["file"]) for s, stage, kw in got if stage == "second_pass_pruned"] == [("main", "replay")] * 2


def test_the_cohere_shadows_rows_expire_too_each_by_its_own_date(tmp_path, monkeypatch):
    """A turn goes by when he spoke, though it was logged later; the script's own events by when they were logged. A
    rescore saved under another name of its own goes too; the script's pid stays, and so does a file of anyone else's."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    def at(days):
        return _aged(days)["wall"]
    def said(turn, spoke):
        return {"logged": at(NEW), "turn": turn, "wall": at(spoke), "parakeet": "his words", "cohere": "his words"}
    def event(name, days):
        return {"logged": at(days), "event": name}
    # (the order it is really written in: a start, his older turns caught up on, a start again, his newer ones)
    cut = '{"logged": "%s", "turn": 3, "wall": "20' % at(NEW)
    log = tmp_path / "cohere-shadow.jsonl"
    _lines(log, event("gone", OLD), said(1, OLD), event("kept", NEW), said(2, OLD), cut, said(4, NEW))
    copy, others = tmp_path / "cohere-shadow.jsonl.prune-tmp", [tmp_path / "cohere-shadow.pid", tmp_path / "my-cohere-shadow.jsonl",
                                                                tmp_path / "cohere-shadow.err.log"]
    again = tmp_path / "cohere-shadow-2.jsonl"
    for f in (copy, again, *others):
        _lines(f, said(1, OLD))
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: got.append((session, stage, kw)))
    server._turn_audio_upkeep(prune=True)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [r.get("event") or r["turn"] for r in rows] == ["kept", 4]
    assert not copy.exists() and not again.exists() and all(_turns(f) == [1] for f in others)
    assert [(s, stage, kw) for s, stage, kw in got if stage.startswith("second_pass")] == [
        ("main", "second_pass_pruned", {"file": "cohere", "rows": n}) for n in (1, 4)]


def test_a_folder_that_cannot_be_listed_takes_no_rows_unsaid(logs, tmp_path, monkeypatch):
    """Everything is listed before anything goes: rows gone with no stamp would be a deletion nobody was told of."""
    (tmp_path / "main.asr-ab").mkdir()
    real, said, before = os.listdir, [], [p.read_bytes() for p in logs]

    def listdir(path):
        if str(path).endswith(".asr-ab"):
            raise PermissionError("no listing")
        return real(path)
    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: said.append(stage))
    server._turn_audio_upkeep(prune=True)
    assert [p.read_bytes() for p in logs] == before and said == ["second_pass_prune_failed"]


def test_no_sessions_folder_yet_is_nothing_to_say(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path / "not-yet"))
    said = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: said.append(stage))
    server._turn_audio_upkeep(prune=True)
    assert said == []


def test_a_row_after_one_cut_short_is_not_lost_in_it(logs):
    logs[0].write_bytes(b'{"turn": 7, "second": "cut sho')
    server._second_pass_log("main", _aged(0))
    assert json.loads(logs[0].read_text(encoding="utf-8").splitlines()[1])["turn"] == 0


def test_no_other_file_of_the_session_is_touched(logs, tmp_path):
    other = tmp_path / "main.jsonl"
    other.write_text(json.dumps(_aged(30)) + "\n", encoding="utf-8")
    server._turn_audio_upkeep(prune=True)
    assert other.exists()


def test_a_row_written_while_pruning_is_never_lost(logs, monkeypatch):
    """The prune rewrites the file: a row that lands between its read and its write must wait for it."""
    import threading
    real, late = os.replace, []

    def replace(src, dst):
        if not late and dst == str(logs[0]):
            late.append(threading.Thread(target=server._second_pass_log, args=("main", _aged(0))))
            late[0].start()
            time.sleep(0.3)
        real(src, dst)
    monkeypatch.setattr(os, "replace", replace)
    server._turn_audio_upkeep(prune=True)
    late[0].join(5)
    assert _turns(logs[0]) == [*KEPT, 0]


def test_an_expiry_that_fails_is_said_and_never_stops_the_audios_own(logs, tmp_path, monkeypatch):
    old = tmp_path / "main.turn-audio" / "1.wav"
    old.parent.mkdir()
    old.write_bytes(b"")
    long_ago = time.time() - 30 * 86400
    os.utime(old, (long_ago, long_ago))
    said = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **kw: said.append(stage))

    def locked(*_a):
        raise PermissionError("open elsewhere")
    monkeypatch.setattr(second_pass, "_prune_one", locked)
    server._turn_audio_upkeep(prune=True)
    assert "second_pass_prune_failed" in said and not old.exists()
