"""mizar L1 (vela 11-18 12:43, 12:51): html, svg and markdown frames went into the canvas page through innerHTML as
written, so an `onerror` on an <img>, a `javascript:` link or a `data:` URL ran in the page's own origin, the one whose
URL carries the token. "Frame scripts don't run" was only half true. The page now parses a frame in an inert
<template>, strips what can run, and only then puts it on the page.

The sanitizer runs under node against stand-in elements (no browser); a real-page test with a live onerror is in
test_frame_sanitize_page (browser, needs the slot)."""
from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from command_bridge.canvas import server as canvas

PAGE = canvas.render()
_NODE = shutil.which("node")


def _block(src: str, head: str) -> str:
    start = src.index(head)
    depth, i = 0, src.index("{", start)
    while True:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _run(elements: str) -> dict:
    js = """
function El(tag, attrs) {
  const el = { tagName: tag.toUpperCase(), localName: tag.toLowerCase(), attrs: Object.assign({}, attrs), removed: false };
  el.getAttribute = k => (k in el.attrs ? el.attrs[k] : null);
  el.setAttribute = (k, v) => { el.attrs[k] = String(v); };
  el.removeAttribute = k => { delete el.attrs[k]; };
  el.remove = () => { el.removed = true; };
  Object.defineProperty(el, 'attributes', { get: () => Object.keys(el.attrs).map(name => ({ name, value: el.attrs[name] })) });
  return el;
}
const els = """ + elements + """;
const root = { querySelectorAll: () => els };
""" + PAGE[PAGE.index("const FRAME_DROP"):PAGE.index("function sanitizeFrame(")] + _block(PAGE, "function sanitizeFrame(") + """
sanitizeFrame(root);
console.log(JSON.stringify(els.map(e => ({ tag: e.localName, attrs: e.attrs, removed: e.removed }))));
"""
    out = subprocess.run([_NODE, "-e", js], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20).stdout
    return json.loads(out)


@pytest.mark.skipif(_NODE is None, reason="node not on PATH")
def test_what_can_run_is_stripped_and_the_rest_kept():
    got = _run("""[
      El('img', { src: 'x', onerror: 'fetch("/steal?"+location.search)', alt: 'a', class: 'pic' }),
      El('a', { href: 'javascript:alert(1)', class: 'l' }),
      El('a', { href: ' JaVa\\tScRiPt:alert(1)' }),
      El('a', { href: 'data:text/html,<script>alert(1)</script>' }),
      El('a', { href: 'https://example.com/x', target: '_blank' }),
      El('a', { href: '#tasks' }),
      El('img', { src: 'data:image/png;base64,AAAA' }),
      El('form', { action: 'javascript:alert(1)' }),
      El('button', { formaction: 'vbscript:x', onclick: 'x()', 'data-cb-action': 'move' }),
      El('svg', { onload: 'alert(1)', viewBox: '0 0 1 1' }),
      El('use', { 'xlink:href': 'javascript:alert(1)' }),
      El('set', { attributeName: 'href', to: 'javascript:alert(1)' }),
      El('animate', { attributeName: 'opacity', values: '0;1' }),
      El('script', { src: '/x.js' }),
      El('object', { data: '/x' }), El('embed', { src: '/x' }), El('base', { href: 'https://evil/' }),
      El('meta', { 'http-equiv': 'refresh', content: '0;url=javascript:alert(1)' }),
      El('iframe', { srcdoc: '<p>map</p>', sandbox: 'allow-scripts allow-same-origin', style: 'width:10px' }),
      El('iframe', { src: 'javascript:alert(1)' }),
      El('div', { style: 'color:red', title: 'onerror=x', 'data-x': '1' }),
    ]""")
    by = [(g["tag"], g["attrs"], g["removed"]) for g in got]
    assert by[0] == ("img", {"src": "x", "alt": "a", "class": "pic"}, False)        # the handler goes, the image stays
    assert by[1] == ("a", {"class": "l"}, False) and by[2] == ("a", {}, False)      # javascript:, however written
    assert by[3] == ("a", {}, False)                                                # a data: page
    assert by[4][1] == {"href": "https://example.com/x", "target": "_blank"} and by[5][1] == {"href": "#tasks"}
    assert by[6][1] == {"src": "data:image/png;base64,AAAA"}                        # an inline picture is fine
    assert by[7][1] == {} and by[8][1] == {"data-cb-action": "move"}                 # an app button keeps its name
    assert by[9][1] == {"viewBox": "0 0 1 1"} and by[10][1] == {}
    assert by[11][2] is True and by[12][2] is False                                 # <set href=javascript:> goes
    assert all(b[2] for b in by[13:18]), by[13:18]                                  # script/object/embed/base/meta
    # a map's iframe keeps running its own scripts, but in an opaque origin: never the page's token or cookies
    assert by[18] == ("iframe", {"srcdoc": "<p>map</p>", "sandbox": "allow-scripts allow-popups",
                                 "style": "width:10px"}, False), by[18]
    assert by[19][1] == {"sandbox": "allow-scripts allow-popups"}
    assert by[20][1] == {"style": "color:red", "title": "onerror=x", "data-x": "1"}  # values aren't attributes


def test_every_frame_kind_written_as_html_goes_through_the_sanitizer():
    js = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", PAGE, re.S))
    paint = _block(js, "async function paint(")
    assert "body.innerHTML = msg.content" not in paint
    assert "marked.parse(msg.content) +" not in paint                  # markdown's raw HTML too
    assert paint.count("frameFragment(") >= 2, "html/svg/ink and markdown"
    frag = _block(js, "function frameFragment(")
    assert 'createElement("template")' in frag and "sanitizeFrame(" in frag


def test_mermaid_runs_strict_and_its_svg_goes_through_the_sanitizer_too():
    """mizar on fec6785 (vela 13:08): both mermaid renders put its SVG in with innerHTML, and securityLevel was
    'loose', so a .mmd `click A call eval(...)` ran a global when he tapped the node."""
    js = "\n".join(re.findall(r"<script[^>]*>(.*?)</script>", PAGE, re.S))
    init = re.findall(r"mermaid\.initialize\(\{[^}]*securityLevel:\s*\"(\w+)\"", js)
    assert init == ["strict"], init
    paint = _block(js, "async function paint(")
    assert "innerHTML = svg" not in paint
    assert paint.count("frameFragment(svg)") == 2, "the .mmd frame and a mermaid block inside markdown"
