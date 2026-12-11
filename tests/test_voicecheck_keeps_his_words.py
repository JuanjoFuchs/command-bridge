"""His words, then desk noise: nothing that protects the words may read the voice check.

The verifier of 2026-11-06, on `9371286`: `speaking_now` read false for "words, then a second of desk noise",
and four things trust it. A restart went down in 5.7 s with "Or should I use a sharp knife?" never logged; a
session switch moved his words to the session he hadn't spoken in; a CLI mute discarded them; a `say` went out
310 ms before they were transcribed. magnus, 11:44: *"losing a turn is worse than a phantom one."*

The audio is his (`COMMAND_BRIDGE_VOICE_CORPUS`; see `tests/test_voicecheck_replay.py`) and the server is a real
one on a real socket, isolated: its own session folder, an ephemeral port, on the CPU. Each noise here runs past
the point where a reply may speak, or the test would pass on the old code's patience rather than on the rule.
"""
import asyncio
import glob
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from typing import Any

import numpy as np
import pytest

CORPUS = os.environ.get("COMMAND_BRIDGE_VOICE_CORPUS")
pytestmark = [pytest.mark.skipif(not CORPUS or not os.path.isdir(CORPUS),
                                 reason="needs COMMAND_BRIDGE_VOICE_CORPUS: his audio isn't in the repo"),
              pytest.mark.voice_check]   # a real serve with the check on (server_env): heavy

ROOT = os.path.join(os.path.dirname(__file__), "..")
_spec = importlib.util.spec_from_file_location("voicecheck_replay", os.path.join(ROOT, "scripts", "voicecheck_replay.py"))
assert _spec and _spec.loader
replay: Any = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(replay)

SR = 16000
TOKEN = "probe"
NOISE_S = 7.0
"""Well past VOICE_CHECK_HOLD_MS, which is where a reply is let through."""


def config_silence_floor() -> float:
    from command_bridge import config

    return float(config.SILENCE_RMS_FLOOR)


def config_turn_min_silence_ms() -> int:
    from command_bridge import config

    return config.turn_min_silence_ms()


def _trimmed(row: dict) -> np.ndarray | None:
    """His words without the silence that closed the turn, or None if the turn is no use here: too short, too
    long, or with a pause in it long enough for the turn model to close it before the noise starts."""
    audio = replay.read_wav(os.path.join(CORPUS or "", "speech", row["file"]))[int(row["lead_s"] * SR):]
    levels = [float(np.sqrt(np.mean(audio[i:i + 320] ** 2))) for i in range(0, audio.size - 319, 320)]
    loud = [i for i, level in enumerate(levels) if level > 0.01]
    if not loud or any(b - a > 20 for a, b in zip(loud, loud[1:], strict=False)):        # 20 windows: 0.4 s, under the 0.8 s floor
        return None
    cut = audio[:(loud[-1] + 3) * 320]
    return cut if 1.5 * SR <= cut.size <= 8 * SR else None


def his_turn() -> tuple[dict, np.ndarray]:
    """Picked from the corpus by what the test needs, so any build can run it: several words, spoken without a
    long pause, and the clearest of those. Never a `live` row: a live WAV's alignment is by hand."""
    with open(os.path.join(CORPUS or "", "manifest.json"), encoding="utf-8") as fh:
        rows = [r for r in json.load(fh) if r["bucket"] != "live" and len(r["text"].split()) >= 4]
    for row in sorted(rows, key=lambda r: -r["rms"]):
        cut = _trimmed(row)
        if cut is not None:
            return row, cut
    raise AssertionError("no turn in this corpus suits these tests: rebuild it")


def his_words() -> np.ndarray:
    return his_turn()[1]


def logged_his_words(turns: list[dict]) -> bool:
    """The recognizer heard at least some of what the log says he said: words, not just a turn."""
    said = {w.strip(".,?!").lower() for w in his_turn()[0]["text"].split()}
    heard = {w.strip(".,?!").lower() for t in turns for w in t["text"].split()}
    return bool(said & heard)


LONGEST_NOISE_S = NOISE_S + 4.0
"""The most noise any test here plays after his words: the restart's, which goes on after the shutdown."""


def _tiled(dense: np.ndarray, seconds: float) -> np.ndarray:
    return np.tile(dense, int(seconds * SR / dense.size) + 1)[:int(seconds * SR)]


def _holds_his_words_open(dense: np.ndarray) -> bool:
    """On the real segmenter, as `serve` builds it: his words, then this noise as the tests play it, and his
    utterance is the one still open at the end, with no pause in the noise long enough for the timer or the turn
    model to close it. The segmenter MEASURES its floor (a percentile of the last 8 s), so a steady enough bed
    becomes the room in a few seconds and the timer closes his turn inside it: a test over that noise is about
    a noise utterance, and passes or fails for reasons that aren't its own."""
    from command_bridge import asr

    buffer = asr.UtteranceBuffer()
    pause = int(SR * config_turn_min_silence_ms() / 1000)
    his = -1
    for i, part in enumerate((replay.room(replay.PRE_ROOM_S), his_words(),
                              _tiled(dense, NOISE_S), _tiled(dense, LONGEST_NOISE_S - NOISE_S))):
        if i == 2:
            his = buffer.utterance_id
        for j in range(0, part.size, replay.FRAME):
            if buffer.feed(part[j:j + replay.FRAME]) is not None:
                return False
            if i >= 2 and (buffer.utterance_id != his or buffer.commit_point(0, pause, 0) is not None):
                return False
    return buffer.utterance_open


_DENSE: list[np.ndarray] = []


def desk_noise(seconds: float) -> np.ndarray:
    """His real desk sounds as a desk makes them: a sharp one, a gap, a sharp one. Every 100 ms is a chunk of his
    noise clips, a loud one then a quiet one, so the noise is what holds his words open.

    Not the loud chunks alone, which is what this was until 2026-11-07: that bed is steady, and the segmenter
    measures its floor (the 20th percentile of the last 8 s, times 3), so it becomes the room. It held on the
    clips of 2026-11-06 at 11:39; on the ones a later build copied from `main.empty` the timer closed his turn
    6.6 s into it, and every test here was about a noise utterance. Sharp sounds over a quiet bed stay over the
    floor. What's loud is raised until the real segmenter keeps HIS utterance open through the longest noise
    here, and a build where nothing does is skipped, saying so."""
    if not _DENSE:
        bed = np.concatenate([replay.read_wav(p)
                              for p in sorted(glob.glob(os.path.join(CORPUS or "", "noise", "*.wav")))])
        step = int(0.1 * SR)
        chunks = [bed[i:i + step] for i in range(0, bed.size - step, step)]
        levels = [float(np.sqrt(np.mean(c ** 2))) for c in chunks]
        for pct in (50, 60, 70, 80, 90):
            bar = max(float(np.percentile(levels, pct)), config_silence_floor() * 1.5)
            loud = [c for c, level in zip(chunks, levels, strict=True) if level > bar]
            quiet = [c for c, level in zip(chunks, levels, strict=True) if level <= bar]
            if len(loud) < 10 or not quiet:
                continue
            dense = np.concatenate([part for i, c in enumerate(loud) for part in (c, quiet[i % len(quiet)])])
            if _holds_his_words_open(dense):
                _DENSE.append(dense)
                break
        else:
            pytest.skip("no part of this build's desk noise holds his words open on the segmenter: it measures "
                        "its floor, and noise this steady becomes the room and closes his turn inside it, so "
                        "these tests would be about a noise utterance. Build from clips with sharper sounds.")
    return _tiled(_DENSE[0], seconds)


def pcm(samples: np.ndarray) -> bytes:
    return replay.to_pcm(samples)


def server_env(dir_: str) -> dict:
    """The corpus serve's environment. THE VOICE CHECK IS ON HERE, ALWAYS (mizar, 2026-11-14): conftest turns it
    off for every test that doesn't ask, and a serve started from os.environ would inherit that, so these "keeps
    his words" tests would pass with nothing checked."""
    env = dict(os.environ, COMMAND_BRIDGE_DIR=dir_, COMMAND_BRIDGE_TTS="sapi", CUDA_VISIBLE_DEVICES="",
               COMMAND_BRIDGE_ENV_FILE=os.path.join(dir_, "no-such.env"), COMMAND_BRIDGE_WAKE_NAME="magnus",
               COMMAND_BRIDGE_MODELS_DIR=replay.live_models_dir(), COMMAND_BRIDGE_VOICE_CHECK="1")
    env.pop("COMMAND_BRIDGE_VOICE_CORPUS", None)
    # These tests are about noise holding his words open; `test_voice_close_on_his_audio` turns this on.
    env.setdefault("COMMAND_BRIDGE_VOICE_CLOSE", "0")
    return env


class Server:
    """A real `serve`, stopped by the exact pid it started, children included."""

    def __init__(self, tmp_path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.dir = str(tmp_path)
        self.base = f"http://127.0.0.1:{self.port}"
        env = server_env(self.dir)
        self.log = open(os.path.join(self.dir, "serve.log"), "wb")
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "bin", "command-bridge-run.py"), "serve",
             "--port", str(self.port), "--token", TOKEN],
            cwd=ROOT, stdout=self.log, stderr=subprocess.STDOUT, env=env,
            start_new_session=os.name != "nt")  # its own group, so live._kill_tree's killpg reaches all of it

    def stop(self) -> None:
        if self.proc.poll() is None:
            from command_bridge import live
            live._kill_tree(self.proc)  # taskkill on Windows, its process group elsewhere (no taskkill on Linux)
        self.log.close()

    def turns(self, session: str = "main") -> list[dict]:
        path = os.path.join(self.dir, f"{session}.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [t for t in (json.loads(line) for line in fh) if t.get("text")]


async def wait_up(http: Any, server: Server) -> None:
    for _ in range(240):
        try:
            async with http.get(f"{server.base}/status?token={TOKEN}") as r:
                st = await r.json()
            if (st.get("voice_check") or {}).get("available"):
                return
        except Exception:  # noqa: BLE001 — not up yet
            pass
        await asyncio.sleep(0.25)
    raise AssertionError("the isolated server never came up with its voice check loaded")


async def stream(ws: Any, samples: np.ndarray, *, as_a_page: bool = False) -> None:
    """In the page's 40 ms frames. Five times a page's pace unless `as_a_page`: the segmenter runs on the
    audio's own clock, so a turn comes out the same either way, but a wait on the WALL clock sees a fifth of the
    audio. The restart's quiet hold is one (`SHUTDOWN_QUIET_S`, 1.5 s): at five times, 4 s of noise and the room
    that closes his turn both fit inside it, so the turn is pending before any wait could let go, the drain holds
    the process for it, and a wait that never waited for him passes. Anything after a wall-clock wait starts goes
    at a page's pace."""
    for i in range(0, samples.size, 640):
        await ws.send_bytes(pcm(samples[i:i + 640]))
        await asyncio.sleep(0.04 if as_a_page else 0.008)


async def words_then_noise(ws: Any) -> None:
    await ws.send_json({"type": "hello", "sample_rate": SR})
    await ws.send_json({"type": "channel", "value": True})
    await ws.send_json({"type": "capturing", "value": True})
    await asyncio.sleep(0.3)
    await stream(ws, (replay.room(2.0) * 32767 / 32767))
    await stream(ws, his_words())
    await stream(ws, desk_noise(NOISE_S))


def drive(tmp_path, scenario) -> "Server":
    aiohttp = pytest.importorskip("aiohttp")
    desk_noise(NOISE_S)                     # a build whose noise can't hold his words skips here, before a server
    server = Server(tmp_path)

    async def go() -> None:
        async with aiohttp.ClientSession() as http:
            await wait_up(http, server)
            async with http.ws_connect(f"{server.base}/ws?token={TOKEN}") as ws:
                await words_then_noise(ws)
                await scenario(http, ws, server)

    try:
        asyncio.run(go())
    except BaseException:
        server.stop()
        raise
    return server


async def turn_lands(server: Server, session: str = "main", timeout: float = 60.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = server.turns(session)
        if found:
            return found
        await asyncio.sleep(0.2)
    return []


def test_a_restart_waits_for_his_words_through_the_noise_and_logs_them(tmp_path):
    seen: dict[str, Any] = {}

    async def ack_the_notice(ws):
        """A page that has played "Restarting the server" the moment it arrives. One that never answers holds
        the shutdown 20 s on its own, which outlasts the noise: then a wait that let him go would pass here."""
        while True:
            msg = await ws.receive()
            if msg.type.name in ("CLOSE", "CLOSING", "CLOSED", "ERROR"):
                return
            if not isinstance(msg.data, str):
                continue
            if json.loads(msg.data).get("cue") == "shutdown":
                await ws.send_json({"type": "played", "id": "cue-shutdown"})
                return

    async def scenario(http, ws, server):
        acking = asyncio.create_task(ack_the_notice(ws))
        async with http.post(f"{server.base}/shutdown?token={TOKEN}", json={}) as r:
            seen["reply"] = await r.json()
        # The noise goes on at a page's pace, past the wait's quiet hold, and the process must wait it out: at
        # the fast pace this and the room fit inside the hold, his turn is already pending, and the drain after
        # the wait holds the process for it whether the wait waited or not (2026-11-07, the planted
        # `reply_held` passed this test on both corpora).
        try:
            await stream(ws, desk_noise(4.0), as_a_page=True)
        except (ConnectionError, RuntimeError):
            pass                                             # it went down in the noise: asserted below
        seen["alive_through_the_noise"] = server.proc.poll() is None
        # The room, until the process is gone, as a page sends it: frames that stop read as him stopping, and
        # then the wait lets go with his words still open in the buffer (the gap `frames_stale` leaves).
        deadline = time.monotonic() + 60
        try:
            while server.proc.poll() is None and time.monotonic() < deadline:
                await stream(ws, replay.room(0.5), as_a_page=True)
        except (ConnectionError, RuntimeError):
            pass                                             # the process went down under the page
        acking.cancel()

    server = drive(tmp_path, scenario)
    try:
        server.proc.wait(timeout=120)
        turns = server.turns()
        assert seen["reply"].get("waiting_for_him") is True, seen["reply"]
        assert seen["alive_through_the_noise"], "the restart went down in the noise, his words still open"
        # The turn he said, closed by the room after the noise rather than cut short or rescued by a flush: ONE
        # turn, from where his words start to past the end of the noise that held them open.
        noise_end = 2.0 + his_words().size / SR + NOISE_S + 4.0
        assert len(turns) == 1 and logged_his_words(turns), turns
        assert turns[0]["t_start"] <= 2.0 + 0.5 and turns[0]["t_end"] >= noise_end - 0.5, (turns, noise_end)
    finally:
        server.stop()


def test_a_session_switch_is_refused_and_his_words_stay_in_his_session(tmp_path):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        async with http.post(f"{server.base}/session?token={TOKEN}", json={"name": "other"}) as r:
            seen["status"], seen["body"] = r.status, await r.json()
        await ws.close()
        seen["main"] = await turn_lands(server)

    server = drive(tmp_path, scenario)
    try:
        assert seen["status"] == 409 and seen["body"]["code"] == "user_speaking", seen
        assert logged_his_words(seen["main"])
        assert server.turns("other") == [], "his words landed in a session he never spoke in"
    finally:
        server.stop()


def test_a_cli_mute_is_refused_and_his_words_are_kept(tmp_path):
    seen: dict[str, Any] = {}

    async def scenario(http, ws, server):
        async with http.post(f"{server.base}/mute?token={TOKEN}", json={"value": True}) as r:
            seen["status"], seen["body"] = r.status, await r.json()
        await ws.close()
        seen["main"] = await turn_lands(server)

    server = drive(tmp_path, scenario)
    try:
        assert seen["status"] == 409 and seen["body"]["code"] == "he_is_speaking", seen
        assert logged_his_words(seen["main"])
    finally:
        server.stop()


class _Req:
    def __init__(self, state, body):
        self.app = {"state": state}
        self._body = body
        self.remote = "127.0.0.1"
        self.query = {}
        self.headers = {}

    async def json(self):
        return self._body


def test_the_wait_for_him_to_finish_does_not_end_on_the_voice_check(tmp_path, monkeypatch):
    """The wait itself, past the hold, with the noise still holding his words in the buffer."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CLOSE", "0")
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    from command_bridge import config
    from command_bridge import server as srv

    monkeypatch.setattr(config, "SHUTDOWN_QUIET_S", 0.05)
    noise = desk_noise(NOISE_S)
    state = replay.make_state(replay.load_model())

    async def go() -> bool:
        await replay.feed(state, replay.room(replay.PRE_ROOM_S))
        await replay.feed(state, his_words())
        his = state.buffer.utterance_id
        await replay.feed(state, noise)
        assert state.reply_held() is False, "fixture: past the hold, a reply may speak"
        assert state.buffer.utterance_open and state.buffer.utterance_id == his, \
            "fixture: the noise is what holds HIS words open, not a noise utterance of its own"
        waiting = asyncio.create_task(srv._wait_for_him_to_finish(state))
        await replay.feed(state, desk_noise(2.0))
        await asyncio.sleep(0.2)
        done = waiting.done()
        waiting.cancel()
        return done

    assert asyncio.run(go()) is False


def test_a_say_while_his_words_are_transcribing_is_refused(tmp_path, monkeypatch):
    """Off the socket, because the moment has to be held open: the recognizer stands still until the say is
    answered, where live the window is 310 ms. Words, noise past the hold, then the room closes the utterance."""
    monkeypatch.setenv("COMMAND_BRIDGE_VOICE_CLOSE", "0")
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    monkeypatch.setenv("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    from command_bridge import config
    from command_bridge import server as srv

    monkeypatch.setattr(srv.tts, "synthesize", lambda *a, **k: (b"\x00\x00" * 1000, 22050))
    noise = desk_noise(NOISE_S)
    state = replay.make_state(replay.load_model())
    transcribing = threading.Event()
    release = threading.Event()

    def transcribe(*_a, **_k):
        transcribing.set()
        release.wait(30)
        return "Or should I just use a sharp knife?"

    state.recognizer.transcribe = transcribe
    seen: dict[str, Any] = {}

    async def go() -> None:
        await replay.feed(state, replay.room(replay.PRE_ROOM_S))
        await replay.feed(state, his_words())
        his = state.buffer.utterance_id
        await replay.feed(state, noise)
        assert state.buffer.utterance_open and state.buffer.utterance_id == his, \
            "fixture: his words are still open when the room closes them, so it's them in the recognizer"
        closing = asyncio.create_task(replay.feed(state, replay.room(config.END_OF_UTTERANCE_MS / 1000 + 2.5)))
        while not transcribing.is_set():
            await asyncio.sleep(0.01)
        req: Any = _Req(state, {"text": "answer", "async": True})
        resp = await srv.handle_say(req)
        seen["status"], seen["body"] = resp.status, json.loads(resp.text or "{}")
        seen["pending"] = state.snapshot()["speech_pending"]
        release.set()
        await closing

    asyncio.run(go())
    assert seen["pending"] == 1
    assert seen["status"] == 428 and seen["body"]["code"] == config.SPEAKING_REFUSAL_CODE, seen
