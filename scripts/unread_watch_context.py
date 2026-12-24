"""A BRIEF PRINTED TO A WATCH OUTPUT NOBODY READ IS A LOST BRIEF. A `watch --context` acks what it was handed once its
result is printed, and the server then forgets it. Run in the background by an agent harness, the result is printed to
an output file, and the agent sees only a "completed (exit code 0)" notice, the same notice a quiet return gives. When
that notice lands while the agent is busy with another turn, it can re-arm without reading the file, and the brief is
gone with nothing left to deliver it again. This reads a Claude Code session log and the output files of the background
watches it started, and lists every brief carried by a result that no later tool call read.

    python scripts/unread_watch_context.py <session log .jsonl>           one line per lost brief, then a count
    python scripts/unread_watch_context.py <session log .jsonl> --json    the same as JSON

A result counts as read when any tool call after it names its task id or its output file (a `cat`, a Read). A watch
is a background Bash call that runs `command-bridge watch` (any path to it; another tool's `watch` is not one). An
output that is missing, not JSON, or empty after the task ended is UNREADABLE: whether it carried briefs is unknown, so
it is listed and fails the run, never counted as carrying none. An empty output with no end notice is still running.
Exit: 0 every result carrying context was read and none is unreadable, 1 briefs lost or a result unreadable (listed),
2 bad arguments or an unreadable log. Reads only; no server needed."""
import json
import re
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from command_bridge import watch_text  # noqa: E402

TASK_ID = re.compile(r"<task-id>(\w+)</task-id>")
ENDED = re.compile(r"<task-id>(\w+)</task-id>.*?<status>(?:completed|failed|killed)</status>", re.S)
WATCH = re.compile(r"(?:^|[\s/\\\"'])command[-_]bridge(?:\.cmd|\.exe)?[\"']?\s+watch(?:\s|$)")
"""This tool's own `watch`, by any path to it: `mail_watch.py` or `notes watch` are other tools' watches."""


def _entries(lines: Iterable[str]) -> list[dict[str, Any]]:
    out = []
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def _content(d: dict[str, Any]) -> list[dict[str, Any]]:
    c = (d.get("message") or {}).get("content")
    return [x for x in c if isinstance(x, dict)] if isinstance(c, list) else []


def background_watches(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each background watch the session started, in order: its task id, output file, and the index of the log entry
    that started it (reads before that index can't be of it)."""
    commands: dict[str, str] = {}
    out = []
    for i, d in enumerate(entries):
        for c in _content(d):
            if c.get("type") == "tool_use":
                inp = c.get("input") or {}
                commands[str(c.get("id"))] = str(inp.get("command") or "") if isinstance(inp, dict) else ""
        tr = d.get("toolUseResult")
        if not (isinstance(tr, dict) and tr.get("backgroundTaskId")):
            continue
        use_ids = [str(c.get("tool_use_id")) for c in _content(d) if c.get("type") == "tool_result"]
        command = next((commands[u] for u in use_ids if u in commands), "")
        if WATCH.search(command):
            out.append({"task": str(tr["backgroundTaskId"]), "output": tr.get("backgroundOutputPath"), "at": i,
                        "started": d.get("timestamp"), "command": command})
    return out


def _reads_after(entries: list[dict[str, Any]], start: int) -> str:
    return "\n".join(json.dumps(c.get("input")) for d in entries[start + 1:] for c in _content(d)
                     if c.get("type") == "tool_use")


def _notices(entries: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """Task ids whose completion notice landed mid-turn, and task ids that have any end notice at all."""
    mid, ended = set(), set()
    for d in entries:
        raw = json.dumps(d).replace("\\n", "\n")
        if "<task-id>" not in raw:
            continue
        ended.update(ENDED.findall(raw))
        if "absorbed_mid_turn" in raw:
            mid.update(TASK_ID.findall(raw))
    return mid, ended


def _result(path: Any) -> dict[str, Any] | str:
    """The printed result, or why it can't be read: `missing`, `empty` (no result printed), or `not JSON`."""
    try:
        text = Path(str(path)).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "missing"
    lines = text.splitlines()
    if not lines or not lines[0].strip():
        return "empty"
    printed = watch_text.read_back(text)          # what `watch` prints since spec 072; before it, or with --json, JSON
    if printed is not None:
        return printed
    if lines[0].startswith(watch_text.RUNNING):
        return "empty"
    try:
        res = json.loads(lines[0])
    except ValueError:
        return "not JSON"
    return res if isinstance(res, dict) else "not JSON"


def lost_briefs(entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The briefs carried by a watch result nobody read, the watch results that can't be read (so whether they carried
    any is unknown, never assumed to be none), and the counts behind the verdict. An empty output of a watch with no
    end notice yet is still running, and is neither."""
    watches = background_watches(entries)
    mid_turn, ended = _notices(entries)
    lost: list[dict[str, Any]] = []
    lost_turns: list[dict[str, Any]] = []
    unreadable: list[dict[str, Any]] = []
    carried = carried_turns = running = 0
    for w in watches:
        res = _result(w["output"]) if w["output"] else "missing"
        if isinstance(res, str):
            if res == "empty" and w["task"] not in ended:
                running += 1
            else:
                unreadable.append({"task": w["task"], "started": w["started"], "why": res, "output": w["output"]})
            continue
        # HIS TURNS TOO, not only briefs: a background watch that took his turn and printed it to a file nobody read
        # loses the turn the same way, and the next watch finds it already consumed (a quiet foreground
        # watch two seconds after the background one had taken it).
        turns = [t for t in (res.get("turns") or []) if isinstance(t, dict)]
        if not (res.get("context") or turns):
            continue
        carried += 1 if res.get("context") else 0
        carried_turns += 1 if turns else 0
        reads = _reads_after(entries, w["at"])
        if w["task"] in reads or (w["output"] and Path(str(w["output"])).name in reads):
            continue
        for b in res.get("context") or []:
            lost.append({"task": w["task"], "started": w["started"], "reason": res.get("reason"),
                         "notified_mid_turn": w["task"] in mid_turn, "brief_at": b.get("at"),
                         "text": str(b.get("text") or "")})
        for t in turns:
            lost_turns.append({"task": w["task"], "started": w["started"], "reason": res.get("reason"),
                               "notified_mid_turn": w["task"] in mid_turn, "turn": t.get("id"),
                               "lane": t.get("lane"), "text": str(t.get("text") or "")})
    return lost, {"watches": len(watches), "carried_context": carried, "lost": len(lost), "running": running,
                  "unreadable": unreadable, "carried_turns": carried_turns, "lost_turns": lost_turns}


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--json"]
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        lines = Path(args[0]).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        print(f"cannot read {args[0]}: {e}", file=sys.stderr)
        return 2
    lost, counts = lost_briefs(_entries(lines))
    if "--json" in argv:
        print(json.dumps({"briefs": lost, **counts}, indent=1))
    else:
        for b in lost:
            print(f"LOST  task {b['task']}  started {b['started']}  reason={b['reason']}  "
                  f"notified_mid_turn={b['notified_mid_turn']}  {b['text'][:100]}")
        for t in counts["lost_turns"]:
            print(f"LOST TURN  {t['turn']}  task {t['task']}  started {t['started']}  reason={t['reason']}  "
                  f"notified_mid_turn={t['notified_mid_turn']}  {t['text'][:100]}")
        for w in counts["unreadable"]:
            print(f"UNREADABLE  task {w['task']}  started {w['started']}  output {w['why']}: {w['output']}")
        print(f"{counts['lost']} brief(s) and {len(counts['lost_turns'])} turn(s) never read; "
              f"{len(counts['unreadable'])} watch result(s) unreadable, so unknown; {counts['carried_context']} of "
              f"{counts['watches']} background watch results carried context, {counts['carried_turns']} carried turns; "
              f"{counts['running']} still running")
    return 1 if lost or counts["lost_turns"] or counts["unreadable"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
