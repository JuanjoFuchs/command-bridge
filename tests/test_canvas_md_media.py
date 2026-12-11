"""A video or a song written as a picture in a markdown frame (`![](clip.mp4)`) plays, instead of showing nothing.

JJ on a frame of three mp4s embedded that way: "the frame that you focused ... doesn't have any
pictures." marked turns `![](clip.mp4)` into an <img> of an mp4, and the page only wires <video>/<audio>; magnus had
to rewrite it by hand. vela: the proper fix, with the attributes of the written recipe (autoplay muted loop playsinline, plus controls), and an audio file
controls only. The function runs under node on the PAGE the server sends (skipped without node), against a small DOM.
"""
import json
import shutil
import subprocess

import pytest

from command_bridge.canvas import folder, page

PAGE = page.PAGE
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(name: str) -> str:
    start = PAGE.rindex("\n", 0, PAGE.index(f"function {name}(")) + 1
    return PAGE[start:PAGE.index("\n  }\n", start) + len("\n  }")]


def _const(name: str) -> str:
    start = PAGE.index(f"const {name} = ")
    return PAGE[start:PAGE.index("\n", start)]


# An <img> and the elements document.createElement makes: attributes, the `muted` property, and replaceWith.
_DOM = r"""
const el = (tag, attrs) => {
  const e = { tagName: tag.toUpperCase(), attrs: { ...attrs }, muted: false, replacedBy: null };
  e.getAttribute = (k) => (k in e.attrs ? e.attrs[k] : null);
  e.setAttribute = (k, v) => { e.attrs[k] = String(v); };
  e.replaceWith = (n) => { e.replacedBy = n; };
  return e;
};
globalThis.document = { createElement: (tag) => el(tag, {}) };
const body = (imgs) => ({ querySelectorAll: (s) => (s === "img[src]" ? imgs.filter(i => i.getAttribute("src")) : []) });
const out = (i) => i.replacedBy ? { tag: i.replacedBy.tagName, attrs: i.replacedBy.attrs, muted: i.replacedBy.muted }
                                : { tag: "IMG", kept: true };
"""


def _run(js: str):
    prog = _DOM + _const("MEDIA_EXTS") + "\n" + _fn("mediaFromImages") + "\n" + js
    res = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)  # type: ignore[list-item]
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


@needs_node
def test_a_video_written_as_an_image_becomes_the_guides_video():
    got = _run(r"""
const i = el("img", { src: "clip.mp4", alt: "the red flow" });
mediaFromImages(body([i]));
process.stdout.write(JSON.stringify(out(i)));""")
    assert got["tag"] == "VIDEO"
    assert got["attrs"] == {"src": "clip.mp4", "controls": "", "autoplay": "", "muted": "", "loop": "",
                            "playsinline": "", "title": "the red flow"}
    assert got["muted"] is True        # the property, which autoplay needs on an element made in script


@needs_node
def test_an_audio_file_gets_a_player_with_controls_only():
    got = _run(r"""
const i = el("img", { src: "song.MP3?v=abc", alt: "" });
mediaFromImages(body([i]));
process.stdout.write(JSON.stringify(out(i)));""")
    assert got == {"tag": "AUDIO", "attrs": {"src": "song.MP3?v=abc", "controls": ""}, "muted": False}


@needs_node
def test_a_picture_stays_a_picture_and_a_name_that_only_contains_mp4_is_not_a_video():
    got = _run(r"""
const imgs = [el("img", { src: "flow.png" }), el("img", { src: "mp4-notes.svg" }), el("img", { src: "noext" })];
mediaFromImages(body(imgs));
process.stdout.write(JSON.stringify(imgs.map(out)));""")
    assert got == [{"tag": "IMG", "kept": True}] * 3


def test_every_media_type_the_server_serves_plays_and_nothing_else():
    exts = json.loads(_const("MEDIA_EXTS").split(" = ", 1)[1].split(";", 1)[0])
    assert exts == {ext: mime.split("/")[0] for ext, mime in folder.MEDIA_TYPES.items()}
    assert set(exts.values()) == {"video", "audio"}


def test_a_markdown_frame_converts_before_its_files_are_resolved_to_the_lane():
    # resolveLaneImages rewrites video[src] to the lane file and holds a hidden lane's player (preload=none), so the
    # conversion must come first or the player would point at the canvas page's own URL.
    md = PAGE[PAGE.index('} else if (msg.kind === "markdown") {'):]
    assert md.index("mediaFromImages(body);") < md.index("resolveLaneImages(body, msg.lane || live);")
