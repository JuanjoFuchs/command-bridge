"""The code map's data (scripts/codemap): the files a session edited, per repo, each as its rows with the diff in place,
badged committed / uncommitted / new, and links from an edit to a definition it uses in another edited file.

A generated repo in tmp (rigs read generated data only): a base commit, the session's start after it, one commit in the
session, an uncommitted edit and a new file. No file, name or line of his. Light: git in tmp, no server.
"""
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

CODEMAP = Path(__file__).resolve().parent.parent / "scripts" / "codemap"
sys.path.insert(0, str(CODEMAP))

import codemap  # noqa: E402
import collect  # noqa: E402
import demo_repo  # noqa: E402

T0 = demo_repo.T0
_git = demo_repo.git


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "shop-repo"
    demo_repo.make(root)
    return root


def _paths(root, *rels):
    return [codemap.norm(str(root / r)) for r in rels]


# ---------------------------------------------------------------------- which files
def test_only_edited_or_written_files_count_newest_first():
    ent = {"files": {"a.py": {"read": 3, "edit": 0, "write": 0, "t": 9.0},
                     "b.py": {"read": 0, "edit": 1, "write": 0, "t": 5.0},
                     "c.py": {"read": 0, "edit": 0, "write": 1, "t": 7.0}}}
    assert [p for p, _ in codemap.touched(ent)] == ["c.py", "b.py"]


# ---------------------------------------------------------------------- the diff, pure
def test_a_diff_places_added_and_removed_lines_and_folds_the_rest():
    fv = codemap.FileView(path="x", rel="x.py", lines=[f"line {i}" for i in range(1, 201)])
    codemap.parse_diff("@@ -100 +100 @@\n-old 100\n+line 100\n", fv)
    assert fv.added == {100} and fv.removed == {100: ["old 100"]}
    codemap.layout_rows(fv, context=5)
    kinds = [r[0] for r in fv.rows]
    assert kinds[0] == "f" and kinds[-1] == "f", "the far stretches fold"
    i = next(k for k, r in enumerate(fv.rows) if r[0] == "d")
    assert fv.rows[i] == ["d", "old 100"] and fv.rows[i + 1] == ["l", 100, "line 100", True], "removed before its line"
    assert sum(r[1] for r in fv.rows if r[0] == "f") + sum(1 for r in fv.rows if r[0] == "l") == 200, "every line once"


def test_a_long_line_is_cut():
    fv = codemap.FileView(path="x", rel="x.py", lines=["x" * 500])
    codemap.layout_rows(fv)
    assert len(fv.rows[0][2]) == codemap.MAX_LINE_CHARS


# ---------------------------------------------------------------------- the map of a session
def test_the_session_map_badges_each_file_and_drops_the_untouched_one(repo):
    m = codemap.build(_paths(repo, "shop/coupons.py", "shop/pricing.py", "shop/cart.py", "README.md"), T0 + 100)
    (r,) = m["repos"]
    files = {f["rel"]: f for f in r["files"]}
    assert set(files) == {"shop/coupons.py", "shop/pricing.py", "shop/cart.py"}, "README.md wasn't changed"
    assert files["shop/cart.py"]["committed"] and not files["shop/cart.py"]["uncommitted"]
    assert files["shop/pricing.py"]["uncommitted"] and not files["shop/pricing.py"]["committed"]
    assert files["shop/coupons.py"]["new"] and files["shop/coupons.py"]["n_add"] == 5
    assert files["shop/pricing.py"]["n_add"] == 1 and files["shop/pricing.py"]["n_del"] == 1
    assert r["base"] == _git(repo, "rev-list", "-1", "HEAD~1").strip(), "the diff runs from before the session"


def test_an_edit_that_uses_another_edited_files_definition_is_linked(repo):
    m = codemap.build(_paths(repo, "shop/coupons.py", "shop/pricing.py", "shop/cart.py"), T0 + 100)
    got = {(lk["src"], lk["dst"], lk["name"]) for lk in m["repos"][0]["links"]}
    assert ("shop/cart.py", "shop/pricing.py", "with_tax") in got
    assert ("shop/coupons.py", "shop/cart.py", "total") in got
    assert not any(lk["name"] == "TAX" for lk in m["repos"][0]["links"]), "an import line is not a use"


def test_only_a_repos_work_is_on_the_map_and_only_it_counts_toward_the_cap(repo, tmp_path):
    loose = tmp_path / "loose.txt"                       # outside any checkout
    loose.write_text("x\n", encoding="utf-8")
    (repo / ".gitignore").write_text("notes/\n", encoding="utf-8")
    (repo / "notes").mkdir()
    (repo / "notes" / "status.md").write_text("an agent's own notes\n", encoding="utf-8")   # ignored in the checkout
    newest_first = [codemap.norm(str(loose)), codemap.norm(str(repo / "notes" / "status.md"))] + \
        _paths(repo, "shop/coupons.py", "shop/pricing.py", "shop/cart.py")
    m = codemap.build(newest_first, T0 + 100, max_files=2)
    rels = [f["rel"] for r in m["repos"] for f in r["files"]]
    assert sorted(rels) == ["shop/coupons.py", "shop/pricing.py"], "the loose and the ignored file took no slot"
    assert m["over"] == _paths(repo, "shop/cart.py")
    assert "outside" not in m and "notes/status.md" not in json.dumps(m)
    assert codemap.build([codemap.norm(str(loose))], T0 + 100)["repos"] == []


def test_ignored_paths_asks_git_once_for_all_of_them(repo):
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    paths = _paths(repo, "a.log", "shop/cart.py", "b.log")
    assert codemap.ignored_paths(codemap.norm(str(repo)), paths) == set(_paths(repo, "a.log", "b.log"))


def test_a_commit_map_is_that_commits_diff(repo):
    sha = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "shop" / "cart.py").write_text("changed after the commit\n", encoding="utf-8")
    m = codemap.build_commit([codemap.norm(str(repo))], sha)
    (r,) = m["repos"]
    assert [f["rel"] for f in r["files"]] == ["shop/cart.py"] and r["commit"] == sha
    assert r["files"][0]["n_add"] == 2 and r["files"][0]["n_del"] == 2
    texts = [row[2] for row in r["files"][0]["rows"] if row[0] == "l"]
    assert "    return with_tax(sum(lines))" in texts, "the file as the commit left it, not the working tree"
    assert codemap.build_commit([codemap.norm(str(repo))], "f" * 40)["repos"] == []


# ---------------------------------------------------------------------- the live action
def test_collect_maps_the_lanes_newest_session(repo, tmp_path, monkeypatch, capsys):
    reg = tmp_path / "panes"
    reg.mkdir()
    (reg / "a.json").write_text(json.dumps({"lane": "lane-a", "session_id": "old", "registered_at": "t1"}))
    (reg / "b.json").write_text(json.dumps({"lane": "lane-a", "session_id": "new", "registered_at": "t2"}))
    monkeypatch.setattr(collect, "sources", lambda: {"registry": str(reg), "gatherer": "http://127.0.0.1:9"})
    files = {p: {"edit": 1, "t": float(i)} for i, p in enumerate(_paths(repo, "shop/cart.py", "shop/pricing.py"))}
    asked = []
    monkeypatch.setattr(collect, "entity_of", lambda sid, g: asked.append(sid) or {"id": sid, "started": T0 + 100,
                                                                                    "files": files})
    req = {"action": "refresh", "args": {}, "data": {}, "lane": "lane-a", "context": {"running_lanes": ["lane-b"]}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", type("O", (), {"buffer": out})())
    assert collect.main() == 0
    got = json.loads(out.getvalue())
    st = got["data"]["state"]
    assert asked == ["new"] and st["lane"] == "lane-a" and st["lanes"] == ["lane-a", "lane-b"]
    assert {f["rel"] for f in st["repos"][0]["files"]} == {"shop/cart.py", "shop/pricing.py"}
    assert "generated" not in json.dumps(got["data"]), "no clock in the data: an unchanged map writes nothing"


def test_collect_says_plainly_when_a_lane_has_no_session(tmp_path, monkeypatch):
    monkeypatch.setattr(collect, "sources", lambda: {"registry": str(tmp_path), "gatherer": "http://127.0.0.1:9"})
    req = {"action": "show", "args": {"lane": "nobody"}, "data": {}, "lane": "lane-a", "context": {}}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(req)))
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", type("O", (), {"buffer": out})())
    collect.main()
    assert json.loads(out.getvalue())["error"]["code"] == "no_session"


LAYOUT_JS = """
const boxes = (L, lays) => L.pos.map((p, i) => ({ x0: p.x, y0: p.y, x1: p.x + COL_W, y1: p.y + HEAD_H + lays[i].height }));
const inside = (x, y, b) => x > b.x0 + 0.5 && x < b.x1 - 0.5 && y > b.y0 + 0.5 && y < b.y1 - 0.5;
function audit(repo, perRow) {
  const lays = repo.files.map(rowsLayout), L = layoutRepo(repo, lays, perRow), bs = boxes(L, lays);
  let crossings = 0, labelHits = 0;
  for (const p of L.paths) {
    for (let s = 0; s + 1 < p.pts.length; s++) {
      const [ax, ay] = p.pts[s], [bx, by] = p.pts[s + 1], n = Math.ceil(Math.hypot(bx - ax, by - ay) / 2);
      for (let k = 1; k < n; k++) {
        const x = ax + (bx - ax) * k / n, y = ay + (by - ay) * k / n;
        if (bs.some(b => inside(x, y, b))) { crossings++; break; }
      }
    }
    const [lx, ly] = p.label, lw = p.name.length * 6.5;      // monospace 10 px: about 6 px a character
    const lb = { x0: lx - 2, y0: ly - 10, x1: lx + lw + 2, y1: ly + 2 };
    if (bs.some(b => !(lb.x1 < b.x0 - 2 || lb.x0 > b.x1 + 2 || lb.y1 < b.y0 - 2 || lb.y0 > b.y1 + 2))) labelHits++;
  }
  const rows = new Set(L.pos.map(p => p.y)).size;
  // the closest two lines of different links come running side by side: vertical runs that overlap in y
  const vert = [];
  L.paths.forEach((p, k) => { for (let s = 0; s + 1 < p.pts.length; s++) { const [ax, ay] = p.pts[s], [bx, by] = p.pts[s + 1];
    if (Math.abs(ax - bx) < 0.01 && Math.abs(ay - by) > 1) vert.push({ k, x: ax, y0: Math.min(ay, by), y1: Math.max(ay, by) }); } });
  let closest = Infinity;
  for (const a of vert) for (const b of vert)
    if (a.k < b.k && a.y0 < b.y1 && b.y0 < a.y1) closest = Math.min(closest, Math.abs(a.x - b.x));
  return { crossings, labelHits, rows, paths: L.paths.length, w: L.w, h: L.h, closest,
           colors: L.paths.map(p => p.color), bodies: lays.map(l => l.height) };
}
"""


def _page_js(names):
    src = (CODEMAP / "index.html").read_text(encoding="utf-8")
    consts = "\n".join(line for line in src.splitlines() if line.startswith("const ") and "=" in line
                       and ("COL_W" in line or "ROW_GAP" in line or "LINK_COLORS" in line))
    fns = "\n".join(_js_function(src, n) for n in names)
    return consts + "\n" + fns + "\n" + LAYOUT_JS


def _js_function(src, name):
    start = src.index(f"function {name}(")
    depth, i = 0, src.index("{", start)
    while True:
        depth += {"{": 1, "}": -1}.get(src[i], 0)
        if depth == 0:
            return src[start:i + 1]
        i += 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_no_link_crosses_a_box_and_no_label_touches_one_at_any_row_width(repo):
    m = codemap.build(_paths(repo, "shop/coupons.py", "shop/pricing.py", "shop/cart.py"), T0 + 100)
    js = _page_js(["rowsLayout", "layoutRepo", "bestPerRow"]) + "\nconst repo = " + json.dumps(m["repos"][0]) + ";\n" \
        "console.log(JSON.stringify([1, 2, 3].map(n => audit(repo, n)).concat([bestPerRow(repo, 1372, 760)])));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    *audits, best = out
    for n, a in enumerate(audits, 1):
        assert a["paths"] == 2, a
        assert a["crossings"] == 0, f"{n} a row: a link runs through a box: {a}"
        assert a["labelHits"] == 0, f"{n} a row: a label touches a box: {a}"
    assert [a["rows"] for a in audits] == [3, 2, 1], "the files wrap into rows"
    assert best in (1, 2, 3)
    for a in audits:
        assert len(set(a["colors"])) == len(a["colors"]), f"each link its own color: {a['colors']}"
        assert a["closest"] >= 10, f"two links running side by side are {a['closest']} px apart"
    rels = [f["rel"] for f in m["repos"][0]["files"]]
    bodies = dict(zip(rels, audits[0]["bodies"], strict=False))
    assert bodies["shop/coupons.py"] == 5 * 3, "a 5-line file's body is its 5 lines, no empty box under them"


def test_both_ends_of_a_link_get_a_dot():
    src = (CODEMAP / "index.html").read_text(encoding="utf-8")
    assert "for (const q of [p.pts[0], p.pts[p.pts.length - 1]])" in src


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_frame_wraps_rows_when_that_draws_the_map_bigger():
    """Six tall files in a wide, tall frame: one row would be wide and short; the layout picks more rows."""
    files = [{"rel": f"f{i}.py", "rows": [["l", k, "x", False] for k in range(1, 120)], "binary": False}
             for i in range(6)]
    repo = {"files": files, "links": []}
    js = _page_js(["rowsLayout", "layoutRepo", "bestPerRow"]) + "\nconst repo = " + json.dumps(repo) + ";\n" \
        "console.log(JSON.stringify({wide: bestPerRow(repo, 1372, 2000), flat: bestPerRow(repo, 3000, 400)}));"
    out = json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, encoding="utf-8", check=True).stdout)
    assert out["wide"] < 6, out
    assert out["flat"] == 6, out


def test_the_frame_ships_no_machine_paths():
    assert not (CODEMAP / "source.json").exists(), "source.json is written into a lane folder, never the repo"
    manifest = json.loads((CODEMAP / "live.json").read_text(encoding="utf-8"))
    assert manifest["actions"]["refresh"]["every_s"] >= 60 and manifest["actions"]["refresh"]["args"] == []
