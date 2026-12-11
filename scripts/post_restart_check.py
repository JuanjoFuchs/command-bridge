#!/usr/bin/env python
"""After a Command Bridge restart: is the new server speaking, on the GPU voice, with the code it should run?

    python scripts/post_restart_check.py [--session main] [--want <commit>]

Read-only, one JSON object, one row per check ({ok, detail}) and `ok` for all of them:
  code          the running server's commit (status --debug), and whether --want is in it (git merge-base)
  voice         status.voice_engine loaded and able to speak, and doctor's server_voice check
  tts_load      this boot's `engine_loaded` tts load stamp, and the provider it got (gpu expected)
  tts_first_use this boot's tts first_use stamp (the warm-up's run, the first one the shrink option met)
  shrink        `tts_shrink_dropped` on this boot: absent = the pool-shrink option holds; present = refused and
                dropped, the voice fine, no shrink (informational, never a failure)
  spoken        a `spoken` stamp on this boot: a real clip played. Informational unless --need-spoken: the check
                never makes a clip, and the voice is proved by tts_first_use (the warm-up synthesis, played nowhere)
  memory        the memory baseline for the 6 h proof: this boot's first `proc_memory` row after the recognizer's
                first use (his first speech, when it loads), and the latest one (private MiB, GPU used MiB). Before
                he has spoken: "no baseline yet", which is not a failure

"This boot" is the newest server_boot in the timing log. Why one command: the kokoro-arena restart has to be one
clean step for a quiet moment (vela), and an agent that checks by hand after it misses one.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memproof  # noqa: E402  (beside this script: the 6 h proof's baseline rule lives there, once)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE = os.path.join(os.path.dirname(ROOT), "command-bridge")


STATUS_ARGS = ["status", "--debug"]
DOCTOR_ARGS = ["doctor"]   # no flags at all: `command-bridge doctor -h`


def row(ok: bool, detail: str, **extra: Any) -> dict[str, Any]:
    return {"ok": ok, "detail": detail, **extra}


def boot_stamps(lines: Iterable[str]) -> tuple[str | None, list[dict]]:
    """The newest server_boot in the log and its stamps, in order."""
    rows = []
    for line in lines:
        if '"server_boot"' not in line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    if not rows:
        return None, []
    boot = rows[-1].get("server_boot")
    return boot, [r for r in rows if r.get("server_boot") == boot]


def checks(boot: str | None, stamps: list[dict], status: dict | None, doctor: dict | None,
           want_in: Callable[[str], bool | None] | None = None, want: str = "",
           need_spoken: bool = False) -> dict[str, Any]:
    """Every check from what was read. PURE: the caller reads the log, status, doctor and git."""
    out: dict[str, Any] = {"boot": boot}
    code = (status or {}).get("code") or {}
    commit = str(code.get("commit") or "")
    if want:
        inside = want_in(commit) if (want_in and commit) else None
        out["code"] = row(bool(inside), f"running {commit[:9] or '?'}{' (dirty)' if code.get('dirty') else ''}; "
                          f"{want} {'is in it' if inside else 'is NOT in it' if inside is False else 'unknown'}",
                          commit=commit)
    else:
        out["code"] = row(bool(commit), f"running {commit[:9] or '?'}", commit=commit)
    eng = (status or {}).get("voice_engine") or {}
    sv = next((c for c in ((doctor or {}).get("checks") or []) if c.get("name") == "server_voice"), None)
    voice_ok = bool(eng.get("loaded")) and not eng.get("cannot_speak") and bool(sv and sv.get("ok"))
    out["voice"] = row(voice_ok, f"{eng.get('backend')} loaded={eng.get('loaded')} cannot_speak={eng.get('cannot_speak')}; "
                       f"doctor server_voice: {(sv or {}).get('detail', 'missing')}")
    loads = [s for s in stamps if s.get("stage") == "engine_loaded" and s.get("engine") == "tts"]
    load = next((s for s in reversed(loads) if s.get("phase") == "load"), None)
    first = next((s for s in loads if s.get("phase") == "first_use"), None)
    out["tts_load"] = row(bool(load and load.get("ok") and load.get("provider") == "gpu"),
                          f"provider {load.get('provider')}, {load.get('load_s')} s" if load else "no tts load stamp",
                          provider=(load or {}).get("provider"))
    out["tts_first_use"] = row(first is not None, f"at {first['wall'][11:19]}" if first else "no tts first_use stamp")
    dropped = [s for s in stamps if s.get("stage") == "tts_shrink_dropped"]
    out["shrink"] = row(True, ("REFUSED and dropped: " + str(dropped[-1].get("error"))[:160]) if dropped
                        else "holds (no tts_shrink_dropped)", dropped=bool(dropped))
    # A CLIP PLAYED IS INFORMATION, NOT A REQUIREMENT (magnus, for a restart while he is away: the
    # check must not queue a clip he hears when the orb comes back). The voice is proved without playback: the warm-up
    # synthesis at serve is tts_first_use, a real run on the new session that plays nowhere. `need_spoken` makes a
    # played clip required, for a restart he is there for.
    spoken = [s for s in stamps if s.get("stage") == "spoken"]
    out["spoken"] = row(bool(spoken) or not need_spoken,
                        f"{len(spoken)} clip(s), first at {spoken[0]['wall'][11:19]}" if spoken
                        else "no clip spoken on this boot yet" + ("" if need_spoken else " (not required)"))
    # THE 6 H PROOF'S BASELINE IS THE FIRST ROW AFTER THE RECOGNIZER'S FIRST USE (memproof.baseline): the recognizer
    # loads only at his first speech, ~3.3 GiB private and ~3.2 GiB GPU at once, so a baseline taken after the voice's
    # warm-up read that load as growth (boot d54-6b0ecbd2: +4136 MiB against the warm-up row, +141 against this
    # one). Before he has spoken there is no baseline, which is not a failure: the proof's clock has not started.
    mem = [s for s in stamps if s.get("stage") == "proc_memory"]
    last = mem[-1] if mem else None
    asr, base = memproof.baseline(stamps)
    latest = (f"latest {last['wall'][11:19]}: private {round(last.get('private_mb', 0))} MiB, GPU used "
              f"{last.get('gpu_used_mib')} MiB") if last else ""
    if not last:
        out["memory"] = row(False, "no proc_memory row on this boot yet", baseline=None, latest=None)
    elif not asr:
        out["memory"] = row(True, f"no baseline yet: no recognizer first use on this boot (he has not spoken); {latest}",
                            baseline=None, latest=last)
    elif not base:
        out["memory"] = row(True, f"no baseline yet: recognizer first use at {asr['wall'][11:19]}, no proc_memory row "
                                  f"after it yet; {latest}", baseline=None, latest=last)
    else:
        out["memory"] = row(True, f"baseline {base['wall'][11:19]} (after the recognizer's first use at "
                                  f"{asr['wall'][11:19]}): private {round(base.get('private_mb', 0))} MiB, GPU used "
                                  f"{base.get('gpu_used_mib')} MiB; {latest}", baseline=base, latest=last)
    out["ok"] = all(v["ok"] for k, v in out.items() if isinstance(v, dict) and "ok" in v)
    return out


def _cli(args: list[str]) -> dict | None:
    """One command-bridge call's JSON, or None. The caller gives the flags: `doctor` takes none, and a `--session` on
    it exits 2 with usage, which read as doctor's server_voice missing (the 16:57 restart, vela)."""
    try:
        p = subprocess.run(["command-bridge", *args], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120, shell=sys.platform == "win32")
        return json.loads(p.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--sessions", default=os.path.join(LIVE, "sessions"))
    ap.add_argument("--want", default="", help="a commit the running server must contain (e.g. the kokoro-arena merge)")
    ap.add_argument("--need-spoken", action="store_true",
                    help="require a clip played on this boot (only for a restart he is there for; never make one)")
    a = ap.parse_args(argv)
    with open(os.path.join(a.sessions, f"{a.session}.timing.jsonl"), encoding="utf-8", errors="replace") as f:
        boot, stamps = boot_stamps(f)

    def want_in(commit: str) -> bool | None:
        r = subprocess.run(["git", "-C", LIVE, "merge-base", "--is-ancestor", a.want, commit], capture_output=True)
        return True if r.returncode == 0 else False if r.returncode == 1 else None
    out = checks(boot, stamps, _cli(STATUS_ARGS + ["--session", a.session]), _cli(DOCTOR_ARGS),
                 want_in if a.want else None, a.want, a.need_spoken)
    print(json.dumps(out, indent=1))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
