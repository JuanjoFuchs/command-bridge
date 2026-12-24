"""A frame app's script, the same for every app: generated into `<name>.live/app.py` by `command-bridge frame ship`,
beside the `spec.json` it reads. Never edited inside one app: a missing behaviour is added here, with its tests.

THE PROTOCOL (`command-bridge describe`, its `live` command): stdin one JSON object {action, args, data, context, ...}, stdout one JSON
object {data, result} or {error: {code, message, hint}}. Actions:
- `refresh`: run the spec's data command, keep only the fields the spec names (as text), and shape the board the page
  draws: columns in the spec's order, rows, the cards in each cell, and the flags (a row over its limit, a row with no
  card where one is required). Each card's entry into its column is remembered across refreshes (`seen`), so a
  `since_column` field shows how long it has sat there without a clock in the data.
- any action the spec declares: every argument must be one the spec allows, a plain short string not starting with
  a dash, and a whole argument; its key, column and row must be on the board the page drew (`targets`); its argv is
  filled and run once, then the board is refreshed.

Standalone: the standard library only, cwd = the frame's folder, CB's minimal environment.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from typing import Any

DATA_TIMEOUT_S = 20.0
ACTION_TIMEOUT_S = 20.0
ARG_MAX = 200
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
SAFE_ARG = re.compile(r"[^\x00-\x1f\x7f]*")
"""A tap argument holds no control character. Matched whole (fullmatch): `$` would let a trailing newline through."""


RUNNER = re.compile(
    r"^(\{python\}|py|pythonw?|python\d+(\.\d+)?w?|node|nodejs|deno|bun|bunx|bash|sh|zsh|dash|ksh|fish|cmd|"
    r"powershell|powershell_ise|pwsh|wsl|perl|ruby|php|lua|osascript|wscript|cscript|java|rscript|"
    r"mshta|rundll32|regsvr32|busybox|"
    r"env|npx|npm|pnpm|yarn|uv|uvx|pipx|poetry|conda|sudo|start|call|xargs|nohup|nice|timeout|time)$")
"""framespec.RUNNER, the same list: interpreters and the launchers that start one (this file stands alone)."""
TAKES_A_TAP = re.compile(
    r"^(\{python\}|py|pythonw?|python\d+(\.\d+)?w?|node|nodejs|deno|bun|bash|sh|zsh|dash|ksh|fish|pwsh|"
    r"perl|ruby|php|lua|osascript|java|rscript)$")
"""framespec.TAKES_A_TAP, the same list: they hand every word after a literal file to that file. No launcher does."""
LITERAL_FILE = re.compile(r"^[^-/{}\s][^{}\s]*\.[A-Za-z0-9]+\Z")
POSIX_FILE = re.compile(r"^/(?:[^/{}\s]+/)+[^-/{}\s][^/{}\s]*\.[A-Za-z0-9]+\Z")
EXEC_EXT = re.compile(r"\.(exe|cmd|bat|com|ps1|vbs|vbe|js|jse|wsf|wsh|msc|cpl|scr|pif)$")


def runner_problem(argv: list) -> str | None:
    """framespec.runner_problem, held again here in case spec.json was edited after `frame check`: an interpreter or
    launcher runs only a literal file named right after it, and a placeholder is never the program."""
    if not argv:
        return None
    first = str(argv[0])
    if PLACEHOLDER.search(first) and first != "{python}":
        return "a tap's value would be the program"
    name = EXEC_EXT.sub("", re.split(r"[\\/]", first)[-1].lower())
    second = str(argv[1]) if len(argv) >= 2 else ""
    # framespec.exe_name and script_file: only `.exe` is taken off, and the script is no runner itself
    one, two = (re.sub(r"\.exe$", "", re.split(r"[\\/]", w)[-1].lower()) for w in (first, second))
    takes = bool(TAKES_A_TAP.match(one))
    literal = bool(LITERAL_FILE.match(second) or (takes and POSIX_FILE.match(second))) and not RUNNER.match(two)
    if RUNNER.match(name) and not literal:
        return f"{first} runs only a literal script file, named right after it"
    # a placeholder goes only to a script run by its interpreter; any other program may run what it is handed
    if not (literal and takes) and any(PLACEHOLDER.search(str(w)) for w in argv[1:]):
        return f"{first} is not the frame's own script, so it takes no tap value"
    return None


class AppError(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def items_of(spec: dict, raw: Any) -> list:
    where = (spec.get("data") or {}).get("items")
    found = raw.get(where) if where and isinstance(raw, dict) else (raw if not where else None)
    if not isinstance(found, list):
        raise AppError("no_items", f"the data has no list at {where!r}" if where else "the data is not a list",
                       "fix the data command or data.items in the spec")
    return found


def read_data(spec: dict) -> list:
    argv = [sys.executable if a == "{python}" else a for a in spec["data"]["from"]]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=DATA_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AppError("data_failed", f"{type(exc).__name__}: {exc}"[:300], "run data.from by hand") from exc
    if r.returncode != 0:
        raise AppError("data_failed", f"exit {r.returncode}: {(r.stderr or '').strip()[:200]}", "run data.from by hand")
    try:
        return items_of(spec, json.loads(r.stdout))
    except ValueError as exc:
        raise AppError("data_failed", f"not JSON: {exc}"[:300], "data.from must print JSON") from exc


def _text(v: Any) -> str:
    return "" if v is None else (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))


def wants(argv: Any) -> list[str]:
    """The values an action's argv takes from a tap, {python} aside: what the page sends with it, and nothing more."""
    return sorted({p for w in argv for p in PLACEHOLDER.findall(str(w))} - {"python"}) if isinstance(argv, list) else []


def shape(spec: dict, items: list, prev: dict | None, now: float, roster: dict | None = None,
          running: list | None = None) -> dict:
    """PURE but for `now`: the items -> the board the page draws. Only the spec's fields reach the page, as text."""
    layout, card_spec = spec["layout"], spec["card"]
    keep = (spec.get("data") or {}).get("filter") or {}
    col_field, row_field = layout.get("columns"), layout.get("rows")
    col_map = layout.get("column_map") or {}
    order = list(layout.get("column_order") or [])
    seen_before = (prev or {}).get("seen") or {}
    recent = layout.get("recent") or {}
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    def too_old(col: str, it: dict) -> bool:
        """A card in a column that keeps only recent ones, with no date or a date older than its days, is left out."""
        rule = recent.get(col)
        if not isinstance(rule, dict):
            return False
        day = _text(it.get(rule.get("field")))[:10]
        cut = time.strftime("%Y-%m-%d", time.localtime(now - 86400 * int(rule.get("days", 0))))
        return not day or day < cut or day > today
    seen: dict[str, list] = {}
    cards = []
    # the declared key (data.key) follows a card across reads; without one, an item's own "key", else its place
    key_field = (spec.get("data") or {}).get("key") or "key"
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            continue
        if any(_text(it.get(f)) not in [_text(v) for v in vals] for f, vals in keep.items()):
            continue
        key = _text(it.get(key_field)) or str(i)
        if key in seen:
            raise AppError("duplicate_key", f"two items share the key {key!r}",
                           f"make {key_field!r} unique per item in the data")
        col = col_map.get(_text(it.get(col_field)), _text(it.get(col_field))) if col_field else ""
        if too_old(col, it):
            continue
        row = _text(it.get(row_field)) if row_field else ""
        before = seen_before.get(key)
        entered = before[1] if isinstance(before, list) and len(before) == 2 and before[0] == col else round(now)
        seen[key] = [col, entered]
        fields = {}
        for f, kind in card_spec.items():
            fields[f] = {"kind": kind, "text": _text(it.get(f))}
            if kind == "since_column":
                fields[f]["since"] = entered
            if kind == "lane":
                hue = ((roster or {}).get(_text(it.get(f))) or {}).get("hue")
                if isinstance(hue, (int, float)):
                    fields[f]["hue"] = hue
        cards.append({"key": key, "column": col, "row": row, "fields": fields})
    for c in cards:
        if c["column"] not in order:
            order.append(c["column"])
    rows = sorted({c["row"] for c in cards}) if row_field else [""]
    for r in (keep.get(row_field) or []) if row_field else []:
        if _text(r) not in rows:
            rows.append(_text(r))
    flags: dict[str, list[str]] = {}
    limit = layout.get("limit") or {}
    for r in rows:
        mine = [c for c in cards if c["row"] == r]
        if limit and sum(1 for c in mine if c["column"] == limit.get("column")) > int(limit.get("max", 1)):
            flags.setdefault(r, []).append("over_limit")
        if layout.get("flag_empty") and not any(c["column"] == layout["flag_empty"] for c in mine):
            flags.setdefault(r, []).append("empty")
    labels = layout.get("column_labels") or {}
    actions = spec.get("actions") or {}
    # the board's reorder: the one action naming {position} (frame check holds it to one), run by a drop in a card's
    # own column; `drag` is run by a drop in another column. Each names the values the page sends with it.
    reorder = next((n for n, argv in actions.items() if "position" in wants(argv)), None)
    out = {"title": spec.get("title") or spec["name"], "layout": layout.get("kind"),
           "columns": [{"id": c, "label": labels.get(c, c)} for c in order], "rows": rows, "cards": cards,
           "flags": flags, "drag": "drag" in actions, "seen": seen}
    if out["drag"]:
        out["drag_args"] = wants(actions["drag"])
    if reorder:
        out["reorder"] = {"action": reorder, "args": wants(actions[reorder])}
    if layout.get("running_toggle"):
        # which rows are lanes running now (CB's running_lanes); the page's button shows only those
        live = {_text(x) for x in running or []}
        out["running"] = [r for r in rows if r in live]
    return out


def fill(spec: dict, action: str, args: dict) -> list[str]:
    """The action's argv with its placeholders filled from `args`, each checked: declared, present, a short plain
    string. Anything else is refused before anything runs."""
    argv = (spec.get("actions") or {}).get(action)
    if not isinstance(argv, list):
        raise AppError("not_in_spec", f"no action {action!r}", "the spec's actions name what a tap may run")
    # a value is a whole argument, never spliced into one (frame check refuses it too; this holds if spec.json changed)
    if any(PLACEHOLDER.search(w) and not PLACEHOLDER.fullmatch(w) for w in argv):
        raise AppError("not_in_spec", f"action {action!r} puts a value inside a word", "run frame check on the spec")
    why = runner_problem(argv)
    if why:
        raise AppError("not_in_spec", f"action {action!r}: {why}", "run frame check on the spec")
    wanted = {p for w in argv for p in PLACEHOLDER.findall(w)} - {"python"}    # {python} is the interpreter
    extra = set(args) - wanted
    if extra:
        raise AppError("bad_args", f"not declared: {', '.join(sorted(extra))}", f"this action takes {sorted(wanted)}")
    for name in wanted:
        v = args.get(name)
        if not isinstance(v, str) or not v or len(v) > ARG_MAX or not SAFE_ARG.fullmatch(v):
            raise AppError("bad_args", f"{name!r} must be a plain string of 1 to {ARG_MAX} characters", "")
        if v.startswith("-"):                          # the program would read it as a flag
            raise AppError("bad_args", f"{name!r} may not start with a dash", "")
    return [sys.executable if w == "{python}" else args[w[1:-1]] if PLACEHOLDER.fullmatch(w) else w for w in argv]


def targets(args: dict, board: dict | None) -> None:
    """A tap names things on the board the page drew: its key a card there, its column and row the board's. Text
    dragged in from outside the page lands as the key, so nothing runs on a key, column or row the board lacks."""
    if not isinstance(board, dict):
        raise AppError("stale_target", "no board to check the tap against", "refresh, then try again")
    known = {"key": {c.get("key") for c in board.get("cards") or [] if isinstance(c, dict)},
             "column": {c.get("id") for c in board.get("columns") or [] if isinstance(c, dict)},
             "row": set(board.get("rows") or [])}
    for name, values in known.items():
        if name in args and args[name] not in values:
            raise AppError("stale_target", f"{name} {args[name]!r} is not on the board", "refresh, then try again")
    if "position" in args:
        # a place in the cell the card was dropped in, from 1: within the cards that cell holds
        cell = [c for c in board.get("cards") or [] if isinstance(c, dict)
                and c.get("column") == args.get("column") and c.get("row") == args.get("row", c.get("row"))]
        pos = args["position"]
        if not (isinstance(pos, str) and pos.isdigit() and 1 <= int(pos) <= max(1, len(cell))):
            raise AppError("stale_target", f"position {pos!r} is not a place in that cell (1 to {max(1, len(cell))})",
                           "refresh, then try again")


def main() -> int:
    try:
        with open("spec.json", encoding="utf-8") as fh:
            spec = json.load(fh)
        req = json.loads(sys.stdin.read() or "{}")
        action, args = req.get("action"), req.get("args") or {}
        prev = req.get("data") if isinstance(req.get("data"), dict) else None
        roster = ((req.get("context") or {}).get("roster") or {})
        running = ((req.get("context") or {}).get("running_lanes") or [])
        if action != "refresh":
            argv = fill(spec, str(action), args if isinstance(args, dict) else {})
            targets(args, prev)
            r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=ACTION_TIMEOUT_S, check=False)
            if r.returncode != 0:
                raise AppError("action_failed", f"exit {r.returncode}: {(r.stderr or '').strip()[:200]}", "")
        data = shape(spec, read_data(spec), prev, time.time(), roster if isinstance(roster, dict) else {},
                     running if isinstance(running, list) else [])
        print(json.dumps({"data": data, "result": {"cards": len(data["cards"])}}, ensure_ascii=False))
        return 0
    except AppError as e:
        print(json.dumps({"error": {"code": e.code, "message": e.message, "hint": e.hint}}))
        return 0
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": {"code": "app_failed", "message": f"{type(exc).__name__}: {exc}"[:300], "hint": ""}}))
        return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
