#!/usr/bin/env python
"""Replay his real audio through the real audio handler, and compare the voice check with the energy rule.

    python scripts/voicecheck_replay.py noise [--empty DIR]     kept empty-ASR clips: how many count as him?
    python scripts/voicecheck_replay.py speech [--wav WAV ...]  session WAVs against their logged turns
    python scripts/voicecheck_replay.py build --out DIR         a corpus for tests/test_voicecheck_replay.py

Prints numbers, never audio (AGENTS.md convention 1). Read-only on `sessions/`; it serves on no port and
touches no live server: `COMMAND_BRIDGE_DIR` points at a throwaway folder before the package loads. A session
WAV holds only the last server run, so a turn is used only from the log's last run and only if it fits.

`build` takes the running session's own `main.wav` (copied first), and finds where that recording sits on the turn log's
clock by lining the logged turns up with the sound (`find_t0`). It refuses when the match is weak, since a corpus cut from
the wrong place would test nothing and look green.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import shutil
import sys
import tempfile
import time
import wave
from typing import Any

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_PLACES = (os.path.join(os.path.dirname(ROOT), "command-bridge", "sessions"),
           os.path.expanduser("~/.local/share/command-bridge/sessions"))
LIVE_SESSIONS = os.environ.get("COMMAND_BRIDGE_REPLAY_SESSIONS") or next(filter(os.path.isdir, _PLACES), _PLACES[0])
"""The real sessions: beside this checkout, or where an installed Command Bridge keeps them."""
SR = 16000
FRAME = 640  # what the page's worklet posts: ~40 ms
PRE_ROOM_S = 2.0
STEP_S = 0.1
"""How finely `find_t0` places a recording."""
T0_MIN_TURNS = 5
T0_MIN_MATCH = 0.5
T0_MIN_LEAD = 0.15
"""A match is taken when this many turns lie inside the recording, sound and turns agree at least this well (correlation,
1 is perfect), and no place more than T0_APART_S away comes within this much of it."""
T0_APART_S = 5.0
START_FIT_S = 0.06
"""How close to a turn's logged start its sound must begin to count for a place."""


def read_wav(path: str) -> np.ndarray:
    with wave.open(path) as w:
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768.0


def room(seconds: float, seed: int = 0) -> np.ndarray:
    """A quiet room under the silence floor, so the threshold sits where it does live."""
    return (0.001 * np.random.default_rng(seed).standard_normal(int(SR * seconds))).astype(np.float32)


class _Page:
    async def send_json(self, _p: Any) -> None:
        pass

    async def send_bytes(self, _d: Any) -> None:
        pass


def live_models_dir() -> str:
    """The models of the checkout whose sessions these are. A worktree's own `models/` is empty, and there the
    turn model silently isn't installed: the first replay ran entirely on the silence timer because of it."""
    return os.path.join(os.path.dirname(LIVE_SESSIONS), "models")


_TURN_MODEL: Any = None


def turn_model() -> Any:
    """The real turn model, warmed once. A close decided by it is what a live session has, and it isn't
    what a silence timer would decide: `speech` replays with it and says so, and fails if it isn't there."""
    global _TURN_MODEL
    if _TURN_MODEL is None:
        from command_bridge import turndetect

        _TURN_MODEL = turndetect.TurnDetector()
        if not _TURN_MODEL.warm().get("available"):
            raise SystemExit(f"turn model unavailable: {_TURN_MODEL.unavailable_reason}")
    return _TURN_MODEL


def make_state(model: Any, text: str = "", session: str = "replay", turn: Any = None) -> Any:
    """The real TunnelState, its recognizer stood in for: ASR is not under test and is costly. On the timer
    unless `turn` is given, for a clip whose close doesn't matter and to keep a model load out of each one."""
    from command_bridge import server

    state = server.TunnelState(session, token=None, gate_enabled=True)
    state.buffer.turn_detector = turn.complete if turn is not None else None
    state.consumed_cursor = -1
    state.clients.add(_Page())
    state.channel_open = True
    state.capturing = True
    state.voice_check.model = model
    state.voice_model = model
    state.recognizer.transcribe = lambda *_a, **_k: text
    state.recognizer.try_transcribe = lambda *_a, **_k: text
    state.embedder.model_path = "no-such-voiceprint.onnx"
    return state


def to_pcm(samples: np.ndarray) -> bytes:
    return (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()


async def feed(state: Any, samples: np.ndarray, on_frame: Any = None) -> None:
    """Through the real `_on_audio`, in the frames the page posts, reading the answer after each."""
    from command_bridge import server

    loop = asyncio.get_running_loop()
    for i in range(0, samples.size, FRAME):
        await server._on_audio(state, to_pcm(samples[i:i + FRAME]), loop)
        if on_frame is not None:
            on_frame(state)


def energy_rule(state: Any) -> bool:
    """What `speaking_now` answered before the voice check: the energy count alone."""
    b = state.buffer
    return bool(b.speech_confirmed and b.utterance_open)


def replay_clip(model: Any, clip: np.ndarray) -> dict[str, Any]:
    """One clip after a quiet room, then the room until it closes: what the energy rule and the check said."""
    state = make_state(model)
    start = int(PRE_ROOM_S * SR)
    frames: list[tuple[bool, bool]] = []

    async def go() -> None:
        await feed(state, room(PRE_ROOM_S))
        await feed(state, clip, lambda s: frames.append((energy_rule(s), bool(s.reply_held()))))
        await feed(state, room(2.5, 1))

    asyncio.run(go())
    return {"start": start, "energy_refuses": any(f[0] for f in frames), "check_refuses": any(f[1] for f in frames),
            "energy_frames": sum(f[0] for f in frames), "check_frames": sum(f[1] for f in frames),
            "frames": len(frames)}


def load_model() -> Any:
    from command_bridge import voicecheck

    model = voicecheck.VoiceModel()
    model.warm()
    if not model.ready:
        raise SystemExit(f"voice model unavailable: {model.unavailable_reason}")
    return model


def last_run(log: str) -> list[dict[str, Any]]:
    """The turns with words of the log's last server run: `t_start` falls back at a restart."""
    run: list[dict[str, Any]] = []
    prev = -1.0
    with open(log, encoding="utf-8") as fh:
        for t in map(json.loads, fh):
            if not t.get("text"):
                continue
            s = float(t["t_start"])
            if s < prev - 1:
                run = []
            run.append(t)
            prev = s
    return run


def find_t0(audio: np.ndarray, turns: list[dict[str, Any]]) -> dict[str, Any]:
    """The turn clock at the recording's first sample: where the times somebody spoke, by the log, best cover the times
    there is sound. `{t0, match, next_best, turns, ok}`; `ok` is False when the match is weak (T0_MIN_*). Numbers only.

    🔴 THE BEST COVER IS ONLY NEAR. A turn is logged as ending about a second after its last word, so the sound fits inside
    it anywhere in that second, and a clock nearly a second off cut the start of every sentence. The START settles it (`by_starts`)."""
    hop = int(SR * STEP_S)
    n = audio.size // hop
    weak = {"t0": None, "match": 0.0, "next_best": 0.0, "turns": 0, "ok": False}
    if n < 2 or len(turns) < T0_MIN_TURNS:
        return weak
    level = np.sqrt((audio[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
    loud = (level > max(0.004, 3 * float(np.median(level)))).astype(np.float64)
    if not 0 < loud.sum() < n:
        return weak
    starts = np.array([float(t["t_start"]) for t in turns])
    ends = np.array([float(t["t_end"]) for t in turns])
    before = int(T0_APART_S / STEP_S)           # (a recording may begin a little before the clock does)
    said = np.zeros(before + int(ends.max() / STEP_S) + 1 + n)
    for s, e in zip(starts, ends, strict=True):
        said[before + int(s / STEP_S):before + int(e / STEP_S)] = 1
    places = said.size - n + 1
    size = 1 << (said.size + n).bit_length()
    both = np.fft.irfft(np.fft.rfft(said, size) * np.conj(np.fft.rfft(loud, size)), size)[:places]
    total = np.concatenate(([0.0], np.cumsum(said)))
    share = (total[n:n + places] - total[:places]) / n
    quiet = loud.mean()
    spread = np.sqrt(np.clip(share * (1 - share), 0, None) * quiet * (1 - quiet))
    t0s = (np.arange(places) - before) * STEP_S
    inside = np.array([np.count_nonzero((starts >= t) & (ends <= t + n * STEP_S)) for t in t0s])
    usable = (inside >= T0_MIN_TURNS) & (spread > 1e-9)
    if not usable.any():
        return weak
    match = np.where(usable, (both / n - share * quiet) / np.where(spread > 1e-9, spread, 1), -1.0)
    best = int(match.argmax())
    away = match[np.abs(t0s - t0s[best]) > T0_APART_S]
    nxt = max(0.0, float(away.max())) if away.size else 0.0
    t0 = by_starts(audio, float(t0s[best]), starts)
    return {"t0": None if t0 is None else round(t0, 2) + 0.0, "match": round(float(match[best]), 3), "next_best": round(nxt, 3),
            "turns": int(inside[best]), "ok": bool(t0 is not None and match[best] >= T0_MIN_MATCH and match[best] - nxt >= T0_MIN_LEAD)}


def by_starts(audio: np.ndarray, near: float, starts: np.ndarray) -> float | None:
    """`near` moved so that sound begins where the log says each turn did: its start is the first sound less the
    segmenter's lead. The move on which the most turns agree; None when fewer than T0_MIN_TURNS do."""
    from command_bridge.asr import PREROLL_S

    hop = int(SR * 0.02)
    n = audio.size // hop
    level = np.sqrt((audio[:n * hop].reshape(n, hop) ** 2).mean(axis=1))
    loud = level > max(0.004, 3 * float(np.median(level)))
    before = np.concatenate(([0], np.cumsum(loud)))
    gap = int(0.4 / 0.02)
    at = np.flatnonzero(loud)
    begins = np.array([i for i in at if before[i] - before[max(0, i - gap)] == 0]) * 0.02
    off = (begins[:, None] + near - starts[None, :] - PREROLL_S).ravel()
    turn = np.tile(np.arange(starts.size), begins.size)
    close = np.abs(off) < T0_APART_S
    off, turn = off[close], turn[close]
    hits = [np.unique(turn[np.abs(off - o) <= START_FIT_S]).size for o in off]
    if not hits or max(hits) < T0_MIN_TURNS:
        return None
    return near - float(np.median(off[np.abs(off - off[int(np.argmax(hits))]) <= START_FIT_S]))


def last_run_turns(wav_path: str, duration: float, t0: float = 0.0) -> list[dict[str, Any]]:
    """Turns of the log's last server run (t_start falls back at a restart) that fit the WAV, on the
    WAV's clock. `t0`: the turn clock at the WAV's first sample, when the file was reopened mid-run (a page
    reconnecting rewrites it while the clock runs on); `replay_wav` checks the alignment either way."""
    out = []
    for t in last_run(wav_path[:-4] + ".jsonl"):
        if float(t["t_start"]) < t0 or float(t["t_end"]) - t0 > duration + 0.5 or not t.get("addressed"):
            continue
        if str(t.get("reason", "")).startswith(("not-owner", "echo")):
            continue
        out.append({**t, "t_start": float(t["t_start"]) - t0, "t_end": float(t["t_end"]) - t0})
    return out


def cmd_noise(args: argparse.Namespace) -> None:
    model = load_model()
    clips = sorted(glob.glob(os.path.join(args.empty, "*.wav")))
    rows = []
    for path in clips:
        r = replay_clip(model, read_wav(path))
        r["clip"] = os.path.basename(path)
        rows.append(r)
    opened = [r for r in rows if r["energy_refuses"]]
    print(json.dumps({"clips": len(rows), "energy_rule_refuses": len(opened),
                      "voice_check_refuses": sum(r["check_refuses"] for r in rows),
                      "refused_by_check": [r["clip"] for r in rows if r["check_refuses"]],
                      "ms_per_window": model.describe()["ms_per_window"]}, indent=1))


def replay_wav(model: Any, path: str, index: int = 0, t0: float = 0.0, use_turn_model: bool = True) -> list[dict[str, Any]]:
    from command_bridge import store

    audio = read_wav(path)
    turns = last_run_turns(path, audio.size / SR, t0)
    session = f"replay{index}"
    state = make_state(model, "words", session, turn=turn_model() if use_turn_model else None)
    n = (audio.size // FRAME) + 1
    old = np.zeros(n, dtype=bool)
    new = np.zeros(n, dtype=bool)
    opened = np.zeros(n, dtype=bool)
    k = [0]

    def on_frame(s: Any) -> None:
        i = k[0]
        old[i] = energy_rule(s)
        new[i] = bool(s.reply_held())
        opened[i] = bool(s.buffer.utterance_open)
        k[0] += 1

    asyncio.run(feed(state, audio, on_frame))
    # IS THE LOG ON THIS WAV'S CLOCK? The file is rewritten when a page reconnects and the turn clock isn't,
    # and a turn cut from the wrong audio reads as a false negative or as silence. The real segmenter just
    # found the utterances in this audio: each logged turn should start where one did.
    found = [float(t["t_start"]) for t in store.read_turns(session) if t.get("text")]
    drift = sorted(min((abs(f - float(t["t_start"])) for f in found), default=1e9) for t in turns)
    drift_s = round(drift[len(drift) // 2], 2) if drift else None
    if drift_s is None or drift_s > 0.5:
        return [{"summary": True, "wav": path, "frames": k[0], "drift_s": drift_s, "excluded": True,
                 "outside_old_s": 0, "outside_new_s": 0}]
    out: list[dict[str, Any]] = []
    in_turn = np.zeros(n, dtype=bool)
    for t in turns:
        a, b = int(float(t["t_start"]) * SR / FRAME), int(float(t["t_end"]) * SR / FRAME) + 1
        in_turn[a:b] = True
        seg = audio[int(float(t["t_start"]) * SR):int(float(t["t_end"]) * SR)]
        first_open = next((i for i in range(a, min(b, n)) if opened[i]), None)
        first_old = next((i for i in range(a, min(b, n)) if old[i]), None)
        first_new = next((i for i in range(a, min(b, n)) if new[i]), None)
        drop = 0
        longest = run = 0
        if first_new is not None:
            for i in range(first_new, min(b, n)):
                if old[i] and not new[i]:
                    drop += 1
                    run += 1
                    longest = max(longest, run)
                else:
                    run = 0
        loud = max(1, int(np.sum(np.abs(seg) > 0)))
        out.append({"src": os.path.basename(os.path.dirname(path)) or "", "wav": os.path.basename(path),
                    "id": t["id"], "text": t["text"][:50], "reason": t.get("reason"),
                    "dur": round(float(t["t_end"]) - float(t["t_start"]), 2),
                    "rms": round(float(np.sqrt(np.mean(seg * seg))) if seg.size and loud else 0, 4),
                    "old_ms": None if first_old is None or first_open is None else (first_old - first_open) * 40,
                    "new_ms": None if first_new is None or first_open is None else (first_new - first_open) * 40,
                    "opened": first_open is not None, "old": first_old is not None, "new": first_new is not None,
                    "released_frames": drop, "longest_release_ms": longest * 40})
    outside_old = int(np.sum(old[:k[0]] & ~in_turn[:k[0]]))
    outside_new = int(np.sum(new[:k[0]] & ~in_turn[:k[0]]))
    out.append({"summary": True, "wav": path, "frames": k[0], "drift_s": drift_s, "excluded": False,
                "outside_old_s": outside_old * .04, "outside_new_s": outside_new * .04})
    return out


def _speech_wavs() -> list[str]:
    """Recorded through the real page and segmenter, with their turn logs beside them. `main.wav` is
    rewritten on every reconnect, so it holds minutes at best; pass it by hand with `--wav` and `--t0`."""
    return [os.path.join(LIVE_SESSIONS, "demo.wav")] + sorted(
        glob.glob(os.path.join(LIVE_SESSIONS, "chief-of-staff.*", "*.wav")))


def cmd_speech(args: argparse.Namespace) -> None:
    model = load_model()
    wavs = args.wav or _speech_wavs()
    rows: list[dict[str, Any]] = []
    summaries = []
    t0 = time.perf_counter()
    for index, w in enumerate(wavs):
        for r in replay_wav(model, w, index, args.t0, not args.timer):
            (summaries if r.get("summary") else rows).append(r)
    audio_s = sum(s["frames"] for s in summaries if not s["excluded"]) * .04
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump({"turns": rows, "wavs": summaries}, fh)
    opened = [r for r in rows if r["opened"]]
    missed = [r for r in opened if r["old"] and not r["new"]]
    new_ms = [r["new_ms"] for r in opened if r["new_ms"] is not None]
    old_ms = [r["old_ms"] for r in opened if r["old_ms"] is not None]
    def pct(v: list[int]) -> Any:
        return [int(x) for x in np.percentile(v, [50, 90, 99, 100])] if v else []
    print(json.dumps({
        "wavs": len(wavs), "excluded_off_the_log_clock": [s["wav"] for s in summaries if s["excluded"]],
        "audio_s": round(audio_s), "wall_s": round(time.perf_counter() - t0),
        "turns": len(rows), "opened": len(opened),
        "energy_rule_refused": sum(r["old"] for r in opened),
        "check_refused": sum(r["new"] for r in opened),
        "missed_by_check_but_refused_by_energy": len(missed),
        "missed_by_both": sum(1 for r in opened if not r["old"] and not r["new"]),
        "caught_by_check_not_energy": sum(1 for r in opened if r["new"] and not r["old"]),
        "lag_ms_from_open_p50_90_99_max": {"energy": pct(old_ms), "check": pct(new_ms)},
        "turns_released_after_confirm": sum(1 for r in opened if r["released_frames"]),
        "released_s_total": round(sum(r["released_frames"] for r in opened) * .04, 1),
        "longest_release_ms": max((r["longest_release_ms"] for r in opened), default=0),
        "refused_outside_any_turn_s": {"energy": round(sum(s["outside_old_s"] for s in summaries), 1),
                                       "check": round(sum(s["outside_new_s"] for s in summaries), 1)},
        "ms_per_window": model.describe()["ms_per_window"],
        "turn_model_calls": _TURN_MODEL.calls if _TURN_MODEL is not None else 0,
    }, indent=1))
    for r in missed:
        print("MISSED", json.dumps(r))


def live_copy(folder: str) -> str | None:
    """The running session's recording and its log, copied: a page reconnecting rewrites the original at any moment."""
    wav = os.path.join(LIVE_SESSIONS, "main.wav")
    if not (os.path.isfile(wav) and os.path.isfile(wav[:-4] + ".jsonl")):
        return None
    for ext in (".wav", ".jsonl"):
        shutil.copy2(wav[:-4] + ext, os.path.join(folder, "main" + ext))
    return os.path.join(folder, "main.wav")


def placed(wav: str, t0: float | None) -> float:
    """`--t0` as given, else found; exits when it can't be told."""
    if t0 is not None:
        return t0
    got = find_t0(read_wav(wav), last_run(wav[:-4] + ".jsonl"))
    print(json.dumps({"clock": got}))
    if not got["ok"]:
        raise SystemExit(f"{os.path.basename(wav)} can't be placed on its log's clock, so nothing was built: it needs "
                         f"{T0_MIN_TURNS} turns inside it, a match of {T0_MIN_MATCH} and a lead of {T0_MIN_LEAD} over any "
                         "other place. Record a longer talk, or give --t0")
    return float(got["t0"])


def cmd_build(args: argparse.Namespace) -> None:
    """Noise clips as they are; his turns picked for what's hard (quiet, short, with a pause), each cut with the
    audio that led into it, so the floor sits where it did. Stays outside the repo: his audio is never committed."""
    with tempfile.TemporaryDirectory(prefix="cb-corpus-") as tmp:
        args.live_wav = args.live_wav or live_copy(tmp)
        args.t0 = placed(args.live_wav, args.t0) if args.live_wav else 0.0
        _build(args)


def _build(args: argparse.Namespace) -> None:
    noise_dir = os.path.join(args.out, "noise")
    speech_dir = os.path.join(args.out, "speech")
    os.makedirs(noise_dir, exist_ok=True)
    os.makedirs(speech_dir, exist_ok=True)
    for f in glob.glob(os.path.join(args.empty, "*.wav")):
        shutil.copy2(f, noise_dir)
    picked: list[dict[str, Any]] = []
    manifest = []
    if args.live_wav:
        # His turns today, on the mic he's on. A live WAV is rewritten on a reconnect, so its clock is found (`placed`).
        audio = read_wav(args.live_wav)
        for t in last_run_turns(args.live_wav, audio.size / SR, args.t0):
            s, e = t["t_start"], t["t_end"]
            lead = int(min(s, 3.0) * SR)
            name = f"live-{len(manifest):03d}.wav"
            with wave.open(os.path.join(speech_dir, name), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SR)
                out.writeframes(to_pcm(audio[int(s * SR) - lead:int(e * SR)]))
            seg = audio[int(s * SR):int(e * SR)]
            rms = float(np.sqrt(np.mean(seg * seg))) if seg.size else 0.0
            manifest.append({"file": name, "bucket": "live", "lead_s": lead / SR, "text": t["text"], "dur": e - s,
                             "rms": rms, "source": "main.wav", "turn": t["id"]})
            if rms >= 0.003:            # the quiet, short and long ones are picked from these too
                picked.append({"wav": args.live_wav, "id": t["id"], "text": t["text"], "s": s, "e": e, "rms": rms,
                               "dur": e - s})
    for w in _speech_wavs():
        # (a log that isn't on its recording's clock says nothing about it: `replay_wav`'s drift check found these)
        if w.endswith("demo.wav") or os.path.basename(w).startswith("pre2-") or not os.path.isfile(w):
            continue
        audio = read_wav(w)
        for t in last_run_turns(w, audio.size / SR):
            s, e = float(t["t_start"]), float(t["t_end"])
            seg = audio[int(s * SR):int(e * SR)]
            if not seg.size or float(np.sqrt(np.mean(seg[:4 * SR] ** 2))) < 0.003:
                continue                # digital silence: a page that stopped sending, nothing to test on
            picked.append({"wav": w, "id": t["id"], "text": t["text"], "s": s, "e": e,
                           "rms": float(np.sqrt(np.mean(seg * seg))), "dur": e - s})
    quiet = sorted(picked, key=lambda r: r["rms"])[:30]
    short = sorted(picked, key=lambda r: r["dur"])[:30]
    rest = sorted(picked, key=lambda r: -r["dur"])[:15]
    seen: set[tuple[str, str]] = set()
    for bucket, rows in (("quiet", quiet), ("short", short), ("long", rest)):
        for r in rows:
            key = (r["wav"], str(r["id"]))
            if key in seen:
                continue
            seen.add(key)
            audio = read_wav(r["wav"])
            lead = int(min(r["s"], 3.0) * SR)
            start = int(r["s"] * SR) - lead
            cut = audio[start:int(r["e"] * SR)]
            name = f"{bucket}-{len(manifest):03d}.wav"
            with wave.open(os.path.join(speech_dir, name), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(SR)
                out.writeframes(to_pcm(cut))
            manifest.append({"file": name, "bucket": bucket, "lead_s": lead / SR, "text": r["text"], "dur": r["dur"],
                             "rms": r["rms"], "source": os.path.relpath(r["wav"], LIVE_SESSIONS), "turn": r["id"]})
    if not manifest:
        raise SystemExit(f"no turn of his was found under {LIVE_SESSIONS}: nothing was built")
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1)
    print(json.dumps({"noise": len(glob.glob(noise_dir + "/*.wav")), "speech": len(manifest), "out": args.out}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("noise")
    n.add_argument("--empty", default=os.path.join(LIVE_SESSIONS, "main.empty"))
    s = sub.add_parser("speech")
    s.add_argument("--wav", nargs="*")
    s.add_argument("--out")
    s.add_argument("--t0", type=float, default=0.0, help="the turn clock at the WAV's first sample")
    s.add_argument("--timer", action="store_true", help="close turns on the silence timer, without the turn model")
    b = sub.add_parser("build")
    b.add_argument("--out", required=True)
    b.add_argument("--empty", default=os.path.join(LIVE_SESSIONS, "main.empty"))
    b.add_argument("--live-wav", help="another recording, with its .jsonl beside it (default: the running session's)")
    b.add_argument("--t0", type=float, help="the turn clock at that WAV's first sample (default: found from the sound)")
    args = parser.parse_args()
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    if args.cmd == "build":
        cmd_build(args)
        return
    scratch = tempfile.mkdtemp(prefix="cb-voice-replay-")
    os.environ["COMMAND_BRIDGE_DIR"] = scratch
    os.environ.setdefault("COMMAND_BRIDGE_MODELS_DIR", live_models_dir())
    os.environ.setdefault("COMMAND_BRIDGE_WAKE_NAME", "magnus")
    try:
        {"noise": cmd_noise, "speech": cmd_speech}[args.cmd](args)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    main()
