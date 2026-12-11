"""The code map: one minimap per file a session edited, per repo, its diff in place, and links between edits.

The ask: a live frame, per repo, of the files a session touched and which are still uncommitted; many minimaps like
the one on the right in VS Code, each the whole file with its diff, readable when the canvas zooms in; a line between
minimaps whose edits connect. It also serves approvals: a worker points at the diff instead of describing it. Not a
folder-structure map.

This module builds the frame's data; `collect.py` beside it is the live action, `index.html` draws it. Everything
here but `git` and the file reads is pure. Standard library only: it runs under CB's interpreter in a live frame's
minimal environment.

The data, per repo: {name, root, base, files: [{path, rel, dir, name, total, n_add, n_del, committed, uncommitted,
new, deleted, binary, rows, ticks}], links: [{src, src_line, dst, dst_line, name}]}. A file's `rows` is what its
minimap draws top to bottom: ["l", n, text, added] a line of the file now, ["d", text] a removed line in place,
["f", count] a fold of unchanged lines.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any

CONTEXT = 40
"""Unchanged lines kept around each change; longer unchanged stretches fold. The minimap shows the whole file only when
it is short: a 3000-line file is its edits and their surroundings, which is what he reads it for."""
MAX_FILES = 40
"""Files per map, the most recently touched first: past this the frame lists the rest by name."""
MAX_LINE_CHARS = 160
"""A line's text is cut here: past it nothing is readable at the minimap's size, and data.json stays small."""
BINARY_SNIFF = 8000
SKIP_NAMES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "poetry.lock", "uv.lock")
"""Generated files listed by name only: their diffs are noise and their size is the frame's whole budget."""
GIT_TIMEOUT_S = 10


def git(root: str, *args: str) -> str:
    """git's stdout, or raise CalledProcessError. Bounded, so one hung repo can't hold the action past its timeout."""
    return subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", check=True, timeout=GIT_TIMEOUT_S).stdout


def norm(path: str) -> str:
    return os.path.normpath(path).replace("\\", "/")


# ---------------------------------------------------------------------- which files (pure)
def touched(entity: dict) -> list[tuple[str, float]]:
    """The files a session EDITED or WROTE (reads are noise for a diff map), newest touch first: [(path, t)]."""
    out = []
    for path, f in (entity.get("files") or {}).items():
        if isinstance(f, dict) and (f.get("edit", 0) or 0) + (f.get("write", 0) or 0) > 0:
            out.append((norm(path), float(f.get("t") or 0.0)))
    return sorted(out, key=lambda x: -x[1])


# ---------------------------------------------------------------------- the diff (pure)
@dataclass
class FileView:
    path: str
    rel: str
    lines: list[str]
    added: set[int] = field(default_factory=set)                # 1-based line numbers of the file now
    removed: dict[int, list[str]] = field(default_factory=dict)  # removed lines, shown before line n of the file now
    rows: list[list] = field(default_factory=list)
    committed: bool = False
    uncommitted: bool = False
    new: bool = False
    deleted: bool = False
    binary: bool = False


HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_diff(diff: str, fv: FileView) -> None:
    """A `git diff -U0` of the file onto `fv`: the lines added (numbered in the file now) and the lines removed, each
    placed before the line of the file now that follows it."""
    new_n = 0
    for ln in diff.splitlines():
        m = HUNK.match(ln)
        if m:
            start, count = int(m.group(1)), int(m.group(2) or "1")
            new_n = start if count else start + 1   # a pure deletion sits before the line after `start`
            continue
        if ln.startswith("+++") or ln.startswith("---") or ln.startswith("\\"):
            continue
        if ln.startswith("+"):
            fv.added.add(new_n)
            new_n += 1
        elif ln.startswith("-"):
            fv.removed.setdefault(new_n, []).append(ln[1:])


def layout_rows(fv: FileView, context: int = CONTEXT) -> None:
    """The rows the minimap draws: every line within `context` of a change, removed lines in place, the rest folded.
    A file with no change in it (touched and reverted) shows whole."""
    changed = sorted(fv.added | set(fv.removed))
    keep: set[int] = set()
    for c in changed:
        keep.update(range(max(1, c - context), c + context + 1))
    n, total = 1, len(fv.lines)
    rows: list[list] = []
    while n <= total + 1:
        for t in fv.removed.get(n, []):
            rows.append(["d", t[:MAX_LINE_CHARS]])
        if n > total:
            break
        if n in keep or not changed:
            rows.append(["l", n, fv.lines[n - 1][:MAX_LINE_CHARS], n in fv.added])
            n += 1
        else:
            run = n
            while run <= total and run not in keep and run not in fv.removed:
                run += 1
            rows.append(["f", run - n])
            n = run
    fv.rows = rows


# ---------------------------------------------------------------------- links between edits (pure)
TOP_DEF_RE = re.compile(r"^(?:async\s+)?(?:def|class)\s+(\w+)|^([A-Za-z_]\w*)\s*(?::[^=]+)?=")
FROM_RE = re.compile(r"^\s*from\s+(\.*[\w.]*)\s+import\s+\(?([^)#]+)")
IMPORT_RE = re.compile(r"^\s*import\s+([\w.]+)(?:\s+as\s+(\w+))?")


def _module_file(mod: str, here: str, by_rel: dict[str, FileView]) -> FileView | None:
    """A dotted module (relative dots resolved against `here`'s package) -> the touched file it is, else None."""
    if mod.startswith("."):
        dots = len(mod) - len(mod.lstrip("."))
        pkg = here.split("/")[:-1]
        pkg = pkg[: len(pkg) - (dots - 1)] if dots > 1 else pkg
        rest = mod.lstrip(".")
        parts = pkg + (rest.split(".") if rest else [])
    else:
        parts = mod.split(".")
    base = "/".join(parts)
    return by_rel.get(base + ".py") or by_rel.get(base + "/__init__.py")


def _prose_lines(lines: list[str]) -> set[int]:
    """1-based lines inside a triple-quoted string, or that are only a comment: words there name things, never use
    them. A line-level toggle on triple quotes."""
    out, inside = set(), False
    for i, t in enumerate(lines, 1):
        q = t.count('"""') + t.count("'''")
        if inside or q or t.lstrip().startswith("#"):
            out.add(i)
        if q % 2:
            inside = not inside
    return out


def _top_defs(fv: FileView) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, t in enumerate(fv.lines, 1):
        m = TOP_DEF_RE.match(t)
        if m:
            out.setdefault(m.group(1) or m.group(2), i)
    return out


def links(files: list[FileView]) -> list[dict[str, Any]]:
    """{src, src_line, dst, dst_line, name}: an ADDED line in one Python file that uses a top-level name of another
    touched file of the same repo, resolved through the file's imports, never by spelling: `from m import name` binds
    `name`, `from pkg import m as alias` and `import m as alias` bind `alias.<name>`. One link per (file, definition),
    at its first use; a docstring, a comment or the import line itself is not a use."""
    py = [f for f in files if f.rel.endswith(".py") and not f.binary]
    by_rel = {f.rel: f for f in py}
    defs = {f.rel: _top_defs(f) for f in py}
    out, seen = [], set()
    for fv in py:
        names: dict[str, tuple[FileView, str]] = {}
        modules: dict[str, FileView] = {}
        for t in fv.lines:
            m = FROM_RE.match(t)
            if m:
                mod, items = m.group(1), m.group(2)
                for item in items.split(","):
                    item = item.strip()
                    if not item:
                        continue
                    orig, _, alias = item.partition(" as ")
                    orig, alias = orig.strip(), (alias.strip() or orig.strip())
                    target = _module_file(mod, fv.rel, by_rel)
                    if target is not None and target is not fv:
                        names[alias] = (target, orig)
                    sub = _module_file((mod.rstrip(".") + "." if mod.strip(".") else mod) + orig, fv.rel, by_rel)
                    if sub is not None and sub is not fv:
                        modules[alias] = sub
                continue
            m = IMPORT_RE.match(t)
            if m:
                target = _module_file(m.group(1), fv.rel, by_rel)
                if target is not None and target is not fv:
                    modules[m.group(2) or m.group(1)] = target
        prose = _prose_lines(fv.lines)
        for n in sorted(fv.added):
            text = fv.lines[n - 1] if n - 1 < len(fv.lines) else ""
            if n in prose or FROM_RE.match(text) or IMPORT_RE.match(text):
                continue
            text = text.split("#", 1)[0]
            hits = [(modules[a], nm) for a, nm in re.findall(r"\b(\w+)\.(\w+)", text) if a in modules]
            hits += [names[w] for w in re.findall(r"\b\w+\b", text) if w in names]
            for target, nm in hits:
                line = defs[target.rel].get(nm)
                if line is None:
                    continue
                key = (fv.rel, target.rel, nm)
                if key in seen:
                    continue
                seen.add(key)
                out.append({"src": fv.rel, "src_line": n, "dst": target.rel, "dst_line": line, "name": nm})
    return out


# ---------------------------------------------------------------------- reading the repos
def repo_root(path: str, cache: dict[str, str | None]) -> str | None:
    """The checkout `path` is in (a worktree is its own), or None outside git. One git call per directory."""
    d = os.path.dirname(path)
    if d not in cache:
        try:
            cache[d] = norm(git(d, "rev-parse", "--show-toplevel").strip()) if os.path.isdir(d) else None
        except (subprocess.SubprocessError, OSError):
            cache[d] = None
    return cache[d]


def ignored_paths(root: str, paths: list[str]) -> set[str]:
    """Which of `paths` git ignores in `root`: one `check-ignore` for them all. Unreadable: none, never a guess."""
    rels = {norm(os.path.relpath(p, root)): p for p in paths}
    try:
        r = subprocess.run(["git", "-C", root, "check-ignore", "--stdin", "-z"], input="\0".join(rels) + "\0",
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=GIT_TIMEOUT_S)
    except (subprocess.SubprocessError, OSError):
        return set()
    if r.returncode not in (0, 1):                  # 1: none ignored
        return set()
    return {rels[x] for x in r.stdout.split("\0") if x in rels}


def base_commit(root: str, started: float | None) -> str | None:
    """The last commit before the session started: the diff runs from it to the working tree, so the session's own
    commits and what is still uncommitted both show. None when the repo has none that old (born in the session)."""
    try:
        if started:
            got = git(root, "rev-list", "-1", f"--before=@{int(started)}", "HEAD").strip()
        else:
            got = git(root, "rev-parse", "HEAD").strip()
        return got or None
    except subprocess.SubprocessError:
        return None


def _is_binary(raw: bytes) -> bool:
    return b"\0" in raw[:BINARY_SNIFF]


def file_view(root: str, path: str, base: str | None, dirty: set[str], committed: set[str]) -> FileView:
    """One file: its text now, its diff from `base` to the working tree, and its badges."""
    rel = norm(os.path.relpath(path, root))
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
        exists = True
    except OSError:
        raw, exists = b"", False
    fv = FileView(path=path, rel=rel, lines=[])
    fv.uncommitted, fv.committed = rel in dirty, rel in committed
    fv.deleted = not exists
    if _is_binary(raw) or os.path.basename(rel) in SKIP_NAMES:
        fv.binary = True
        return fv
    fv.lines = raw.decode("utf-8", errors="replace").splitlines()
    in_base = False
    if base is not None:
        try:
            git(root, "cat-file", "-e", f"{base}:{rel}")
            in_base = True
        except subprocess.SubprocessError:
            in_base = False
    fv.new = exists and not in_base
    if fv.new:
        fv.added = set(range(1, len(fv.lines) + 1))
    elif base is not None:
        try:
            parse_diff(git(root, "diff", "-U0", "--no-color", base, "--", rel), fv)
        except subprocess.SubprocessError:
            pass
    layout_rows(fv)
    return fv


def _changed_since(root: str, base: str | None) -> tuple[set[str], set[str]]:
    """(uncommitted paths, paths changed by commits since `base`), relative to the root."""
    dirty: set[str] = set()
    try:
        out = git(root, "status", "--porcelain", "-z", "--untracked-files=all")
        fields = out.split("\0")
        i = 0
        while i < len(fields):
            e = fields[i]
            i += 1
            if len(e) > 3:
                dirty.add(e[3:])
                if e[0] in "RC":
                    i += 1
    except subprocess.SubprocessError:
        pass
    committed: set[str] = set()
    if base is not None:
        try:
            committed = {p for p in git(root, "diff", "--name-only", base, "HEAD").splitlines() if p}
        except subprocess.SubprocessError:
            pass
    return dirty, committed


def repo_name(root: str) -> str:
    """The repo by its folder; a worktree by its folder and branch, so two checkouts of one repo read apart."""
    name = os.path.basename(root.rstrip("/"))
    try:
        if os.path.isfile(os.path.join(root, ".git")):
            branch = git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
            return f"{name} ({branch})"
    except subprocess.SubprocessError:
        pass
    return name


def file_json(fv: FileView) -> dict[str, Any]:
    d, _, name = fv.rel.rpartition("/")
    return {"path": fv.path, "rel": fv.rel, "dir": d, "name": name, "total": len(fv.lines),
            "n_add": len(fv.added), "n_del": sum(len(v) for v in fv.removed.values()),
            "committed": fv.committed, "uncommitted": fv.uncommitted, "new": fv.new, "deleted": fv.deleted,
            "binary": fv.binary, "rows": fv.rows, "ticks": sorted(fv.added | set(fv.removed))}


def build(paths: list[str], started: float | None, max_files: int = MAX_FILES) -> dict[str, Any]:
    """The map for these files (newest touched first): grouped by repo, each with its files and links. Only a repo's
    work is on it: a file outside any checkout, or one git ignores in its checkout (a lane's own notes inside a repo),
    is left out and takes no place in the cap; past `max_files` repo files, listed by name."""
    roots: dict[str, str | None] = {}
    per_root: dict[str, list[str]] = {}
    for p in paths:
        r = repo_root(p, roots)
        if r is not None:
            per_root.setdefault(r, []).append(p)
    ignored = {p for r, ps in per_root.items() for p in ignored_paths(r, ps)}
    by_root: dict[str, list[str]] = {}
    over: list[str] = []
    kept = 0
    for p in paths:                                  # newest first, as given
        r = roots.get(os.path.dirname(p))
        if r is None or p in ignored:
            continue
        if kept >= max_files:
            over.append(p)
            continue
        by_root.setdefault(r, []).append(p)
        kept += 1
    repos = []
    for root, ps in by_root.items():
        base = base_commit(root, started)
        dirty, committed = _changed_since(root, base)
        files = [file_view(root, p, base, dirty, committed) for p in ps]
        files = [f for f in files if f.added or f.removed or f.deleted or f.binary or f.uncommitted or f.committed]
        if not files:
            continue
        repos.append({"name": repo_name(root), "root": root, "base": base,
                      "files": [file_json(f) for f in files], "links": links(files)})
    return {"repos": repos, "over": over}


def build_commit(roots: list[str], commit: str) -> dict[str, Any]:
    """One commit's map (the approval case): the repo among `roots` that has it, its files at that commit, the diff
    from its parent."""
    for root in roots:
        try:
            git(root, "cat-file", "-e", f"{commit}^{{commit}}")
        except subprocess.SubprocessError:
            continue
        rels = [p for p in git(root, "show", "--name-only", "--format=", commit).splitlines() if p]
        files = []
        for rel in rels[:MAX_FILES]:
            fv = FileView(path=f"{root}/{rel}", rel=rel, lines=[], committed=True)
            try:
                raw = git(root, "show", f"{commit}:{rel}")
            except subprocess.SubprocessError:
                fv.deleted = True
                raw = ""
            fv.lines = raw.splitlines()
            try:
                parse_diff(git(root, "diff", "-U0", "--no-color", f"{commit}^", commit, "--", rel), fv)
            except subprocess.SubprocessError:
                fv.new = True
                fv.added = set(range(1, len(fv.lines) + 1))
            layout_rows(fv)
            files.append(fv)
        return {"repos": [{"name": repo_name(root), "root": root, "base": f"{commit}^", "commit": commit,
                           "files": [file_json(f) for f in files], "links": links(files)}],
                "over": rels[MAX_FILES:]}
    return {"repos": [], "over": [], "error": f"no touched repo has commit {commit}"}
