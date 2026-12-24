"""Every name the page scripts use is defined: no browser, about a second.

    python scripts/page_names.py             all page code in the working tree
    python scripts/page_names.py --staged    the page files this commit stages, as staged (the commit hook)

A script that names something out of its reach throws there, and the rest of it never runs: the page's minute report named
a `token` that only another script had, so the page also stopped hearing `reload`. Nothing but a browser saw it.

Page code is the .html files under command_bridge/ and the scripts inside its Python strings (found by their script tag;
meeting.py's two hold none, so they are named here). The scripts of one page share their top level, as in a browser. The
reading is node's (scripts/page_names.js). A name that is only read off `window.` is never judged, nor one under `typeof`.
Exit: 0 clean, 1 findings (each printed as file:line), 2 the check could not run, never a silent pass.
"""
from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGES = "command_bridge/"
SKIP = "command_bridge/web/vendor/"
BARE = {"command_bridge/meeting.py": ("_SCRIPT", "_GRIP")}
"""Scripts kept in a string with no tag of their own."""
LIBRARIES = {"command_bridge/web/index.html": ["d3"], "command_bridge/web/pair.html": ["qrcodegen"],
             "command_bridge/canvas/page.py": ["mermaid", "vega", "vegaEmbed", "marked", "hljs"]}
"""What the vendored libraries each page loads define."""
SCRIPT = re.compile(r"<script(?P<at>[^>]*)>(?P<src>.*?)</script>", re.S)
SHELL_FACTS = re.compile(r"const S = SH \? SH\.state : \{(.*?)\n  \};", re.S)
"""The audio facts index.html puts on `window` one by one, from this object's keys (all but `connected`)."""


def _names(path: str, html: str) -> list[str]:
    """What this page has from elsewhere: its libraries, and the shell's facts."""
    facts = SHELL_FACTS.search(html)
    return LIBRARIES.get(path, []) + (sorted(set(re.findall(r"(\w+):", facts[1])) - {"connected"}) if facts else [])


def _text(node: ast.AST) -> str | None:
    """A string written as literals, alone or joined with `+`; None for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _text(node.left), _text(node.right)
        return None if left is None or right is None else left + right
    return None


def pages(path: str, text: str) -> list[dict]:
    """The pages in one file: [{page, names, scripts: [{line, src}]}], each script with the line it starts on."""
    if path.endswith(".html"):
        found = [(1, text)]
    else:
        tree = ast.parse(text)
        strings = [(n.lineno, _text(n) or "") for n in ast.walk(tree) if isinstance(n, (ast.Constant, ast.BinOp))]
        found = [(line, s) for line, s in strings if SCRIPT.search(s)]
        bare = [(n.lineno, _text(n.value) or "") for n in tree.body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id in BARE.get(path, ()) for t in n.targets)]
        if bare:
            found.append((bare[0][0], "<script>" + "\n".join(s for _, s in bare) + "</script>"))
    out = []
    for first, html in found:
        tags = list(SCRIPT.finditer(html))
        out.append({"page": path, "names": _names(path, html),
                    "scripts": [{"line": first + html.count("\n", 0, m.start("src")), "src": m["src"]}
                                for m in tags if m["src"].strip()]})
    return [p for p in out if p["scripts"]]


def undefined(found: list[dict]) -> list[dict]:
    """What node finds in these pages: [{page, line, name}], or `error` for a script that doesn't parse."""
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is not on PATH, so the page scripts were not read; install node 18 or newer")
    r = subprocess.run([node, "--expose-internals", str(Path(__file__).with_suffix(".js"))], input=json.dumps(found),
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode != 0:
        raise RuntimeError("the page scripts were not read: " + r.stderr.strip()[-400:])
    return json.loads(r.stdout)


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=True).stdout.decode("utf-8")


def files(staged: bool) -> list[str]:
    names = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z") if staged else _git("ls-files", "-z", PAGES)
    return [p for p in names.split("\0") if p.startswith(PAGES) and not p.startswith(SKIP) and p.endswith((".html", ".py"))]


def main(argv: list[str]) -> int:
    staged = "--staged" in argv
    found = [page for f in files(staged)
             for page in pages(f, _git("show", f":{f}") if staged else (REPO / f).read_text(encoding="utf-8"))]
    if not found:
        return 0
    try:
        bad = undefined(found)
    except RuntimeError as exc:
        print(f"page_names: {exc}")
        return 2
    for b in bad:
        print(f"{b['page']}:{b['line']}: " + (f"`{b['name']}` is defined nowhere this script can see" if "name" in b
                                              else f"the script does not parse: {b['error']}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
