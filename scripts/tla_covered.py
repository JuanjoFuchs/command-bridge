"""Which code the TLA+ model stands for, and whether that code changed since the model was last checked against it.

    python scripts/tla_covered.py check                 # exit 1 and the changed functions when the code moved on
    python scripts/tla_covered.py record                # after a re-sync: the hashes of the code as it is now
    python scripts/tla_covered.py record --rev <commit> # the hashes as they were at <commit> (to see the check go red)

tla/covered.json lists, per source file, each function a model action stands for and a hash of its code. The hash is
taken over the function's syntax tree, written out by `_plain`, with every docstring taken out, so a comment or a
docstring edit doesn't count as drift, and any change to what the code does does. A model that stands for code nobody
checks it against goes stale silently; this makes that loud.

The hash is of ONE FUNCTION'S OWN BODY: a changed module constant (a timeout in config), or a helper outside the listed
functions that one of them calls, is not drift here. Name such a helper in covered.json when the model depends on it.

The re-sync, when `check` names functions: read each one's change against the model (`git log -L` on the function,
from the commit that last changed covered.json), change the model where the change is a real new path, run the TLC
configs (`python scripts/tla.py tla/ClipQueue.tla --config <cfg> --each`), then `record`.

The hash is the same on every Python the suite runs on. `ast.unparse` and `ast.dump` are not: both print the same code
differently from one version to the next, and a check recorded on 3.14 was red on 3.10 with no code changed.
Exit 0 in step, 1 drift, 2 bad input (no covered.json, a file or function that isn't there).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COVERED = ROOT / "tla" / "covered.json"


def _strip_docstrings(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                node.body = body[1:] or [ast.Pass()]


def _plain(x: object) -> str:
    """A syntax tree as text that no Python version words its own way: each node's name and its fields by name, without
    the empty ones (a newer version adds fields, empty in older code) and without `kind`, the `u` before a string."""
    if isinstance(x, ast.AST):
        fields = sorted((k, v) for k, v in ast.iter_fields(x) if v is not None and v != [] and k != "kind")
        return f"{type(x).__name__}({','.join(f'{k}={_plain(v)}' for k, v in fields)})"
    if isinstance(x, list):
        return f"[{','.join(map(_plain, x))}]"
    return repr(x)


def function_hashes(source: str, names: list[str]) -> dict[str, str | None]:
    """{name: hash} for each module-level or nested function called `name` in `source`; None when there is none.
    Two definitions of one name are refused: the hash would stand for only one of them."""
    tree = ast.parse(source)
    found: dict[str, list[ast.AST]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            found.setdefault(node.name, []).append(node)
    out: dict[str, str | None] = {}
    for name in names:
        nodes = found.get(name) or []
        if len(nodes) > 1:
            raise ValueError(f"{name} is defined {len(nodes)} times; covered.json can't tell which the model means")
        if not nodes:
            out[name] = None
            continue
        node = nodes[0]
        _strip_docstrings(node)
        out[name] = hashlib.sha256(_plain(node).encode("utf-8")).hexdigest()[:16]
    return out


def page_function_hashes(source: str, names: list[str]) -> dict[str, str | None]:
    """The same for a page's script: each `function name(` up to the closing brace at its own indent, with its comments
    and its spacing left out. A `//` counts as a comment only at the start of a line or after a space."""
    lines = source.splitlines()
    out: dict[str, str | None] = {}
    for name in names:
        starts = [i for i, ln in enumerate(lines) if re.match(rf"\s*(?:async )?function {re.escape(name)}\(", ln)]
        if len(starts) > 1:
            raise ValueError(f"{name} is defined {len(starts)} times; covered.json can't tell which the model means")
        if not starts:
            out[name] = None
            continue
        first = lines[starts[0]]
        close = first[:len(first) - len(first.lstrip())] + "}"
        end = starts[0]
        if not (first.rstrip().endswith("}") and first.count("{") == first.count("}")):      # not all on one line
            end = next((i for i in range(starts[0] + 1, len(lines)) if lines[i].rstrip() == close), len(lines) - 1)
        code = [re.sub(r"(^|\s)//.*$", "", ln).strip() for ln in lines[starts[0]:end + 1]]
        out[name] = hashlib.sha256("\n".join(ln for ln in code if ln).encode("utf-8")).hexdigest()[:16]
    return out


def hashes_in(path: str, source: str, names: list[str]) -> dict[str, str | None]:
    return (page_function_hashes if path.endswith(".html") else function_hashes)(source, names)


def _source(path: str, rev: str | None) -> str:
    if rev is None:
        return (ROOT / path).read_text(encoding="utf-8")
    return subprocess.run(["git", "-C", str(ROOT), "show", f"{rev}:{path}"], capture_output=True, text=True,
                          encoding="utf-8", check=True).stdout


def load(path: Path = COVERED) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check(covered: dict, read=_source) -> dict:
    """{ok, changed: [{file, function}], missing: [...], remedy?}. Pure over `read(path, rev)`."""
    changed, missing = [], []
    for path, funcs in covered["functions"].items():
        now = hashes_in(path, read(path, None), list(funcs))
        for name, was in funcs.items():
            if now[name] is None:
                missing.append({"file": path, "function": name})
            elif now[name] != was:
                changed.append({"file": path, "function": name})
    res: dict = {"ok": not changed and not missing, "changed": changed, "missing": missing}
    if not res["ok"]:
        res["remedy"] = (f"re-sync the model: read each change since {COVERED.name} last changed (git log) against {covered['model']}, model any new"
                         " path, run the TLC configs, then python scripts/tla_covered.py record")
    return res


def record(covered: dict, rev: str | None = None, read=_source) -> dict:
    """covered with every hash taken from the code at `rev` (the working tree when None). At an old `rev` a function
    that didn't exist yet is recorded as null, which `check` reads as changed: it is code the model was never synced to."""
    funcs = {}
    for path, names in covered["functions"].items():
        hashes = hashes_in(path, read(path, rev), list(names))
        gone = [n for n, h in hashes.items() if h is None]
        if gone and rev is None:
            raise ValueError(f"{path} has no {', '.join(gone)}")
        funcs[path] = hashes
    return {**covered, "functions": funcs}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    rec = sub.add_parser("record")
    rec.add_argument("--rev", help="take the hashes from this commit instead of the working tree")
    args = ap.parse_args(argv)
    try:
        covered = load()
        if args.cmd == "check":
            res = check(covered)
            print(json.dumps(res, indent=1))
            return 0 if res["ok"] else 1
        new = record(covered, args.rev)
        COVERED.write_text(json.dumps(new, indent=1) + "\n", encoding="utf-8")
        print(json.dumps({"recorded": sum(len(f) for f in new["functions"].values())}))
        return 0
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"error": str(exc), "code": "bad_input",
                          "remedy": "check tla/covered.json names files and functions that exist"}))
        return 2


if __name__ == "__main__":
    sys.exit(main())
