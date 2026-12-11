"""Check the clip queue's eight rules (JJ's) against a session's timing log, and print the report as JSON.

    python scripts/clip_monitor.py                 # the `main` session
    python scripts/clip_monitor.py --session demo
    python scripts/clip_monitor.py --log path/to/x.timing.jsonl --examples 20

Read-only: it opens the log, never the server, so it is safe during a live session. The rules and what each check
can and can't see are in `command_bridge/clip_monitor.py`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from command_bridge import clip_monitor, timing  # noqa: E402


def _records(path: str):
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                continue                     # a torn line is skipped, never fatal


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--session", default="main")
    ap.add_argument("--log", help="a timing log path; overrides --session")
    ap.add_argument("--examples", type=int, default=clip_monitor.EXAMPLES)
    a = ap.parse_args()
    path = a.log or timing.path(a.session)
    if not os.path.exists(path):
        print(json.dumps({"error": f"no timing log at {path}", "code": "no_log",
                          "remedy": "python scripts/clip_monitor.py --session <name>"}))
        return 2
    clip_monitor.EXAMPLES = a.examples
    report = clip_monitor.check(_records(path))
    report["log"] = path
    print(json.dumps(report, indent=1))
    broken = sum(v["violations"] for v in report.get("rules", {}).values())
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
