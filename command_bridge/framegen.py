"""Build a frame app from its spec: the live folder `command-bridge frame ship` installs.

Every app gets the same three pieces, written by the tool, never by hand: `app.py` (frame_app_template.py: runs the
data command, shapes the board, checks every tap), `index.html` (frame_page_template.html: draws with textContent only)
and `live.json` (the manifest: a scheduled `refresh` from data.every, and one action per spec action, taking exactly the
placeholders it declares). The spec itself goes beside them as `spec.json`, which app.py reads. A missing behaviour is
added to these templates with their tests, never inside one app.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .framespec import every_seconds

HERE = Path(__file__).resolve().parent
APP = HERE / "frame_app_template.py"
PAGE = HERE / "frame_page_template.html"
SIZES = {"board": [1380, 860], "list": [720, 860], "grid": [1180, 860]}
"""A layout's starting card size on the canvas; the page reports its real size after it draws."""
PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def every_s(every: str) -> int:
    """A checked spec's `every` in seconds; `frame check` has already refused one under the server's minute."""
    return every_seconds(every)


def manifest(spec: dict) -> dict[str, Any]:
    actions: dict[str, Any] = {"refresh": {"argv": ["{python}", "app.py"], "args": [], "timeout_s": 30,
                                           "every_s": every_s(spec["data"]["every"])}}
    for name, argv in (spec.get("actions") or {}).items():
        args = sorted({p for w in argv for p in PLACEHOLDER.findall(w)} - {"python"})    # {python}: the interpreter
        actions[name] = {"argv": ["{python}", "app.py"], "args": args, "timeout_s": 45}
    return {"page": "index.html", "size": SIZES.get(spec["layout"]["kind"], SIZES["board"]), "actions": actions}


def files(spec: dict) -> dict[str, str]:
    """{file name: text} for the app's folder."""
    return {"live.json": json.dumps(manifest(spec), indent=1) + "\n",
            "spec.json": json.dumps(spec, indent=1, ensure_ascii=False) + "\n",
            "app.py": APP.read_text(encoding="utf-8"),
            "index.html": PAGE.read_text(encoding="utf-8")}


def _swap(staging: str, folder: str) -> None:
    """Put `staging` where `folder` is: the old folder steps aside first and comes back if the move fails."""
    if not os.path.exists(folder):
        os.replace(staging, folder)
        return
    old = f"{staging}.old"
    os.replace(folder, old)
    try:
        os.replace(staging, folder)
    except OSError:
        os.replace(old, folder)
        raise
    shutil.rmtree(old, ignore_errors=True)


def install(spec: dict, lane_dir: str, replace: bool = False,
            prove: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Write the app into `<lane_dir>/<name>.live/`. An existing folder is left alone unless `replace`, and then only
    the tool's own four files are rewritten (data.json, written by CB, stays).

    The app is built in a staging folder beside the target (a copy of the existing one when replacing), and `prove`,
    given that folder, checks it there; only when it returns no `error` does the staging folder take the target's
    place. So a refused or failed build, or a write that fails halfway, leaves the lane as it was: no new app, and an
    existing (maybe trusted) one untouched. The staging name starts with a dot, which the canvas never lists."""
    folder = os.path.join(lane_dir, f"{spec['name']}.live")
    if os.path.exists(folder) and not replace:
        return {"error": f"{folder} exists", "code": "exists",
                "remedy": "pass --replace to rewrite the tool's files in it (its data.json stays)"}
    staging = os.path.join(lane_dir, f".{spec['name']}.live.ship-{os.getpid()}.tmp")
    try:
        shutil.rmtree(staging, ignore_errors=True)
        if os.path.isdir(folder):
            shutil.copytree(folder, staging)
        else:
            os.makedirs(staging)
        written = []
        for name, text in files(spec).items():
            with open(os.path.join(staging, name), "w", encoding="utf-8", newline="\n") as fh:
                fh.write(text)
            written.append(name)
        proof = prove(staging) if prove else {}
        if "error" in proof:
            return proof
        _swap(staging, folder)
        return {"folder": folder, "files": written, **proof}
    except OSError as exc:
        if not os.path.exists(folder) and os.path.isdir(f"{staging}.old"):
            return {"error": f"installing {folder} failed and putting the old app back failed too: {exc}",
                    "code": "install_failed", "kept": f"{staging}.old",
                    "remedy": f"move {staging}.old back to {folder} by hand: it is the old app, whole"}
        return {"error": f"installing {folder} failed: {exc}", "code": "install_failed",
                "remedy": "check the lane folder is writable and has room; nothing was changed in it"}
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        # if the restore failed too, `.old` IS the old app and the target is gone: it stays for a hand to put back
        if os.path.exists(folder):
            shutil.rmtree(f"{staging}.old", ignore_errors=True)
