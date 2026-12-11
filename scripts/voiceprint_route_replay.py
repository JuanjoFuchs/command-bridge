"""Would a speakerphone-only voiceprint hear him better? A replay on his own audio (the card).

The review found his own short turns on the phone app (speakerphone, per `heard_via`) score 0.660 against his
gallery, 8.9% under the 0.50 line, where the laptop mics score 0.74-0.77 and under 3%; and the 26 low wake turns did not
even match the phone profile best. The phone profile is not thin (895 samples), so the hypothesis is that it blends
routes (browser and app, earpiece and speakerphone) and fits none tightly.

This replays his turns from one server run: each turn's span is cut from the run's session WAV (as scripts in
scratch/asr-ab did), grouped by its `heard_via` route, and embedded with the server's own Embedder (the middle window
included). The speakerphone turns are split in two by id: one half builds a speakerphone-only centroid, the other
half (never used to build it) is scored against that centroid and against the gallery's current phone profile. It
reports how many held-out turns clear 0.50 each way, and how his laptop-mic turns score against the speakerphone
centroid (a centroid that also fits them is not specific to the route).

LOADS THE VOICEPRINT MODEL (titanet): a model load, so an away slot. Read-only: writes nothing, enrolls nothing.

    python scripts/voiceprint_route_replay.py [--session main] [--since 2026-11-25T09:00] [--route android_app:speakerphone]

From a worktree or export, name his sessions and models (read-only; by default both resolve inside the checkout):
    COMMAND_BRIDGE_DIR=<CB>/sessions COMMAND_BRIDGE_MODELS_DIR=<CB>/models python scripts/voiceprint_route_replay.py ...
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import wave
from collections import defaultdict
from typing import Any

THRESHOLD = 0.50
SR = 16000


# --- pure: no model, no audio (tests/test_voiceprint_route_replay.py) -------------------------------------------------

def route_of(turn: dict) -> str | None:
    """`<client>:<mic route>` from the turn's heard_via, e.g. "android_app:speakerphone"; None when it has none."""
    hv = turn.get("heard_via")
    if not isinstance(hv, dict):
        return None
    client = hv.get("client") or "?"
    m = hv.get("mic")
    route = m.get("route") if isinstance(m, dict) else None
    return f"{client}:{route or '?'}"


def his_turns(turns: list[dict], since: str, wav_s: float) -> dict[str, list[dict]]:
    """His turns of one run, by route: final, with text, addressed (he meant them: the wake word or his voice let them
    in), at or after `since` (wall, ISO), with a span inside the run's WAV (`wav_s` long) of at least 1 s."""
    out: dict[str, list[dict]] = defaultdict(list)
    for t in turns:
        if not (t.get("final") and t.get("text") and t.get("addressed")):
            continue
        if str(t.get("wall") or "") < since:
            continue
        a, b = t.get("t_start"), t.get("t_end")
        if not isinstance(a, (int, float)) or not isinstance(b, (int, float)) or b - a < 1.0 or b > wav_s:
            continue
        r = route_of(t)
        if r:
            out[r].append(t)
    return dict(out)


def holdout(turns: list[dict]) -> tuple[list[dict], list[dict]]:
    """Deterministic halves by turn id: even ids build, odd ids are scored. Never the same turn on both sides."""
    build = [t for t in turns if int(t.get("id", 0)) % 2 == 0]
    test = [t for t in turns if int(t.get("id", 0)) % 2 == 1]
    return build, test


def centroid(vecs: list[Any]) -> Any:
    import numpy as np
    m = np.mean(np.asarray(vecs, dtype=np.float32), axis=0)
    n = float(np.linalg.norm(m))
    return m / n if n else m


def summary(scores: list[float]) -> dict[str, Any]:
    if not scores:
        return {"n": 0}
    return {"n": len(scores), "mean": round(statistics.mean(scores), 3), "median": round(statistics.median(scores), 3),
            "clear": sum(s >= THRESHOLD for s in scores), "below": sum(s < THRESHOLD for s in scores)}


# --- the run: audio and the model ------------------------------------------------------------------------------------

def _cut(pcm: Any, t: dict) -> Any:
    import numpy as np
    a, b = int(round(t["t_start"] * SR)), int(round(t["t_end"] * SR))
    return np.ascontiguousarray(pcm[a:b].astype(np.float32) / 32768.0)


def main() -> int:
    ap = argparse.ArgumentParser(description="Replay his turns against a speakerphone-only voiceprint (model load).")
    ap.add_argument("--session", default="main")
    ap.add_argument("--since", required=True, help="first wall time of THIS server run (its WAV starts there), ISO")
    ap.add_argument("--route", default="android_app:speakerphone")
    ap.add_argument("--wav", help="the run's session WAV, if copied aside (every server start rewrites <session>.wav)")
    a = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import numpy as np

    from command_bridge import config, voiceprint
    base = config.session_dir()
    with wave.open(a.wav or os.path.join(base, f"{a.session}.wav"), "rb") as w:
        if w.getframerate() != SR or w.getsampwidth() != 2 or w.getnchannels() != 1:
            print(json.dumps({"error": "the session WAV is not 16 kHz mono 16-bit"}))
            return 1
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    with open(os.path.join(base, f"{a.session}.jsonl"), encoding="utf-8") as f:
        turns = [json.loads(line) for line in f if line.strip()]
    groups = his_turns(turns, a.since, pcm.size / SR)
    if a.route not in groups:
        print(json.dumps({"error": f"no turns of his on {a.route} in this run", "routes": {k: len(v) for k, v in groups.items()}}))
        return 1

    emb = voiceprint.Embedder()
    # NO MODEL, NO NUMBERS (the slot run, from a worktree): models_dir() resolved to the worktree's own
    # models/, every embed returned None, and the report said `scored: 0` with exit 0. Refuse, naming the path.
    if not emb.available:
        print(json.dumps({"error": f"no voiceprint model at {emb.model_path}",
                          "remedy": "set COMMAND_BRIDGE_MODELS_DIR to the models dir `command-bridge doctor` names "
                                    "(runtime.models_dir); from a worktree it is not found by default"}))
        return 1
    gallery = voiceprint._load()
    me = (gallery.get("speakers") or {}).get(config.owner_name()) or {}
    phone = ((me.get("profiles") or {}).get("phone") or {}).get("centroid")

    def embed(ts: list[dict]) -> list[Any]:
        out = []
        for t in ts:
            v = emb.embed(_cut(pcm, t))
            if v is not None:
                out.append(v)
        return out

    build, test = holdout(groups[a.route])
    build_v = embed(build)
    if not build_v:
        print(json.dumps({"error": f"none of the {len(build)} build turns gave an embedding",
                          "remedy": "check the WAV is this run's (--since = code.started_at) and the turns' spans"}))
        return 1
    route_c = centroid(build_v)
    test_v = embed(test)
    if not test_v:
        print(json.dumps({"error": f"none of the {len(test)} held-out turns gave an embedding: nothing was scored",
                          "remedy": "check the WAV is this run's (--since = code.started_at) and the turns' spans"}))
        return 1
    others = {r: embed(ts) for r, ts in groups.items() if r != a.route and not r.startswith("android_app")}
    report = {
        "route": a.route, "routes_in_run": {k: len(v) for k, v in groups.items()},
        "built_from": len(build_v), "scored": len(test_v),
        "held_out_vs_current_phone_profile": summary([voiceprint.cosine(v, phone) for v in test_v]) if phone else None,
        "held_out_vs_route_centroid": summary([voiceprint.cosine(v, route_c) for v in test_v]),
        "other_routes_vs_route_centroid": {r: summary([voiceprint.cosine(v, route_c) for v in vs]) for r, vs in others.items()},
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
