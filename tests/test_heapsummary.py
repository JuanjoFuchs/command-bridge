"""heapsummary.py reads a heap snapshot and prints counts, sizes and class names only, never contents.

A snapshot of his real tab carries his transcript and likely his token. Run on a small made-up snapshot in the Chrome
format, holding the kinds of names that must never come out.
"""
import json
import pathlib
import subprocess
import sys

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "heapsummary.py"
SECRET = "his words and the token abc123secret"
URL = "http://127.0.0.1:8765/?token=abc123secret"
TYPES = ["hidden", "array", "string", "object", "code", "closure", "regexp", "number", "native", "synthetic",
         "concatenated string", "sliced string", "symbol", "bigint", "object shape"]


def _snapshot(tmp_path):
    strings = ["", "ImageBitmap", SECRET, "HTMLCanvasElement", "system / JSArrayBufferData", f"Window / {URL}",
               "WebGLTexture", "Texture", "Detached HTMLDivElement", "some prose with spaces in it"]
    # type, name, id, self_size, edge_count, detachedness
    rows = [
        (8, 1, 1, 400, 0, 0),          # native ImageBitmap
        (8, 1, 3, 600, 0, 0),          # native ImageBitmap
        (2, 2, 5, 70, 0, 0),           # string: his words
        (3, 3, 7, 200, 0, 0),          # object HTMLCanvasElement
        (8, 4, 9, 5_000_000, 0, 0),    # native ArrayBuffer backing
        (3, 5, 11, 50, 0, 0),          # object Window / URL with token
        (8, 6, 13, 300, 0, 0),         # native WebGLTexture
        (3, 7, 15, 80, 0, 0),          # object Texture (three.js)
        (8, 8, 17, 90, 0, 0),          # native Detached div
        (3, 9, 19, 10, 0, 0),          # object with prose for a name
    ]
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 0},
            "nodes": [v for r in rows for v in r], "edges": [], "strings": strings}
    p = tmp_path / "made-up.heapsnapshot"
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    return p


def _run(path, *extra):
    out = subprocess.run([sys.executable, str(SCRIPT), str(path), *extra], capture_output=True, text=True, check=True)
    return out.stdout


def _owned(tmp_path):
    """A colony window retains a sheet cache holding two 2D contexts; a canvas window retains one bitmap."""
    strings = ["", f"Window / {URL.replace('8765/', '8765/tni/')}", "sheets", "SheetCache", "CanvasRenderingContext2D",
               "Window / http://127.0.0.1:8765/canvas?token=abc123secret", "ImageBitmap", "art", SECRET]
    #       type name id size edges detached
    rows = [(3, 1, 1, 10, 1, 0),   # 0 colony window -> sheets
            (3, 3, 3, 10, 2, 0),   # 1 SheetCache -> 2 contexts
            (8, 4, 5, 10, 0, 0),   # 2 context
            (8, 4, 7, 10, 0, 0),   # 3 context
            (3, 5, 9, 10, 1, 0),   # 4 canvas window -> art
            (8, 6, 11, 10, 0, 0),  # 5 bitmap
            (2, 8, 13, 10, 0, 0)]  # 6 his words, unreferenced
    nf = 6
    edges = [2, 2, 1 * nf,         # property "sheets" -> SheetCache
             1, 0, 2 * nf,         # element -> context
             1, 1, 3 * nf,         # element -> context
             2, 7, 5 * nf]         # property "art" -> bitmap
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element", "property", "internal", "hidden", "shortcut",
                                                  "weak"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 4},
            "nodes": [v for r in rows for v in r], "edges": edges, "strings": strings}
    p = tmp_path / "owned.heapsnapshot"
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    return p


TOKENISH = "q7Xk2PmZ9vR4tL8wN3bY6cH1"    # made up, token-shaped


def test_a_token_shaped_property_closure_or_native_name_never_prints(tmp_path):
    """The reviewer's case: such a name passes any character filter, so only names on the allowlist print."""
    strings = ["", "Window / http://127.0.0.1:8799/ui", "Object", "CanvasRenderingContext2D", TOKENISH, "ctx"]
    rows = [(8, 1, 1, 100, 1, 0),      # 0 window
            (3, 2, 3, 50, 1, 0),       # 1 holder, reached by a property named like a token
            (8, 3, 5, 4000, 0, 0),     # 2 the canvas context
            (5, 4, 7, 60, 0, 0),       # 3 a closure named like a token
            (8, 4, 9, 80, 0, 0)]       # 4 a native named like a token
    nf = 6
    edges = [2, 4, 1 * nf, 2, 5, 2 * nf]
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element", "property", "internal", "hidden", "shortcut",
                                                  "weak"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 2},
            "nodes": [v for r in rows for v in r], "edges": edges, "strings": strings}
    p = tmp_path / "tokenish.heapsnapshot"
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    summary, owned = _run(p), _run(p, "--owners")
    assert TOKENISH not in summary and TOKENISH not in owned
    assert '"[other]"' in summary, "the token-named closure and native are counted, unnamed"
    assert ".[property] -> Object" in owned and "ctx" not in owned


def test_frames_split_what_each_window_alone_holds_by_its_marker(tmp_path):
    """Two windows named by the same origin: the colony one has __tni, the canvas one CB_CANVAS_UP. Each alone holds a
    2D context; both reach one shared object; a window never walks into another."""
    origin = "Window / http://127.0.0.1:8765?token=abc123secret"
    strings = ["", origin, "__tni", "CB_CANVAS_UP", "CanvasRenderingContext2D", "Object", "shared", "x", TOKENISH]
    #       type name id size edges detached
    rows = [(3, 1, 1, 10, 3, 0),   # 0 colony window: __tni -> 2, x -> 4, a link to the other window (not followed)
            (3, 1, 3, 10, 2, 0),   # 1 canvas window: CB_CANVAS_UP -> 3, x -> 4
            (8, 4, 5, 7, 0, 0),    # 2 colony's context
            (8, 4, 7, 9, 0, 0),    # 3 canvas's context
            (3, 5, 9, 100, 0, 0),  # 4 shared object
            (5, 8, 11, 60, 0, 0)]  # 5 a token-named closure nobody reaches
    nf = 6
    edges = [2, 2, 2 * nf, 2, 7, 4 * nf, 2, 7, 1 * nf,
             2, 3, 3 * nf, 2, 7, 4 * nf]
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element", "property", "internal", "hidden", "shortcut",
                                                  "weak"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 5},
            "nodes": [v for r in rows for v in r], "edges": edges, "strings": strings}
    p = tmp_path / "frames.heapsnapshot"
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    out = _run(p, "--frames")
    r = json.loads(out)
    assert r["windows_marked"] == 2
    f = r["frames"]
    assert f["colony"]["kinds"] == {"CanvasRenderingContext2D": 1} and f["canvas"]["kinds"] == {"CanvasRenderingContext2D": 1}
    assert f["shared"]["nodes"] == 1 and f["shared"]["self_mb"] == 0.0
    assert f["colony"]["nodes"] == 2 and f["canvas"]["nodes"] == 2, "each window and its own context; never the other"
    assert r["unreached_nodes"] == 1
    for bad in ("abc123secret", TOKENISH, "8765", "http", "__tni", "CB_CANVAS_UP"):
        assert bad not in out, bad


def test_owners_name_each_frame_by_its_marker_when_windows_share_an_origin(tmp_path):
    """The canvas-frames answer rests on this: two windows of one origin, the colony one with __tni and the canvas
    one with CB_CANVAS_UP, a 2D context under each; --owners must name both frames, not one label for both."""
    origin = "Window / http://127.0.0.1:8765"
    strings = ["", origin, "__tni", "CB_CANVAS_UP", "CanvasRenderingContext2D", "ctx"]
    rows = [(3, 1, 1, 10, 3, 0),   # 0 colony window: __tni -> 4 (marker target), ctx -> 2, ctx -> 5
            (3, 1, 3, 10, 2, 0),   # 1 canvas window: CB_CANVAS_UP -> 4, ctx -> 3
            (8, 4, 5, 7, 0, 0),    # 2 colony's context
            (8, 4, 7, 9, 0, 0),    # 3 canvas's context
            (3, 0, 9, 1, 0, 0),    # 4 a value the markers point at
            (8, 4, 11, 7, 0, 0)]   # 5 colony's second context (two against one: a swap of labels shows)
    nf = 6
    edges = [2, 2, 4 * nf, 2, 5, 2 * nf, 2, 5, 5 * nf,
             2, 3, 4 * nf, 2, 5, 3 * nf]
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element", "property", "internal", "hidden", "shortcut",
                                                  "weak"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 5},
            "nodes": [v for r in rows for v in r], "edges": edges, "strings": strings}
    p = tmp_path / "markers.heapsnapshot"
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    out = _run(p, "--owners")
    got = {(o["kind"], o["frame"]): o["count"] for o in json.loads(out)["owners"]}
    assert got == {("CanvasRenderingContext2D", "colony"): 2, ("CanvasRenderingContext2D", "canvas"): 1}
    assert "__tni" not in out and "CB_CANVAS_UP" not in out


def test_owners_name_the_frame_and_the_path_never_the_url(tmp_path):
    out = _run(_owned(tmp_path), "--owners")
    r = json.loads(out)
    got = {(o["kind"], o["frame"]): o["count"] for o in r["owners"]}
    assert got == {("CanvasRenderingContext2D", "colony"): 2, ("ImageBitmap", "canvas"): 1}
    paths = {p["kind"]: p["path_from_frame"] for p in r["paths"]}
    # neither "sheets" nor "SheetCache" is on the allowlist: the path keeps its shape and loses the names
    assert paths["CanvasRenderingContext2D"] == ".[property] -> [other] / .[element] -> CanvasRenderingContext2D"
    for bad in ("abc123secret", "his words", "token", "8765", "http"):
        assert bad not in out, bad


def test_it_counts_the_kinds_asked_about(tmp_path):
    r = json.loads(_run(_snapshot(tmp_path)))
    k = r["kinds"]
    assert k["ImageBitmap"]["count"] == 2 and k["HTMLCanvasElement"]["count"] == 1
    assert k["ArrayBuffer backing"]["count"] == 1 and k["ArrayBuffer backing"]["mb"] == 4.8
    assert k["WebGL"]["count"] == 1 and k["three.js"]["count"] == 1 and k["Detached DOM"]["count"] == 1
    assert r["nodes"] == 10 and r["by_type"]["string"]["count"] == 1


def test_no_content_url_or_token_ever_comes_out(tmp_path):
    out = _run(_snapshot(tmp_path))
    for bad in ("abc123secret", "his words", "token", "8765", "http", "prose"):
        assert bad not in out, bad


# ---- what grew between two snapshots (a soak's start and end)

def _snap_of(tmp_path, file, rows):
    """A made-up snapshot from (type index, name, self_size) rows, over the strings below."""
    strings = ["", "CanvasRenderingContext2D", "HTMLCanvasElement", "Map", SECRET, f"Window / {URL}", "Float32Array"]
    flat = []
    for i, (t, name, size) in enumerate(rows):
        flat += [t, strings.index(name), 2 * i + 1, size, 0, 0]
    snap = {"snapshot": {"meta": {"node_fields": ["type", "name", "id", "self_size", "edge_count", "detachedness"],
                                  "node_types": [TYPES, "string", "number", "number", "number", "number"],
                                  "edge_fields": ["type", "name_or_index", "to_node"],
                                  "edge_types": [["context", "element"], "string_or_number", "node"]},
                         "node_count": len(rows), "edge_count": 0},
            "nodes": flat, "edges": [], "strings": strings}
    p = tmp_path / file
    p.write_text(json.dumps(snap, separators=(",", ":")), encoding="utf-8")
    return p


def test_the_diff_names_what_grew_biggest_first_and_what_shrank(tmp_path):
    before = _snap_of(tmp_path, "a.heapsnapshot", [(8, "CanvasRenderingContext2D", 100), (3, "Map", 5000),
                                                   (3, "Float32Array", 800)])
    after = _snap_of(tmp_path, "b.heapsnapshot", [(8, "CanvasRenderingContext2D", 100)] * 4
                     + [(3, "HTMLCanvasElement", 60)] * 3 + [(3, "Map", 1000), (3, "Float32Array", 800)])
    r = json.loads(_run(before, after))
    grew = [(g["type"], g["name"], g["count"], g["bytes"]) for g in r["grew"]]
    assert grew == [("native", "CanvasRenderingContext2D", 3, 300), ("object", "HTMLCanvasElement", 3, 180)]
    assert [(s["name"], s["bytes"]) for s in r["shrank"]] == [("Map", -4000)]
    assert r["kinds"]["Canvas2D"] == {"count": 3, "bytes": 300} and "ImageBitmap" not in r["kinds"]
    assert r["nodes"] == 6 and r["self_size_bytes"] == 300 + 180 - 4000


def test_the_biggest_growth_in_bytes_comes_first_even_with_fewer_objects(tmp_path):
    before = _snap_of(tmp_path, "a.heapsnapshot", [(3, "Map", 10)])
    after = _snap_of(tmp_path, "b.heapsnapshot", [(3, "Map", 10)] + [(3, "HTMLCanvasElement", 60)] * 5
                     + [(3, "Float32Array", 4_000_000)])
    r = json.loads(_run(before, after))
    assert [g["name"] for g in r["grew"]] == ["Float32Array", "HTMLCanvasElement"]


def test_the_diff_never_names_what_the_summary_would_not(tmp_path):
    before = _snap_of(tmp_path, "a.heapsnapshot", [(3, "Map", 10)])
    after = _snap_of(tmp_path, "b.heapsnapshot", [(3, "Map", 10), (3, SECRET, 70), (3, f"Window / {URL}", 50),
                                                  (2, SECRET, 900)])
    out = _run(before, after)
    for bad in ("abc123secret", "his words", "token", "8765", "http"):
        assert bad not in out, bad
    r = json.loads(out)
    assert [(g["type"], g["name"], g["count"]) for g in r["grew"]] == [("object", "[other]", 2)]
