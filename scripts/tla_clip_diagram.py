"""Draw the life of one clip, as TLC found it in tla/ClipQueue.tla, as a Mermaid state diagram JJ can read instead of the TLA+.

    python scripts/tla_clip_diagram.py --config tla/ClipQueueCode.cfg --clip 1 > clip.mmd

TLC dumps every reachable state of the model and every step between them. This projects each state onto the stage of
one clip (waiting for him, held, in flight, heard, cut and reported, or LOST: the server let go of it with no receipt)
and keeps each step that moves the clip between stages, labelled with the actions that did it. It is the
`tla-diagram` idea (brilliant.ai) done for this one model: a reviewer checks the arrows, not the spec.
"""
from __future__ import annotations

import argparse
import collections
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("tla_wrapper", os.path.join(HERE, "tla.py"))
assert _spec and _spec.loader
tla = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tla)

SPEC = os.path.join(os.path.dirname(HERE), "tla", "ClipQueue.tla")
_NODE = re.compile(r'^(-?\d+) \[label="(.*?)"')
_EDGE = re.compile(r'^(-?\d+) -> (-?\d+) \[label="([^"]*)"')


def _ints(val: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", val)]


def _clips(val: str) -> list[int]:
    """The clips a list of plays, receipts or barged records names, in order."""
    return [int(x) for x in re.findall(r"clip \|-> (\d+)", val)]


def stage(state: dict[str, str], clip: int) -> str:
    """Where one clip stands in a state: the server's view first, then the truth of what he heard."""
    heard = _clips(state.get("playLog", "")).count(clip)
    if clip >= int(state.get("next", "1")):
        return "not said yet"
    if clip in _ints(state.get("inflight", "")):
        return "in flight"
    if clip in _ints(state.get("held", "")):
        return "held"
    if clip in _ints(state.get("composing", "")):
        return "waiting for him"
    if clip in _ints(state.get("away", "")):
        return "waiting for a player"
    if heard:
        return "heard" if heard == 1 else "heard twice"
    if clip in _ints(state.get("parking", "")) or clip in _ints(state.get("whole", "")):
        return "on its way back"
    if clip in _clips(state.get("barged", "")) or clip in _ints(state.get("cut", "")):
        return "cut, its fate open"
    if clip in _ints(state.get("settled", "")) or clip in _clips(state.get("inTransit", "")):
        return "cut, reported"
    if clip in _clips(state.get("page", "")):
        return "only on the page"
    return "LOST, nobody told"


def project(dot: str, clip: int) -> dict[tuple[str, str], set[str]]:
    states: dict[str, str] = {}
    edges: dict[tuple[str, str], set[str]] = collections.defaultdict(set)
    raw = []
    for line in dot.splitlines():
        n = _NODE.match(line)
        if n:
            body = n.group(2).replace("\\n", "\n")
            st = {}
            for part in body.split("\n"):
                part = part.replace("/\\\\ ", "").replace("/\\ ", "").strip()
                if " = " in part:
                    k, _, v = part.partition(" = ")
                    st[k.strip()] = v.strip()
            states[n.group(1)] = stage(st, clip)
            continue
        e = _EDGE.match(line)
        if e:
            raw.append(e.groups())
    for a, b, label in raw:
        sa, sb = states.get(a), states.get(b)
        if sa and sb and sa != sb:
            edges[(sa, sb)].add(re.sub(r"\(.*\)", "", label))
    return edges


PLAIN = {"Speak": "it is his turn to hear", "Send": "sent", "Made": "its sound is all made", "Park": "back on the hold",
         "Player": "the player comes or goes", "Return": "the player is ready", "SettleWorded": "he did speak",
         "SettleWordless": "it was only a sound", "Disconnect": "the page goes away", "SweepBarged": "no receipt in time",
         "PagePlays": "page plays it", "Receipt": "receipt", "Barge": "barge-in",
         "Sweep": "no receipt in time", "ReleaseLiveHold": "his turn ends", "SwitchFlush": "lane switch",
         "PageDrops": "page drops it", "Talk": "he talks", "Say": "agent says", "Restart": "server restarts"}
"""The model's action names in his words, for `--plain`."""


def mermaid(edges: dict[tuple[str, str], set[str]], plain: bool = False) -> str:
    ids: dict[str, str] = {}

    def node(name: str) -> str:
        return ids.setdefault(name, "s" + str(len(ids)))

    lines = ["stateDiagram-v2"]
    for (a, b), acts in sorted(edges.items()):
        if a == "not said yet":
            continue
        names = sorted({PLAIN.get(x, x) for x in acts} if plain else acts)
        lines.append(f"    {node(a)} --> {node(b)}: {', '.join(names)}")
    head = [f'    state "{name}" as {sid}' for name, sid in ids.items()]
    return "\n".join(lines[:1] + head + lines[1:]) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--config", required=True, help="a .cfg for tla/ClipQueue.tla; its invariants are ignored")
    ap.add_argument("--clip", type=int, default=1)
    ap.add_argument("--n", type=int, default=2, help="clips in the model for the drawing (default 2)")
    ap.add_argument("--plain", action="store_true", help="label the arrows in plain words, not action names")
    a = ap.parse_args()
    java = tla.java()
    if not java:
        print("no java: not on PATH, no JDK in ~/.local/opt", file=sys.stderr)
        return 2
    jar = tla.ensure_jar()
    with open(a.config, encoding="utf-8") as f:
        cfg = re.sub(r"^INVARIANTS?[ \t]*\n(?:[ \t]+\w+[ \t]*(?:\n|$))+", "", f.read(), flags=re.M)
    # Two clips show every stage one clip can reach (one is enough to be overtaken) and keep the full graph small:
    # with three, today's design (no invariant to stop at) runs past five minutes.
    cfg = re.sub(r"^(\s*N\s*=\s*)\d+", rf"\g<1>{a.n}", cfg, flags=re.M)
    work = tempfile.mkdtemp(prefix="tlcdot-")
    try:
        cfg_path, dot_path = os.path.join(work, "d.cfg"), os.path.join(work, "g.dot")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(cfg)
        subprocess.run([java, "-cp", jar, "tlc2.TLC", "-workers", "2", "-metadir", os.path.join(work, "meta"),
                        "-dump", "dot,actionlabels", dot_path, "-config", cfg_path, os.path.basename(SPEC)],
                       cwd=os.path.dirname(SPEC), capture_output=True, text=True, check=True)
        with open(dot_path, encoding="utf-8") as f:
            sys.stdout.write(mermaid(project(f.read(), a.clip), plain=a.plain))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
