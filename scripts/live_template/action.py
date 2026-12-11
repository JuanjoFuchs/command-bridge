"""__NAME__: the live frame's action (CB describe `live`). stdin one JSON object {action, args, data, lane, context,
...}; stdout {data, result} or {error: {code, message, hint}}.

The protocol and its rules are done here; only `view` is yours to write:
- `refresh` (every 60 s, no args) and `show` {pick} both answer with the whole frame state from `view`.
- THE DATA CARRIES NO CLOCK (no "generated at"): an unchanged answer is the same data, so CB writes nothing and no page
  redraws. Put a time in only if the page shows it, and then only one that changes when the content does.
- A refusal (`Refused`) keeps the last data on the page and says why; never answer with a guess.
- READ ONLY unless the frame's purpose is to write: what this reads is named in source.json beside it.
- Standard library only: it runs under CB's interpreter in a live frame's minimal environment (no CB token, no .env).
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))


class Refused(Exception):
    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code, self.message, self.hint = code, message, hint


def sources() -> dict[str, str]:
    """source.json beside this file: what the frame reads (paths, URLs). Written at deploy, never in the repo."""
    try:
        with open(os.path.join(HERE, "source.json"), encoding="utf-8") as fh:
            return {k: os.path.expanduser(str(v)) for k, v in json.load(fh).items()}
    except (OSError, ValueError) as exc:
        raise Refused("no_sources", f"source.json can't be read: {exc}", "write source.json beside action.py") from exc


def view(pick: str, prev: dict[str, Any], context: dict[str, Any], src: dict[str, str]) -> dict[str, Any]:
    """THE FRAME'S STATE: everything the page draws, built from what `src` names. `pick` is the page's last choice
    (the `show` action's arg), `prev` the state it holds now, `context` CB's {running_lanes, roster, session_dir,
    viewport}. Replace this body."""
    return {"title": "__NAME__", "pick": pick, "rows": [{"name": ln} for ln in context.get("running_lanes") or []]}


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    action, args = req.get("action"), req.get("args") or {}
    prev = (req.get("data") or {}).get("state") or {}
    pick = str(args["pick"] if "pick" in args else prev.get("pick") or "")
    try:
        if action not in ("refresh", "show"):
            raise Refused("unknown_action", f"no action {action!r}", "refresh or show")
        state = view(pick, prev, req.get("context") or {}, sources())
        out = {"data": {"state": state}, "result": {"pick": pick}}
    except Refused as exc:
        out = {"error": {"code": exc.code, "message": exc.message, "hint": exc.hint}}
    sys.stdout.buffer.write(json.dumps(out).encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
