"""What a Chrome heap snapshot holds, by kind: counts and bytes only, never a string's contents.

    python scripts/heapsummary.py <file.heapsnapshot> [--top 25]
    python scripts/heapsummary.py <before.heapsnapshot> <after.heapsnapshot>   (what grew between them, by name)

For a tab found holding far more memory than its page should. A snapshot of his real tab carries his transcript, his
voice and likely his token, so it is a CREDENTIAL: this reads it in place, prints only counts, sizes and class or
native names, and never a string node's name (its contents). A name is printed only when it looks like a class name: no
slash, colon, question mark, equals sign or space run, so a URL, a query string or a token can't come out. It runs below
normal priority and keeps the node table as one numpy array.

Prints one JSON report: totals by node type, the kinds asked about (bitmaps, canvases, WebGL, images, audio, array
buffer backing stores), and the top names by self size.
"""
import argparse
import json
import os
import sys

KINDS = {   # a report key -> names that count toward it (exact, or prefix with a trailing *)
    "ImageBitmap": ["ImageBitmap"],
    "HTMLCanvasElement": ["HTMLCanvasElement"],
    "OffscreenCanvas": ["OffscreenCanvas"],
    "Canvas2D": ["CanvasRenderingContext2D", "OffscreenCanvasRenderingContext2D"],
    "WebGL": ["WebGL*"],
    "HTMLImageElement": ["HTMLImageElement", "Image"],
    "AudioBuffer": ["AudioBuffer", "AudioContext", "AudioBufferSourceNode"],
    "ArrayBuffer backing": ["system / JSArrayBufferData", "JSArrayBufferData"],
    "three.js": ["Texture", "DataTexture", "CanvasTexture", "WebGLRenderer", "BufferGeometry", "BufferAttribute",
                 "WebGLRenderTarget"],
    "Detached DOM": ["Detached *"],
}
SAFE_TYPES = {"hidden", "array", "object", "closure", "native", "synthetic", "object shape", "code"}
# 🔴 ONLY NAMES ON THESE LISTS ARE EVER PRINTED (the reviewer's fail on 602527e: a character filter let a token-shaped
# property, closure or native name through). Anything else prints as [other], an edge as [property].
ALLOWED = set("""
Window HTMLDocument Document DocumentFragment Text Comment Attr CSSStyleDeclaration CSSStyleSheet DOMTokenList NodeList
HTMLCollection DOMRect Event CustomEvent MessageEvent EventTarget AbortController AbortSignal MutationObserver
ResizeObserver IntersectionObserver PerformanceObserver WebSocket Worker MessagePort MessageChannel BroadcastChannel
HTMLElement HTMLDivElement HTMLSpanElement HTMLCanvasElement HTMLImageElement HTMLIFrameElement HTMLScriptElement
HTMLStyleElement HTMLLinkElement HTMLButtonElement HTMLInputElement HTMLSelectElement HTMLOptionElement HTMLLabelElement
HTMLBodyElement HTMLHeadElement HTMLHtmlElement HTMLAnchorElement HTMLParagraphElement HTMLPreElement HTMLUListElement
HTMLLIElement HTMLTableElement HTMLTableRowElement HTMLTableCellElement HTMLAudioElement HTMLVideoElement
HTMLTemplateElement HTMLDetailsElement HTMLTextAreaElement HTMLHeadingElement HTMLBRElement HTMLHRElement
SVGSVGElement SVGGElement SVGPathElement SVGRectElement SVGTextElement SVGTSpanElement SVGLineElement SVGCircleElement
SVGPolygonElement SVGDefsElement SVGMarkerElement SVGForeignObjectElement SVGStyleElement SVGTitleElement
ImageBitmap ImageData OffscreenCanvas CanvasRenderingContext2D OffscreenCanvasRenderingContext2D CanvasGradient
CanvasPattern Path2D TextMetrics Image Blob File URL FontFace
WebGLRenderingContext WebGL2RenderingContext WebGLTexture WebGLBuffer WebGLProgram WebGLShader WebGLFramebuffer
WebGLRenderbuffer WebGLVertexArrayObject WebGLUniformLocation WebGLActiveInfo WebGLQuery WebGLSampler WebGLSync
AudioContext AudioBuffer AudioBufferSourceNode AnalyserNode GainNode AudioWorkletNode MediaStream MediaStreamTrack
MediaStreamAudioSourceNode
Object Array Map Set WeakMap WeakSet WeakRef Function Promise Error Date RegExp Symbol ArrayBuffer SharedArrayBuffer
DataView Uint8Array Uint8ClampedArray Int8Array Uint16Array Int16Array Uint32Array Int32Array Float32Array Float64Array
BigInt64Array BigUint64Array
Texture DataTexture CanvasTexture WebGLRenderer BufferGeometry BufferAttribute WebGLRenderTarget Mesh Scene Material
MeshBasicMaterial PlaneGeometry Group OrthographicCamera PerspectiveCamera Object3D
""".split()) | {
    "(object elements)", "(object properties)", "(GC roots)", "(system)", "(array)", "(closure)", "(compiled code)",
    "(concatenated string)", "(sliced string)", "(string)", "(number)", "(code)", "(Internalized strings)",
    "(Strong roots)", "(Handle scope)", "(Global handles)", "(Bootstrapper)", "(Builtins)", "(Stack roots)",
} | {f"system / {x}" for x in """
ExternalStringData InstructionStream TrustedByteArray JSArrayBufferData Map BytecodeArray DescriptorArray
FunctionTemplateInfo PropertyArray WeakArrayList FeedbackVector ScopeInfo Context NativeContext SharedFunctionInfo
FixedArray WeakFixedArray AllocationSite PropertyCell Code ObjectTemplateInfo AccessorInfo AccessorPair ArrayList
Foreign FeedbackCell FeedbackMetadata ClosureFeedbackCellArray EnumCache TransitionArray PrototypeInfo Oddball
""".split()}
ALLOWED_EDGES = set("""
context table source children properties elements prototype constructor native_context shared map __proto__ parent
image texture map_ material geometry renderer canvas data buffer __tniStep __advance __tni __tniWorld __voiceTunnel
diag document defaultView frames
""".split())


def safe_name(name: str) -> str | None:
    """The name if it is on the allowlist (a DOM, V8, WebGL, audio or three.js class, or one of V8's own); None for
    anything else, so no name that could carry content, a URL or a token is ever printed."""
    if name in ALLOWED:
        return name
    if name.startswith("Detached ") and name[9:] in ALLOWED:
        return name
    return None


def kind_of(name: str) -> str | None:
    for kind, pats in KINDS.items():
        for p in pats:
            if (p.endswith("*") and name.startswith(p[:-1])) or name == p:
                return kind
    return None


def _array_after(text: str, key: str):
    """The flat integer array that follows `"key":[` in the snapshot text, as numpy."""
    import numpy as np
    i = text.index(f'"{key}":[') + len(key) + 4
    j = text.index("]", i)
    return np.array(text[i:j].split(","), dtype=np.int64) if j > i else np.zeros(0, dtype=np.int64)


def _strings(text: str) -> list[str]:
    i = text.rindex('"strings":[') + len('"strings":')
    return json.loads(text[i:text.rindex("]") + 1])


def summarize(path: str, top: int = 25) -> dict:
    by_type, by_name, kinds, total, count = _tally(path)
    mb = lambda b: round(b / 2**20, 1)   # noqa: E731
    return {
        "file_mb": mb(os.path.getsize(path)), "nodes": count, "self_size_total_mb": mb(total),
        "by_type": {k: {"count": c, "mb": mb(b)} for k, (c, b) in sorted(by_type.items(), key=lambda kv: -kv[1][1])},
        "kinds": {k: {"count": v["count"], "mb": mb(v["bytes"])} for k, v in kinds.items()},
        "top_names": [{"type": tn, "name": name, "count": c, "mb": mb(b)}
                      for (tn, name), (c, b) in sorted(by_name.items(), key=lambda kv: -kv[1][1])[:top]],
    }


def diff(before: str, after: str, top: int = 25) -> dict:
    """WHAT GREW BETWEEN TWO SNAPSHOTS, BY NAME (a soak's start and end; Lyra's perf check 2): per safe name, the change
    in count and bytes, the biggest growth first, then what shrank most. Names off the allowlist pool as [other], so this
    prints nothing the summary wouldn't. Counts and sizes only."""
    _, a, ka, ta, na = _tally(before)
    _, b, kb, tb, nb = _tally(after)
    rows = []
    for key in set(a) | set(b):
        (ca, ba), (cb, bb) = a.get(key, (0, 0)), b.get(key, (0, 0))
        if (ca, ba) != (cb, bb):
            rows.append({"type": key[0], "name": key[1], "count": cb - ca, "bytes": bb - ba, "count_after": cb})
    grew = sorted((r for r in rows if r["bytes"] > 0 or r["count"] > 0), key=lambda r: (-r["bytes"], -r["count"]))
    shrank = sorted((r for r in rows if r["bytes"] < 0 and r["count"] <= 0), key=lambda r: r["bytes"])
    kinds = {k: {"count": kb[k]["count"] - ka[k]["count"], "bytes": kb[k]["bytes"] - ka[k]["bytes"]}
             for k in KINDS if (kb[k]["count"], kb[k]["bytes"]) != (ka[k]["count"], ka[k]["bytes"])}
    return {"nodes": nb - na, "self_size_bytes": tb - ta, "kinds": kinds, "grew": grew[:top], "shrank": shrank[:top]}


def _tally(path: str) -> tuple:
    """(by_type, by_name, kinds, total self size, node count) of one snapshot; by_name keys are (type, safe name)."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta = json.loads(text[text.index('{"meta":') + 8:text.index(',"node_count"')])
    fields, types = meta["node_fields"], meta["node_types"][0]
    nodes = _array_after(text, "nodes")
    strings = _strings(text)
    del text
    n = len(fields)
    t, nm, size = nodes[fields.index("type")::n], nodes[fields.index("name")::n], nodes[fields.index("self_size")::n]
    by_type: dict = {}
    by_name: dict = {}
    kinds: dict = {k: {"count": 0, "bytes": 0} for k in KINDS}
    for ti, ni, si in zip(t.tolist(), nm.tolist(), size.tolist(), strict=False):
        tname = types[ti]
        bt = by_type.setdefault(tname, [0, 0])
        bt[0] += 1
        bt[1] += si
        if tname not in SAFE_TYPES:
            continue
        raw = strings[ni]
        name = safe_name(raw) or "[other]"          # counted, never named, when off the allowlist
        b = by_name.setdefault((tname, name), [0, 0])
        b[0] += 1
        b[1] += si
        k = kind_of(raw)                            # matched in memory, against the fixed kinds; the raw name never prints
        if k:
            kinds[k]["count"] += 1
            kinds[k]["bytes"] += si
    return by_type, {k: tuple(v) for k, v in by_name.items()}, kinds, int(size.sum()), int(len(t))


FRAME_OF = (("/tni/", "colony"), ("/canvas", "canvas"), ("/ui", "ui"))   # matched INSIDE a window's name, never shown


def frame_label(name: str) -> str | None:
    """A window node's frame, by its URL path, as a label; the URL itself is never returned."""
    if not name.startswith("Window"):
        return None
    for part, label in FRAME_OF:
        if part in name:
            return label
    return "shell" if "/" in name else "window"


def owners(path: str, targets: tuple = ("CanvasRenderingContext2D", "ImageBitmap", "OffscreenCanvas",
                                        "HTMLCanvasElement"), hops: int = 4, max_seen: int = 20000) -> dict:
    """For each node named in `targets`: the frame whose window retains it (walking retainers, weak edges skipped),
    and the first `hops` steps of that path as safe class and property names, counted. Counts only."""
    import collections
    from collections import deque

    import numpy as np
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta = json.loads(text[text.index('{"meta":') + 8:text.index(',"node_count"')])
    nf, ef = len(meta["node_fields"]), len(meta["edge_fields"])
    etypes = meta["edge_types"][0]
    nodes, edges = _array_after(text, "nodes"), _array_after(text, "edges")
    strings = _strings(text)
    del text
    n = len(nodes) // nf
    name = nodes[meta["node_fields"].index("name")::nf]
    ec = nodes[meta["node_fields"].index("edge_count")::nf]
    src = np.repeat(np.arange(n), ec)
    etype, ename, dst = edges[0::ef], edges[1::ef], edges[2::ef] // nf
    keep = etype != etypes.index("weak")
    src, etype, ename, dst = src[keep], etype[keep], ename[keep], dst[keep]
    order = np.argsort(dst, kind="stable")
    rsrc, rtype, rname, rdst = src[order], etype[order], ename[order], dst[order]
    start = np.searchsorted(rdst, np.arange(n + 1))
    named = {"element", "hidden"}
    frame_cache: dict = {}
    # each window's frame by its marker global (MARKERS), so the nearest window names its frame even when every
    # window's name carries the same origin; a window without a marker falls back to frame_label
    first = np.concatenate(([0], np.cumsum(ec)))
    prop = etypes.index("property")
    for v in np.flatnonzero(np.array([strings[x].startswith("Window") for x in name.tolist()])).tolist():
        for i in range(int(first[v]), int(first[v + 1])):
            if edges[i * ef] == prop and strings[edges[i * ef + 1]] in MARKERS:
                frame_cache[v] = MARKERS[strings[edges[i * ef + 1]]]
                break

    def edge_label(i: int) -> str:
        if etypes[rtype[i]] in named:
            return f"[{etypes[rtype[i]]}]"
        label = strings[rname[i]]
        return label if label in ALLOWED_EDGES else "[property]"

    def walk(t: int):
        seen: dict = {t: None}                       # node -> (the node one step nearer the target, the edge to it)
        q = deque([t])
        while q and len(seen) < max_seen:
            v = q.popleft()
            lab = frame_cache.get(v)
            if lab is None:
                lab = frame_label(strings[name[v]])
                frame_cache[v] = lab or ""
            if lab:
                steps, u = [], v                     # from the frame's window toward the target, one edge a step
                while seen[u] is not None:
                    w, i = seen[u]
                    steps.append(f".{edge_label(i)} -> {safe_name(strings[name[w]]) or '[other]'}")
                    u = w
                return lab, tuple(steps)[:hops]
            for i in range(start[v], start[v + 1]):
                w = int(rsrc[i])
                if w not in seen:
                    seen[w] = (v, i)
                    q.append(w)
        return "unreached", ()

    by_owner: dict = collections.Counter()
    paths: dict = collections.Counter()
    for t in range(n):
        nm = strings[name[t]]
        if nm not in targets:
            continue
        lab, steps = walk(t)
        by_owner[(nm, lab)] += 1
        paths[(nm, lab, " / ".join(steps))] += 1
    return {"owners": [{"kind": k, "frame": f, "count": c} for (k, f), c in by_owner.most_common()],
            "paths": [{"kind": k, "frame": f, "path_from_frame": p, "count": c}
                      for (k, f, p), c in paths.most_common(12)]}


# Each frame's window holds its own page's globals; these fixed markers say which frame a window is, matched in memory,
# never printed: a window's name carries only the origin, so every frame looked alike by name.
MARKERS = {"__tni": "colony", "CB_CANVAS_UP": "canvas", "__voiceTunnel": "ui", "cbShell": "shell"}
FRAME_KINDS = ("CanvasRenderingContext2D", "ImageBitmap", "HTMLCanvasElement", "OffscreenCanvas", "HTMLImageElement",
               "SVGSVGElement", "HTMLIFrameElement", "WebGLTexture", "WebGLBuffer", "HTMLDivElement", "Text")


def frames(path: str) -> dict:
    """What each frame alone holds: walking forward from its window (weak edges skipped, never into another window),
    the nodes only that frame reaches, their own size, and the native-backed kinds among them. A node reached from two
    frames is counted as shared. Labels and kinds are fixed lists; no name from the snapshot is printed."""
    import collections
    from collections import deque

    import numpy as np
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    meta = json.loads(text[text.index('{"meta":') + 8:text.index(',"node_count"')])
    fields = meta["node_fields"]
    nf, ef = len(fields), len(meta["edge_fields"])
    etypes = meta["edge_types"][0]
    nodes, edges = _array_after(text, "nodes"), _array_after(text, "edges")
    strings = _strings(text)
    del text
    n = len(nodes) // nf
    name = nodes[fields.index("name")::nf].tolist()
    size = nodes[fields.index("self_size")::nf].tolist()
    ec = nodes[fields.index("edge_count")::nf]
    first = np.concatenate(([0], np.cumsum(ec))).tolist()
    etype, ename, dst = edges[0::ef].tolist(), edges[1::ef].tolist(), (edges[2::ef] // nf).tolist()
    weak, prop = etypes.index("weak"), etypes.index("property")
    is_window = [strings[name[v]].startswith("Window") for v in range(n)]
    label_of: dict = {}
    for v in range(n):
        if not is_window[v]:
            continue
        for i in range(first[v], first[v + 1]):
            if etype[i] == prop and strings[ename[i]] in MARKERS:
                label_of[v] = MARKERS[strings[ename[i]]]
                break
    owner: dict = {}
    for lab in sorted(set(label_of.values())):
        q = deque(v for v, lb in label_of.items() if lb == lab)
        seen = set(q)
        while q:
            v = q.popleft()
            prev = owner.get(v)
            owner[v] = lab if prev in (None, lab) else "shared"
            for i in range(first[v], first[v + 1]):
                w = dst[i]
                if etype[i] == weak or w in seen or (is_window[w] and label_of.get(w) != lab):
                    continue
                seen.add(w)
                q.append(w)
    out: dict = {}
    for v, lab in owner.items():
        o = out.setdefault(lab, {"nodes": 0, "self_bytes": 0, "kinds": collections.Counter()})
        o["nodes"] += 1
        o["self_bytes"] += size[v]
        nm = strings[name[v]]
        if nm in FRAME_KINDS:
            o["kinds"][nm] += 1
    return {"windows_marked": len(label_of), "frames": {
        lab: {"nodes": o["nodes"], "self_mb": round(o["self_bytes"] / 2**20, 1), "kinds": dict(o["kinds"])}
        for lab, o in sorted(out.items())}, "unreached_nodes": n - len(owner)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot")
    ap.add_argument("later", nargs="?", default=None, help="a second snapshot: print what grew from the first to it")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--owners", action="store_true", help="which frame retains each canvas context and bitmap")
    ap.add_argument("--frames", action="store_true", help="what each frame (colony, canvas, ui, shell) alone holds")
    a = ap.parse_args()
    try:
        import psutil
        psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
    except Exception:  # noqa: BLE001 — a priority it can't set is not a reason to stop
        pass
    result = (diff(a.snapshot, a.later, a.top) if a.later else frames(a.snapshot) if a.frames
              else owners(a.snapshot) if a.owners else summarize(a.snapshot, a.top))
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
