"""Model-check a TLA+ spec with TLC and print the result as JSON: one run per invariant, each with its shortest trace.

    python scripts/tla.py tla/ClipQueue.tla --config tla/ClipQueueCode.cfg
    python scripts/tla.py tla/ClipQueue.tla --config tla/ClipQueueCode.cfg --each

Why a wrapper: TLC prints a wall of text an agent has to read whole to find the counterexample. This runs it with a
pinned tla2tools.jar (downloaded once and checked against its SHA-256), then returns per invariant `ok` or `violated`
with the trace as the list of actions that broke it, plus the variables of the last state. `--each` checks every
invariant in the config on its own, so one violation doesn't hide the rest (TLC stops at the first).

Needs Java 11+: `java()` says where it is looked for. Exit 0 when every invariant holds, 1 when one is violated, 2 on bad input or a TLC error.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

VERSION = "1.7.4"
"""A final release: 1.8.0 is a prerelease whose jar is rebuilt under the same name, so no hash of it stays true."""
URL = f"https://github.com/tlaplus/tlaplus/releases/download/v{VERSION}/tla2tools.jar"
SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
"""That release's jar. A different hash is refused, never run."""


class JarError(Exception):
    """No jar to run: what to print, as {error, code, remedy}."""


def java() -> str | None:
    """The java to run: TLA_JAVA, the one on PATH, or the newest JDK unpacked in ~/.local/opt (no install, no root)."""
    if os.environ.get("TLA_JAVA"):
        return os.environ["TLA_JAVA"]
    unpacked = glob.glob(os.path.expanduser("~/.local/opt/jdk*/bin/java"))
    return shutil.which("java") or max(unpacked, key=lambda p: [int(n) for n in re.findall(r"\d+", p)], default=None)


def jar_path() -> str:
    if os.environ.get("TLA2TOOLS_JAR"):
        return os.environ["TLA2TOOLS_JAR"]
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache")
    return os.path.join(base, "command-bridge", "tla", f"tla2tools-{VERSION}.jar")


def _checked(path: str, what: str, remedy: str) -> None:
    with open(path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    if digest != SHA256:
        raise JarError({"error": f"{what} has SHA-256 {digest}, expected {SHA256}", "code": "jar_mismatch", "remedy": remedy})


def ensure_jar() -> str:
    path = jar_path()
    if os.environ.get("TLA2TOOLS_JAR"):
        return path
    if os.path.exists(path):
        _checked(path, f"tla2tools.jar at {path}", f"delete {path} and run again")
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # (a name of this run's own, checked before it takes the cached name: two runs at once never read each other's half,
    # and a wrong download is never kept)
    fd, tmp = tempfile.mkstemp(suffix=".part", dir=os.path.dirname(path))
    os.close(fd)
    try:
        try:
            urllib.request.urlretrieve(URL, tmp)
        except OSError as e:
            raise JarError({"error": f"could not download {URL}: {e}", "code": "jar_download",
                            "remedy": f"check the network and run again, or put the jar at {path}"}) from e
        _checked(tmp, f"the jar at {URL}", "run again; if it repeats, the release changed: pin another in scripts/tla.py")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return path


_STATE = re.compile(r"^State (\d+): <(.+?)>\s*$")
_ACTION = re.compile(r"^(\w+)(\([^)]*\))?")


def parse(out: str) -> dict:
    """TLC's stdout -> {result, invariant?, trace?, last_state?, states?, distinct?, error?}. Pure, for the tests."""
    res: dict = {}
    m = re.search(r"(\d[\d,]*) states generated, (\d[\d,]*) distinct states found", out)
    if m:
        res["states"], res["distinct"] = (int(x.replace(",", "")) for x in m.groups())
    v = re.search(r"Error: Invariant (\w+) is violated", out)
    if v:
        res["result"] = "violated"
        res["invariant"] = v.group(1)
        trace, state = [], {}
        for line in out.splitlines():
            s = _STATE.match(line)
            if s:
                label = s.group(2)
                a = _ACTION.match(label)
                trace.append("Init" if label.startswith("Initial predicate") else
                             (a.group(1) + (a.group(2) or "")) if a else label)
                state = {}
            elif line.startswith("/\\ ") and " = " in line:
                k, _, val = line[3:].partition(" = ")
                state[k.strip()] = val.strip()
        res["trace"] = trace
        res["last_state"] = state
    elif "No error has been found" in out:
        res["result"] = "ok"
    else:
        res["result"] = "error"
        errs = [ln for ln in out.splitlines() if ln.startswith(("Error", "***", "Semantic error", "Parse Error"))]
        res["error"] = errs[:10] or out.strip().splitlines()[-10:]
    return res


def _invariants(cfg_text: str) -> list[str]:
    m = re.search(r"^INVARIANTS?[ \t]*\n((?:[ \t]+\w+[ \t]*(?:\n|$))+)", cfg_text, re.M)
    return re.findall(r"\w+", m.group(1)) if m else []


def run(spec: str, cfg: str, jar: str, workers: int) -> dict:
    meta = tempfile.mkdtemp(prefix="tlc-")
    try:
        # (this release writes no <Spec>_TTrace_<time> files beside the spec, and refuses the flag that turns them off
        # in a newer one)
        p = subprocess.run([java() or "java", "-XX:+UseParallelGC", "-cp", jar, "tlc2.TLC", "-workers", str(workers),
                            "-metadir", meta, "-config", os.path.abspath(cfg), os.path.basename(spec)],
                           cwd=os.path.dirname(os.path.abspath(spec)), capture_output=True, text=True)
        return parse(p.stdout + p.stderr)
    finally:
        shutil.rmtree(meta, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("spec")
    ap.add_argument("--config", required=True)
    ap.add_argument("--each", action="store_true", help="check every invariant in the config on its own")
    ap.add_argument("--workers", type=int, default=2, help="TLC worker threads (default 2: light on the laptop)")
    a = ap.parse_args()
    if not java():
        print(json.dumps({"error": "no java: not on PATH, no JDK in ~/.local/opt", "code": "no_java",
                          "remedy": "unpack a JDK 11+ in ~/.local/opt, or set TLA_JAVA"}))
        return 2
    try:
        jar = ensure_jar()
    except JarError as e:
        print(json.dumps(e.args[0]))
        return 2
    with open(a.config, encoding="utf-8") as f:
        cfg_text = f.read()
    names = _invariants(cfg_text) if a.each else []
    out: dict = {"spec": a.spec, "config": a.config, "tla2tools": VERSION}
    if not names:
        out["run"] = run(a.spec, a.config, jar, a.workers)
        results = [out["run"]]
    else:
        out["invariants"] = {}
        base = re.sub(r"^INVARIANTS?[ \t]*\n(?:[ \t]+\w+[ \t]*(?:\n|$))+", "", cfg_text, flags=re.M)
        for name in names:
            fd, tmp = tempfile.mkstemp(suffix=".cfg", dir=os.path.dirname(os.path.abspath(a.config)))
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(base.rstrip() + f"\nINVARIANT {name}\n")
            try:
                out["invariants"][name] = run(a.spec, tmp, jar, a.workers)
            finally:
                os.remove(tmp)
        results = list(out["invariants"].values())
    print(json.dumps(out, indent=1))
    if any(r["result"] == "error" for r in results):
        return 2
    return 1 if any(r["result"] == "violated" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
