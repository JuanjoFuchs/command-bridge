"""GPU use per process, from the Windows GPU Engine counters: which process holds the GPU, on which engine, and whether
it is past a threshold. Read-only; no server, no browser.

    python scripts/gpuproc.py                          5 samples 2 s apart, every process above 1% on any engine
    python scripts/gpuproc.py --samples 10 --every 1
    python scripts/gpuproc.py --red-over 30 --name chrome --engine 3d
                                                       exit 1 when a process whose name or command line holds `chrome`
                                                       averaged more than 30% on its 3D engine: the GPU bug, red

Each row: pid, name, its Chromium `--type` (gpu-process, renderer, ...) when it has one, and per engine type (3d, copy,
videodecode, compute, cuda ...) the mean and max utilization over the samples, a sample where the process did not
show counting as 0. Windows reports one instance per process per physical engine; engines of one type are summed
per sample, as Task Manager does.

Exit: 0 nothing past --red-over (or no --red-over), 1 a matching process past it (listed in `red`), 2 bad arguments or
counters that can't be read (not Windows, or the counter set is missing)."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from typing import Any

INSTANCE = re.compile(r"pid_(\d+)_.*?_engtype_(\w*)", re.IGNORECASE)
CHROMIUM_TYPE = re.compile(r"--type=([\w-]+)")


def aggregate(samples: list[list[tuple[str, float]]]) -> dict[int, dict[str, dict[str, float]]]:
    """PURE. samples: one list per sample of (counter instance name, utilization %). Returns
    {pid: {engine type: {mean, max}}}, engines of one type summed within a sample, a missing sample counting as 0."""
    per: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    n = len(samples)
    for i, sample in enumerate(samples):
        summed: dict[tuple[int, str], float] = defaultdict(float)
        for inst, value in sample:
            m = INSTANCE.search(inst or "")
            if not m:
                continue
            summed[(int(m.group(1)), (m.group(2) or "other").lower())] += float(value or 0)
        for (pid, eng), v in summed.items():
            series = per[pid][eng]
            series.extend([0.0] * (i - len(series)))
            series.append(v)
    out: dict[int, dict[str, dict[str, float]]] = {}
    for pid, engines in per.items():
        out[pid] = {}
        for eng, series in engines.items():
            series = series + [0.0] * (n - len(series))
            out[pid][eng] = {"mean": round(sum(series) / max(n, 1), 1), "max": round(max(series), 1)}
    return out


def red(rows: list[dict[str, Any]], over: float, name: str | None, engine: str) -> list[dict[str, Any]]:
    """PURE. The rows past `over` on `engine`, among those whose name or command line holds `name` (any, when None)."""
    hits = []
    for r in rows:
        if name and name.lower() not in (str(r.get("name") or "") + " " + str(r.get("cmd") or "")).lower():
            continue
        e = (r.get("engines") or {}).get(engine)
        if e and e["mean"] > over:
            hits.append(r)
    return hits


def _pwsh(script: str) -> Any:
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or f"powershell exit {out.returncode}")
    return json.loads(out.stdout or "null")


def read_samples(samples: int, every: float) -> list[list[tuple[str, float]]]:
    got = _pwsh(
        "$c = Get-Counter '\\GPU Engine(*)\\Utilization Percentage' "
        f"-SampleInterval {max(1, int(every))} -MaxSamples {int(samples)} -ErrorAction Stop; "
        "ConvertTo-Json -Compress -Depth 4 @($c | ForEach-Object { ,@($_.CounterSamples | "
        "Where-Object { $_.CookedValue -gt 0 } | ForEach-Object { ,@($_.InstanceName, $_.CookedValue) }) })")
    return [[(str(i), float(v)) for i, v in (s or [])] for s in (got or [])]


def processes(pids: list[int]) -> dict[int, dict[str, str]]:
    if not pids:
        return {}
    flt = " or ".join(f"ProcessId={p}" for p in pids)
    got = _pwsh(f"ConvertTo-Json -Compress @(Get-CimInstance Win32_Process -Filter '{flt}' | "
                "Select-Object ProcessId,Name,CommandLine)")
    rows = got if isinstance(got, list) else [got] if got else []
    return {int(r["ProcessId"]): {"name": r.get("Name") or "", "cmd": r.get("CommandLine") or ""} for r in rows}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--every", type=float, default=2.0, help="seconds between samples (whole seconds)")
    ap.add_argument("--min", type=float, default=1.0, help="leave out a process under this mean on every engine")
    ap.add_argument("--red-over", type=float, default=None)
    ap.add_argument("--name", default=None, help="with --red-over: only processes whose name or command line holds it")
    ap.add_argument("--engine", default="3d")
    a = ap.parse_args(argv)
    if a.samples < 1:
        print("--samples must be at least 1", file=sys.stderr)
        return 2
    try:
        agg = aggregate(read_samples(a.samples, a.every))
        info = processes(sorted(agg))
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": f"GPU counters unreadable: {exc}"}))
        return 2
    rows = []
    for pid, engines in agg.items():
        if max(e["mean"] for e in engines.values()) < a.min:
            continue
        p = info.get(pid, {})
        t = CHROMIUM_TYPE.search(p.get("cmd", ""))
        rows.append({"pid": pid, "name": p.get("name") or "(gone)", **({"type": t.group(1)} if t else {}),
                     "engines": engines, "cmd": (p.get("cmd") or "")[:160]})
    rows.sort(key=lambda r: -max(e["mean"] for e in r["engines"].values()))
    hits = red(rows, a.red_over, a.name, a.engine.lower()) if a.red_over is not None else []
    print(json.dumps({"samples": a.samples, "every_s": a.every, "rows": rows,
                      **({"red": [{"pid": r["pid"], "name": r["name"], "type": r.get("type"),
                                   a.engine: r["engines"][a.engine.lower()]} for r in hits]}
                         if a.red_over is not None else {})}, indent=1))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
