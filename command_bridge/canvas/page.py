"""The page itself — one HTML document, served whole, no build step.

Everything the browser needs is here: the SSE client, the canvas, the camera,
the pointer, and the self-upgrade check. It is a string rather than a file on
disk so the server has nothing to find at runtime and packaging has nothing to
miss.

`__VERSION__` is replaced at serve time with a hash of this template. A page
running an older hash reloads itself, so changing this file upgrades every open
tab without anyone being told to refresh.
"""

from __future__ import annotations

import hashlib
import json
import time

from ..config import CANVAS_READABLE_PX, DEFAULT_SESSION
from .folder import KINDS, MEDIA_TYPES

PAGE = """<!doctype html>
<meta charset="utf-8">
<title>command-bridge</title>
<script>
  // THE CANVAS'S LIBRARIES CANNOT TAKE ITS STREAM DOWN (JJ: "So the canvas is open, but it
  // says nothing drawn yet."). They were blocking tags from a CDN and the canvas's one big script opened with
  // `mermaid.initialize`, so a page that loaded while the CDN could not be reached threw before it ever opened
  // its stream: no frames, no `inspect` answer, no pushed `reload`, and a static "Nothing drawn yet" over a
  // full board. They are served from this repo now (web/vendor/, magnus 2026-11-06 16:07: "It removes the cause
  // rather than handling each failure"), and still load apart from that script: a missing or corrupt file costs
  // a frame its rendering, never the canvas its stream. They start first, and the stream gives them a moment
  // (STREAM_HOLD_MS, not forever): once a big board starts replaying, mermaid measured over 3 minutes coming from
  // the same server, where before it came from a CDN that the replay had no effect on. A file that failed is
  // asked for again on its own, soon and then less often (LIB_RETRY_MS doubling to LIB_RETRY_MAX_MS), and at once
  // when the stream reconnects. It used to wait for that reconnect alone (mizar, canvas-empty: "stream healing
  // needs a reconnect"), so on a page whose stream simply stayed up, frames showed their source until a restart
  // or a refresh however long ago the cause had gone. One small request per missing file at most every
  // LIB_RETRY_MAX_MS, and none once they are all here.
  //
  // `@highlightjs/cdn-assets`, NOT the `highlight.js` npm package: the latter ships modules, not a browser
  // bundle, so its /lib/highlight.min.js 404s and `hljs` is silently undefined. Two stylesheets, media-gated,
  // so code reads in either theme without the page having to know which one it is in. Vega is the chart tier:
  // the spec goes out once and every update after it is a changeset of rows, the only render tier here whose
  // second update is cheaper than its first.
  window.CB_LIBS = (function () {
    var V = "/vendor/";
    // One at a time, most needed and smallest first (vega-embed needs vega). In parallel, most of them would sit
    // queued behind this page's other connections, where a queued request and a hung one look the same.
    var FILES = [
      ["marked", V + "marked-14.1.4/marked.min.js"],
      ["hljs", V + "highlightjs-11.12.0/highlight.min.js"],
      ["mermaid", V + "mermaid-11.17.2/mermaid.min.js"],
      ["vega", V + "vega-5.33.1/vega.min.js"],
      ["vegaLite", V + "vega-lite-5.23.0/vega-lite.min.js"],
      ["vegaEmbed", V + "vega-embed-6.29.0/vega-embed.min.js"],
    ];
    var CSS = [["light", V + "highlightjs-11.12.0/github.min.css"],
               ["dark", V + "highlightjs-11.12.0/github-dark.min.css"]];
    var cssAsked = {};
    var busy = false, again = false, current = null;
    var settle, patienceT, retryT = null, retryMs = __LIB_RETRY_MS__;
    var api = { done: false, settled: new Promise(function (r) { settle = r; }), missing: missing,
                load: function () { if (missing().length) pass(); } };
    function missing() {
      return FILES.filter(function (e) { return !window[e[0]]; }).map(function (e) { return e[0]; });
    }
    function announce() { window.dispatchEvent(new Event("cb-libs")); }
    // Fetched, not a <script src> or <link href>: a hung tag cannot be aborted, keeps its connection for good
    // and blocks asking for the same URL again. This lets go once no byte has come for a while, longer than a big
    // board's longest stretch of keeping this thread busy, so a big file on a slow phone is still fine. Resolves to
    // null if it failed.
    function fetchBlob(url, type, isCurrent) {
      var ctrl = new AbortController(), t;
      if (isCurrent) current = ctrl;
      function alive() {
        patient();
        clearTimeout(t);
        t = quiet(__LIB_STALL_MS__, function () { ctrl.abort(); }, function (again) { t = again; });
      }
      alive();
      return fetch(url, { signal: ctrl.signal }).then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        var reader = r.body.getReader(), parts = [];
        return (function read() {
          return reader.read().then(function (c) {
            alive();
            if (c.done) return new Blob(parts, { type: type });
            parts.push(c.value);
            return read();
          });
        })();
      }).catch(function () { return null; }).then(function (blob) { clearTimeout(t); return blob; });
    }
    function loadOne(entry) {
      if (window[entry[0]]) return Promise.resolve();
      return fetchBlob(entry[1], "text/javascript", true).then(function (blob) {
        if (!blob) return;
        return new Promise(function (resolve) {
          var s = document.createElement("script");
          s.src = URL.createObjectURL(blob);
          s.onload = s.onerror = function () { URL.revokeObjectURL(s.src); patient(); resolve(); announce(); };
          document.head.appendChild(s);
        });
      });
    }
    function loadCss() {
      CSS.forEach(function (c) {
        if (cssAsked[c[0]]) return;
        cssAsked[c[0]] = true;
        fetchBlob(c[1], "text/css").then(function (blob) {
          if (!blob) { cssAsked[c[0]] = false; return; }
          var l = document.createElement("link");
          l.rel = "stylesheet";
          l.media = "(prefers-color-scheme: " + c[0] + ")";
          l.href = URL.createObjectURL(blob);
          document.head.appendChild(l);
        });
      });
    }
    function settleNow() {
      clearTimeout(patienceT);
      if (!api.done) { api.done = true; settle(); }
      announce();
    }
    // Frames wait on the first load while it is getting somewhere, and show their source once it isn't. Measured
    // from the last sign of progress, not from the start: a big board keeps this thread busy, and a wall-clock
    // limit had every diagram on a healthy page flash its source.
    function patient() {
      if (api.done) return;
      clearTimeout(patienceT);
      patienceT = quiet(__LIB_WAIT_MS__, settleNow, function (again) { patienceT = again; });
    }
    // A timer for "nothing has happened for this long". One that fires late proves only that this thread was busy:
    // the progress it would have seen is queued behind it. So it waits again, and acts only when it fired on time.
    function quiet(ms, act, rearmed) {
      var armed = performance.now();
      return setTimeout(function () {
        if (performance.now() - armed > ms * 1.5) rearmed(quiet(ms, act, rearmed));
        else act();
      }, ms);
    }
    function pass() {
      // A reconnect during a pass is news: stop waiting on the file in hand, and ask again for what's left after.
      if (busy) { again = true; if (current) current.abort(); return; }
      busy = true;
      clearTimeout(retryT);
      patient();
      loadCss();
      FILES.reduce(function (p, e) { return p.then(function () { return loadOne(e); }); }, Promise.resolve()).then(function () {
        busy = false;
        settleNow();
        if (again) { again = false; api.load(); }
        else retryLater();
      });
    }
    // The cause of a failure goes away without telling anyone: the server restarting, a replay that was holding its
    // connections finishing, a file put back. So nothing waits to be told, and the cost stays a few small requests.
    function retryLater() {
      if (!missing().length) { retryMs = __LIB_RETRY_MS__; return; }
      retryT = setTimeout(api.load, retryMs);
      retryMs = Math.min(retryMs * 2, __LIB_RETRY_MAX_MS__);
    }
    api.load();
    return api;
  })();
</script>
<style>
  :root {
    --bg: #fbfaf8; --fg: #24211d; --dim: #8a8378;
    --edge: #e5e0d8; --glow: #d97757; --card: #ffffff;
  }
  @media (prefers-color-scheme: dark) {
    :root { --bg: #171513; --fg: #eeeae4; --dim: #8a8378;
            --edge: #302c28; --glow: #e08a68; --card: #1e1c1a; }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body {
    background: var(--bg); color: var(--fg);
    font: 15px/1.55 ui-sans-serif, -apple-system, "Segoe UI", system-ui, sans-serif;
    display: flex; flex-direction: column;
  }
  header {
    display: flex; align-items: center; gap: .6rem;
    padding: .5rem .9rem; border-bottom: 1px solid var(--edge);
    font-size: 12px; color: var(--dim); flex: none;
  }
  /* EMBED MODE (?embed=1): the meeting page (spec 006) embeds this canvas and already carries a
     header + the participant orbs, so the canvas's own header — the lane chips, the title, the
     frame count — is redundant inside it (JJ: 'on the canvas there's no need to show
     the lane names … it's live with the agent that's selected'). Hidden, not removed, so /canvas
     standalone is unchanged. */
  html.embed header { display: none; }
  #dot { width: 7px; height: 7px; border-radius: 50%; background: var(--dim); flex: none; }
  #dot.live { background: #4a9d5f; }
  #count { margin-left: .8rem; }
  #lanes { display: flex; gap: .35rem; margin-left: auto; align-items: center; }
  /* THE PAGE'S OWN ELEMENTS ONLY (JJ, a tasks mock: "These are not cards, these are lines").
     A frame's HTML renders inline in this page, so a rule on a bare common class reaches the frame's own elements: the
     mock's `.card` boxes took the card chrome's position:absolute and stacked. So the chrome is keyed on what only the
     page's elements carry: `.card[data-frame]`, the chips in `#lanes`, a halo straight under `#stage`
     (tests/test_frame_css_scope.py). */
  #lanes .lane {
    font: 11px/1 ui-sans-serif, system-ui, sans-serif; letter-spacing: .04em;
    padding: .3rem .55rem; border: 1px solid var(--edge); border-radius: 999px;
    background: transparent; color: var(--dim); cursor: pointer;
  }
  #lanes .lane:hover { color: var(--fg); }
  #lanes .lane.live { color: var(--fg); border-color: var(--fg); }
  /* A raised hand is the whole point of a background lane: it must be visible
     without being loud enough to interrupt what he is reading. */
  #lanes .lane.raised { border-color: var(--glow); color: var(--glow); }
  #lanes .lane .hand { margin-left: .3rem; }
  main {
    flex: 1; min-height: 0; overflow: hidden; position: relative;
    cursor: grab; touch-action: none;
    /* Dragging the canvas is a PAN, and it must not also sweep a text
       selection across every card it crosses. Selection stays off for the
       whole surface rather than per card: a drag that starts on a card is
       still a pan, so re-enabling selection inside cards just moves the bug
       to wherever the pointer happened to go down. */
    user-select: none; -webkit-user-select: none;
  }
  main.dragging { cursor: grabbing; }
  /* The camera. One transform on a wrapper, so nothing inside needs to know it
     is being zoomed — which is what keeps `point` working at any scale. */
  #stage {
    position: absolute; top: 0; left: 0;
    transform-origin: 0 0; will-change: transform;
  }
  /* Cards are absolutely positioned in canvas space. The layout pass measures
     them at scale 1 and packs them; nothing here depends on the camera. */
  .card[data-frame] {
    position: absolute;
    background: var(--card); border: 1px solid var(--edge); border-radius: 8px;
    box-shadow: 0 1px 3px rgba(0,0,0,.06);
    /* `width: max-content` is load-bearing. An absolutely-positioned box
       shrink-wraps against its containing block, and #stage has no width of its
       own — so without this every card collapsed into a narrow column and the
       camera dutifully zoomed out to fit the wrong shape. */
    width: max-content; max-width: 1400px;
  }
  /* A DIAGRAM sizes its own card. The 1400px cap exists to stop a wall of
     HTML growing without limit, but an SVG ignores it (`max-width: none`
     below), so a wide sequence diagram spilled past its own frame and
     `look` fitted the BOX rather than the drawing — he had to zoom out by
     hand. Whatever the camera is asked to frame has to be what the card
     actually measures. */
  .card[data-frame][data-kind="mermaid"], .card[data-frame][data-kind="svg"] { max-width: none; }
  .card[data-frame] > .bar {
    font-size: 11px; letter-spacing: .06em; text-transform: uppercase;
    color: var(--dim); padding: .45rem .8rem; border-bottom: 1px solid var(--edge);
    white-space: nowrap; display: flex; gap: .8rem; justify-content: space-between;
  }
  /* Age sits to the right of the title and stays quieter than it: it answers
     "is this still true", which is a second question, not the headline. */
  .card[data-frame] > .bar > .age { opacity: .62; letter-spacing: .04em; }
  /* COPY BUTTONS in the title bar (JJ): one copies the frame's content (its source,
     or the image itself), one copies the full path of the file it renders. Quiet until hovered. */
  .card[data-frame] > .bar > .tools { margin-left: auto; display: flex; gap: .3rem; }
  .card[data-frame] > .bar > .tools > button {
    font: inherit; font-size: 10px; letter-spacing: .04em; color: var(--dim); background: none;
    border: 1px solid var(--edge); border-radius: 4px; padding: 0 .4rem; cursor: pointer; opacity: .55;
  }
  .card[data-frame]:hover > .bar > .tools > button { opacity: 1; }
  .card[data-frame] > .bar > .tools > button:hover { color: var(--fg, #e7eaf1); }
  .card[data-frame] > .bar > .tools > button.done { color: #5fd38d; border-color: #5fd38d; }
  /* READ MODE (JJ: "it would also be great if I could highlight text to copy it in the canvas";
     double-click to enter): selection is off on the whole surface because a drag is a pan, so it comes
     back on the ONE frame he double-clicked (long-pressed), which stops panning; Esc or a press elsewhere leaves. */
  .card[data-frame].reading { outline: 2px solid var(--accent, #6aa3ff); outline-offset: 3px; cursor: text; }
  .card[data-frame].reading, .card[data-frame].reading * { user-select: text; -webkit-user-select: text; }
  /* EDIT IN PLACE (JJ: "It'd be great if we could edit right in the canvas"): his markdown as text. */
  .card[data-frame] > .editor { display: flex; flex-direction: column; gap: .45rem; padding: .5rem .6rem .6rem; }
  .card[data-frame] > .editor textarea {
    box-sizing: border-box; width: 100%; min-width: 62ch; min-height: 22em; resize: both;
    font: 13px/1.5 ui-monospace, "Cascadia Mono", Consolas, monospace; color: var(--fg, #e7eaf1);
    background: rgba(0,0,0,.25); border: 1px solid var(--edge); border-radius: 6px; padding: .6rem .7rem;
    user-select: text; -webkit-user-select: text; cursor: text;
  }
  .card[data-frame] > .editor .row { display: flex; gap: .4rem; align-items: center; }
  .card[data-frame] > .editor button {
    font: inherit; font-size: 12px; color: var(--fg, #e7eaf1); background: none; cursor: pointer;
    border: 1px solid var(--edge); border-radius: 4px; padding: .15rem .6rem;
  }
  .card[data-frame] > .editor button.save { border-color: #5fd38d; color: #5fd38d; }
  .card[data-frame] > .editor .msg { font-size: 12px; color: #f0b450; }
  /* ONE PER CODE BLOCK (JJ), the title bar's look, in the block's top-right corner. */
  .card[data-frame] pre { position: relative; }
  /* room for the button, so a long line never runs under it (the first render covered `ClaudeCode`) */
  .card[data-frame] pre:has(> button.codecopy) { padding-right: 3.8rem; }
  .card[data-frame] pre > button.codecopy {
    position: absolute; top: .3rem; right: .3rem; font: 10px/1.4 ui-sans-serif, system-ui;
    letter-spacing: .04em; color: var(--dim); background: var(--bg, #0d1117);
    border: 1px solid var(--edge); border-radius: 4px; padding: 0 .4rem; cursor: pointer; opacity: .55;
  }
  .card[data-frame] pre:hover > button.codecopy { opacity: 1; }
  .card[data-frame] pre > button.codecopy:hover { color: var(--fg, #e7eaf1); }
  .card[data-frame] pre > button.codecopy.done { color: #5fd38d; border-color: #5fd38d; }
  /* AN IMAGE NEVER GRABS THE DRAG (JJ: "when I try to drag the canvas it doesn't move
     and it's like as if I'm grabbing the image"). The browser's native image drag swallowed the
     pan gesture; with it off, a drag over a picture pans the canvas like anywhere else. */
  .card[data-frame] img, .card[data-frame] video, .card[data-frame] svg image { -webkit-user-drag: none; user-drag: none; user-select: none; }
  /* `zoom` rather than `transform: scale()` — zoom changes the element's LAYOUT
     box, so the packer and the camera measure the scaled size and everything
     downstream just works. A transform would leave a card claiming its
     unscaled footprint and overlapping its neighbour. */
  .card[data-frame] > .body { padding: .4rem; }
  /* Media fills the frame. A body whose ONLY child is an image or a video sheds
     its padding and the element bleeds to the card edges — no wasted margin, no
     caption strip. The LABEL goes in the frame title (the `.bar`), never a line of
     text below the media. `line-height:0` kills the inline descender gap that
     otherwise leaves a thin strip under a replaced element. (Live 2026-09-11 —
     JJ: "the content should feel the full frame, and don't add labels below it.") */
  .card[data-frame] > .body:has(> img:only-child),
  .card[data-frame] > .body:has(> video:only-child) { padding: 0; line-height: 0; }
  .card[data-frame] > .body > img:only-child,
  .card[data-frame] > .body > video:only-child { display: block; max-width: 100%; border-radius: 0 0 7px 7px; }
  /* An animation is media too: its iframe bleeds to the card edges at the size the file declares,
     past the 1400px card cap like a diagram (the camera's look fits it to the screen). */
  .card[data-frame][data-kind="anim"] { max-width: none; }
  .card[data-frame] > .body:has(> iframe.anim:only-child) { padding: 0; line-height: 0; }
  .card[data-frame] > .body > iframe.anim { display: block; border: 0; border-radius: 0 0 7px 7px; }
  /* A live frame: its own folder's page in a sandboxed iframe (live.py), sized by its manifest or by cb-live-size. */
  .card[data-frame][data-kind="live"] { max-width: none; }
  .card[data-frame] > .body:has(> iframe.live:only-child) { padding: 0; line-height: 0; }
  .card[data-frame] > .body > iframe.live { display: block; border: 0; border-radius: 0 0 7px 7px; background: var(--card); }
  /* A POINTED ANIMATION IS RINGED, NOT OUTLINED (JJ, on the phone: "it's like the whole
     thing is re-rendering, and there's this awful flickering"). An outline paints AFTER the card's
     contents, over the iframe's own compositor layer, and that forced every frame the animation drew
     to repaint and re-raster the whole card and the whole camera layer too (~30 tiles of each per
     frame, measured) — more than a phone's GPU keeps up with, so tiles flashed. A box-shadow ring
     paints UNDER the contents, so only the animation's own pixels are redrawn. Same look: a 3px gap,
     then the 2px glow. */
  .card[data-frame][data-kind="anim"][data-cb-pointed][data-cb-pointed] { outline: none !important;
    box-shadow: 0 0 0 3px var(--bg), 0 0 0 5px var(--glow); }
  /* ...AND IT DOES NOT PULSE (JJ: "whenever an agent points to the graph right now,
     I see some flickering within the animation for the first few seconds, and then it calms down").
     The arrival pulse animates the card's box-shadow for 2.2 s, and that repainted and re-rasterised
     the whole camera layer every frame (~900 raster tasks per 0.5 s on the phone stack, against ~100
     without it). The animation is already moving; the steady ring is the highlight. */
  .card[data-frame][data-kind="anim"][data-cb-pointed][data-cb-pointed] { animation: none; }
  .card[data-frame] svg { max-width: none !important; }
  .card[data-frame] pre { white-space: pre-wrap; font: 13px/1.5 ui-monospace, "Cascadia Code", monospace; }
  /* Markdown. Deliberately narrow: a measure wider than about 70 characters is
     where a rendered document stops being glanceable and becomes the wall of
     text this surface exists to replace. */
  /* 🔴 NOTHING INSIDE A CARD SCROLLS. A long document is simply a tall card,
     and the CANVAS is the scrollbar — that is what the camera is for. A card
     with its own scroll region traps content in a box the camera cannot reach,
     so zooming out shows you a small box with a scrollbar rather than the
     document. `look` handles the tall case by fitting the WIDTH and starting
     at the top, which is reading position rather than an unreadable overview. */
  /* THE PROSE MEASURE IS THE CANVAS THIS PAGE HAS (JJ: "why are we enforcing that same
     width when I'm in the computer? ... they should adapt to the available space on the canvas, to the
     screen real estate", and "something that the tool handles by itself dynamically without the agent
     having to know"). `100vw` here is THIS document's viewport, i.e. the canvas area on THIS device,
     so the same file wraps to the width each screen has. The 96px is the 80px `look` gutter
     (FOCUS_MARGIN) plus the card's border and body padding: a paragraph frame is exactly as wide as a
     `look` can show at 1:1, so its text lands at its authored size on every device.
     History: a fixed 68ch contained at ~0.52 on a phone (the frame gate refused every wrapped paragraph
     — orion, 2026-10-19, three rewrites on camera), so a 600px media query cut it to 30ch; that left
     the computer at 68ch, a 565px column in a 1114px canvas (measured 2026-10-22). The 30ch floor
     is for a canvas that is still hidden (0px wide), so a closed canvas lays out like a phone, not 0. */
  .md { max-width: max(30ch, calc(100vw - 96px)); }
  .md > :first-child { margin-top: 0; }
  .md > :last-child { margin-bottom: 0; }
  .md h1, .md h2, .md h3 { line-height: 1.25; margin: 1.4em 0 .5em; }
  .md h1 { font-size: 1.6em; } .md h2 { font-size: 1.3em; } .md h3 { font-size: 1.1em; }
  .md p, .md ul, .md ol, .md blockquote { margin: 0 0 .9em; }
  .md li { margin: .2em 0; }
  .md code { font: .87em ui-monospace, "Cascadia Code", monospace;
             background: rgba(128,128,128,.13); border-radius: 4px; padding: .1em .35em; }
  /* `pre-wrap`, not `overflow-x` — a code block that scrolls sideways hides
     its own right-hand side from the camera. Wrapping keeps every character
     reachable by zooming. */
  .md pre { background: rgba(128,128,128,.09); border: 1px solid rgba(128,128,128,.22);
            border-radius: 6px; padding: .7rem .9rem; white-space: pre-wrap; }
  .md pre code { background: none; padding: 0; font-size: 13px; }
  /* A mermaid diagram rendered inside a markdown frame keeps mermaid's natural pixel width, which
     ran past the card's right edge; scale it DOWN to the prose column instead (never up). */
  .md-mermaid { margin: 12px 0; }
  /* !important because mermaid writes its natural width as an INLINE max-width on the svg, which
     outranks any stylesheet rule — the first version of this rule was silently ignored. */
  .md-mermaid svg { max-width: 100% !important; height: auto; }
  .md blockquote { border-left: 3px solid var(--edge); padding-left: .9em;
                   margin-left: 0; opacity: .85; }
  .md table { border-collapse: collapse; margin: 0 0 .9em; }
  .md th, .md td { padding: .3em .8em; border-bottom: 1px solid rgba(128,128,128,.25);
                   text-align: left; }
  .md a { color: inherit; }
  .md hr { border: 0; border-top: 1px solid var(--edge); margin: 1.4em 0; }
  .md img { max-width: 100%; }
  /* Vega paints axis text and lines with its own theme colours, which is the
     same both-themes problem matplotlib has. Force them to inherit the page. */
  .vega-embed { width: max-content; }
  .card[data-frame] .vega-embed svg text { fill: currentColor !important; }
  .card[data-frame] .vega-embed .role-axis line,
  .card[data-frame] .vega-embed .role-axis path { stroke: currentColor !important; opacity: .45; }
  .card[data-frame] .vega-embed summary { display: none; }   /* the actions menu is noise here */
  #empty {
    position: absolute; inset: 0; display: grid; place-items: center;
    color: var(--dim); font-size: 13px; pointer-events: none;
  }
  .libnote { color: var(--dim); font-size: 12px; padding: 0 0 .4rem; }
  #zoom {
    position: absolute; right: .7rem; bottom: 3rem;   /* above the step buttons (#steps) */
    font: 11px ui-monospace, "Cascadia Code", monospace;
    color: var(--dim); background: color-mix(in srgb, var(--bg) 82%, transparent);
    border: 1px solid var(--edge); border-radius: 4px; padding: .15rem .4rem;
    pointer-events: none; opacity: 0; transition: opacity .25s;
  }
  #zoom.show { opacity: 1; }
  /* A frame link whose frame is not on the lane says so here, instead of opening a 404. */
  #linknote {
    position: absolute; left: 50%; bottom: .6rem; transform: translateX(-50%);
    font: 12px ui-sans-serif, system-ui, sans-serif; color: var(--fg);
    background: color-mix(in srgb, var(--card) 92%, transparent);
    border: 1px solid var(--edge); border-radius: 6px; padding: .3rem .6rem;
    pointer-events: none; opacity: 0; transition: opacity .25s;
  }
  #linknote.show { opacity: 1; }

  /* The pointer. A highlighted thing pulses twice and then holds, so a glance
     that arrives late still finds it. The page marks what it points at with `data-cb-pointed` ONLY, never a class
     a frame's own `.pointed` is its business. The attribute is written twice in each selector to
     keep the weight `.pointed[data-cb-pointed]` had, so no frame rule that lost to it before wins now. */
  [data-cb-pointed][data-cb-pointed] {
    outline: 2px solid var(--glow) !important;
    outline-offset: 3px; border-radius: 3px;
  }
  /* The pulse is on the HTML halo ONLY, never on `[data-cb-pointed][data-cb-pointed]`. A CSS animation on
     an SVG element that lives inside a CSS-`transform`ed, `will-change: transform`
     ancestor (our `#stage` camera) makes WebKit promote that element to its own
     layer WITHOUT the ancestor transform — so the node visibly JUMPS to the
     untransformed origin, animates there, and snaps back. JJ saw exactly this:
     "the box has an animation and moves around away from its location on the
     diagram" (2026-09-11). The box-shadow the pulse animates is invisible on an
     SVG node anyway, so scoping it to the halo loses nothing and the static
     outline still holds the highlight for a late glance. */
  div[data-cb-pointed][data-cb-pointed] { animation: pulse 1.1s ease-out 2; }
  /* A mermaid node (g.node) is a self-contained box: the `[data-cb-pointed][data-cb-pointed]` outline above
     already IS the pointer rectangle. Recolouring its own border on top drew a
     SECOND orange line 3px inside the outline — "two orange lines next to each
     other" (JJ). So exclude `.node` from the descendant recolour and
     let the outline stand alone; non-node containers (a hand-authored group, a
     sequence step's parts) still get their inner shapes marked. */
  /* 🔴 NEVER A WHOLE FRAME'S INSIDES (JJ: "you're highlighting every word and every
     line inside of the frame. Make sure that when you highlight, you highlight specific pieces on
     purpose, or the frame outline"). `point <frame-id>` puts `[data-cb-pointed][data-cb-pointed]` on the CARD, and these
     descendant recolours then lit every bar, axis and label of a chart. A card (`[data-frame]`) gets
     the outline alone; only a piece pointed at INSIDE a frame recolours its own parts. */
  [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) rect,
  [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) polygon,
  [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) circle,
  [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) path {
    stroke: var(--glow) !important; stroke-width: 2.5px !important;
  }
  /* A sequence STEP is pointed at as three separate elements, and two of them
     are an SVG `line` and a `text`. The rule above only reaches descendants, so
     without these the arrow and the label stayed grey while the number lit —
     which is what "only the number was highlighted" looked like. Text takes a
     fill; a line takes a stroke. */
  line[data-cb-pointed][data-cb-pointed] { stroke: var(--glow) !important; stroke-width: 2.5px !important; }
  text[data-cb-pointed][data-cb-pointed], [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) text,
  [data-cb-pointed][data-cb-pointed]:not(.node):not(.cluster):not([data-frame]) tspan {
    fill: var(--glow) !important; font-weight: 600;
  }
  /* When the thing being pointed at is SEVERAL elements — a sequence step is a
     number, a label and an arrow — outlining each one draws three or four
     separate boxes, which reads as several things rather than one. JJ:
     "I would like just one orange rectangle grouping the number, the arrow,
     the label." So a group gets a single halo over their combined bounds. */
  #stage > .halo {
    position: absolute; pointer-events: none;
    border: 2px solid var(--glow); border-radius: 6px;
    animation: pulse 1.1s ease-out 2;
  }
  @keyframes pulse {
    0%   { box-shadow: 0 0 0 0 color-mix(in srgb, var(--glow) 55%, transparent); }
    100% { box-shadow: 0 0 0 14px transparent; }
  }

  /* ---- spec 015: the drawing layer (his ink) --------------------------------
     An INK frame is the human's freehand strokes, and it is deliberately NOT a packed card: it is a
     transparent overlay positioned in canvas space at the coordinates he drew, so a stroke laid over
     a frame stays ON that frame (FR2a/AC5). No card chrome, no title bar, and pointer-events:none so
     it never blocks a drag — or a stroke drawn on the frame beneath it. The packer already skips it
     because a submitted sketch always carries an explicit `at`. */
  .card[data-frame][data-kind="ink"] {
    background: transparent; border: none; box-shadow: none;
    max-width: none; pointer-events: none;
  }
  .card[data-frame][data-kind="ink"] > .bar { display: none; }
  .card[data-frame][data-kind="ink"] > .body { padding: 0; }
  .card[data-frame][data-kind="ink"] svg { overflow: visible; }
  /* The LIVE preview while he draws. A child of #stage so it lives in canvas space and pans/zooms
     with the frames — which is why a stroke stays glued to what it was drawn over. It draws no
     events itself, and it carries no size of its own: absolute canvas coordinates paint outside its
     1x1 box because overflow is visible. */
  #ink-live { position: absolute; left: 0; top: 0; width: 1px; height: 1px;
              overflow: visible; pointer-events: none; }
  /* A spare toolbar (FR5): pen, eraser, send — "whatever is fastest". Anchored to the viewport
     corner so it is reachable on a phone without hunting, and above the canvas. */
  #tools { position: absolute; left: .6rem; bottom: .6rem; display: flex; gap: .3rem; z-index: 10; }
  #tools .tool, #steps .tool {
    font: 12px ui-sans-serif, system-ui, sans-serif; letter-spacing: .02em;
    padding: .4rem .62rem; border: 1px solid var(--edge); border-radius: 7px;
    background: color-mix(in srgb, var(--card) 88%, transparent); color: var(--fg);
    cursor: pointer; -webkit-user-select: none; user-select: none;
    touch-action: manipulation;   /* a tap on a tool fires at once, never held for a gesture */
  }
  #tools .tool.on { border-color: var(--glow); color: var(--glow); }
  /* Previous / next frame (JJ: "arrow buttons in the bottom right of the canvas"), the
     drawing toolbar's twin in the other corner. Hidden with nothing to step to; an end that goes nowhere dims. */
  #steps { position: absolute; right: .6rem; bottom: .6rem; display: flex; gap: .3rem; z-index: 10; }
  #steps[hidden] { display: none; }
  #steps .tool { font-size: 15px; line-height: 1; padding: .34rem .7rem; }
  #steps .tool:disabled { opacity: .35; cursor: default; }
  /* While a drawing tool is active the surface is a canvas to ink on, not one to grab-and-pan. */
  main.inking { cursor: crosshair; }
</style>

<script>if (new URLSearchParams(location.search).has("embed")) document.documentElement.classList.add("embed");
  // WHICH SESSION'S CANVAS this page shows (spec 059 FR7): `?session=<name>`, absent = the server's
  // default. Every URL this page asks the server for carries it, so a session's frames, its live lane
  // and the geometry this page reports all stay in that session.
  var CB_SESSION = new URLSearchParams(location.search).get("session") || "";
  function withSession(u) {
    if (!CB_SESSION) return u;
    return u + (u.indexOf("?") < 0 ? "?" : "&") + "session=" + encodeURIComponent(CB_SESSION);
  }</script>
<header>
  <span id="dot"></span><span id="title">waiting for the agent…</span>
  <span id="lanes"></span>
  <span id="count"></span>
</header>
<main id="view">
  <div id="stage"></div>
  <!-- Never "Nothing drawn yet" here: this text is on screen before anything is known. See emptyView. -->
  <div id="empty">Connecting to the canvas…</div>
  <div id="zoom">100%</div>
  <div id="linknote"></div>
  <!-- spec 015: the drawing toolbar. Pen / eraser / send — the whole tool JJ asked for. -->
  <div id="tools">
    <button id="tool-pen" class="tool" title="Draw with a finger or pen">Pen</button>
    <button id="tool-erase" class="tool" title="Erase strokes">Erase</button>
    <button id="tool-send" class="tool" title="Hand the sketch to the agent">Send</button>
  </div>
  <div id="steps" hidden>
    <button id="step-prev" class="tool" title="Previous frame (Left arrow)" aria-label="Previous frame">&#8249;</button>
    <button id="step-next" class="tool" title="Next frame (Right arrow)" aria-label="Next frame">&#8250;</button>
  </div>
</main>

<script>
  // IF THE CANVAS CANNOT START, IT SAYS SO, TRIES A FEW TIMES, THEN STOPS AND SAYS THAT. A separate <script>
  // because it has to outlive the big one: a throw or a syntax error there leaves this standing. The big script
  // sets CB_CANVAS_UP as its last line, and its `sync` handler can still call CB_CANVAS_FAILED after that. Two
  // kinds of reload loop came before this, one forever and one every 6 s where sessionStorage was denied, so the
  // count rides in this iframe's own URL, which nothing can deny, and `sync` clears it. A reload here is this
  // iframe only, so the audio never notices (spec 023); `shot` mode is left alone because a capture has no
  // business reloading under its own shutter.
  (function () {
    if (new URLSearchParams(location.search).has("shot")) return;
    var url = new URL(location.href);
    var tries = Number(url.searchParams.get("boot")) || 0;
    var failing = false;
    function say(text) {
      window.CB_CANVAS_SAYS = text;
      var el = document.getElementById("empty");
      el.textContent = text;
      el.style.display = "grid";
    }
    window.CB_CANVAS_FAILED = function () {
      if (failing) return;
      failing = true;
      var stop = tries >= __BOOT_TRIES__;
      fetch("/canvas/page-trouble" + location.search, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ what: stop ? "gave_up" : "script_died" }) }).catch(function () {});
      if (stop) { say("The canvas couldn't start, and has stopped trying. Refresh the page."); return; }
      say("The canvas didn't start. Trying again…");
      setTimeout(function () {
        url.searchParams.set("boot", String(tries + 1));
        location.replace(url.href);
      }, __BOOT_RETRY_MS__ * Math.pow(2, tries));
    };
    window.addEventListener("error", function (e) {
      // This document's own script only: a library that throws as it runs costs its frames, not the canvas.
      if (!window.CB_CANVAS_UP && e.filename === location.href) window.CB_CANVAS_FAILED();
    });
    setTimeout(function () { if (!window.CB_CANVAS_UP) window.CB_CANVAS_FAILED(); }, __BOOT_RETRY_MS__);
  })();
</script>
<script>
  // A built-in Command Bridge mermaid theme so an agent writes a plain diagram and it
  // matches the canvas with no hand-styling (JJ). The load-bearing rule:
  // NO orange anywhere in here — orange is the deixis POINTER's colour (var(--glow)), and
  // a node painted the pointer's colour reads as permanently pointed-at, so a real point at
  // it barely shows ("that is confusing"). Nodes stay uniform + neutral; focus comes from the
  // pointer, and any deliberate accent an agent adds must be a COOL hue, never the glow.
  // Runs whenever mermaid arrives (see CB_LIBS), so nothing below may assume it is here yet, or that what
  // arrived is what it should be: a corrupt file can define the name and throw on the first call.
  function initMermaid() { try { setUpMermaid(); } catch (_) {} }
  function setUpMermaid() {
    if (!window.mermaid || setUpMermaid.done) return;
    setUpMermaid.done = true;
    var dark = matchMedia("(prefers-color-scheme: dark)").matches;
    var vars = dark ? {
      darkMode: true, background: "transparent",
      fontFamily: "system-ui, -apple-system, 'Segoe UI', sans-serif",
      primaryColor: "#242a36", primaryBorderColor: "#5a6478", primaryTextColor: "#eef0f4",
      secondaryColor: "#2b3240", tertiaryColor: "#20242e",
      mainBkg: "#242a36", nodeBorder: "#5a6478", nodeTextColor: "#eef0f4",
      lineColor: "#8791a3", textColor: "#eef0f4",
      clusterBkg: "#1a1e27", clusterBorder: "#3a4150", titleColor: "#eef0f4",
      edgeLabelBackground: "#1a1e27",
    } : {
      darkMode: false, background: "transparent",
      fontFamily: "system-ui, -apple-system, 'Segoe UI', sans-serif",
      primaryColor: "#eef1f5", primaryBorderColor: "#8a93a5", primaryTextColor: "#2d3142",
      secondaryColor: "#e3e7ee", tertiaryColor: "#f3f5f8",
      mainBkg: "#eef1f5", nodeBorder: "#8a93a5", nodeTextColor: "#2d3142",
      lineColor: "#6b7280", textColor: "#2d3142",
      clusterBkg: "#f3f5f8", clusterBorder: "#c7cdd8", titleColor: "#2d3142",
      edgeLabelBackground: "#f3f5f8",
    };
    // suppressErrorRendering: on a bad definition mermaid otherwise injects its
    // own "Syntax error in text" bomb graphic into document.body — an orphan that
    // is NOT scoped to the failing card, so it hangs over EVERY lane in an already-
    // open browser until a reload. We already catch the throw in paint() and show
    // the message inside the card; this stops the global bomb so a single agent's
    // bad frame can't smear an error across the whole canvas. (Live 2026-09-11.)
    // securityLevel "strict" (mizar on fec6785, vela 2026-11-18 13:08): "loose" let a .mmd `click A call eval(...)` run
    // a global when he tapped the node. Strict still keeps labels' line breaks; its SVG also goes through
    // frameFragment like any frame's HTML (paint).
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: "base", themeVariables: vars, suppressErrorRendering: true });
    // Icon packs for architecture-beta diagrams and flowchart `@{ icon: }` nodes (JJ:
    // "Let's register an icon pack. Or multiple."). Lazy: a pack is fetched only when a diagram names it,
    // from web/vendor like mermaid itself. Use as `service x(logos:python)[...]` or `(mdi:brain)`.
    if (mermaid.registerIconPacks) {
      const pack = (name, folder) => ({ name, loader: () =>
        fetch(`/vendor/${folder}/icons.json`).then(r => r.json()) });
      mermaid.registerIconPacks([pack("logos", "iconify-logos-1.2.19"), pack("mdi", "iconify-mdi-1.2.3"),
                                 pack("simple-icons", "iconify-simple-icons-1.2.101")]);
    }
  }
  initMermaid();

  const stage = document.getElementById("stage");
  const view = document.getElementById("view");
  const dot = document.getElementById("dot");
  const title = document.getElementById("title");
  const countTag = document.getElementById("count");
  const emptyTag = document.getElementById("empty");
  const zoomTag = document.getElementById("zoom");
  const lanesTag = document.getElementById("lanes");

  // One canvas per lane. `cards`/`order` always point at the LIVE lane's, so
  // every function below stays lane-agnostic — switching swaps what they see.
  const canvases = new Map();   // lane -> {cards, order, cam, el}
  const hands = new Map();      // lane -> {count, why}
  const views = new Map();      // frame id -> live vega view, for row streaming
  let live = "main";
  let cards, order;             // bound to the live canvas by `useLane`
  let seq = 0;

  // THE CAMERA SURVIVES A RELOAD (JJ: only pointing moves the camera). A pushed `reload`
  // or the version self-reload re-runs this page, and a page that forgot its camera landed on the
  // latest edited frame: a camera move nobody pointed. So each lane's camera is parked in
  // sessionStorage as the page goes away, and read back once as the reloaded page builds that lane.
  // The default session has two spellings: no `session` in the iframe's first src, its name once the page
  // has been told. Under two keys it came back from a session switch or a restart with its camera lost
  // (the verifier: session back), so they are one key.
  const CAM_KEY = "command-bridge.canvas.cam." + (CB_SESSION === "__CB_DEFAULT_SESSION__" ? "" : CB_SESSION);
  let savedCams = {};
  try {
    savedCams = JSON.parse(sessionStorage.getItem(CAM_KEY) || "{}") || {};
    sessionStorage.removeItem(CAM_KEY);
  } catch (_) {}
  const camRestored = Object.keys(savedCams).length > 0;  // ...AND SO DOES WHICH FRAME EACH LANE'S CAMERA WAS BROUGHT TO (`aims`, see focusedFrameOf), or the frame he
  // is plainly reading stops being named the moment the page reloads (magnus, 2026-11-06 18:17: "a reload
  // shouldn't change what he's reading").
  const AIM_KEY = CAM_KEY + ".aim";
  let aims = {};   // lane -> {id, k, hand}: the frame an explicit move brought the camera to, at the zoom it landed,
                   // and whether his hand has moved the camera since
  try {
    aims = JSON.parse(sessionStorage.getItem(AIM_KEY) || "{}") || {};
    sessionStorage.removeItem(AIM_KEY);
  } catch (_) {}
  window.addEventListener("pagehide", () => {
    // A lane this page never got to build keeps what it was handed: a reload right after a reload loses nothing.
    const cams = { ...savedCams };
    for (const [name, c] of canvases) cams[name] = name === live ? cam : c.cam;
    try {
      sessionStorage.setItem(CAM_KEY, JSON.stringify(cams));
      sessionStorage.setItem(AIM_KEY, JSON.stringify(aims));
    } catch (_) {}
  });
  // THE LAST LOOK THIS TAB LANDED, PER LANE (JJ, twice, his phone asleep: "your frames don't focus").
  // The server replays a lane's last camera move to a page that connects (`replay`, stamped `at` on its clock),
  // because a look sent while the phone slept went to a stream that had died. It runs only when it is newer than
  // the last look landed here AND his own hand since, so a reconnect never re-runs a move he panned away from
  // (2026-10-22), and only if it came after this tab was SERVED (`from`), so a new tab keeps its landing.
  // In sessionStorage: the UI frame re-points this document on wake, and the record must outlive it.
  // SERVED, NOT FIRST CONNECTED (2026-11-12, the media-look flake, 3 reds in ~50 runs): `from` was the server's
  // clock at this tab's first `sync`, so a look sent between the page arriving and its stream connecting was
  // stamped before `from` and dropped as old. The tab then landed on the latest note, not the frame being talked
  // about: a new tab, or a phone app relaunched, inside its load-to-connect second. The page now carries the
  // server's clock from when it was served (`render`), the same clock a look's `at` is on.
  const LOOK_KEY = CAM_KEY + ".looks";
  const SERVED_AT = Number("__SERVED_AT__");
  let looks = { from: null, done: {} };
  try { looks = Object.assign(looks, JSON.parse(sessionStorage.getItem(LOOK_KEY) || "{}") || {}); } catch (_) {}
  if (looks.from === null && Number.isFinite(SERVED_AT)) { looks.from = SERVED_AT; keepLooks(); }
  const lookKnown = {};   // lane -> the newest look's stamp this document has been sent
  function keepLooks() { try { sessionStorage.setItem(LOOK_KEY, JSON.stringify(looks)); } catch (_) {} }
  function lookSent(msg) { if (msg.at > (lookKnown[msg.lane || live] || 0)) lookKnown[msg.lane || live] = msg.at; }
  // WHAT THIS PAGE DID WITH A CAMERA MOVE, in the timing log (backlog 10-02, "canvas focus misses on a
  // long-open page", which only a live miss can explain; vela). One report per ending,
  // keyed by the server's `at` so it joins `canvas_look_sent` (a look that must wait for its frame says `waiting`
  // first, so the server hears the page got it, see `canvas.not_landed`): framed, parked while the canvas was hidden,
  // superseded by a newer move, expired waiting for its frame (found? settled?), or meant for another
  // lane. With how long it waited, how old this page is, and whether the tab and the canvas were visible.
  function lookReq(msg, kind) {
    return { at: msg && typeof msg.at === "number" ? msg.at : null, kind, t0: performance.now() };
  }
  // WHICH PAGE ANSWERED: the UI frame's view id, the one its `canvas_view` report carries, so the server can tell
  // the page he is on from another that is still awake (`canvas.not_landed`; JJ, the app
  // minimized: "the frame didn't move"). Null on a page that reports no view (spectate, a mock, the bare canvas).
  function pageView() {
    try {
      const s = window.parent !== window && window.parent.cbViewStream ? window.parent.cbViewStream() : "";
      return new URLSearchParams(s).get("view");
    } catch (_) { return null; }
  }
  function reportRepack(body) {
    fetch(withSession("/canvas/repack"), { method: "POST", headers: { "Content-Type": "application/json" },
                                           body: JSON.stringify(body) }).catch(() => {});
  }
  function reportLook(req, outcome, extra) {
    if (!req) return;
    // seen_frame: the frame the page last settled on, which a re-pack keeps under him (see layout)
    const body = Object.assign({ at: req.at, kind: req.kind, outcome, lane: live, view: pageView(), seen_frame: seenFrame,
      waited_ms: Math.round(performance.now() - req.t0), page_age_s: Math.round(performance.now() / 1000),
      visible: document.visibilityState === "visible", shown: portReady() }, extra || {});
    fetch(withSession("/canvas/look-outcome"), { method: "POST", headers: { "Content-Type": "application/json" },
                                                 body: JSON.stringify(body) }).catch(() => {});
  }
  // The camera is on the newest look it was sent, or his hand has moved it since: either way, done with.
  function looksDone() {
    const at = lookKnown[live];
    if (at && at > (looks.done[live] || 0)) { looks.done[live] = at; keepLooks(); }
  }
  function replayIsNews(msg) {
    return looks.from !== null && msg.at > looks.from && msg.at > (looks.done[msg.lane || live] || 0);
  }
  function savedCam(lane) {
    const s = savedCams[lane];
    delete savedCams[lane];
    const ok = s && [s.x, s.y, s.k].every(Number.isFinite) && s.k > 0;
    return ok ? { x: s.x, y: s.y, k: s.k } : { x: 0, y: 0, k: 1 };
  }

  // WHAT THE EMPTY CANVAS SAYS IS A PURE FUNCTION OF WHAT THE PAGE KNOWS, and only `paintEmpty` paints it, the
  // same rule as `applyOrb` and `applyLanes`. "Nothing drawn yet" is a claim about the server's lane, so it
  // needs the server's word: `sync` names every frame the replay after it will carry, and only a lane with no
  // frame still owed may say it. It used to be the static default: on a board this size it stood over every
  // load, and it was still standing when a load had failed.
  function emptyView({ cards, synced, waiting, link, hidden, says }) {
    if (cards) return null;
    if (says) return says;     // the watchdog's word on a canvas that could not start
    if (link === "lost") {
      return waiting ? "Lost the connection with " + waiting + (waiting === 1 ? " frame" : " frames")
                       + " still to load. Retrying…"
                     : "Can't reach the server. Retrying…";
    }
    if (!synced) return "Connecting to the canvas…";
    if (waiting) return "Loading " + waiting + (waiting === 1 ? " frame…" : " frames…");
    // A frame nobody has edited or shown for a day is not sent here, so an empty lane may not be a lane
    // that drew nothing, and the empty state says which (JJ).
    if (hidden) return hidden + (hidden === 1 ? " older frame is hidden." : " older frames are hidden.");
    return "Nothing drawn yet.";
  }
  let synced = false;
  let link = "connecting";          // connecting | open | lost: this page's stream to the server
  const owed = new Map();           // lane -> ids `sync` promised that have not arrived
  function frameArrived(lane, id) {
    const ids = owed.get(lane);
    if (!ids) return;
    ids.delete(id);
    if (!ids.size) owed.delete(lane);
  }
  function paintEmpty() {
    const text = emptyView({ cards: cards ? cards.size : 0, synced, link,
                             waiting: owed.has(live) ? owed.get(live).size : 0,
                             hidden: canvasFor(live).hidden || 0, says: window.CB_CANVAS_SAYS });
    emptyTag.style.display = text === null ? "none" : "grid";
    if (text !== null) emptyTag.textContent = text;
  }

  function canvasFor(lane) {
    let c = canvases.get(lane);
    if (!c) {
      const el = document.createElement("div");
      el.className = "canvas";
      el.dataset.lane = lane;
      el.style.display = "none";
      stage.appendChild(el);
      c = { cards: new Map(), order: [], cam: savedCam(lane), el };
      canvases.set(lane, c);
    }
    return c;
  }

  // spec 022 FR6's on-demand re-pack: forget every pinned position on the lane and pack it afresh (the new
  // positions are pinned again and reported, so the tidy board is the sticky one). The camera stays where it
  // is (JJ: only pointing moves it) — the agent that re-packed brings him to a frame with
  // `point <id> --look`.
  // AN AUTOMATIC RE-PACK WAITS UNTIL HE CAN'T SEE THE BOARD MOVE (2026-11-10). The server re-packs a lane by
  // itself when frames expiring leave its survivors scattered (`auto` names what ran the check), and laid
  // out at once that moved the frames under his camera whenever another page connected or the expiry tick
  // swept. On the lane he is looking at it now waits for the canvas closing, the tab hiding, a lane switch
  // or his next look, and several waiting are one. One an agent asked for is still at once. `var`: useLane
  // can run before this line has.
  var repackLater = new Set();
  function repackNow(lane) {
    const canvas = canvasFor(lane);
    for (const c of canvas.cards.values()) if (c.el.dataset.kind !== "ink") c.at = null;
    if (lane === live) layout("repack");
  }
  function repackSeen(lane) {
    return lane === live && portReady() && !document.hidden;
  }
  function onRelayout(msg) {
    const lane = msg.lane || "main";
    if (msg.auto && repackSeen(lane)) { repackLater.add(lane); return; }
    repackLater.delete(lane);
    repackNow(lane);
  }
  function repackUnseen() {
    for (const lane of [...repackLater]) {
      if (!repackSeen(lane)) { repackLater.delete(lane); repackNow(lane); }
    }
  }
  function repackBeforeLook() {
    if (!repackLater.has(live)) return;
    repackLater.delete(live);
    repackNow(live);   // the flight that follows hides the move, and it lands on the frame's new spot
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden) repackUnseen(); });
  function useLane(lane) {
    // Park the outgoing lane's camera so switching back returns the view
    // where it was left, rather than resetting it.
    if (live && canvases.has(live)) canvases.get(live).cam = { ...cam };
    live = lane;
    repackUnseen();   // the lane he left can't be seen now
    const c = canvasFor(lane);
    for (const [name, other] of canvases) other.el.style.display = name === lane ? "" : "none";
    wakeImages(c.el);   // pictures painted while this lane was hidden (see holdImages)
    // the sound word is the lane he is on now (soundTrouble); before the sink code below has run there is no word yet
    try { tellSound(); } catch (_) { /* not initialised yet: routeAllMedia tells it once it runs */ }
    endHold("superseded");   // a look belongs to the lane it was made on
    seenFrame = null;   // so does the frame he was looking at (see layout)
    cards = c.cards; order = c.order;
    cam = { ...c.cam };
    apply(false);
    hands.delete(lane);
    paintLanes();
    layout("lane");
    repaintPending();   // diagrams this lane received while hidden (see place())
    landIfLeftBlank();  // the frame he left it on went away while he was elsewhere
    // spec 022: a lane he has never framed opens on its latest edited frame (a held off-lane
    // `say --show` look, replayed right after this by the server, still wins — the more specific ask).
    if (focusLatestFor === lane) { focusLatestFor = null; focusLatestOnOpen(); }
    else if (cards.size && cam.x === 0 && cam.y === 0 && cam.k === 1) {
      const latest = latestCardId();
      if (latest) autoFocus(latest);
    }
    // A playing clip's frame (`say --show`) that was posted before this lane was live here: it wins
    // over the landing above, as the agent's explicit ask.
    if (clipLookFor && clipLookFor.lane === lane) { const { id, at } = clipLookFor; clipLookFor = null; clipLook(id, at); }
    // The moment that matters for a held clip: this lane just got the floor, so
    // anything armed for it starts now.
    fireArmed(lane);
  }

  function paintLanes() {
    lanesTag.innerHTML = "";
    for (const lane of [...canvases.keys()].sort()) {
      // Same rule the server applies to `status`: an empty lane is a name
      // somebody typed, not a canvas. Clicking a chip is a switch and a switch
      // creates the lane, so browsing the header used to leave a chip behind
      // for every name ever visited. Keep it if it holds something, has the
      // floor, or is asking for it.
      const canvas = canvases.get(lane);
      if (!canvas.cards.size && lane !== live && !hands.has(lane)) continue;
      const b = document.createElement("button");
      b.className = "lane" + (lane === live ? " live" : "") + (hands.has(lane) ? " raised" : "");
      const hand = hands.get(lane);
      b.textContent = lane;
      if (hand) {
        const s = document.createElement("span");
        s.className = "hand";
        s.textContent = hand.count > 1 ? "✋" + hand.count : "✋";
        b.appendChild(s);
        if (hand.why) b.title = hand.why;
      }
      // The HUMAN switches. Nothing else on this page may.
      b.onclick = () => {
        fetch(withSession("/switch"), { method: "POST",
                           headers: { "Content-Type": "application/json" },
                           body: JSON.stringify({ to: lane }) }).catch(() => {});
        useLane(lane);
      };
      lanesTag.appendChild(b);
    }
  }

  const GAP = 48;            // canvas-space gutter between cards
  // The board shape the packer aims for while the canvas has no size of its own (a closed canvas is a
  // 0x0 iframe): a computer screen's. With a size, the packer aims for the canvas's own shape.
  const BOARD_ASPECT = 16 / 10;

  // ---- the camera -------------------------------------------------------
  let cam = { x: 0, y: 0, k: 1 };
  let tagTimer = null;
  let flightEnds = 0;   // when the camera's current move arrives (performance.now), for `cbLookLeft`; above `apply`, which sets it

  // An animated apply is a camera move too: `cbLookLeft` counts it (procyon). Only `flyTo` set `flightEnds`,
  // so the board's opening fit and every other `apply(true)` slid for .35 s while `cbLookLeft` read 0: a test clicking
  // "once the camera is still" hit the canvas where the link had been (test_frame_expiry_page, 2 of 5 traced runs).
  const SLIDE_MS = 350;
  function apply(animate) {
    stage.style.transition = animate ? `transform ${SLIDE_MS / 1000}s cubic-bezier(.4,0,.2,1)` : "none";
    if (animate) flightEnds = Math.max(flightEnds, performance.now() + SLIDE_MS);
    stage.style.transform = `translate(${cam.x}px, ${cam.y}px) scale(${cam.k})`;
    zoomTag.textContent = Math.round(cam.k * 100) + "%";
    zoomTag.classList.add("show");
    clearTimeout(tagTimer);
    tagTimer = setTimeout(() => zoomTag.classList.remove("show"), 1200);
    viewMoved();
  }

  // WHICH FRAME HE IS LOOKING AT (JJ: "what frame is focused right now so that you
  // know what I'm seeing"). Read from the screen, so a pan or a zoom-out changes the answer with nobody
  // telling anybody. The frame under the centre of the view, if the view is about it:
  // - the camera was brought to it and is still at about that zoom (`aim`). That covers a small frame at the
  //   capped zoom among bigger ones, and a neighbour taking as much of the screen beside it. It lasts through
  //   a small drag, a wheel notch, a lane switch, a reload and a restart: the same picture, the same name. A
  //   comparison of screen shares alone flipped it to null on 0.298 v 0.288 (the verifier, 1 px of drag).
  // - or nothing else on screen competes: no other frame shown nearly whole (VIEW_WHOLE of it) and at least
  //   half this one's area on screen. A neighbour cut off by the edge of the view doesn't count.
  // Otherwise null, and only then: over a board at a zoom-out, or panned off onto nothing, or two frames side
  // by side he has found by hand, no one frame is what he is looking at. It must also be big enough to read
  // (VIEW_MIN_SHARE of the view) unless the camera was brought to it. Pure so the test runs it.
  // AN AIM HIS HAND HAS NOT MOVED (`held`) holds while it takes the largest share of the view of any frame, centre or
  // not: the board can move under a still camera (a re-pack, a copy landing, a tall frame's pictures loading) and put
  // another frame at the centre while most of what he sees is still the one he was brought to. A sliver of it beside a
  // frame that fills the view does not hold. Once his hand has moved the camera, the centre decides as above.
  const VIEW_WHOLE = 0.6, VIEW_RIVAL = 0.5, VIEW_MIN_SHARE = 0.05, AIM_MIN_ZOOM = 0.6;
  function focusedFrameOf(rows, port, aim, held) {
    const cx = (port.left + port.right) / 2, cy = (port.top + port.bottom) / 2;
    const seen = r => Math.max(0, Math.min(r.right, port.right) - Math.max(r.left, port.left))
                    * Math.max(0, Math.min(r.bottom, port.bottom) - Math.max(r.top, port.top));
    const whole = r => seen(r) / Math.max(1, (r.right - r.left) * (r.bottom - r.top));
    const aimed = aim && held ? rows.find(r => r.id === aim) : null;
    if (aimed && seen(aimed) > 0 && rows.every(r => r === aimed || seen(r) <= seen(aimed))) return aim;
    let c = null;
    for (const r of rows) {
      if (r.left <= cx && cx <= r.right && r.top <= cy && cy <= r.bottom && (!c || seen(r) > seen(c))) c = r;
    }
    if (!c) return null;
    if (c.id === aim) return c.id;
    const area = seen(c);
    if (area < VIEW_MIN_SHARE * (port.right - port.left) * (port.bottom - port.top)) return null;
    return rows.some(r => r !== c && whole(r) >= VIEW_WHOLE && seen(r) >= VIEW_RIVAL * area) ? null : c.id;
  }
  // Which frame this lane's camera was brought to, while it is still about at that zoom: far enough out
  // and it is a view of the board, whatever is at its centre.
  function viewAim() {
    const a = aims[live];
    if (!a) return null;
    if (a.k == null) a.k = cam.k;   // read once it has landed: the first settled reading after the move
    return cam.k >= a.k * AIM_MIN_ZOOM ? a.id : null;
  }
  function aimAt(id) { aims[live] = { id, k: null, hand: false }; }
  // Whether the aim still stands as the camera left it: no wheel, pinch or drag of his since (handCancelsLook).
  function aimHeld() { return !!(aims[live] && !aims[live].hand); }
  // The parent page puts this together with whether the canvas is open, and tells the server. Only once
  // the camera has come to rest and only when the answer changed: a flight is one report, not sixty.
  const VIEW_SETTLE_MS = 450;
  let viewT = 0, viewSaid = null;
  // THE FRAME HE WAS LOOKING AT, read when the view last settled, never at the moment of a change (2026-11-20, the
  // repack page test): a frame that grows past the one on his screen covers the view's centre by the time layout()
  // runs, so reading the screen then named no frame and the board slid 1933 px under the camera. layout() follows this
  // one; it is re-read on every settled move and forgotten on a lane switch.
  let seenFrame = null;
  function viewMoved() {
    clearTimeout(viewT);
    viewT = setTimeout(() => { if (!flight) seenFrame = frameInView(); paintSteps(); tellView(); gateAnims(); },
                       VIEW_SETTLE_MS);
  }
  // The one frame he is looking at on the live lane, or null (focusedFrameOf): what `canvas_view` reports, and
  // where a step goes on from.
  function frameInView() {
    if (!portReady() || !cards) return null;
    const rows = [];
    for (const [id, { el }] of cards) {
      const b = el.getBoundingClientRect();
      rows.push({ id, left: b.left, top: b.top, right: b.right, bottom: b.bottom });
    }
    return focusedFrameOf(rows, view.getBoundingClientRect(), viewAim(), aimHeld());
  }
  function tellView() {
    if (window.parent === window || SHOT !== null) return;
    if (flight) { viewMoved(); return; }
    const frame = frameInView();
    // The canvas, hidden, still says its view: the parent reports null while it is closed, and the moment it
    // opens this is already known. (Nothing to read at a 0x0 port.)
    const said = JSON.stringify([live, frame]);
    if (said === viewSaid) return;
    viewSaid = said;
    try { window.parent.postMessage({ type: "cb-view", lane: live, frame }, location.origin); } catch (_) {}
  }

  function extent() {
    // The union of every card, in canvas space.
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const { el } of cards.values()) {
      const x = el.offsetLeft, y = el.offsetTop;
      x0 = Math.min(x0, x); y0 = Math.min(y0, y);
      x1 = Math.max(x1, x + el.offsetWidth); y1 = Math.max(y1, y + el.offsetHeight);
    }
    if (!isFinite(x0)) return null;
    return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }

  // Spec 007: a long move ZOOMS OUT, travels, and zooms back in — the way a map
  // does — because a straight interpolation across a big canvas reads as a cut
  // and throws away the spatial relationship, which is the only thing a canvas
  // buys over a list. A short hop stays a direct move; flying out and back for
  // a neighbour is theatre.
  const FLIGHT_MS = 600, HOP_MS = 350;
  let flight = null;

  function cancelFlight() {
    if (flight) { cancelAnimationFrame(flight); flight = null; }
    flightEnds = 0;
  }

  function flyTo(target) {
    cancelFlight();
    // A HIDDEN DOCUMENT RUNS NO ANIMATION FRAME (JJ, his phone's screen off: "You didn't focus
    // the frame"). The flight below moves `cam` only inside requestAnimationFrame, so a look that came while the
    // screen was off left `cam` on the old frame, and that stale camera is what this page parks when the UI frame
    // re-points it on wake. Nobody is watching a flight: land at once.
    if (document.hidden) { cam = { ...target }; apply(false); report(); return; }
    const port = view.getBoundingClientRect();
    const from = { ...cam };
    // Canvas-space centres of both endpoints; the dip is whatever scale shows
    // both at once, and never further out than that.
    const c0 = { x: (port.width / 2 - from.x) / from.k, y: (port.height / 2 - from.y) / from.k };
    const c1 = { x: (port.width / 2 - target.x) / target.k,
                 y: (port.height / 2 - target.y) / target.k };
    const span = Math.hypot(c1.x - c0.x, c1.y - c0.y);
    const both = Math.min(port.width, port.height) / Math.max(span + 1, 1);
    const low = Math.min(from.k, target.k, Math.max(both, 0.05));
    // A hop is a move that is already mostly on screen, or barely a scale change.
    const hop = span * Math.min(from.k, target.k) < Math.min(port.width, port.height);
    if (hop || low >= Math.min(from.k, target.k) * 0.9) {
      cam = { ...target };
      apply(true);
      flightEnds = performance.now() + HOP_MS;
      setTimeout(report, HOP_MS + 40);
      return;
    }
    const t0 = performance.now();
    flightEnds = t0 + FLIGHT_MS;
    const ease = t => t < .5 ? 4*t*t*t : 1 - Math.pow(-2*t + 2, 3) / 2;
    const step = now => {
      const t = Math.min(1, (now - t0) / FLIGHT_MS);
      const e = ease(t);
      // Scale dips to `low` at the midpoint, then recovers: out, across, in.
      const dip = Math.sin(Math.PI * t);
      const k = Math.exp(Math.log(from.k) * (1 - e) + Math.log(target.k) * e)
              * Math.pow(low / Math.min(from.k, target.k), dip);
      const cx = c0.x + (c1.x - c0.x) * e, cy = c0.y + (c1.y - c0.y) * e;
      cam = { k, x: port.width / 2 - cx * k, y: port.height / 2 - cy * k };
      stage.style.transition = "none";
      stage.style.transform = `translate(${cam.x}px, ${cam.y}px) scale(${cam.k})`;
      zoomTag.textContent = Math.round(cam.k * 100) + "%";
      zoomTag.classList.add("show");
      if (t < 1) { flight = requestAnimationFrame(step); }
      else { flight = null; clearTimeout(tagTimer);
             tagTimer = setTimeout(() => zoomTag.classList.remove("show"), 1200);
             report(); }
    };
    flight = requestAnimationFrame(step);
  }

  function frameBox(box, animate, margin = 16) {
    // Scale to FILL the viewport, up as well as down. A small drawing sitting
    // at 100% in the middle of a big window is the bug, not the safe default.
    // Margin is tight and the cap is 8× (raised from 4×): a small diagram should
    // use the canvas, not float in it (JJ: "the frame does not take
    // the full available canvas").
    const port = view.getBoundingClientRect();
    if (!box || !box.w || !box.h) return;
    if (!portReady()) { focusWhenShown = true; return; }
    const k = Math.max(0.05, Math.min(
      (port.width - margin) / box.w, (port.height - margin) / box.h, 8));
    cam = {
      k,
      x: port.width / 2 - (box.x + box.w / 2) * k,
      y: port.height / 2 - (box.y + box.h / 2) * k,
    };
    apply(animate);
  }

  function fit(animate) { delete aims[live]; frameBox(extent(), animate); }   // the whole board: not aimed at one

  function renderedCam() {
    // The camera as RENDERED right now (the computed matrix, which tracks a CSS transition
    // mid-flight), falling back to `cam` — see boxOf for why the target is the wrong divisor.
    const m = getComputedStyle(stage).transform;
    if (m && m.startsWith("matrix(")) {
      const v = m.slice(7, -1).split(",").map(Number);
      if (v.length === 6 && v.every(isFinite) && v[0] > 0) return { k: v[0], x: v[4], y: v[5] };
    }
    return { k: cam.k, x: cam.x, y: cam.y };
  }

  function boxOf(el) {
    // An element's box in CANVAS space, whatever the camera is doing. The element's rect is what is
    // RENDERED right now, so divide by the RENDERED transform (the computed matrix, which tracks a
    // CSS transition mid-flight), not by `cam` — `apply(true)` sets `cam` to the TARGET at once, and
    // measuring against the target during the 0.35s glide landed the camera off its frame (JJ:
    // "whenever I open it, it kind of sometimes scrolls off screen").
    const b = el.getBoundingClientRect();
    const port = view.getBoundingClientRect();
    const { k, x, y } = renderedCam();
    return {
      x: (b.left - port.left - x) / k,
      y: (b.top - port.top - y) / k,
      w: b.width / k,
      h: b.height / k,
    };
  }

  // The canvas is created with the parent page and stays display:none until he opens it, so for
  // most of its life the viewport measures 0x0. Camera maths against a 0x0 port lands at the 5% zoom
  // floor with the frame on the top-left corner — and that bad camera was then KEPT (parked per lane,
  // and no longer the untouched default that triggers a re-focus), so the canvas opened on empty
  // space. Every framing function now refuses while the port is not really there; the focus it
  // skipped is replayed the moment the canvas becomes visible (the #view ResizeObserver below).
  function portReady() {
    const p = view.getBoundingClientRect();
    return p.width > 40 && p.height > 40;
  }
  let focusWhenShown = false;

  // The FR1/FR2 fork (spec 018): CONTAIN the whole frame down to this fraction of its authored
  // size; below it, a whole-frame view is too small to be worth it, so a genuinely long DOCUMENT
  // fits its width and parks at the top instead (reading position, pan down). This is the "diagram
  // vs long document" decision, made by SCALE — the page owns it (TC2), and it is the ONE knob.
  //
  // Lowered from 0.62 to 0.30 on 2026-09-11. At 0.62 a frame merely TALLER than wide — a status
  // board, contain-scale ~0.44 measured in a 1280x800 window — fell below the floor and was
  // width-filled, so its top and bottom ran off screen and JJ could not see the whole thing
  // ("frames that have a lot more height than width ... do not allow me to see the full height").
  // Measured (scripts/framefit.py): tall/wide diagrams and boards contain at 0.42-0.52 and a
  // genuinely long markdown document contains at ~0.07 — so 0.30 sits with clear margin between the
  // two clusters, containing the diagrams (FR1) while the long document still falls back (FR2).
  const READABLE = 0.30;

  // ...AND BY LEGIBILITY (JJ, a ~80-line markdown handoff after `point --look`: "It's
  // too small to read and it's not making use of the full width available in the canvas ... I want you
  // to make full use of the available width"). Scale alone let a medium document contain at ~0.35-0.4:
  // the whole card fitted vertically as a narrow column of 5px text in wide empty margins, and the say
  // gate — measured at the same scale — refused it. So containing also needs the frame's smallest text
  // to stay at or above the say gate's floor (config.CANVAS_READABLE_PX, stamped in by page.py — ONE
  // number, so the camera and the gate cannot disagree). A frame that would contain below it is read
  // like a long document: width-fitted and parked at the top. A tall board whose text still reads whole
  // keeps containing (the 2026-09-11 fix above).
  const READABLE_PX = __READABLE_PX__;

  function containsWhole(across, whole, minFont) {
    // Contain (show the whole frame) or width-fit + park at the top? `across` is the width-fit scale,
    // `whole` the contain scale, `minFont` the frame's smallest canvas-space text (null = no text).
    if (whole < READABLE) return false;   // spec 018 FR2: too small to be worth a whole view
    if (whole >= across) return true;     // width binds anyway: contain IS the width fit, centred
    return minFont == null || minFont * whole >= READABLE_PX;
  }

  // ---- spec 019: per-frame font legibility ----------------------------------------------------
  // The page is the only thing that knows the rendered text sizes AND the contain fit (TC1), so it
  // measures, on the same `report()` beat it already sends geometry and the viewport, each frame's
  // EFFECTIVE minimum font: its smallest text element, times the scale a `look` would CONTAIN the
  // frame at on his screen (spec 018's fit). The agent that drew it reads that back and knows whether
  // the frame will be readable before JJ ever focuses it.
  //
  // FOCUS_MARGIN is the gutter `look` leaves around a focused frame (`zoomTo(el, 80)` — the `look`
  // event handler below passes 80), so the fit scale reported here is the scale `look` actually
  // applies, never a second inferable number (NFR1).
  const FOCUS_MARGIN = 80;

  function fitScaleFor(w, h, minFont) {
    // The scale `look` (zoomTo with FOCUS_MARGIN) lands a w×h CANVAS-space box at in the current
    // viewport — BOTH of zoomTo's branches, decided by the SAME containsWhole (with the same smallest
    // font), so the say gate reads the zoom the camera actually uses. Reporting the contain scale for a
    // frame `look` width-fits (a 0.07 overview, or a 0.35 column of 5px text) refused documents he
    // reads fine at the top (2026-10-22: a markdown email refused at "8.7px at the zoom look lands on").
    const port = view.getBoundingClientRect();
    if (!w || !h) return null;
    const across = (port.width - FOCUS_MARGIN) / w;
    const whole = Math.min(across, (port.height - FOCUS_MARGIN) / h);
    if (containsWhole(across, whole, minFont)) return Math.max(0.05, Math.min(whole, 8));
    return Math.min(across, 8);
  }

  function renderedFontPx(el, k) {
    // One text element's font size in CANVAS space (stage scale 1) — the camera divided out, so the
    // caller can multiply by the predictive fit scale to get the on-screen size when focused.
    // Measured from the element's OWN geometry (its screen box over its local box) so SVG viewBox
    // scaling, mermaid's intrinsic sizing and a body `zoom` are all captured with no per-kind special
    // case: font-size is in the same local space as that box, so the ratio cancels cleanly and the
    // result is the true rendered px whatever the drawing's internal scale.
    const local = parseFloat(getComputedStyle(el).fontSize) || 0;
    if (!local) return 0;
    const rect = el.getBoundingClientRect();
    if (!rect.height) return 0;
    let screenPerLocal;
    if (el.getBBox) {                        // SVG text: getBBox is in user units
      let bb; try { bb = el.getBBox(); } catch (_) { return 0; }
      if (!bb || !bb.height) return 0;
      screenPerLocal = rect.height / bb.height;
    } else {                                 // HTML: offsetHeight is the same box in local px
      const oh = el.offsetHeight || 0;
      if (!oh) return 0;
      screenPerLocal = rect.height / oh;
    }
    // `k` is the RENDERED camera scale (renderedCam), not `cam.k`: `look` measures this mid-glide
    // (zoomTo), when `cam` is already the target and the element still renders at the old zoom.
    return local * screenPerLocal / k;
  }

  function minFontPx(bodyEl) {
    // The SMALLEST rendered text in the frame's BODY (KD3 — the worst-case glyph decides readability,
    // not the average; the title BAR is chrome held at a fixed size, so it is excluded — the caller
    // passes `.body`). Measured on THE TEXT HE CAN SEE: each element holding a non-blank text node of its
    // own, at its own size. Never a container by the size it inherits: a card's root div with no font set
    // and every word in 38 px children read the canvas's 15 px, and the say gate refused good cards on his
    // phone (scripts/phone_fit.py explained it). Any tag counts, so a 13 px <small> caption still reads small.
    // Not counted: the text of a style or script block (code, not words), and an element he cannot see
    // (display none or laid out to nothing, visibility hidden, opacity 0 on it or on any ancestor in the card).
    if (!bodyEl) return null;
    // A live frame's text is inside its iframe, out of reach: it reports its own smallest font (cb-live-size).
    const lf = bodyEl.querySelector && bodyEl.querySelector(":scope > iframe.live");
    if (lf) return lf.dataset.minFont ? Number(lf.dataset.minFont) : null;
    const TEXT_NOT_READ = new Set(["STYLE", "SCRIPT", "TEMPLATE", "NOSCRIPT", "TITLE"]);
    const holders = new Set();
    (function walk(node) {
      for (const n of node.childNodes || []) {
        if (n.nodeType === 3) { if ((n.textContent || "").trim()) holders.add(node); }
        // Opacity is not inherited, so a transparent element hides its whole subtree with every child still at
        // opacity 1: the walk does not go into it.
        else if (n.nodeType === 1 && !TEXT_NOT_READ.has(n.tagName.toUpperCase())
                 && Number(getComputedStyle(n).opacity) !== 0) walk(n);
      }
    })(bodyEl);
    holders.delete(bodyEl);   // as before, the body's own loose text is not measured: only elements inside it
    let min = Infinity;
    const k = renderedCam().k;
    for (const el of holders) {
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden" || Number(cs.opacity) === 0) continue;
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const fs = renderedFontPx(el, k);
      if (fs > 0) min = Math.min(min, fs);
    }
    return isFinite(min) ? min : null;
  }

  // ---- pictures sharp enough to zoom into ------------------------------------------------------
  // JJ: "the goal of having a canvas is to be able to zoom in, and there's no point
  // on zooming in into a pixelated picture ... So we need to include high resolution ones." Beside the
  // min font, `report()` names the frame's WORST picture when it has fewer pixels than it shows at the
  // zoom `look` lands on, zoomed in LOW_RES_ZOOM times, on this screen's devicePixelRatio. `imgs` are
  // `{src, nw, nh, cw, ch}`: natural size, and CANVAS-space size (camera divided out). Vector pictures
  // scale, and an unloaded one has no size yet, so both are skipped. Null when every picture is fine.
  const LOW_RES_ZOOM = 2;
  function imageNeed(imgs, fit, dpr) {
    let worst = null, worstRatio = 1;
    for (const im of imgs || []) {
      const src = String(im.src || "");
      if (!im.nw || !im.nh || !im.cw || !im.ch) continue;
      if (/^data:image[/]svg/i.test(src) || /[.]svg([?#]|$)/i.test(src)) continue;
      const needs = [Math.ceil(im.cw * fit * LOW_RES_ZOOM * dpr), Math.ceil(im.ch * fit * LOW_RES_ZOOM * dpr)];
      const ratio = Math.min(im.nw / needs[0], im.nh / needs[1]);
      if (ratio < worstRatio) {
        worstRatio = ratio;
        const name = src.startsWith("data:") ? "an inline picture" : src.split("?")[0].split("#")[0].split("/").pop();
        worst = { src: name, natural: [im.nw, im.nh], needs };
      }
    }
    return worst;
  }

  // ---- a frame the canvas's shape --------------------------------------------------------------
  // A frame he called too tall is a rule, not a taste. How many canvas heights a w x h frame is when its width
  // fills a cw x ch canvas: 1 is the canvas's own shape. Much taller fails whichever way `look` lands: contain
  // shrinks a column of pictures to a strip, width-fit turns a document into scrolling. The CLI judges it
  // against CANVAS_TALL_X. Null when either box has no size yet.
  function tallX(w, h, cw, ch) {
    if (!w || !h || !cw || !ch) return null;
    return Math.round((h / w) / (ch / cw) * 10) / 10;
  }
  // How much of a frame's height its pictures take: the union of their [top, bottom] spans (canvas space, from the
  // card's top) over the card's height, so two pictures side by side count once. A tall markdown frame that is
  // mostly pictures is a gallery, not a document he reads from the top: the frame he called too tall was markdown,
  // twelve pictures under headings. Null with no height.
  function imageShare(spans, h) {
    if (!h) return null;
    const s = (spans || []).filter((p) => p[1] > p[0]).sort((a, b) => a[0] - b[0]);
    let total = 0, end = -Infinity;
    for (const p of s) {
      if (p[1] <= end) continue;
      total += p[1] - Math.max(p[0], end);
      end = p[1];
    }
    return Math.round(Math.min(1, total / h) * 100) / 100;
  }

  // ---- text readable against what is behind it -------------------------------------------------
  // Black text over a black background is a frame drawn for the other theme, and he cannot read it. Only this
  // page knows the colours it is showing, so `report()` names each frame's worst text: its colour against the
  // colour painted behind it, as a WCAG contrast ratio. The CLI judges it against CANVAS_CONTRAST_MIN. Colours
  // are [r, g, b, a], channels 0-255 and alpha 0-1; `cssColor` reads what getComputedStyle returns (and hex),
  // and is null for anything that is not one flat colour (a gradient, a pattern, `none`).
  function cssColor(s) {
    s = String(s || "").trim().toLowerCase();
    if (s[0] === "#") {
      let h = s.slice(1);
      if (h.length === 3 || h.length === 4) h = h.split("").map((c) => c + c).join("");
      if (!/^[0-9a-f]{6}([0-9a-f]{2})?$/.test(h)) return null;
      const n = (i) => parseInt(h.slice(i, i + 2), 16);
      return [n(0), n(2), n(4), h.length === 8 ? Math.round(n(6) / 255 * 1000) / 1000 : 1];
    }
    const m = s.match(/^(rgba?|color)[(](.*)[)]$/);
    if (!m) return null;
    let body = m[2].trim(), unit = 1;
    if (m[1] === "color") {
      if (!body.startsWith("srgb ")) return null;   // another colour space: not judged rather than misjudged
      body = body.slice(5);
      unit = 255;
    }
    const halves = body.split("/");
    const parts = halves[0].split(/[ ,]+/).filter(Boolean);
    if (parts.length < 3) return null;
    const alpha = halves.length > 1 ? halves[1].trim() : parts[3];
    const chan = (v) => v.endsWith("%") ? parseFloat(v) * 2.55 : parseFloat(v) * unit;
    const out = parts.slice(0, 3).map((v) => Math.round(chan(v) * 1000) / 1000);
    out.push(alpha === undefined ? 1 : alpha.endsWith("%") ? parseFloat(alpha) / 100 : parseFloat(alpha));
    return out.some((v) => !isFinite(v)) ? null : out;
  }
  function overColor(top, under) {
    const a = top[3] + under[3] * (1 - top[3]);
    if (!a) return [0, 0, 0, 0];
    const c = (i) => (top[i] * top[3] + under[i] * under[3] * (1 - top[3])) / a;
    return [c(0), c(1), c(2), a];
  }
  // `layers` top first, each composited over the one under it, down to `base` (the page's own background).
  function behindColor(layers, base) {
    let c = base[3] >= 1 ? base : overColor(base, [255, 255, 255, 1]);
    for (let i = layers.length - 1; i >= 0; i--) c = overColor(layers[i], c);
    return c;
  }
  function luminance(c) {
    const lin = (v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * lin(c[0]) + 0.7152 * lin(c[1]) + 0.0722 * lin(c[2]);
  }
  // Text with alpha shows blended into what is behind it, so it is judged as it shows.
  function contrastRatio(fg, bg) {
    if (bg[3] < 1) bg = overColor(bg, [255, 255, 255, 1]);
    if (fg[3] < 1) fg = overColor(fg, bg);
    const a = luminance(fg), b = luminance(bg);
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  }
  // `samples` are {fg, bg, text}; a null fg or bg is text over a picture, a gradient or a pattern: counted as
  // unmeasured, never as a pass. `ratio` is null when nothing in the frame could be measured.
  function worstContrast(samples) {
    let worst = null, unmeasured = 0;
    for (const s of samples || []) {
      if (!s.fg || !s.bg) { unmeasured++; continue; }
      const bg = s.bg[3] >= 1 ? s.bg : overColor(s.bg, [255, 255, 255, 1]);
      const fg = s.fg[3] >= 1 ? s.fg : overColor(s.fg, bg);
      const r = contrastRatio(fg, bg);
      if (!worst || r < worst.r) worst = { r, fg, bg, text: s.text };
    }
    const hex = (c) => "#" + c.slice(0, 3).map((v) => Math.round(v).toString(16).padStart(2, "0")).join("");
    if (!worst) return { ratio: null, unmeasured };
    return { ratio: Math.round(worst.r * 100) / 100, fg: hex(worst.fg), bg: hex(worst.bg),
             text: String(worst.text || "").slice(0, 40), unmeasured };
  }
  // The DOM half: each text run in a frame's BODY (capped), its own colour (`fill` for SVG text), and what is
  // behind it: up its ancestors to the first opaque background, and inside an SVG the filled shapes painted
  // before it under its centre. A CSS background picture or gradient, or a url() fill, is not judged. Memoised
  // per frame render and theme, so a re-layout that moved nothing costs nothing.
  const CONTRAST_MAX_TEXTS = 400;
  const contrastSeen = new WeakMap();
  function textContrast(bodyEl) {
    if (!bodyEl || bodyEl.querySelector(":scope > iframe")) return null;   // live and anim frames draw out of reach
    const dark = matchMedia("(prefers-color-scheme: dark)").matches;
    const key = (dark ? "d" : "l") + bodyEl.getElementsByTagName("*").length;
    const first = bodyEl.firstElementChild;
    const memo = first && contrastSeen.get(first);
    if (memo && memo.key === key) return memo.val;
    const base = cssColor(getComputedStyle(document.body).backgroundColor) || [255, 255, 255, 1];
    const shapesOf = new Map();
    function shapesUnder(root, anchor, x, y) {
      let shapes = shapesOf.get(root);
      if (!shapes) {
        shapes = [...root.querySelectorAll("rect, circle, ellipse, path, polygon, polyline")].map((sh) => {
          const cs = getComputedStyle(sh);
          return { sh, box: sh.getBoundingClientRect(), fill: cs.fill,
                   op: (parseFloat(cs.fillOpacity) || 0) * (parseFloat(cs.opacity) || 0),
                   shown: cs.display !== "none" && cs.visibility !== "hidden" };
        });
        shapesOf.set(root, shapes);
      }
      const out = [];
      for (let i = shapes.length - 1; i >= 0; i--) {
        const s = shapes[i], b = s.box;
        if (!s.shown || s.fill === "none" || s.op <= 0 || s.sh.contains(anchor)) continue;
        if (!(anchor.compareDocumentPosition(s.sh) & Node.DOCUMENT_POSITION_PRECEDING)) continue;   // painted over it
        if (x < b.left || x > b.right || y < b.top || y > b.bottom) continue;
        // A circle, a path: its box is not its fill. Map the point into its user space from its own two boxes
        // (the same ratio renderedFontPx uses), so the camera's transform needs no special case.
        if (s.sh.localName !== "rect" && s.sh.isPointInFill && s.sh.getBBox) {
          try {
            const bb = s.sh.getBBox();
            if (bb.width && bb.height && b.width && b.height) {
              const p = new DOMPoint(bb.x + (x - b.left) * bb.width / b.width, bb.y + (y - b.top) * bb.height / b.height);
              if (!s.sh.isPointInFill(p)) continue;
            }
          } catch (_) { /* measured by its box */ }
        }
        const c = cssColor(s.fill);
        if (!c) return null;                       // a gradient or a pattern under the text
        c[3] *= Math.min(1, s.op);
        out.push(c);
        if (c[3] >= 1) break;
      }
      return out;
    }
    function behind(el, x, y) {
      const layers = [];
      let node = el;
      while (node && node !== document.documentElement) {
        if (node instanceof SVGElement) {
          let root = node;
          while (root.ownerSVGElement) root = root.ownerSVGElement;
          if (root !== node) {
            const under = shapesUnder(root, node, x, y);
            if (under === null) return null;
            layers.push(...under);
            if (under.length && under[under.length - 1][3] >= 1) return layers;
          }
          node = root;                             // the outer <svg> can carry a CSS background like any element
        }
        const s = getComputedStyle(node);
        if (s.backgroundImage && s.backgroundImage !== "none") return null;   // a picture or a gradient
        const bg = cssColor(s.backgroundColor);
        if (bg && bg[3] > 0) {
          layers.push(bg);
          if (bg[3] >= 1) return layers;
        }
        node = node.parentElement;
      }
      return layers;
    }
    const samples = [], seen = new Set();
    const walker = document.createTreeWalker(bodyEl, NodeFilter.SHOW_TEXT);
    for (let t = walker.nextNode(); t && samples.length < CONTRAST_MAX_TEXTS; t = walker.nextNode()) {
      const text = t.nodeValue.trim();
      const el = t.parentElement;
      if (!text || !el || seen.has(el)) continue;
      seen.add(el);
      if (el.closest("style, title, desc, defs, metadata, clipPath, mask, marker, symbol, pattern")) continue;
      const cs = getComputedStyle(el);
      if (cs.display === "none" || cs.visibility === "hidden" || cs.opacity === "0") continue;
      const r = el.getBoundingClientRect();
      if (!r.width || !r.height) continue;
      const isSvg = el instanceof SVGElement;
      let fg = cssColor(isSvg ? cs.fill : cs.color);
      if (fg && isSvg) fg[3] *= Math.min(1, parseFloat(cs.fillOpacity) || 0);
      if (fg && !fg[3]) fg = null;                 // transparent text is a picture's (background-clip: text)
      const layers = behind(el, r.left + r.width / 2, r.top + r.height / 2);
      samples.push({ fg, bg: layers ? behindColor(layers, base) : null, text });
    }
    const val = samples.length ? worstContrast(samples) : null;
    if (first) contrastSeen.set(first, { key, val });
    return val;
  }

  function zoomTo(el, margin = 24, fly = false) {
    // Hidden: remember THIS target (spec 037). A bare focusWhenShown replays as "the latest edit",
    // which is not what an explicit look asked for.
    // Returns whether the camera moved: a target with no size yet frames nothing (mizar's N1, vela).
    if (!portReady()) { lookWhenShown = { el, margin }; return false; }
    const box = boxOf(el);
    const port = view.getBoundingClientRect();
    if (!box.w || !box.h) return false;
    const across = (port.width - margin) / box.w;
    const whole = Math.min(across, (port.height - margin) / box.h);
    // The frame's own body when `el` is a card; a pointed-at element inside one measures itself.
    const minFont = minFontPx(el.querySelector(":scope > .body") || el);
    if (containsWhole(across, whole, minFont)) {
      if (fly) { flyTo(camFor(box, margin)); } else { frameBox(box, true, margin); }
      return true;
    }
    // Too tall to show whole AND read. Fit the width and park at the top —
    // reading position. He pans down with the canvas, which is the scrollbar.
    const k = Math.min((port.width - margin) / box.w, 8);
    const target = { k, x: port.width / 2 - (box.x + box.w / 2) * k,
                     y: margin / 2 - box.y * k };
    if (fly) flyTo(target); else { cam = target; apply(true); }
    return true;
  }

  function camFor(box, margin) {
    const port = view.getBoundingClientRect();
    const k = Math.max(0.05, Math.min((port.width - margin) / box.w,
                                      (port.height - margin) / box.h, 8));
    return { k, x: port.width / 2 - (box.x + box.w / 2) * k,
             y: port.height / 2 - (box.y + box.h / 2) * k };
  }

  view.addEventListener("wheel", e => {
    // His editor scrolls its own text; a wheel there is never a canvas zoom.
    if (e.target.closest && e.target.closest(".card[data-frame] > .editor")) return;
    e.preventDefault();
    tellTouched();
    cancelFlight();                    // the human always wins an in-flight move
    handCancelsLook("wheel");          // …and a look still waiting for its frame, or following its card
    looksDone();                       // …and a look replayed on a reconnect
    stage.style.transition = "none";
    const port = view.getBoundingClientRect();
    const mx = e.clientX - port.left, my = e.clientY - port.top;
    const k = Math.max(0.05, Math.min(6, cam.k * Math.exp(-e.deltaY * 0.0015)));
    cam.x = mx - (mx - cam.x) * (k / cam.k);
    cam.y = my - (my - cam.y) * (k / cam.k);
    cam.k = k;
    apply(false);
    clearTimeout(window._rt);
    window._rt = setTimeout(report, 250);
  }, { passive: false });

  let drag = null;

  // ---- pinch-zoom (touch) ----------------------------------------------
  // Two fingers zoom the camera about their midpoint (and pan by it) in BOTH pan and draw modes, so
  // a phone can zoom into a sketch without leaving the pen. `touch-action: none` stops the browser
  // doing this for us, so we track the raw pointers and drive the same `cam` the wheel handler does.
  // Registered BEFORE the pan and draw handlers so `pts` is already updated when their
  // `pts.size >= 2` guards run — a second finger then turns a pan, or a half-drawn stroke, into a
  // pinch cleanly. JJ: two-finger zoom did nothing on the phone.
  const pts = new Map();          // every active canvas pointer: id -> {x, y} in client coords
  let pinch = null;               // set when the 2nd finger lands: start distance, anchor, and k

  function pinchStart() {
    const [a, b] = [...pts.values()];
    const port = view.getBoundingClientRect();
    const mx = (a.x + b.x) / 2 - port.left, my = (a.y + b.y) / 2 - port.top;
    // The canvas-space point under the initial midpoint; held under the (moving) midpoint as they
    // zoom, which is zoom-about-the-pinch and two-finger pan at once.
    pinch = { dist: Math.hypot(a.x - b.x, a.y - b.y) || 1,
              ax: (mx - cam.x) / cam.k, ay: (my - cam.y) / cam.k, k: cam.k };
    // A pinch is neither a pan nor a stroke: drop whatever the first finger began so it neither
    // commits a stray line nor keeps panning under the zoom.
    drag = null; view.classList.remove("dragging");
    if (inking) { curStroke = null; inking = false; renderInk(); }
  }

  function pinchMove() {
    const [a, b] = [...pts.values()];
    const port = view.getBoundingClientRect();
    const dist = Math.hypot(a.x - b.x, a.y - b.y) || 1;
    const mx = (a.x + b.x) / 2 - port.left, my = (a.y + b.y) / 2 - port.top;
    cancelFlight();                 // the human always wins an in-flight move
    handCancelsLook("pinch");
    looksDone();
    cam.k = Math.max(0.05, Math.min(6, pinch.k * dist / pinch.dist));
    cam.x = mx - pinch.ax * cam.k;
    cam.y = my - pinch.ay * cam.k;
    apply(false);
  }

  view.addEventListener("pointerdown", e => {
    if (e.target.closest("#tools, #steps")) return;
    // A PRIMARY pointer going down means no other finger is on the glass, so anything still in `pts` is a
    // ghost (JJ: "If I just move with one finger, it zooms, and two fingers does
    // nothing"). A frame re-rendered under his finger takes the touched node out of the document, so its
    // lift never bubbles to #view and the finger stayed here: one real finger then pinched against it, and
    // two made three, which never starts a pinch. More often since the canvas stays open while agents draw.
    if (e.isPrimary) { pts.clear(); pinch = null; }
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pts.size === 2) { e.preventDefault(); pinchStart(); }
  }, { passive: false });
  view.addEventListener("pointermove", e => {
    if (!pts.has(e.pointerId)) return;
    pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (pts.size >= 2 && pinch) { e.preventDefault(); pinchMove(); }
  }, { passive: false });
  const dropPinchPointer = e => {
    if (!pts.delete(e.pointerId)) return;
    // Back to one finger: pan/draw resumes on the next fresh touch. The frame he let go on is read by endDrag, which
    // every pointerup and pointercancel runs, a lifted finger included (planting that read out turned the after-pinch
    // test red, so no second read here).
    if (pts.size < 2) pinch = null;
  };
  view.addEventListener("pointerup", dropPinchPointer);
  view.addEventListener("pointercancel", dropPinchPointer);

  // His hand on the canvas never reaches the parent document's listeners: he is on this page.
  function tellTouched() {
    if (window.parent === window) return;
    try { window.parent.postMessage({ type: "cb-view-touch" }, location.origin); } catch (_) {}
  }
  view.addEventListener("pointerdown", tellTouched);
  // The mouse moving over the canvas or the wheel turning on it is his hand too, and the canvas fills most of the
  // page. Only a real move (not the same screen point again, not the first sight of the cursor), and at most once a
  // second from here: the parent throttles hands again.
  let movedAtX = null, movedAtY = null, movedSent = 0;
  function tellMoved(e) {
    if (e.type === "pointermove") {
      const first = movedAtX === null, still = e.screenX === movedAtX && e.screenY === movedAtY;
      movedAtX = e.screenX; movedAtY = e.screenY;
      if (first || still) return;
    }
    if (Date.now() - movedSent < 1000) return;
    movedSent = Date.now();
    tellTouched();
  }
  view.addEventListener("pointermove", tellMoved, { passive: true });
  view.addEventListener("wheel", tellMoved, { passive: true });
  // Escape closes the canvas, and that is the parent's to do. Once he has clicked in here the key comes to
  // this document, not to the parent's listener. Whether it means anything is the parent's call too.
  window.addEventListener("keydown", e => {
    if (e.key !== "Escape") return;
    // His editor owns Esc (it cancels an unchanged edit), and a frame he is reading leaves read mode first:
    // neither closes the canvas from under him.
    if (e.target && e.target.closest && e.target.closest(".card[data-frame] > .editor")) return;
    if (reading) { stopReading(); return; }
    if (window.parent === window) return;
    try { window.parent.postMessage({ type: "cb-canvas-escape" }, location.origin); } catch (_) {}
  });
  // The shortcuts (Space: this canvas, 1-9: a lead, M: mute) are the parent's too, for the same reason.
  // Only this document can see whether he is typing here or holding a modifier, so that is checked here;
  // what a key means is the parent's call (`shortcutOf` in web/index.html). Space's own default, scrolling
  // or clicking a focused toolbar button, is cancelled: the shortcut wins over a focused control.
  function relayShortcutKey(e) {
    if (window.parent === window || e.ctrlKey || e.altKey || e.metaKey) return;
    const t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
    if (!/^([1-9]|m|M| )$/.test(e.key || "")) return;
    if (e.key === " ") e.preventDefault();
    if (e.repeat || e.type === "keyup") return;
    try { window.parent.postMessage({ type: "cb-canvas-key", key: e.key }, location.origin); } catch (_) {}
  }
  window.addEventListener("keydown", relayShortcutKey);
  window.addEventListener("keyup", e => { if (e.key === " ") relayShortcutKey(e); });

  view.addEventListener("pointerdown", e => {
    // A pointerdown on a toolbar button bubbles up to here; capturing it would steal the button's
    // own click (pointer capture retargets the click off the button). So the toolbar owns its taps.
    if (e.target.closest("#tools, #steps")) return;
    if (pts.size >= 2) return;          // two fingers is a pinch-zoom, not a pan
    if (drawMode) return;              // a drawing tool owns the pointer (spec 015); do not pan
    // The frame he is reading selects text, and his editor is a text box: neither pans. A press anywhere else
    // leaves read mode and pans as before.
    if (e.target.closest(".card[data-frame] > .editor")) return;
    // On a phone, text is selected with a long-press, never a drag, and he has no Esc: there a drag still pans in
    // read mode, and a tap on the frame's title bar leaves it (review of f79d329, finding 4).
    if (reading && reading.contains(e.target)) {
      if (e.target.closest(".bar")) stopReading();
      else if (e.pointerType !== "touch") return;
    } else if (reading) stopReading();
    cancelFlight();
    handCancelsLook("touch");
    looksDone();
    stage.style.transition = "none";
    drag = { x: e.clientX - cam.x, y: e.clientY - cam.y, moved: false,
             // a finger in the frame he is reading: a real swipe pans, a finger rolling off a long-press selection
             // doesn't, and what he selected stays selected (second review, finding 2)
             inRead: !!(reading && reading.contains(e.target)), sx: e.clientX, sy: e.clientY };
  });
  view.addEventListener("pointermove", e => {
    if (pts.size >= 2) return;          // a pinch is in progress; the pan is suspended
    if (!drag) return;
    // Only claim the gesture once it has actually moved. A click that never
    // travels should still be able to select, focus or follow a link.
    // The pointer CAPTURE is part of the claim (2026-10-22): taken on pointerdown it retargeted every
    // mouse click to #view, so a link inside a frame never received its click on a computer at all.
    if (!drag.moved) {
      if (drag.inRead && Math.hypot(e.clientX - drag.sx, e.clientY - drag.sy) <= LONG_PRESS_SLOP_PX) return;
      drag.moved = true;
      view.classList.add("dragging");
      try { view.setPointerCapture(e.pointerId); } catch (_) {}
    }
    // Belt and braces: a selection can still be started before `user-select`
    // is consulted on some paths, and a half-highlighted card during a pan is
    // exactly what he reported. Not in the frame he is reading: that selection is his.
    if (!drag.inRead) getSelection()?.removeAllRanges();
    cam.x = e.clientX - drag.x;
    cam.y = e.clientY - drag.y;
    apply(false);
  });
  // His hand lets go: what he is looking at now is the frame a re-pack follows, at once, not after the settle delay
  // (mizar on 7515fe9: a re-pack within ~450 ms of his pan slid 2310 px, following the frame from before the pan).
  // A mouse pan, a finger pan and the end of a pinch all end here: every pointerup and pointercancel runs it.
  const endDrag = () => {
    drag = null; view.classList.remove("dragging"); report();
    if (!flight) seenFrame = frameInView();
  };
  view.addEventListener("pointerup", endDrag);
  view.addEventListener("pointercancel", endDrag);
  // READ MODE: the one frame whose text he can select (CSS `.reading`). Double-click a frame, or long-press it on a
  // phone, to read it; Esc, or a press on anything else, leaves. A double-click on the empty canvas still fits it.
  let reading = null;
  const LONG_PRESS_MS = 500, LONG_PRESS_SLOP_PX = 8;
  function readable(card) {
    return card && card.dataset.kind !== "ink" && !card.querySelector(":scope > .editor");
  }
  function startReading(card) {
    if (reading === card) return;
    stopReading();
    reading = card;
    card.classList.add("reading");
  }
  function stopReading() {
    if (!reading) return;
    reading.classList.remove("reading");
    reading = null;
    const sel = getSelection();
    if (sel && !sel.isCollapsed) sel.removeAllRanges();
  }
  view.addEventListener("dblclick", e => {
    const card = e.target.closest && e.target.closest(".card[data-frame]");
    if (card && card === reading) return;          // a double-click inside it selects a word, as anywhere
    if (readable(card)) { startReading(card); return; }
    if (!card) fit(true);
  });
  let press = null;
  view.addEventListener("pointerdown", e => {
    if (e.pointerType !== "touch") return;
    if (!e.isPrimary) { endPress(); return; }          // a second finger: a pinch, and the held thumb is not a press
    const card = e.target.closest && e.target.closest(".card[data-frame]");
    if (!readable(card) || card === reading) return;
    press = { x: e.clientX, y: e.clientY, timer: setTimeout(() => {
      press = null;
      if (pts.size >= 2) return;
      drag = null; view.classList.remove("dragging");     // the hold is not a pan
      startReading(card);
    }, LONG_PRESS_MS) };
  });
  view.addEventListener("pointermove", e => {
    if (press && Math.hypot(e.clientX - press.x, e.clientY - press.y) > LONG_PRESS_SLOP_PX) {
      clearTimeout(press.timer); press = null;
    }
  });
  const endPress = () => { if (press) { clearTimeout(press.timer); press = null; } };
  view.addEventListener("pointerup", endPress);
  view.addEventListener("pointercancel", endPress);
  // A resize does NOT refit. Where he is looking is his, and a window resize
  // is not a request to go somewhere else — refitting threw away his place
  // every time the window changed size. It also broke `shot --look`: the
  // headless browser fires a resize while sizing itself, which silently
  // overrode the frame that had just been requested, so the capture came
  // back showing the whole canvas while the server reported the look ok.
  addEventListener("resize", () => report());

  // ---- the drawing layer (spec 015) -------------------------------------
  // His ink, draw-then-submit (KD5). Strokes are captured straight into CANVAS coordinates — the
  // inverse of the camera transform, the same math `boxOf` uses — so a stroke stays glued to
  // whatever it was drawn over even if he pans or zooms between strokes, and the sketch he hands
  // over lands on the shared canvas exactly where the frames are (FR2a/AC5). The agent reads it by
  // screenshot (KD3); the browser only captures and submits, it parses nothing.
  //
  // Pointer/touch, and NOT gated on a secure context — pointer events work over plain http, which
  // is what makes reaching this on a LAN cheaper than voice (TC3). No pressure (KD6).
  const PEN_PX = 3;      // on-screen stroke width; stored in canvas units as PEN_PX / cam.k
  const ERASE_PX = 16;   // on-screen eraser radius
  let drawMode = null;   // null = pan (unchanged), 'pen', or 'erase'
  let strokes = [];      // committed strokes: [{ pts:[{x,y} in canvas coords], w }]
  let curStroke = null;
  let inking = false;

  // The preview lives in canvas space, on top of everything, rebuilt on each move — a human draws a
  // handful of strokes, so a full rebuild is far cheaper than tracking nodes, and it stays correct
  // through pan/zoom for free because it rides #stage.
  const inkLive = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  inkLive.id = "ink-live";
  stage.appendChild(inkLive);

  const toolPen = document.getElementById("tool-pen");
  const toolErase = document.getElementById("tool-erase");
  const toolSend = document.getElementById("tool-send");

  function viewToCanvas(e) {
    const port = view.getBoundingClientRect();
    return { x: (e.clientX - port.left - cam.x) / cam.k,
             y: (e.clientY - port.top - cam.y) / cam.k };
  }

  function strokeD(pts, ox, oy) {
    if (!pts.length) return "";
    // A single tap is `M x y L x y` — with a round linecap that paints a dot rather than nothing.
    const p = pts.map(q => (q.x - ox).toFixed(1) + " " + (q.y - oy).toFixed(1));
    return pts.length === 1 ? ("M" + p[0] + " L" + p[0]) : ("M" + p.join(" L"));
  }

  function strokePath(s, ox, oy) {
    return '<path d="' + strokeD(s.pts, ox || 0, oy || 0) + '" fill="none" stroke="currentColor"'
      + ' stroke-width="' + s.w.toFixed(2) + '" stroke-linecap="round" stroke-linejoin="round"/>';
  }

  function renderInk() {
    const all = curStroke ? strokes.concat([curStroke]) : strokes;
    inkLive.innerHTML = all.map(s => strokePath(s, 0, 0)).join("");
  }

  function eraseAt(p) {
    // Canvas-space hit test: drop any stroke that passes within the eraser radius of the pointer.
    const r = ERASE_PX / cam.k;
    const kept = strokes.filter(s => !s.pts.some(q => Math.hypot(q.x - p.x, q.y - p.y) <= r));
    if (kept.length !== strokes.length) { strokes = kept; renderInk(); }
  }

  view.addEventListener("pointerdown", e => {
    if (!drawMode) return;             // pan mode owns the pointer (handler above)
    if (pts.size >= 2) return;         // two fingers is a pinch-zoom, not a stroke
    if (e.target.closest("#tools, #steps")) return;   // a tap on Send/Erase is not the start of a stroke
    e.preventDefault();
    view.setPointerCapture(e.pointerId);
    inking = true;
    const p = viewToCanvas(e);
    if (drawMode === "erase") { eraseAt(p); return; }
    curStroke = { pts: [p], w: PEN_PX / cam.k };
    renderInk();
  });
  view.addEventListener("pointermove", e => {
    if (pts.size >= 2) return;          // suspended while a pinch-zoom is happening
    if (!drawMode || !inking) return;
    const p = viewToCanvas(e);
    if (drawMode === "erase") { eraseAt(p); return; }
    curStroke.pts.push(p);
    renderInk();
  });
  function endStroke() {
    if (curStroke && curStroke.pts.length) strokes.push(curStroke);
    curStroke = null; inking = false; renderInk();
  }
  view.addEventListener("pointerup", () => { if (drawMode) endStroke(); });
  view.addEventListener("pointercancel", () => { if (drawMode) endStroke(); });

  function setMode(m) {
    drawMode = drawMode === m ? null : m;   // tapping the active tool again returns to pan
    toolPen.classList.toggle("on", drawMode === "pen");
    toolErase.classList.toggle("on", drawMode === "erase");
    view.classList.toggle("inking", !!drawMode);
    // Keep the preview above any frame placed since (a later DOM sibling paints last).
    if (drawMode) stage.appendChild(inkLive);
  }
  toolPen.onclick = () => setMode("pen");
  toolErase.onclick = () => setMode("erase");
  toolSend.onclick = () => submitDrawing();

  async function submitDrawing() {
    if (!strokes.length) return;            // nothing to hand over
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, maxW = 0;
    for (const s of strokes) {
      maxW = Math.max(maxW, s.w);
      for (const q of s.pts) {
        x0 = Math.min(x0, q.x); y0 = Math.min(y0, q.y);
        x1 = Math.max(x1, q.x); y1 = Math.max(y1, q.y);
      }
    }
    // Pad by the stroke width so a mark at the very edge is not clipped by the viewBox.
    const pad = maxW + 4;
    const ox = x0 - pad, oy = y0 - pad;
    const w = (x1 - x0) + pad * 2, h = (y1 - y0) + pad * 2;
    // Author the svg in LOCAL coords (translated by the bbox origin) with a viewBox of the same
    // size, and hand over `at:[ox,oy]` in CANVAS space. Placed there, the local coords map straight
    // back onto the canvas — so the ink lands exactly over the frame it annotates (AC5).
    const paths = strokes.map(s => strokePath(s, ox, oy)).join("");
    const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + w.toFixed(1) + '" height="'
      + h.toFixed(1) + '" viewBox="0 0 ' + w.toFixed(1) + ' ' + h.toFixed(1) + '">' + paths + '</svg>';
    try {
      await fetch("/draw" + withSession(""), { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: svg, at: [ox, oy], title: "sketch" }) });
    } catch (_) {
      return;   // keep the strokes so a failed send can be retried rather than silently lost
    }
    // Draw-then-submit clears the local buffer on send; the ink now lives as a frame on the shared
    // canvas and arrives back over /events like any other frame.
    strokes = []; curStroke = null; renderInk();
    setMode(null);
  }

  // ---- the canvas -------------------------------------------------------

  // WHERE EACH FRAME GOES: READING ORDER (JJ: "it should go top to bottom left to right
  // ... So that if I want to find a specific frame, I know roughly where it should be"; 2026-11-14 11:39:14,
  // creation order, not last-edited: "it should be by created. I agree."). Design:
  // sessions/main.canvas/regulus/reading-order-design.md.
  //
  // `items` arrive in CREATION order (the lane's `order`: an edit keeps its place, a re-show doesn't move
  // it, a delete-then-rewrite is new and goes last). Returns one {at, pin} per item.
  //
  // STICKY (spec 022 FR6 — JJ: "I wouldn't want the whole board to jump every time"): a frame with a
  // position keeps it, so adding, editing or removing a frame never moves another. Ink (his sketch) keeps
  // its spot and blocks nothing: it is drawn on top of what it annotates.
  //
  // One pass in creation order. A frame with no position goes at the END of the reading order so far:
  // right of the frame before it, top-aligned in its row, if it fits within the row width W and clears
  // everything; else it starts a new row under every frame before it. It never goes into a gap a delete
  // left, since that would put it before older frames; gaps close at the next re-pack, which already waits
  // until he can't see the board (repackLater). A re-pack clears every position, so the whole lane is laid
  // out afresh in creation order.
  //
  // THE FIRST PINNED FRAME THAT HAS TO MOVE REFLOWS EVERY FRAME AFTER IT, in creation order (mizar,
  // 2026-11-14, on 3891f99): moving only the one in the way sent it to the end. It has to move when an
  // older frame grew over it, or when a frame before it was still rendering (0x0) as it was placed and has
  // now measured. Frames before it never move.
  //
  // W keeps the board about his screen's shape, as the skyline it replaces did (JJ, against a
  // column of frames): of the widths a fresh shelf pack could wrap at, the one a contain fit on this canvas
  // shows largest, and never narrower than the board already is. (The design's sqrt(area x aspect) came out
  // too narrow, because shelves waste the height under short frames: a laptop board read taller than wide.)
  // It is computed from the frames, not stored, so this stays page-only; an append can change it, which
  // moves nothing already placed. Deterministic: the same frames in the same order on the same canvas
  // shape land in the same places.
  function packFrames(items, aspect, gap) {
    const placed = [];
    const hits = (x, y, w, h) => placed.some(r =>
      x < r.x + r.w + gap && x + w + gap > r.x && y < r.y + r.h + gap && y + h + gap > r.y);
    // W: of the row widths a fresh pack could wrap at, the one whose board a contain fit shows largest.
    const sized = items.filter(it => !it.ink && it.w > 0 && it.h > 0);
    const shelfBoard = (W) => {   // a fresh shelf pack of every sized frame at row width W: [width, height]
      let x = 0, y = 0, rowH = 0, bw = 0;
      for (const it of sized) {
        if (x > 0 && x + it.w > W) { y += rowH + gap; x = 0; rowH = 0; }
        bw = Math.max(bw, x + it.w); rowH = Math.max(rowH, it.h); x += it.w + gap;
      }
      return [bw, y + rowH];
    };
    let W = 0, bestCost = Infinity;
    for (let n = 0, run = 0; n < sized.length; n++) {
      run += (n ? gap : 0) + sized[n].w;
      const [bw, bh] = shelfBoard(run);
      const cost = Math.max(bw, bh * aspect);   // the board's size in "screens", as the skyline scored it
      if (cost < bestCost - 0.5) { bestCost = cost; W = run; }
    }
    // A row may always run as wide as the board already is, so an append's W never narrows the rows
    // he has been reading.
    for (const it of items) if (!it.ink && it.at && it.w > 0) W = Math.max(W, it.at[0] + it.w);
    const out = items.map(() => null);
    let reflow = false;
    items.forEach((it, i) => {
      if (it.ink) { out[i] = { at: it.at || [0, 0], pin: false }; return; }
      const { w, h } = it;
      if (!reflow && it.at && !hits(it.at[0], it.at[1], w, h)) {
        out[i] = { at: it.at, pin: false };
        placed.push({ x: it.at[0], y: it.at[1], w, h });
        return;
      }
      let at = [0, 0];
      if (placed.length) {
        const last = placed[placed.length - 1];
        const x = last.x + last.w + gap;
        const below = [0, placed.reduce((b, r) => Math.max(b, r.y + r.h + gap), 0)];
        // The two spots reading order allows: the end of this row, or a new row. Within W the row goes
        // on. Past W it still does when that leaves the board no worse a fit for this screen than a new
        // row would (the skyline's score): frames that arrive one at a time see a W fitted to the few
        // already there, and wrapping at it stacked a laptop's prose frames into a column (mizar,
        // 2138x2536; JJ: "it follows like a vertical pattern").
        const fits = (sx, sy) => {
          let bw = sx + w, bh = sy + h;
          for (const r of placed) { bw = Math.max(bw, r.x + r.w); bh = Math.max(bh, r.y + r.h); }
          return Math.max(bw, bh * aspect);
        };
        if (!hits(x, last.y, w, h) && (x + w <= W || fits(x, last.y) <= fits(below[0], below[1]))) at = [x, last.y];
        else at = below;
      }
      if (it.at && (it.at[0] !== at[0] || it.at[1] !== at[1])) reflow = true;
      out[i] = { at, pin: true };
      placed.push({ x: at[0], y: at[1], w, h });
    });
    return out;
  }

  // Whether pinned frames read in creation order: each one starts a later row than the one before, or
  // the same row further right. A lane laid out before reading order (the skyline's spots) doesn't, and
  // gets one re-pack when he can't see it (mizar, 2026-11-14: "live lanes don't migrate"). A gap a delete
  // left keeps the order, so it never triggers one.
  function outOfReadingOrder(items, spots) {
    let prev = null;
    for (let i = 0; i < items.length; i++) {
      if (items[i].ink || !(items[i].w > 0 && items[i].h > 0)) continue;
      const [x, y] = spots[i].at;
      if (prev && (y < prev[1] || (y === prev[1] && x <= prev[0]))) return true;
      prev = [x, y];
    }
    return false;
  }

  // The camera that keeps a frame where it was on the screen after the frame moved from `before` to `after` (canvas
  // space), or null when it did not move. Pure, so the test runs it.
  // WHERE A CARD SAT BEFORE A PACK, or null when it has never been packed. A card is built at the canvas origin with no
  // place of its own, every card of a reloaded page alike: following one of those from the origin to its packed spot
  // moved a camera restored to where he left it by that card's whole offset, and the neighbour was named after a canvas
  // reload, a session back and a restart.
  function placedAt(el) {
    if (!el || !el.style.left) return null;
    return { x: el.offsetLeft, y: el.offsetTop };
  }
  function followShift(cam, before, after) {
    const dx = after.x - before.x, dy = after.y - before.y;
    if (!dx && !dy) return null;
    return { k: cam.k, x: cam.x - dx * cam.k, y: cam.y - dy * cam.k };
  }

  let migrating = false;   // a re-pack into reading order is running inside layout(): don't start another
  function layout(why) {
    // A halo is drawn over WHERE some elements were, in stage coordinates. Any
    // re-layout — a frame replaced, added, removed — moves or destroys those
    // elements and leaves the box floating over nothing. JJ saw exactly that:
    // "a weird orange box around nothing". A highlight outlives its referent
    // for as long as this is not cleared, which is worse than no highlight. Only the page's own (`:scope > .halo`):
    // a frame's `.halo` is its own business.
    stage.querySelectorAll(":scope > .halo").forEach(n => n.remove());

    const port = view.getBoundingClientRect();
    const aspect = portReady() ? port.width / port.height : BOARD_ASPECT;
    // THE FRAME HE IS LOOKING AT STAYS UNDER HIM (JJ: "I saw that you were showing me this frame,
    // but you didn't speak. Why?"). A frame elsewhere that grows (a copy, a live chart's new version) can re-flow the
    // lane and move every frame after it; with no look in the last 30 s (holdLook) the camera stayed and the board slid
    // under it, so another frame was on his screen. Read which frame is in view before the pack, follow it after.
    // Not mid-flight: a flight is already taking the camera somewhere.
    // The frame he was looking at when the view last settled (seenFrame): read now, a frame that just grew past it
    // already covers the view and hides it. Before any settled reading, the screen as it is.
    const anchorId = portReady() && !flight ? (seenFrame && cards.get(seenFrame) ? seenFrame : frameInView()) : null;
    const anchorEl = anchorId && cards.get(anchorId) ? cards.get(anchorId).el : null;
    const anchorAt = placedAt(anchorEl);
    const items = [];
    for (const id of order) {
      const c = cards.get(id);
      if (!c) continue;
      items.push({ c, w: c.el.offsetWidth, h: c.el.offsetHeight, at: c.at,
                   ink: c.el.dataset.kind === "ink" });
    }
    const spots = packFrames(items, aspect, GAP);
    let shifted = 0, camMoved = false;
    items.forEach(({ c, w, h }, i) => {
      const s = spots[i];
      if (s.pin && w > 0 && h > 0) c.at = s.at;
      const left = s.at[0] + "px", top = s.at[1] + "px";
      if (c.el.style.left && (c.el.style.left !== left || c.el.style.top !== top)) shifted++;
      c.el.style.left = left;
      c.el.style.top = top;
    });
    if (anchorEl && anchorAt && anchorEl.isConnected) {
      const moved = followShift(cam, anchorAt, { x: anchorEl.offsetLeft, y: anchorEl.offsetTop });
      camMoved = Boolean(moved);
      if (moved) {
        // A drag or a pinch in progress sets the camera from an origin it took when it began, so its next move would
        // undo this shift and the frame would jump (mizar on 7515fe9, 1933 px): move that origin with the camera.
        const dx = moved.x - cam.x, dy = moved.y - cam.y;
        if (drag) { drag.x -= dx; drag.y -= dy; }
        if (pinch) { pinch.ax -= dx / moved.k; pinch.ay -= dy / moved.k; }
        cam = moved; apply(false);
      }
    }
    // A RE-PACK THAT MOVED FRAMES IS LOGGED: which lane, why it ran, the frame it kept under him and the one last settled on, and
    // whether the tab was hidden, so a frame that left his screen can be read from the timing log, not guessed.
    if (shifted) reportRepack({ lane: live, why: why || "other", anchor: anchorId || null, seen_frame: seenFrame,
                                in_view: frameInView(), moved: shifted, cam_moved: camMoved, hidden: document.hidden });
    // A lane still on the skyline's spots is re-packed into reading order once, the way an automatic
    // re-pack is: at once if he can't see it, else when he next can't (repackLater). The camera stays.
    if (!migrating && outOfReadingOrder(items, spots)) {
      if (repackSeen(live)) repackLater.add(live);
      else { migrating = true; try { repackNow(live); } finally { migrating = false; } return; }
    }
    paintEmpty();
    paintSteps();
    countTag.textContent = cards.size
      ? cards.size + (cards.size === 1 ? " frame" : " frames") : "";
    report();
  }

  // RE-PACK WHEN A FRAME'S MEASURED SIZE SETTLES (JJ: frames "one on top of the other",
  // and "blank" until a double-click). `layout()` packs by offsetWidth/offsetHeight, but async
  // content — a mermaid SVG being unshrunk, markdown reflow, a webfont load — finishes AFTER the
  // post-paint layout ran, so that first pack measured 0/partial sizes and laid every frame at the
  // origin on top of the last. A ResizeObserver re-runs the pack whenever a card actually changes
  // size (debounced so a burst of settling frames costs one pass), and re-frames the view IF he has
  // not moved it yet — so switching to a lane lands on its frames instead of empty space.
  let _relayoutTimer = null;
  let pendingFocus = null;   // spec 022: a landing still waiting for its card's final size
  // AN EXPLICIT CAMERA MOVE WINS (spec 037). `point --look`, `look` and `zoom` are an agent choosing
  // what he sees while it talks about it; the open-time landing is only "here is the latest edit", so
  // an explicit move cancels any landing still pending.
  let lookWhenShown = null;   // an explicit target asked for while the canvas was hidden
  // `by`: the newer gesture, so a `superseded` report says what replaced the look (vela: the log
  // could not say). His own hand is not this: it is the `hand` outcome (handCancelsLook).
  function explicitCamera(by) {
    pendingFocus = null;
    bootFocusUntil = 0;
    focusWhenShown = false;
    // A NEWER EXPLICIT MOVE SUPERSEDES AN OLDER ONE STILL WAITING (JJ: "you have
    // focused the driving frame from two hours ago"). An earlier look parked while the canvas was hidden
    // was replayed when it opened, over a newer look whose frame had not rendered yet.
    supersedeParked();
    lookWhenShown = null;
    dropLook(by || "move");
  }
  // A NEWER GESTURE REPLACES A LOOK STILL WAITING, OR STILL FOLLOWING ITS CARD, AND NAMES ITSELF: the waiting look's
  // tick reports `superseded` with `by`, and a hold that never framed says so at once.
  function dropLook(by) {
    if (pendingLook && !pendingLook.by) pendingLook.by = by;   // the FIRST cause is the one reported (10d138d)
    pendingLook = null;
    endHold("superseded", { by });
  }
  // A look parked while the canvas was hidden, replaced before it ran, still says what became of it.
  function supersedeParked() {
    if (lookWhenShown && lookWhenShown.req) reportLook(lookWhenShown.req, "superseded");
  }
  // A LOOK AT A FRAME THAT IS NOT ON THE PAGE YET WAITS FOR IT (JJ). The agent wrote the file
  // and pointed at it at once; the frame event can trail the point (the watcher's poll), or arrive just
  // ahead of it but not yet painted, sized and placed — and framing it then frames a box about to move.
  // So the look is kept and retried until its target is drawn and holding still, for LOOK_WAIT_MS. Any
  // newer camera move, point or cue — or his own hand — cancels it.
  const LOOK_WAIT_MS = 5000;
  let pendingLook = null;   // {selector, cardOnly, how, until, req, ended, by}
  // How long until the camera is on what it was last told to look at, for a clip about to start
  // (`clipShow`). Waiting on a card: at least the two ticks `lookOrWait` needs to see it hold still, then
  // the flight. A diagram that takes longer to draw than that still lands late.
  const LOOK_SETTLE_MS = 200;
  window.cbLookLeft = () => pendingLook ? LOOK_SETTLE_MS + FLIGHT_MS : Math.max(0, Math.round(flightEnds - performance.now()));
  // `how`: {margin, fly, light} — `light` re-applies `point`'s highlight once the target exists.
  const POINT_LOOK = { margin: 24, fly: false, light: true }, LOOK = { margin: 80, fly: true, light: false };
  // `cardOnly`: the selector IS a frame id, from a message that travels apart from the frame's own event
  // (a clip's header on the socket, a link's reveal), so it can arrive first. Only the card will do: the
  // fuzzy match would find any element whose id merely names the frame, and zoom about 8x onto a link
  // called `to-old` instead of waiting for `old` (the verifier of b1b8862: 3 of 20 clicks).
  function lookTarget(selector, cardOnly) {
    // What `point` lights, arrows included; a name an animation lights inside itself frames that animation's card.
    const lit = !cardOnly && lightOf(selector, []);
    const el = (cardOnly ? liveCardEl(selector) : (findEls(selector)[0] || (lit && lit.host))) || null;
    const card = el && el.closest ? el.closest("[data-frame]") : null;
    return { el, card, c: card && cards ? cards.get(card.dataset.frame) : null };
  }
  // Painted, sized and placed. Not a card on the live lane (a node inside one): nothing to wait for.
  function cardSettled(card, c) {
    return !card || !c || Boolean(card.dataset.painted && c.at && card.offsetWidth && card.offsetHeight);
  }
  const boxSig = card => card
    ? [card.offsetLeft, card.offsetTop, card.offsetWidth, card.offsetHeight].join() : "";
  function lookAt(el, card, selector, how, req) {
    repackBeforeLook();
    // The camera and the search scope move together: a look at a frame scopes later points to it.
    if (card && card.dataset.frame === String(selector).replace(/^[#.]/, "")) setFocused(card.dataset.frame);
    if (card) aimAt(card.dataset.frame);
    rememberExplicit(el, how.margin);
    if (card) wakeImages(card);   // a looked-at card never waits on a lane's held pictures
    // Hidden: park the SELECTOR, re-resolved when the canvas is shown (the #view ResizeObserver).
    if (!portReady()) {
      supersedeParked();
      lookWhenShown = { el, margin: how.margin, selector, how, req };
      reportLook(req, "parked_hidden");
      return;
    }
    // FRAMED ONLY IF THE CAMERA MOVED (mizar's N1, vela): a card found before it has a size (0x0) frames
    // nothing, and reporting `framed` for it read as a landed look. It is `following`: the hold below frames it the
    // moment its box appears, and reports `framed` then.
    const moved = zoomTo(el, how.margin, how.fly);
    endHold("superseded");   // an earlier hold still following its card is replaced by this one
    const h = lookHold = { el, box: card || el, margin: how.margin, lane: live, sig: boxSig(card || el),
                           until: Date.now() + LOOK_HOLD_MS, req, framed: moved, timer: 0 };
    if (moved) { reportLook(req, "framed"); looksDone(); checkLanded(h); }
    else {
      reportLook(req, "following");
      // holdLook runs only on a relayout, so a card that stays sizeless with nothing relaid out would never end: this
      // ends it at the hold's own bound (found on f6e180a, vela). Cleared by any other end.
      h.timer = setTimeout(() => { if (lookHold === h && !h.framed) endHold("expired"); }, LOOK_HOLD_MS);
    }
  }
  // THE LOOK FOLLOWS ITS CARD UNTIL SOMETHING NEWER MOVES THE CAMERA (2026-11-04, the verifier of
  // 6860b61: `switch dexter` then `point d05 --look` framed d05 while its picture was still loading, the
  // picture landed, the card grew to ~9,450 px and the packer moved it to x~26,900: an empty screen, JJ's
  // "your canvas is empty"). A card's size settles when its content loads, so while the latest look is
  // still the latest camera move, a change to its target's box (relayoutSoon) frames it again. His hand,
  // a newer look, point, cue or switch, or LOOK_HOLD_MS, ends it.
  const LOOK_HOLD_MS = 30000;
  let lookHold = null;   // {el, box, margin, lane, sig, until}
  function holdLook() {
    const h = lookHold;
    if (!h) return false;
    if (h.lane !== live || !h.el.isConnected || Date.now() > h.until || !portReady()) { endHold("expired"); return false; }
    const sig = boxSig(h.box);
    if (sig === h.sig) return false;
    h.sig = sig;
    // EACH GROWTH RESTARTS THE HOLD (mizar): counted from the first frame, a card still growing past
    // LOOK_HOLD_MS (three mp4s over his phone's link) stopped being followed. A quiet look at it moves nothing.
    h.until = Date.now() + LOOK_HOLD_MS;
    cancelFlight();
    // WITH THE GLIDE, NEVER A JUMP (vela: "he notices camera moves"): a look frames a card before its media
    // have sized it, so following its growth is part of every such look.
    if (zoomTo(h.el, h.margin, true)) {
      if (!h.framed) {
        h.framed = true;
        clearTimeout(h.timer);
        reportLook(h.req, "framed");
        looksDone();
      }
      checkLanded(h);
    }
    return true;
  }
  // The hold ends. A look it never framed (`following`) says how it ended: expired (the hold ran out or its card went),
  // his hand, or a newer move.
  function endHold(outcome, extra) {
    const h = lookHold;
    lookHold = null;
    if (h) clearTimeout(h.timer);
    if (h && !h.framed && h.req) reportLook(h.req, outcome, Object.assign({ found: true, settled: false }, extra || {}));
  }
  // LANDED: WHERE THE CAMERA STOPPED, NOT WHERE IT WAS SENT (the audit of the focus card, vela:
  // "the small landed-after-flight check"). `framed` says the camera was sent; a flight that landed off its card, or a
  // re-pack that moved the card before the camera stopped, read as a success. So once the camera rests after a framed
  // look, its target is measured against the view and reported `landed` {in_view, seen}: once per look, and only while
  // that look still owns the camera (a newer move or his hand is not this look's landing to judge). LANDED_SETTLE_MS
  // past the flight's end also covers a CSS-transition hop (apply(true), .35 s).
  const LANDED_SETTLE_MS = 450;
  // In view: the view's centre is on the target (framed whole, or a tall one fit to its width and parked at its top),
  // or all of it is on screen. `seen`: the share of the target on screen. Pure so the test runs it.
  function landedOf(r, port) {
    const w = Math.max(0, Math.min(r.right, port.right) - Math.max(r.left, port.left));
    const h = Math.max(0, Math.min(r.bottom, port.bottom) - Math.max(r.top, port.top));
    const seen = Math.round(100 * w * h / Math.max(1, (r.right - r.left) * (r.bottom - r.top))) / 100;
    const cx = (port.left + port.right) / 2, cy = (port.top + port.bottom) / 2;
    const centre = r.left <= cx && cx <= r.right && r.top <= cy && cy <= r.bottom;
    return { in_view: centre || seen >= 0.99, seen };
  }
  function checkLanded(h) {
    if (h.landed) return;
    clearTimeout(h.landT);   // a re-frame mid-flight: wait for the new flight instead
    h.landT = setTimeout(() => {
      if (lookHold !== h || h.landed || !portReady()) return;
      if (flight || performance.now() < flightEnds) { checkLanded(h); return; }   // still moving
      h.landed = true;
      reportLook(h.req, "landed", landedOf(h.el.getBoundingClientRect(), view.getBoundingClientRect()));
    }, Math.max(0, flightEnds - performance.now()) + LANDED_SETTLE_MS);
  }
  // FRAME IT NOW IF IT IS ON THE PAGE, WHEREVER IT IS; WAIT ONLY FOR A CARD NOT THERE YET (LOOK_WAIT_MS).
  // 🔴 NEVER WAIT INVISIBLY (vela, on the read of JJ's phone miss). The look used to wait
  // until its card was painted AND holding still. On a page just back from the background, catching up its canvas
  // stream, the card was there but still settling, so the camera sat still for up to 5 s with nothing on screen to
  // say why; he touched the screen, which cancelled it, and the look never landed. Now the card is framed where it is
  // at once, and `holdLook` (LOOK_HOLD_MS) frames it again each time its box moves while it settles.
  function lookOrWait(selector, how, cardOnly, req) {
    const { el, card } = lookTarget(selector, cardOnly);
    if (el) { lookAt(el, card, selector, how, req); return; }
    rememberExplicit(null);
    reportLook(req, "waiting");   // got it, its frame isn't here yet: the server's `not_landed` hears the page is alive
    const p = pendingLook = { selector, cardOnly, how, until: Date.now() + LOOK_WAIT_MS, req, ended: false };
    const tick = () => {
      if (p.ended) return;                                   // his hand ended it, and said so (handCancelsLook)
      if (pendingLook !== p) {
        p.ended = true;
        reportLook(p.req, "superseded", Object.assign({ by: p.by || "look" }, lookFound(p)));
        return;
      }
      const { el, card } = lookTarget(selector, cardOnly);
      if (el) {
        pendingLook = null;
        p.ended = true;
        if (how.light) point(selector);        // the highlight `point` could not apply before it existed
        lookAt(el, card, selector, how, p.req);
        return;
      }
      if (Date.now() < p.until) setTimeout(tick, 100);
      else {
        pendingLook = null;
        p.ended = true;
        reportLook(p.req, "expired", lookFound(p));
      }
    };
    setTimeout(tick, 100);
  }

  // ---- stepping through the frames ----------------------------------------------------------------------
  // PREVIOUS / NEXT (JJ: "arrow buttons in the bottom right of the canvas, to be able to
  // navigate through the frames in ... a particular order, going next or previous, and the navigation should use
  // the camera animation that we have for whenever you focus. And when I moved from a big frame to a small frame,
  // just the buttons should take care of also zooming in or focusing that thing." 11:48:01: "those buttons should
  // be tied to the left-right arrows."). A step IS an agent's focus move, `LOOK` through `lookOrWait`: the glide,
  // and the fit that zooms a small frame in. The order is the lane's frame order, which is how the packer lays
  // them out, so it is the reading order on screen. His ink is an overlay, not a frame, and a card with no size
  // yet has nowhere to land; both are stepped over. Pure, so the test runs it.
  function stepTargetOf(ids, current, dir) {
    if (!ids.length) return null;
    const i = ids.indexOf(current);
    if (i < 0) return dir > 0 ? ids[0] : ids[ids.length - 1];   // over the board: start at an end
    const j = i + dir;
    return j >= 0 && j < ids.length ? ids[j] : null;
  }
  // A LANE'S OWN ORDER (JJ: "Can you reorganize the frames so that the whole talk, including the
  // agenda, I can follow through the arrows"). `canvas sequence` writes `_sequence.txt` in the lane folder; it reaches
  // this page as a text frame, is never drawn, and the arrows walk its ids (those on the lane, sized) in its order.
  // With none they walk the lane's creation order. Lane -> ids.
  const sequences = new Map();
  const SEQUENCE_ID = "_sequence";
  // One id per line, `#` starts a comment, repeats dropped. Pure.
  function parseSequence(text) {
    const out = [];
    for (const line of String(text || "").split(String.fromCharCode(10))) {   // a CR is trimmed below
      const id = line.split("#")[0].trim();
      if (id && !out.includes(id)) out.push(id);
    }
    return out;
  }
  // A `_`-prefixed background frame (`_status.md`) is stepped over too, as `latestCardId` never lands on one
  // (magnus, 2026-11-19 11:59), unless the lane's sequence names it.
  // THE SEQUENCE FIRST, THEN THE REST OF THE LANE (vela; JJ: "I have noticed that the
  // arrows to navigate frames are gone. Why?"): a `_sequence.txt` whose frames had all left the lane emptied the walk,
  // and the bar hid. So its frames that are here go first, in its order, and every other frame follows in creation
  // order: a sequence orders the walk, it never leaves a frame out of reach.
  function steppable() {
    const seq = sequences.get(live) || [];
    const shown = id => {
      const c = cards && cards.get(id);
      return Boolean(c && c.el.dataset.kind !== "ink" && c.el.offsetWidth && c.el.offsetHeight);
    };
    const first = seq.filter(shown);
    const rest = (order || []).filter(id => !first.includes(id) && !String(id).startsWith("_") && shown(id));
    return first.concat(rest);
  }
  // Where a step goes on from: the frame the last step is still on its way to (mid-glide the screen still shows
  // the one he left, so two quick presses go two frames), else the frame in view.
  let stepTo = null;
  function stepFrom() {
    const moving = performance.now() < flightEnds || Boolean(pendingLook && pendingLook.selector === stepTo);
    return moving && stepTo ? stepTo : frameInView();
  }
  function stepFrame(dir) {
    if (!portReady()) return;
    const id = stepTargetOf(steppable(), stepFrom(), dir);
    if (!id) return;
    stepTo = id;
    explicitCamera("step");
    lookOrWait(id, LOOK, true, null);
    paintSteps();
  }
  // Hidden with nothing to step to; an end that goes nowhere from the frame in view is dimmed.
  // (Looked up here, not held in a const: layout() calls this, and may run before this part of the script has.)
  function paintSteps() {
    const bar = document.getElementById("steps");
    if (!bar) return;
    const ids = steppable(), at = stepFrom();
    bar.hidden = !ids.length;
    document.getElementById("step-prev").disabled = !stepTargetOf(ids, at, -1);
    document.getElementById("step-next").disabled = !stepTargetOf(ids, at, 1);
  }
  // Left / Right, with the shortcuts' guards: never while he types (a caret moves), never with a modifier (Alt+Left
  // is the browser's Back), and a held key steps once rather than flying past every frame. Pure.
  function stepKeyOf(e) {
    if (!e || e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || e.repeat) return 0;
    const t = e.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return 0;
    return e.key === "ArrowLeft" ? -1 : e.key === "ArrowRight" ? 1 : 0;
  }
  function stepByKey(e) {
    const dir = stepKeyOf(e);
    if (!dir || !portReady()) return;
    e.preventDefault();   // no scroll: the key is his "next"
    stepFrame(dir);
  }
  document.getElementById("step-prev").addEventListener("click", () => stepFrame(-1));
  document.getElementById("step-next").addEventListener("click", () => stepFrame(1));
  window.addEventListener("keydown", stepByKey);
  // With focus in the UI frame the keys land there; it hands a step down to this, its own canvas.
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin || e.source !== window.parent || !e.data || e.data.type !== "cb-canvas-step") return;
    stepFrame(e.data.dir < 0 ? -1 : 1);
  });
  // Was the waiting look's card on the page, and painted and placed? Every ending says (G2, vela):
  // `superseded` said neither, and only that would have told a missing card from one still settling.
  function lookFound(p) {
    const { el, card, c } = lookTarget(p.selector, p.cardOnly);
    return { found: Boolean(el), settled: Boolean(el && cardSettled(card, c)) };
  }
  // HIS HAND ENDS A WAITING LOOK, AND THE LOG SAYS IT WAS HIS HAND (G1, vela): his touch cancelled a
  // look and the page reported `superseded`, as if a newer camera move had. `gesture`: wheel, pinch or touch.
  function handCancelsLook(gesture) {
    // His hand on the camera: from now the centre decides what he looks at, not the frame he was brought to.
    if (aims[live]) aims[live].hand = true;
    const p = pendingLook;
    pendingLook = null;
    endHold("hand", { gesture });   // a look still following its card is his hand's too
    if (p && !p.ended) { p.ended = true; reportLook(p.req, "hand", Object.assign({ gesture }, lookFound(p))); }
  }
  // THE EXPLICIT TARGET OUTLIVES A HIDE (JJ, liaison mode: "your update to the Lyra frame
  // stole the camera away from the outline"). `point outline --look` landed, the parent then OPENED the
  // canvas for the clip, and opening always flew to the latest EDITED frame (link-1) — an edit moving
  // the camera in the one mode where edits never may. So the last explicit target per lane is kept, and
  // opening lands on it; only the next explicit move supersedes it (edits never move the camera now).
  let explicitTarget = null;   // {lane, el, margin}
  function rememberExplicit(el, margin) { explicitTarget = el ? { lane: live, el, margin } : null; }
  // spec 022: for a moment after the page FIRST loads, the backlog is still arriving and sizing, so
  // each settle re-lands on the latest edited frame instead of the first frame's whole-board fit. A
  // RELOAD restored his camera instead (savedCams) and must not land anywhere.
  let bootFocusUntil = camRestored ? 0 : Date.now() + 2500;
  // THE LANDING (spec 022): where the camera goes when he OPENS a canvas, or first sees a lane he has
  // never framed — never in answer to an edit (JJ). ZOOM CAP (JJ: "the camera
  // flew to an empty space"): the contain fit of spec 018 blows a SMALL frame up to 8x, so a three-line
  // note filled the screen and a few pixels of settling offset landed him in blank card. A landing is
  // a "here is the newest thing", not a close read: it frames the card at no more than
  // AUTOFOCUS_MAX_K, so it arrives at reading size with the board around it for context.
  const AUTOFOCUS_MAX_K = 1.25;
  function autoFocus(id) {
    const el = liveCardEl(id);
    if (!portReady()) { focusWhenShown = true; return; }
    if (!el || !el.offsetWidth || !el.offsetHeight) return;
    setFocused(id);
    aimAt(id);
    const box = boxOf(el);
    const t = camFor(box, 80);
    if (t.k > AUTOFOCUS_MAX_K) {
      const port = view.getBoundingClientRect();
      const k = AUTOFOCUS_MAX_K;
      t.k = k;
      t.x = port.width / 2 - (box.x + box.w / 2) * k;
      t.y = port.height / 2 - (box.y + box.h / 2) * k;
    }
    cam = t;
    apply(true);
  }
  // The live lane's most recently created or edited frame (by the server's `updated` stamp; ink is
  // the human's own sketch, not something to be brought to).
  function latestCardId() {
    let best = null, t = -1;
    for (const [id, c] of cards || []) {
      if (c.el.dataset.kind === "ink") continue;
      if (String(id).startsWith("_")) continue;   // a `_status.md`-style background frame updates quietly; it is never "the latest thing"
      if ((c.updated || 0) > t) { t = c.updated || 0; best = id; }
    }
    return best;
  }
  // The parent page opened the canvas (spec 022): land on the latest edited frame. Same-origin only.
  // OPENING always lands on the latest frame (JJ: "is not scrolling to the file they
  // touched last") — even on a lane whose view he panned before, because opening is "show me what's
  // new". The message names the lane: it is posted 350ms after the parent's switch request, and when
  // the canvas's own `switch` event has not arrived yet, focusing now would frame the PREVIOUS lane's
  // cards and the new lane would then restore its parked view. So a mismatch waits for useLane.
  let focusLatestFor = null;
  // An AGENT opened it (a `point --look` clip or `canvas open`), not his button: never fall back to
  // "the latest edit" (JJ: "you were showing me an old frame"). Consumed by one open.
  let openByAgent = false;
  function focusLatestOnOpen() {
    layout("open");
    const byAgent = openByAgent;
    openByAgent = false;
    const ex = explicitTarget;
    if (ex && ex.lane === live && ex.el && ex.el.isConnected) {   // the agent's explicit look wins
      pendingFocus = null;
      zoomTo(ex.el, ex.margin, false);
      return;
    }
    if (byAgent) return;   // no target to show: keep the view the agent left, never the latest edit
    const latest = latestCardId();
    if (!latest) return;
    // retried by relayoutSoon while the card is still sizing (mermaid renders after this)
    pendingFocus = { id: latest, until: Date.now() + 2500 };
    autoFocus(latest);
  }
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin || !e.data || e.data.type !== "cb-focus-latest") return;
    const lane = e.data.lane;
    openByAgent = Boolean(e.data.explicit);
    if (lane && lane !== live) {
      focusLatestFor = lane;
      // …but not forever: when the parent already believed it was on this lane it sends no switch at
      // all, so if none arrives, he tapped THIS lane open — show it.
      setTimeout(() => { if (focusLatestFor === lane && live !== lane) useLane(lane); }, 1500);
      return;
    }
    focusLatestOnOpen();
  });
  // `say --show` — THE CLIP ABOUT TO PLAY NAMES ITS FRAME (JJ: "You didn't focus the frame,
  // so I didn't understand what you were saying"). The parent posts it BEFORE the audio starts, and it
  // is exactly `point <frame> --look`'s camera move. A clip held off-lane is replayed on his switch-back,
  // and that switch reaches this page on its own stream, so a look for a lane that is not live here yet
  // waits for `useLane` — and, like cb-focus-latest, switches by itself if no switch arrives.
  let clipLookFor = null;   // {lane, id, at}
  // `at`: the server's stamp of this clip's look (the header's `look_at`), so the outcome joins its
  // `canvas_look_sent` like a `point --look`'s (vela); a clip from an older server has none.
  function clipLook(id, at) {
    explicitCamera("clip");
    lookOrWait(id, LOOK, true, lookReq(typeof at === "number" ? { at } : null, "clip"));
  }
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin || !e.data || e.data.type !== "cb-look" || !e.data.id) return;
    if (PIN) return;   // a pinned capture is not his page
    const lane = e.data.lane, id = String(e.data.id), at = e.data.at;
    if (lane && lane !== live) {
      clipLookFor = { lane, id, at };
      setTimeout(() => { if (clipLookFor && clipLookFor.lane === lane && live !== lane) useLane(lane); }, 1500);
      return;
    }
    clipLookFor = null;
    clipLook(id, e.data.at);
  });
  // The parent is holding a clip's first word for the camera (`clipShow`). A cue's marks are offsets into
  // that audio, so a cue that arrives during the hold starts when it ends.
  let clipLeadUntil = 0;
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin || !e.data || e.data.type !== "cb-clip-lead") return;
    clipLeadUntil = Date.now() + (Number(e.data.ms) || 0);
  });
  // The parent forwards the shell's clipStarted / clipEnded, so a cue's marks run on their clip's own clock.
  window.addEventListener("message", (e) => {
    if (e.origin !== location.origin || !e.data || e.data.type !== "cb-clip" || !e.data.id) return;
    if (e.data.kind === "start") onClipStarted(String(e.data.id));
    else if (e.data.kind === "end") onClipEnded(String(e.data.id));
  });
  // The canvas becoming VISIBLE (display:none -> shown) resizes the viewport from 0x0: replay any
  // framing that was refused while hidden.
  new ResizeObserver(() => {
    if (!portReady()) repackUnseen();    // the canvas just closed: a re-pack that waited can happen now
    if (portReady()) repaintPending();   // the canvas was just shown: draw what arrived while hidden
    if (portReady()) report();           // a hidden canvas reports nothing, so a shown one says so at once
    if (portReady()) liveResend();       // a live frame told 0x0 while hidden, or the old size, learns the real one
    viewMoved();                         // shown or hidden: what he is looking at just changed
    landIfLeftBlank();                   // the frame it was left on went away while it was closed
    if (lookWhenShown && portReady()) {   // an explicit target wins over "the latest edit" (spec 037)
      const t = lookWhenShown;
      lookWhenShown = null;
      focusWhenShown = false;
      // A look by selector re-resolves now that the canvas can measure: a card that arrived while it
      // was hidden is only sized and placed once it is shown.
      // Still the same request, now re-run as `shown`: its wait counts from when it was first asked for.
      if (t.selector) lookOrWait(t.selector, t.how, false, t.req ? Object.assign({}, t.req, { kind: "shown" }) : null);
      else if (t.el && t.el.isConnected) zoomTo(t.el, t.margin, false);
      return;
    }
    if (focusWhenShown && portReady()) { focusWhenShown = false; focusLatestOnOpen(); }
  }).observe(view);
  // The LIVE lane's card for an id. `cardEl` searches every lane's canvas, and a hidden lane that
  // happens to hold the same id would answer first with a zero-size box.
  function liveCardEl(id) {
    const c = cards && cards.get(id);
    return c ? c.el : null;
  }
  function relayoutSoon() {
    clearTimeout(_relayoutTimer);
    _relayoutTimer = setTimeout(() => {
      layout("resize");
      if (holdLook()) return;   // the latest look's card changed size or place: frame it again
      if (pendingFocus) {
        if (Date.now() < pendingFocus.until && liveCardEl(pendingFocus.id)) {
          autoFocus(pendingFocus.id);
          return;
        }
        pendingFocus = null;
      }
      // cam at the untouched default means he has neither panned nor been framed here yet. spec 022
      // (JJ: "whenever I come back to the canvas or open the canvas, the camera would be
      // focused on the last edited or created frame"): land on the most recently edited frame, not
      // the whole board. A panned/zoomed lane is left exactly as he left it.
      if (cards && cards.size && (Date.now() < bootFocusUntil
                                  || (cam.x === 0 && cam.y === 0 && cam.k === 1))) {
        const latest = latestCardId();
        if (latest) autoFocus(latest); else fit(false);
      }
    }, 60);
  }
  const RO = new ResizeObserver(() => relayoutSoon());

  function report() {
    // Tell the server where things ended up and what is on screen. The server
    // models no geometry — only the browser knows how big a rendered thing is,
    // and only the browser knows where the camera ended up.
    viewMoved();   // a card came or went, or the camera finished a flight
    // A HIDDEN CANVAS REPORTS NOTHING (2026-10-22). The server keeps ONE reading per lane, last page
    // wins, and every connected page renders every frame, so his phone's CLOSED canvas (a 0x0 iframe)
    // overwrote the open computer's reading with a 0.05 "fit" and 0.7px text: a size no screen shows,
    // which refused frames he was reading fine. Only a page with a canvas on screen measures anything;
    // opening it re-lays-out and reports (the #view ResizeObserver -> relayoutSoon -> layout).
    if (!portReady()) return;
    const port = view.getBoundingClientRect();
    const frames = {}, visible = [], partial = [], offscreen = [];
    for (const [id, c] of cards) {
      const el = c.el;
      const g = { x: el.offsetLeft, y: el.offsetTop, w: el.offsetWidth, h: el.offsetHeight };
      // spec 019 FR1: the EFFECTIVE min font — the smallest BODY text, at the scale a `look` would
      // contain this frame at on his screen — reported per frame beside the geometry, so the agent
      // that drew it learns whether it is readable without JJ having to look first. `fit_scale` is
      // the zoom `look` lands on (contain, or width-fit when contain would be illegible — the same
      // containsWhole zoomTo uses); `min_font_px` is (smallest canvas-space font) × that scale.
      const mf = minFontPx(el.querySelector(":scope > .body"));
      const fs = fitScaleFor(g.w, g.h, mf);
      if (fs != null) {
        g.fit_scale = Math.round(fs * 1000) / 1000;
        if (mf != null) g.min_font_px = Math.round(mf * fs * 10) / 10;
        // The worst picture, measured the same way (canvas-space size x the zoom `look` lands on).
        const k = renderedCam().k;
        const imgs = [...el.querySelectorAll(":scope > .body img")].map((im) => {
          // A picture still loading has no size yet. One with a fixed width/height keeps its box when it
          // lands, so nothing re-lays-out and it would never be measured (mizar, 2026-11-13): hook it once.
          if (!(im.complete && im.naturalWidth) && !im.dataset.cbresw) {
            im.dataset.cbresw = "1";
            im.addEventListener("load", relayoutSoon, { once: true });
          }
          const r = im.getBoundingClientRect();
          return { src: im.getAttribute("src") || "", nw: im.complete ? im.naturalWidth : 0,
                   nh: im.complete ? im.naturalHeight : 0, cw: r.width / k, ch: r.height / k };
        });
        const low = imageNeed(imgs, fs, window.devicePixelRatio || 1);
        if (low) g.image_px = low;
      }
      // Its shape against the canvas's, and its worst text against what is behind it, in the theme on screen.
      const tx = tallX(g.w, g.h, port.width, port.height);
      if (tx != null) g.tall_x = tx;
      // WHICH VERSION THIS READING IS OF: the server judges a frame only by a reading of the version it holds now, and
      // a report sent after a rewrite can still be of the old layout (in flight, or for a scroll before the redraw).
      if (c.ver) g.ver = c.ver;
      // A PICTURE STILL ON ITS WAY has no height yet, so a gallery measured before its pictures land reads as a
      // few headings: short, and no pictures. Count them so the say gate waits for the real reading, and report
      // again as each one lands or fails (a failed picture's box is final too).
      let loading = 0;
      for (const im of el.querySelectorAll(":scope > .body img")) {
        if (im.complete) continue;
        loading++;
        if (!im.dataset.cbshare) {
          im.dataset.cbshare = "1";
          im.addEventListener("load", relayoutSoon, { once: true });
          im.addEventListener("error", relayoutSoon, { once: true });
        }
      }
      if (loading) g.pictures_loading = loading;
      const pics = el.querySelectorAll(":scope > .body img, :scope > .body video");
      if (pics.length) {
        const kk = renderedCam().k, top = el.getBoundingClientRect().top;
        const share = imageShare([...pics].map((m) => {
          const r = m.getBoundingClientRect();
          return [(r.top - top) / kk, (r.bottom - top) / kk];
        }), g.h);
        if (share != null) g.image_share = share;
      }
      const con = textContrast(el.querySelector(":scope > .body"));
      if (con) g.contrast = con;
      frames[id] = g;
      const b = el.getBoundingClientRect();
      const inside = b.left >= port.left && b.right <= port.right
                  && b.top >= port.top && b.bottom <= port.bottom;
      const touches = b.right > port.left && b.left < port.right
                   && b.bottom > port.top && b.top < port.bottom;
      (inside ? visible : touches ? partial : offscreen).push(id);
    }
    fetch(withSession("/placed"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      // width/height are the MEASURED canvas area (spec 018 FR3/NFR1): the exact rect the fit above
      // uses, so the aspect an agent reads (derived server-side as width/height) is the same ratio
      // the camera fits to — never a second, inferable value that could disagree.
      // `view`: which of his pages measured this, so the gate judges a frame by every page showing it.
      body: JSON.stringify({ lane: live, frames, view: pageView(),
                             viewport: { visible, partial, offscreen, scale: cam.k,
                                         width: Math.round(port.width),
                                         height: Math.round(port.height) } }),
    }).catch(() => { /* the surface works fine without the server knowing */ });
  }
  // HIS THEME CHANGED: the same frames now show other colours, so measure them again at once. A frame that reads in
  // light and goes black on black in dark is reported the moment he switches.
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => report());

  // AN HTML FRAME'S CSS STAYS IN ITS FRAME (2026-09-25). HTML frames are inserted raw, so a frame
  // authored as a standalone page — `<style>body { padding:28px; font:16px Roboto }</style>`, which is
  // what an agent writes for a kanban board or a design mock — restyled the WHOLE canvas document: the
  // leak padded <body> 28px, which is why JJ saw the Pen/Erase/Send bar sitting far from the canvas
  // corner, and it swapped the canvas font too. Every rule in the frame's own <style> tags is rewritten
  // to match only inside this card's body: `html`/`body`/`:root` become the frame itself (so the page's
  // own padding/background still apply — to the frame, as its author meant), everything else becomes a
  // descendant of it. NOT a shadow root: `point`, `cue` and the legibility report find frame elements
  // by id in THIS document, and a shadow boundary would hide them.
  // LINKS IN A FRAME OPEN OUTSIDE THE PAGE (JJ). A plain <a href> in a markdown or html
  // frame navigated the canvas document itself, so tapping a Google Drive link replaced the whole
  // page with Drive and dropped the voice UI. Every outward link opens a new tab instead; in-frame
  // anchors (#…) keep their default.
  function openLinksOutside(body) {
    for (const a of body.querySelectorAll("a[href]")) {
      if (a.getAttribute("href").startsWith("#")) continue;
      if (frameLinkTarget(a.getAttribute("href"))) continue;   // a link to a frame stays on the canvas
      a.target = "_blank";
      a.rel = "noopener noreferrer";
    }
  }

  // A LINK TO ANOTHER FRAME FLIES THE CAMERA THERE (JJ: "How can I click a link that
  // refers to another frame? And have the camera take me to that other frame ... right now, when I
  // click that full table link in that frame, I just got a 404."). An agent links frames the way it
  // links files — `[Full table](applications.md)` beside `applications.md` in its lane folder — and the
  // href resolved against the canvas page's URL, so a tap opened /applications.md: a 404. A RELATIVE
  // href can never be a page (the server serves nothing beneath the canvas), so it is read as a frame
  // on this lane: the file name (`./` or not) or the bare stem, since the stem is the frame id (spec
  // 022). `#<id>` names a frame too WHEN one has that id, and otherwise stays an in-frame anchor. A URL
  // with a scheme, or an absolute path, is not a frame and keeps opening outside (above).
  const FRAME_EXTS = __FRAME_EXTS__;   // folder.KINDS's extensions, longest first (`.vl.json` first)
  function frameLinkTarget(href) {
    const h = String(href || "").trim();
    if (!h || /^[a-z][a-z0-9+.-]*:/i.test(h) || h.startsWith("/")) return null;
    const hash = h.startsWith("#");
    let name = hash ? h.slice(1) : h.split(/[?#]/)[0].replace(/^(\\.\\/)+/, "");
    try { name = decodeURIComponent(name); } catch (_) {}
    if (!hash) {
      const low = name.toLowerCase();
      const ext = FRAME_EXTS.find(x => low.endsWith(x) && name.length > x.length);
      if (ext) name = name.slice(0, -ext.length);
    }
    return name ? { id: name, hash } : null;
  }
  let linkNoteTimer = null;
  function linkNote(text) {
    const n = document.getElementById("linknote");
    n.textContent = text;
    n.classList.add("show");
    clearTimeout(linkNoteTimer);
    linkNoteTimer = setTimeout(() => n.classList.remove("show"), 2600);
  }
  // Delegated, so markdown, html, svg and a mermaid `click` link all take the same path. The same move
  // `look` makes: the explicit camera, the focus scope, the remembered target, and the flight.
  stage.addEventListener("click", e => {
    const a = e.target.closest && e.target.closest(".card[data-frame] a");
    if (!a) return;
    const t = frameLinkTarget(a.getAttribute("href") || a.getAttribute("xlink:href"));
    if (!t) return;
    const el = liveCardEl(t.id);
    if (!el) {
      if (t.hash) return;   // no frame by that name: an ordinary anchor inside this frame
      e.preventDefault();   // never the 404 — say what is missing instead
      // It may be a frame past the expiry, which the server holds back: ask it. A frame that comes back
      // arrives on the stream, and the look waits for its card.
      const lane = live;
      fetch(withSession("/canvas/reveal"), { method: "POST", headers: { "Content-Type": "application/json" },
                                             body: JSON.stringify({ id: t.id, lane }) })
        .then(r => {
          if (!r.ok) throw new Error(String(r.status));
          if (live === lane) { explicitCamera("link"); lookOrWait(t.id, LOOK, true, lookReq(null, "link")); }
        })
        .catch(() => linkNote("No frame \\u201c" + t.id + "\\u201d on this lane"));
      return;
    }
    e.preventDefault();
    explicitCamera("link");
    setFocused(t.id);
    aimAt(t.id);
    rememberExplicit(el, 80);
    zoomTo(el, 80, true);
  });

  // A RELATIVE IMAGE RESOLVES AGAINST THE FRAME'S OWN LANE FOLDER (JJ: "So the images
  // are not rendering"). `![x](join-en.png)` in a markdown or html frame resolved against the canvas
  // page's URL and 404'd on every lane; the agent meant the png beside the frame's file, which the
  // server serves at /canvas/file/<lane>/<name>. Only a plain file name is rewritten (the route
  // serves nothing deeper); a URL, an absolute path or a data: URI is left alone.
  function laneSrc(src, lane) {
    const s = String(src || "").replace(/^\\.\\//, "");
    if (!s || !/^[^/\\\\:?#]+$/.test(s)) return null;
    return "/canvas/file/" + encodeURIComponent(lane) + "/" + encodeURIComponent(s);
  }
  // A FRAME'S SOUND PLAYS ON THE SPEAKER HE PICKED, not on the computer's default. The voice goes where the page's
  // output drop-down says (the shell's applySink, on its AudioContext), but a <video> or <audio> in a frame is an
  // element of this document and plays on the system default unless it is told otherwise: he heard nothing from a
  // frame's videos while his clips came through fine. So every audio and video here, painted now or added later,
  // follows the pick the shell keeps in localStorage, and follows it again when he changes it (a `storage` event
  // reaches every other same-origin window). The shell stays the one place a pick is made; this only follows it.
  // What it cannot reach: a live or animated frame runs in a sandboxed, opaque-origin iframe, so its media stays on
  // the default. A refusal is never thrown: it goes to the agents as `canvas_view.sound` on every say and watch
  // (the parent page's report), because a count nobody reads would leave him pressing play on silence:
  // `speaker_gone` (the picked speaker is unplugged or off), `not_allowed` (the browser wants a gesture first, so his
  // next tap or key on this page tries again) or `refused`. `cbMediaSink()` reads the same, with counts.
  const SINK_KEY = "command-bridge.sinkId";
  // `via`: "shell" (played through the page above, his pick), "sinkid" (this document's own setSinkId: no shell),
  // "default" (the page refused it: a cross-origin file plays on the system default).
  const mediaSink = { applied: 0, refused: 0, why: "", via: "" };
  const SOUND_WORST = ["refused", "not_allowed", "speaker_gone"];   // the order a page's one word is chosen in
  const plainSink = (v) => (!v || v === "default" ? "" : v);   // "" and "default" are one device, as in the shell
  let soundSaid = null, retryArmed = false;
  function sinkPick() {
    try { return plainSink(localStorage.getItem(SINK_KEY)); } catch (_) { return ""; }
  }
  // The browser's names for a refused setSinkId, sent as they are; any other name goes as "Error", so a page can't
  // park text in what every watch carries.
  const SINK_ERRORS = ["AbortError", "InvalidStateError", "NotFoundError", "NotAllowedError", "SecurityError",
                       "NotSupportedError", "TypeError", "CrossOrigin"];
  let soundErr = null;
  function soundTrouble() {
    // ONLY THE LANE HE IS ON: a player in another lane's card is out of sight and plays nothing he could miss,
    // so it never marks this page's sound refused.
    const root = live && canvases.has(live) ? canvases.get(live).el : document;
    let worst = null, err = null;
    for (const m of root.querySelectorAll("video[data-cbsink], audio[data-cbsink]")) {
      const t = m.dataset.cbsink;
      if (SOUND_WORST.includes(t) && (worst === null || SOUND_WORST.indexOf(t) > SOUND_WORST.indexOf(worst))) {
        worst = t; err = m.dataset.cbsinkerr || null;
      }
    }
    return [worst, err];
  }
  function tellSound() {
    const [now, err] = soundTrouble();
    if (now === soundSaid && err === soundErr) return;
    soundSaid = now; soundErr = err;
    if (window.parent !== window) {
      try { window.parent.postMessage({ type: "cb-sound", sound: now, error: err }, location.origin); } catch (_) {}
    }
  }
  function retryOnHisNextGesture() {
    if (retryArmed) return;
    retryArmed = true;
    const again = () => {
      retryArmed = false;
      removeEventListener("pointerdown", again, true);
      removeEventListener("keydown", again, true);
      for (const m of document.querySelectorAll('video[data-cbsink="not_allowed"], audio[data-cbsink="not_allowed"]')) routeMedia(m);
    };
    addEventListener("pointerdown", again, true);
    addEventListener("keydown", again, true);
  }
  // THE SHELL PLAYS IT when there is one: this document, two frames below the page and denied the microphone, is
  // refused a named speaker by the browser, while the shell holds the grant (shell.html makeFrameMedia). Same origin, so
  // the element itself is handed up. No shell (the canvas opened on its own, an older shell): setSinkId below, as before.
  function shellRoute() {
    try { return window.top !== window && typeof window.top.cbRouteFrameMedia === "function" ? window.top.cbRouteFrameMedia : null; }
    catch (_) { return null; }
  }
  function routeMedia(m) {
    const viaShell = shellRoute();
    if (viaShell) {
      const r = viaShell(m) || {};
      if (r.ok) {
        mediaSink.via = "shell";
        if (!r.again) { mediaSink.applied++; mediaSink.why = "routed through the page"; }
        if (m.dataset.cbsink) { delete m.dataset.cbsink; delete m.dataset.cbsinkerr; tellSound(); }
        return;
      }
      // (refused there, a cross-origin file the shell can't take without silencing it: it plays on the default, said)
      mediaSink.via = "default";
      mediaSink.refused++; mediaSink.why = "page refused: " + (r.why || "Error");
      m.dataset.cbsink = "refused";
      m.dataset.cbsinkerr = SINK_ERRORS.includes(r.why) ? r.why : "Error";
      tellSound();
      return;
    }
    mediaSink.via = "sinkid";
    if (typeof m.setSinkId !== "function") { mediaSink.why = "no setSinkId on this platform"; return; }
    const want = sinkPick();
    if (plainSink(m.sinkId) === want) {
      if (m.dataset.cbsink) { delete m.dataset.cbsink; tellSound(); }
      return;
    }
    m.setSinkId(want).then(() => {
      mediaSink.applied++; mediaSink.why = "routed";
      if (m.dataset.cbsink) { delete m.dataset.cbsink; tellSound(); }
    }, (e) => {
      const name = e && e.name || "error";
      mediaSink.refused++; mediaSink.why = name + ": " + (e && e.message || "");
      m.dataset.cbsink = name === "NotFoundError" ? "speaker_gone" : name === "NotAllowedError" ? "not_allowed" : "refused";
      m.dataset.cbsinkerr = SINK_ERRORS.includes(name) ? name : "Error";
      if (m.dataset.cbsink === "not_allowed") retryOnHisNextGesture();
      tellSound();
    });
  }
  function routeAllMedia(root) {
    for (const m of root.querySelectorAll("video, audio")) routeMedia(m);
  }
  new MutationObserver((records) => {
    let removed = false;
    for (const r of records) {
      if (r.removedNodes.length) removed = true;    // a refused player taken away takes its word with it
      for (const n of r.addedNodes) {
        if (n.nodeType !== 1) continue;
        if (n.matches("video, audio")) routeMedia(n); else routeAllMedia(n);
      }
    }
    if (removed && soundSaid !== null) tellSound();
  }).observe(document.documentElement, { childList: true, subtree: true });
  addEventListener("storage", (e) => { if (e.key === SINK_KEY || e.key === null) routeAllMedia(document); });
  routeAllMedia(document);
  window.cbMediaSink = () => ({ wanted: sinkPick(), sound: soundSaid, error: soundErr, ...mediaSink });
  // A VIDEO OR A SONG WRITTEN AS A PICTURE PLAYS (vela). In a markdown frame `![](clip.mp4)` is the
  // natural way to write it, and marked makes it an <img> of an mp4, which shows nothing: on JJ, "the
  // frame that you focused ... doesn't have any pictures", until magnus rewrote it by hand as a <video>. So an image
  // whose file is a video becomes the <video> the canvas's written recipe prescribes ("a lone
  // <video> with autoplay muted loop playsinline for hands-free playback, plus controls"), as magnus wrote it that day;
  // an audio file gets controls only, so nothing makes a sound by itself. Its alt or title carries over as the
  // player's title.
  const MEDIA_EXTS = __MEDIA_EXTS__;   // folder.MEDIA_TYPES: extension -> "video" | "audio", the sidecars the server serves
  function mediaFromImages(body) {
    for (const img of [...body.querySelectorAll("img[src]")]) {
      const src = img.getAttribute("src") || "";
      const file = src.split(/[?#]/)[0].toLowerCase();
      const dot = file.lastIndexOf(".");
      const kind = dot < 0 ? null : MEDIA_EXTS[file.slice(dot)] || null;
      if (!kind) continue;
      const m = document.createElement(kind);
      m.setAttribute("src", src);
      m.setAttribute("controls", "");
      if (kind === "video") {
        for (const a of ["autoplay", "muted", "loop", "playsinline"]) m.setAttribute(a, "");
        m.muted = true;   // the attribute alone is not the property on an element made in script, and autoplay needs it
      }
      const label = img.getAttribute("title") || img.getAttribute("alt");
      if (label) m.setAttribute("title", label);
      img.replaceWith(m);
    }
  }
  function resolveLaneImages(body, lane) {
    // Images, and since 2026-10-28 the video and audio a frame plays (JJ: "the ability to play
    // videos. We used to have that"): a plain file name means the file in the frame's lane folder.
    for (const [sel, attr] of [["img[src]", "src"], ["video[src]", "src"], ["audio[src]", "src"],
                               ["source[src]", "src"], ["video[poster]", "poster"]]) {
      for (const el of body.querySelectorAll(sel)) {
        const url = laneSrc(el.getAttribute(attr), lane);
        if (url) el.setAttribute(attr, withSession(url));   // spec 059: this page's session's folder
      }
    }
    holdImages(body, lane);   // before the reload below, so a hidden lane's player starts with preload=none
    // a <source> rewritten after its <video> parsed is not re-read until the element reloads
    for (const m of body.querySelectorAll("video, audio")) if (m.querySelector("source")) m.load();
  }

  // A HIDDEN LANE'S PICTURES WAIT FOR ITS LANE (JJ: "Now your canvas is empty."). The
  // page holds every lane's frames, and an <img> in a display:none lane still downloads: one load of
  // the main session asked for 282 files, dexter's 191 PNGs among them at up to 25 MB each, six at a
  // time, while the load event waited for all of them. The lane he looks at queued behind the ones he
  // didn't (its pictures took 7.7 s to arrive), and `shot`'s 8 s load gave up with nothing. So a
  // picture painted into a lane that isn't on screen keeps its URL aside, and `useLane` puts it back
  // the moment the lane opens. A video or a song in one fetches nothing either (`preload=none`, its
  // poster held like a picture): dexter's reels took connections the shown lane was waiting for. What a
  // lane shows once open is unchanged.
  function holdImages(body, lane) {
    if (lane === live) return;
    for (const img of body.querySelectorAll("img[src]")) {
      img.dataset.cbsrc = img.getAttribute("src");
      img.removeAttribute("src");
    }
    for (const m of body.querySelectorAll("video, audio")) {
      m.dataset.cbpreload = m.getAttribute("preload") || "";
      m.setAttribute("preload", "none");
      if (m.hasAttribute("poster")) { m.dataset.cbposter = m.getAttribute("poster"); m.removeAttribute("poster"); }
    }
  }
  function wakeImages(el) {
    for (const img of el.querySelectorAll("img[data-cbsrc]")) {
      img.setAttribute("src", img.dataset.cbsrc);
      delete img.dataset.cbsrc;
    }
    for (const m of el.querySelectorAll("[data-cbpreload]")) {
      if (m.dataset.cbpreload) m.setAttribute("preload", m.dataset.cbpreload); else m.removeAttribute("preload");
      if (m.dataset.cbposter) m.setAttribute("poster", m.dataset.cbposter);
      delete m.dataset.cbpreload; delete m.dataset.cbposter;
    }
  }
  // A FILE ANOTHER FRAME EMBEDS WAS REPLACED (magnus, 2026-11-17 18:16: an html frame kept showing, and `say` kept
  // measuring, the 1280x900 picture after mockups-desktop.png was overwritten at 2560x1800). The picture's own image
  // frame re-renders; a frame that embeds it by name did not, so its <img> held the old pixels. Each such reference,
  // live or held for a hidden lane, is pointed at the new content hash (the server serves `?v=` as immutable), and a
  // picture re-measures once it lands.
  function refreshEmbeds(msg, lane) {
    if (!msg || msg.kind !== "image" || typeof msg.content !== "string") return;
    const fresh = new URL(msg.content, location.href);
    const v = fresh.searchParams.get("v");
    if (v) pointEmbedsAt(decodeURIComponent(fresh.pathname), v, lane, msg.id);
  }
  // A PICTURE OR VIDEO THAT IS NOT A FRAME WAS WRITTEN: a `_` picture was overwritten in place and the html frame drawing it, shown again,
  // still drew the old pixels, because a `_` image or a video is no frame and no frame event said so. The server's
  // `file` event names it with its new version, and every element naming it follows, as for an image frame.
  // Kept per lane, because a page that (re)connects is sent every version before the frames, and a frame placed later
  // (a redraw, a frame shown again) draws the file by its plain name: each frame takes them as it lands.
  const fileVersions = new Map();   // lane -> Map(path -> v)
  function refreshFile(msg) {
    if (!msg || typeof msg.name !== "string" || typeof msg.v !== "string" || !msg.v) return;
    const lane = msg.lane || "main";
    const src = laneSrc(msg.name, lane);
    if (!src) return;
    const path = decodeURIComponent(src);
    if (!fileVersions.has(lane)) fileVersions.set(lane, new Map());
    fileVersions.get(lane).set(path, msg.v);
    pointEmbedsAt(path, msg.v, lane, null);
  }
  function applyFileVersions(lane, id) {
    const known = fileVersions.get(lane);
    if (!known) return;
    for (const [path, v] of known) pointEmbedsAt(path, v, lane, null, id);
  }
  function pointEmbedsAt(path, v, lane, skipId, onlyId) {
    if (!path || !v) return;
    for (const [id, card] of canvasFor(lane).cards) {
      if (id === skipId || (onlyId != null && id !== onlyId) || !card || !card.el) continue;
      for (const m of card.el.querySelectorAll("img, video, audio, source")) {
        for (const attr of ["src", "data-cbsrc", "poster", "data-cbposter"]) {
          const cur = m.getAttribute(attr);
          if (!cur) continue;
          const u = new URL(cur, location.href);
          if (decodeURIComponent(u.pathname) !== path || u.searchParams.get("v") === v) continue;
          u.searchParams.set("v", v);
          if (m.tagName === "IMG" && attr === "src") m.addEventListener("load", relayoutSoon, { once: true });
          m.setAttribute(attr, u.pathname + u.search);
          if (m.tagName === "SOURCE" && m.parentElement && m.parentElement.load) m.parentElement.load();
        }
      }
    }
  }

  let frameScopeSeq = 0;
  // EVERY FRAME RENDERS INTO ONE PAGE, so an SVG id two frames both define (a gradient, a pattern,
  // a marker) resolves to whichever frame came first: found 2026-10-15, `strip-d8` drew with
  // `strip-d7`'s stripes. So the ids a frame REFERENCES — url(#x) in an attribute, a style or a
  // <style>, href="#x" on an SVG element — are prefixed with the frame's scope, references with them.
  // An id nothing in the frame references is left alone: that is the one `point` aims at.
  // Runs BEFORE scopeFrameStyles, which rewrites the <style> sheets this edits as text.
  const URL_REF = /url\\(\\s*(['"]?)#([^'")\\s]+)\\1\\s*\\)/g;
  const URL_ATTRS = ["fill", "stroke", "filter", "clip-path", "mask", "marker-start", "marker-mid",
                     "marker-end", "style"];
  function scopeSvgIds(body) {
    const els = body.querySelectorAll("*"), styles = body.querySelectorAll("style");
    const refd = new Set();
    const isHashRef = (el, v) => v && v[0] === "#" && el.namespaceURI === "http://www.w3.org/2000/svg";
    for (const el of els) {
      for (const a of URL_ATTRS) { const v = el.getAttribute(a); if (v) for (const m of v.matchAll(URL_REF)) refd.add(m[2]); }
      for (const a of ["href", "xlink:href"]) { const v = el.getAttribute(a); if (isHashRef(el, v)) refd.add(v.slice(1)); }
    }
    for (const st of styles) for (const m of (st.textContent || "").matchAll(URL_REF)) refd.add(m[2]);
    if (!refd.size) return;
    const tag = body.dataset.cbscope || (body.dataset.cbscope = "f" + (++frameScopeSeq));
    const mine = new Set();
    for (const el of els) if (el.id && refd.has(el.id) && !mine.has(el.id)) { mine.add(el.id); el.id = tag + "--" + el.id; }
    if (!mine.size) return;
    const fix = (v) => v.replace(URL_REF, (all, q, id) => (mine.has(id) ? "url(" + q + "#" + tag + "--" + id + q + ")" : all));
    for (const el of els) {
      for (const a of URL_ATTRS) { const v = el.getAttribute(a); if (v && v.includes("url(")) el.setAttribute(a, fix(v)); }
      for (const a of ["href", "xlink:href"]) { const v = el.getAttribute(a);
        if (isHashRef(el, v) && mine.has(v.slice(1))) el.setAttribute(a, "#" + tag + "--" + v.slice(1)); }
    }
    for (const st of styles) if ((st.textContent || "").includes("url(")) st.textContent = fix(st.textContent);
  }

  function scopeFrameStyles(body) {
    const styles = body.querySelectorAll("style");
    if (!styles.length) return;
    const tag = body.dataset.cbscope || (body.dataset.cbscope = "f" + (++frameScopeSeq));
    const scope = '[data-cbscope="' + tag + '"]';
    const one = (sel) => {
      const s = sel.trim();
      if (!s) return s;
      // (backslashes doubled: this JS lives in a plain Python string, PAGE)
      const rest = s.replace(/^((html|body|:root)(?![\\w-])\\s*)+/i, "");
      if (rest === s) return scope + " " + s;             // an ordinary selector: inside the frame
      if (!rest) return scope;                            // `body` / `html` / `:root` alone: the frame
      return /^[.#\\[:]/.test(rest) ? scope + rest        // `body.dark` -> the frame, with that class
                                   : scope + " " + rest;  // `body .x` / `html > p` -> inside the frame
    };
    const fix = (rules) => {
      for (const r of rules) {
        if (r.selectorText != null) {
          try { r.selectorText = r.selectorText.split(",").map(one).join(", "); } catch (_) {}
        } else if (r.cssRules) {
          fix(r.cssRules);                                // @media / @supports / @layer blocks
        }
      }
    };
    for (const st of styles) { try { if (st.sheet) fix(st.sheet.cssRules); } catch (_) {} }
  }

  // Appended to an `anim` frame's html (after </html> the parser still runs it, and the file keeps its
  // doctype). On load it checks the contract, seeks 0 once so a throw is caught before anything plays,
  // tells the page the size (`window.width`/`height`, default 1280x720), then loops seek over the
  // duration. A `restart` message from the page sets the clock back to 0 and loops again. NARRATION
  // SYNC (2026-10-23): the file may name its beats, `window.beats = {name: seconds}`; a `beat` message
  // seeks to one and plays only to the next beat (or the end), then HOLDS there, so the animation
  // advances as the agent explains it rather than running ahead of the voice. "<" + "/script>" so this
  // page's own script block is not closed by the string.
  // THE FRAME FITS ITS CONTENT, never the other way round (JJ: "But I thought the frames would
  // accommodate the content and not the other way around"; 15:35:38, a bandwidth frame drawn taller than its declared
  // box showed a scroll bar). We can't read a sandboxed opaque-origin document, so the driver reports the content's
  // scroll size whenever it overflows the box ({size}), on load, on a resize and once a second while it plays, and
  // the page grows the box to it (`animSize`). window.width/height stay the first guess. Its own scrollbars are
  // hidden: nothing inside an animation can be scrolled (the iframe takes no pointer), so one only ever hid content.
  // A POINT INSIDE THE ANIMATION (the design, approved, after JJ "Can you highlight in
  // animations?"). A selector can't reach into this sandboxed document, so the file may opt in beside its beats:
  // `window.highlights = [short names]` and `window.highlight(name | null)`. The page sends {cbAnim: "highlight", name};
  // only a declared name (or null, the clear) reaches the file, and the driver re-seeks the current t so it paints now,
  // while the clock keeps running. A throw clears it and is reported once. No API is not an error (highlights: null).
  const ANIM_DRIVER = "<script>(() => {" +
    "const W = window; let t0 = 0, from = 0, until = -1, d = 0, beats = {}, sent = '', lastFit = 0, over = null, asks = 0;" +
    "let lights = null, cur = 0, playing = false, hlTold = false;" +
    // PAUSED: no requestAnimationFrame at all, the last frame held. Each animation repainting every frame while
    // nobody could see it took his GPU to 100% (a lane of 18 of them, open). The page says play or pause
    // (`gateAnims`); resuming shifts the clock by the time paused, so it goes on where it stopped.
    "let paused = false, pausedAt = 0, ticking = false, tick = null;" +
    "const runLoop = () => { if (!ticking && tick && playing && !paused) { ticking = true; requestAnimationFrame(tick); } };" +
    "const light = name => {" +
    "  if (!lights || (name !== null && !lights.includes(name))) return;" +
    "  try { W.highlight(name); }" +
    "  catch (err) {" +
    "    try { W.highlight(null); } catch (_) {}" +
    "    if (!hlTold) { hlTold = true; tell({ highlightError: 'window.highlight(' + JSON.stringify(name) + ') threw: ' + (err && err.message || err) }); }" +
    "  }" +
    "  if (playing) { try { W.seek(cur); } catch (_) {} }" +
    "};" +
    "const tell = m => parent.postMessage(Object.assign({ cbAnim: true }, m), '*');" +
    // A FIXED POINT (mizar, 2026-11-19 15:48): content sized from the box (100vh plus the default body margin)
    // overflows by the same amount at every size, so growing the box to it would never end. An overflow that came
    // back unchanged after a grow is one that grows with the box: stop asking. Three asks at most, ever.
    "const fit = () => {" +
    "  const e = document.documentElement;" +
    "  const dw = e.scrollWidth - e.clientWidth, dh = e.scrollHeight - e.clientHeight;" +
    "  if (dw <= 0 && dh <= 0) return;" +
    "  const k = e.scrollWidth + 'x' + e.scrollHeight;" +
    "  if (k === sent || asks >= 3) return;" +
    "  if (over && Math.abs(over[0] - dw) <= 1 && Math.abs(over[1] - dh) <= 1) { asks = 3; return; }" +
    "  over = [dw, dh]; asks += 1;" +
    "  sent = k; tell({ size: { width: e.scrollWidth, height: e.scrollHeight } });" +
    "};" +
    "addEventListener('message', e => {" +
    "  if (e.source !== parent || !e.data) return;" +
    "  if (e.data.cbAnim === 'restart') { t0 = performance.now(); pausedAt = t0; until = -1; }" +
    "  if (e.data.cbAnim === 'beat' && e.data.name in beats) {" +
    "    from = beats[e.data.name];" +
    "    until = Math.min(d, ...Object.values(beats).filter(v => v > from));" +
    "    t0 = performance.now(); pausedAt = t0;" +
    "  }" +
    "  if (e.data.cbAnim === 'pause' && !paused) { paused = true; pausedAt = performance.now(); }" +
    "  if (e.data.cbAnim === 'play' && paused) { paused = false; t0 += performance.now() - pausedAt; runLoop(); }" +
    "  if (e.data.cbAnim === 'highlight' && (e.data.name === null || typeof e.data.name === 'string')) light(e.data.name);" +
    "});" +
    "addEventListener('load', () => {" +
    "  d = Number(W.duration);" +
    "  if (typeof W.seek !== 'function') return tell({ error: 'does not define window.seek(t)' });" +
    "  if (!(d > 0)) return tell({ error: 'does not set window.duration (seconds, more than 0)' });" +
    "  for (const [k, v] of Object.entries(W.beats || {})) {" +
    "    if (!(Number(v) >= 0 && Number(v) <= d)) return tell({ error: 'window.beats.' + k + ' = ' + v + ' is not seconds within 0..' + d });" +
    "    beats[k] = Number(v);" +
    "  }" +
    "  if (W.highlights !== undefined) {" +
    "    const h = W.highlights;" +
    "    if (typeof W.highlight !== 'function') return tell({ error: 'sets window.highlights but does not define window.highlight(name)' });" +
    "    if (!Array.isArray(h)) return tell({ error: 'window.highlights is not an array of names' });" +
    "    const bad = h.find(n => typeof n !== 'string' || !/^[A-Za-z0-9_-]{1,40}$/.test(n));" +
    "    if (bad !== undefined) return tell({ error: 'window.highlights has ' + JSON.stringify(bad) + ': names are letters, digits, - and _, at most 40' });" +
    "    lights = h.slice(0, 64);" +
    "  }" +
    "  try { W.seek(0); } catch (err) { return tell({ error: 'window.seek(0) threw: ' + (err && err.message || err) }); }" +
    "  tell({ ok: true, width: Number(W.width) || 1280, height: Number(W.height) || 720, beats: Object.keys(beats), highlights: lights });" +
    "  document.documentElement.style.overflow = 'hidden';" +
    "  fit();" +
    "  try { const ro = new ResizeObserver(fit); ro.observe(document.documentElement);" +
    "        if (document.body) ro.observe(document.body); } catch (_) {}" +
    "  t0 = performance.now(); pausedAt = t0; playing = true;" +
    "  tick = now => {" +
    "    if (paused) { ticking = false; return; }" +
    "    if (now - lastFit > 1000) { lastFit = now; fit(); }" +
    "    const s = Math.max(0, now - t0) / 1000;" +
    "    cur = until < 0 ? s % d : Math.min(from + s, until);" +
    "    try { W.seek(cur); } catch (_) { ticking = false; return; }" +
    "    requestAnimationFrame(tick);" +
    "  };" +
    "  runLoop();" +
    "});" +
    "})();<" + "/script>";

  // AN ANIMATION PLAYS ONLY WHERE HE CAN SEE IT. JJ, "whenever I run my Chrome browser, the GPU jumps to 100%": every
  // animation on the open lane repainted every frame, on screen or not, and a lane held 18 of them. Now one plays only
  // while its card is on screen in the open canvas of the live lane, the tab visible, and the card at least
  // ANIM_PLAY_MIN_PX wide (smaller, it is a thumbnail of a board at a zoom-out); otherwise it holds its frame and asks
  // for no animation frames at all. Pure so the test runs it.
  const ANIM_PLAY_MIN_PX = 160;
  function animPlays(s) {
    if (s.lane !== s.live || s.hidden || !s.portReady || !s.rect || !s.port) return false;
    const r = s.rect, p = s.port;
    if (r.width < ANIM_PLAY_MIN_PX) return false;
    return r.right > p.left && r.left < p.right && r.bottom > p.top && r.top < p.bottom;
  }
  // Tell each animation whether to play: on every settled camera move, lane switch, tab show or hide, canvas open or
  // close, a new animation, and once a second for whatever else moves a card. Only a change is posted.
  function gateAnims() {
    const port = portReady() ? view.getBoundingClientRect() : null;
    for (const [lane, c] of canvases) {
      for (const card of c.cards.values()) {
        const a = card.body && card.body._anim;
        if (!a || !a.setPlaying) continue;
        const f = a.frame;
        a.setPlaying(!!f && f.isConnected && animPlays({ lane, live, hidden: document.hidden, portReady: !!port, port,
                                                           rect: f.getBoundingClientRect() }));
      }
    }
  }
  document.addEventListener("visibilitychange", () => gateAnims());
  setInterval(() => gateAnims(), 1000);

  // An animation's reported content size, or null: only from that frame's own window, numbers only, within bounds.
  function animSize(e, win) {
    const d = e && e.data;
    if (!win || e.source !== win || !d || d.cbAnim !== true || !d.size) return null;
    const w = Number(d.size.width), h = Number(d.size.height);
    if (!Number.isFinite(w) || !Number.isFinite(h)) return null;
    const clamp = v => Math.round(Math.min(4000, Math.max(120, v)));
    return { width: clamp(w), height: clamp(h) };
  }

  // A chart's vega view, once drawn, and the rows that arrived before it was. Keyed by lane too: two lanes can
  // each have a frame called `costs`.
  const rowsWaiting = new Map();
  const chartKey = (lane, id) => (lane || "main") + "/" + (id || "main");
  async function applyRows(view, msg) {
    try {
      const cs = vega.changeset();
      if (msg.remove_all) cs.remove(() => true);
      if (msg.insert && msg.insert.length) cs.insert(msg.insert);
      await view.change(msg.data_name || "table", cs).runAsync();
      // Vega does not always resize for new data; the camera measures the card,
      // so a chart that silently outgrew its box would be cropped.
      view.resize();
      if ((msg.lane || "main") === live) requestAnimationFrame(() => layout("chart"));
    } catch (_) { /* a bad row set must not take the surface down */ }
  }

  // WHAT A FRAME CAN'T DO ON THIS PAGE (mizar L1, vela 2026-11-18 12:43). A frame's HTML went in through innerHTML as
  // written, and while a <script> there never runs, an `onerror` on an <img>, a `javascript:` link or a `data:` page
  // did, in this page's origin, whose URL carries the token. So a frame is parsed in an inert <template> (nothing
  // loads, nothing fires), stripped of what can run, and only then put on the page. An <iframe> stays (the maps draw
  // in one) but is sandboxed without allow-same-origin: its scripts run in an opaque origin, never this page's.
  const FRAME_DROP = new Set(["script", "object", "embed", "base", "meta", "frame", "frameset", "applet", "portal"]);
  const FRAME_URL_ATTRS = ["href", "src", "xlink:href", "action", "formaction", "poster", "background", "srcset",
                           "data", "ping", "lowsrc", "dynsrc", "cite", "codebase"];
  function badUrl(v, el, name) {
    let s = "";
    for (const ch of String(v)) if (ch.charCodeAt(0) > 32) s += ch;   // browsers ignore blanks and controls here
    s = s.toLowerCase();
    if (s.startsWith("javascript:") || s.startsWith("vbscript:")) return true;
    if (!s.startsWith("data:")) return false;
    // an inline picture is a picture: data:image on an <img>/<image>/<source> (an SVG there runs no script)
    return !(s.startsWith("data:image/") && ["img", "image", "source"].includes(el.localName) &&
             (name === "src" || name === "href" || name === "xlink:href" || name === "srcset"));
  }
  function sanitizeFrame(root) {
    for (const el of [...root.querySelectorAll("*")]) {
      const tag = el.localName;
      if (FRAME_DROP.has(tag)) { el.remove(); continue; }
      const target = (el.getAttribute("attributeName") || el.getAttribute("attributename") || "").toLowerCase();
      if ((tag === "set" || tag === "animate") && target.includes("href")) { el.remove(); continue; }
      for (const { name } of [...el.attributes]) {
        const n = name.toLowerCase();
        if (n.startsWith("on")) el.removeAttribute(name);
        else if (FRAME_URL_ATTRS.includes(n) && badUrl(el.getAttribute(name), el, n)) el.removeAttribute(name);
      }
      if (tag === "iframe") el.setAttribute("sandbox", "allow-scripts allow-popups");
    }
    return root;
  }
  function frameFragment(html) {
    const t = document.createElement("template");
    t.innerHTML = html;
    return sanitizeFrame(t.content);
  }

  async function paint(body, msg) {
    body._anim = null;   // a redraw that fails, or is no longer an animation, must not keep the old one's beats and names
    if (msg.kind === "mermaid") {
      // Render off-document, then swap in. mermaid.render throws on a bad
      // definition and an agent WILL send one — show it rather than blanking
      // the card, because a blank card looks like the tunnel died.
      try {
        const { svg } = await mermaid.render("m" + (++seq), msg.content);
        body.replaceChildren(frameFragment(svg));   // mermaid's SVG is a frame's HTML too: see sanitizeFrame
      } catch (err) {
        body.innerHTML = "<pre></pre>";
        body.firstChild.textContent = String(err && err.message || err);
        // JJ: the error shows on the canvas but the AGENT that drew it never learned and
        // gave up, falling back to markdown. RETURN it so `place()` reports the failure to the server
        // regardless of live lane — the real case is an agent drawing while JJ is on ANOTHER lane,
        // where the live-lane-only `report()` never runs, so a silent "ok" was all the agent saw.
        return String(err && err.message || err);
      }
    } else if (msg.kind === "vega") {
      // Keep the VIEW, not just the markup: `rows` later calls change() on it,
      // which is what makes an update a changeset instead of a re-render.
      if (!window.vegaEmbed) {
        body.innerHTML = "<pre></pre>";
        body.firstChild.textContent = msg.content;
      } else {
        body.innerHTML = "";
        try {
          const spec = typeof msg.content === "string" ? JSON.parse(msg.content) : msg.content;
          // Transparent, and every colour taken from the page: vega defaults to
          // a white plot area, which is invisible-on-white in one theme and a
          // glaring white slab in the other. Same both-themes rule as the
          // matplotlib chrome.
          const res = await vegaEmbed(body, spec, {
            actions: false, renderer: "svg", background: "transparent",
            config: { background: "transparent",
                      view: { stroke: "transparent" },
                      axis: { domainColor: "currentColor", tickColor: "currentColor",
                              gridColor: "currentColor", gridOpacity: 0.12,
                              labelColor: "currentColor", titleColor: "currentColor" },
                      legend: { labelColor: "currentColor", titleColor: "currentColor" },
                      title: { color: "currentColor" } },
          });
          const key = chartKey(msg.lane, msg.id);
          views.set(key, res.view);
          const waiting = rowsWaiting.get(key) || [];
          rowsWaiting.delete(key);
          for (const r of waiting) await applyRows(res.view, r);
        } catch (err) {
          body.innerHTML = "<pre></pre>";
          body.firstChild.textContent = String(err && err.message || err);
          return String(err && err.message || err);   // reported like a mermaid failure (2026-10-15)
        }
      }
    } else if (msg.kind === "markdown") {
      // Rendered client-side for the same reason mermaid is: the agent emits
      // the source it was going to write anyway, and the browser does the
      // layout. Markdown is the cheapest tier that can carry prose.
      if (window.marked) {
        const md = document.createElement("div");
        md.className = "md";
        md.appendChild(frameFragment(marked.parse(msg.content)));   // markdown passes raw HTML through: same rules
        body.replaceChildren(md);
        scopeSvgIds(body);   // raw inline <svg> in markdown; mermaid's own ids are unique per render
        openLinksOutside(body);
        mediaFromImages(body);   // before resolveLaneImages, so the player's src is the lane file's
        resolveLaneImages(body, msg.lane || live);
        // FENCED MERMAID INSIDE MARKDOWN (JJ: "agents are writing a markdown frame with
        // Mermaid inside of it, and the mermaid doesn't render"). marked turns ```mermaid into a plain
        // <pre><code class="language-mermaid"> block and stops there, so the diagram showed as its
        // source. Render each block with the same mermaid.render a `.mmd` frame uses, in place. A bad
        // block shows its error where the diagram would be, and the first error is RETURNED so the
        // agent learns it, as for a `.mmd` frame (see the mermaid branch above).
        let firstErr = null;
        for (const code of [...body.querySelectorAll("pre > code.language-mermaid")]) {
          const pre = code.parentElement;
          try {
            const { svg } = await mermaid.render("m" + (++seq), code.textContent);
            const fig = document.createElement("div");
            fig.className = "md-mermaid";
            fig.replaceChildren(frameFragment(svg));
            pre.replaceWith(fig);
          } catch (err) {
            const msgText = String(err && err.message || err);
            code.textContent = msgText + "\\n\\n" + code.textContent;   // doubled backslashes: PAGE is a Python string, so a single one becomes a real line break in the JS
            if (!firstErr) firstErr = msgText;
          }
        }
        if (firstErr) return firstErr;
      } else {
        body.innerHTML = '<pre class="md"></pre>';
        body.firstChild.textContent = msg.content;
      }
    } else if (msg.kind === "html" || msg.kind === "svg" || msg.kind === "ink") {
      // `ink` (spec 015) is the human's strokes, already an svg in canvas-local coords — rendered
      // like any inline svg; the card CSS makes it a transparent, click-through overlay so it sits
      // ON TOP of whatever it was drawn over.
      body.replaceChildren(frameFragment(msg.content));   // never innerHTML as written: see sanitizeFrame
      scopeSvgIds(body);   // before scopeFrameStyles: it edits <style> as text
      if (msg.kind === "html") { scopeFrameStyles(body); resolveLaneImages(body, msg.lane || live); }
      openLinksOutside(body);
    } else if (msg.kind === "text") {
      body.innerHTML = "<pre></pre>";
      body.firstChild.textContent = msg.content;
    } else if (msg.kind === "image") {
      // spec 022: an image the agent dropped into its lane folder. The frame carries the URL the
      // server serves it from (content-hashed, so an overwrite re-renders), never the bytes.
      const img = document.createElement("img");
      img.src = withSession(String(msg.content || ""));
      img.alt = msg.id || "";
      img.draggable = false;   // a drag over a picture pans the canvas (see the CSS rule)
      img.style.maxWidth = "100%";
      img.style.display = "block";
      img.onload = () => relayoutSoon();
      body.innerHTML = "";
      body.appendChild(img);
      holdImages(body, msg.lane || live);
    } else if (msg.kind === "anim") {
      // AN ANIMATION PLAYS LIVE (JJ: "why do we need to render to MP4 to play it on the
      // canvas?"). The file sets `window.duration` and defines `window.seek(t)`, drawing every pixel
      // from t; ANIM_DRIVER, appended to it, loops seek over the duration on requestAnimationFrame.
      // SANDBOXED to scripts only: no same-origin, so the agent's code cannot reach this page, its
      // token or its routes; it talks to us only by postMessage. A file that cannot play is shown in
      // the card and RETURNED, so the drawing agent hears about it like a mermaid error.
      const frame = document.createElement("iframe");
      frame.className = "anim";
      frame.setAttribute("sandbox", "allow-scripts");
      // NO CAMERA, NO MIC, whatever this origin was allowed (vela 2026-11-18 14:23): never delegated to a frame
      frame.allow = "camera 'none'; microphone 'none'; display-capture 'none'";
      // FOCUS NEVER GOES IN (vela + mizar, 2026-11-12). With focus inside, his Space, 1-9, M and Escape stayed
      // in the frame; relaying them out gave the frame's own agent-written scripts a channel to fake them
      // (mute him, switch his lane) with no key pressed. So nothing is relayed: the frame takes no click and
      // no tab stop, a click lands on its card here, and his keys reach `relayShortcutKey`, our code. An
      // animation is drawn from seek(t) and beats and takes no input (no frame on disk has a handler).
      frame.setAttribute("tabindex", "-1");
      frame.style.pointerEvents = "none";
      frame.style.width = "1280px"; frame.style.height = "720px";   // until the file says otherwise
      body.innerHTML = "";
      body.appendChild(frame);
      const said = await new Promise(res => {
        const done = v => { removeEventListener("message", on); clearTimeout(timer); res(v); };
        const on = e => { if (e.source === frame.contentWindow && e.data && e.data.cbAnim) done(e.data); };
        const timer = setTimeout(() => done(null), 5000);   // silent: claim nothing either way
        addEventListener("message", on);
        frame.srcdoc = String(msg.content || "") + ANIM_DRIVER;
      });
      if (said && said.error) {
        const text = (msg.file || msg.id) + " " + said.error;
        body.innerHTML = "<pre></pre>";
        body.firstChild.textContent = text;
        return text;
      }
      if (said) { frame.style.width = said.width + "px"; frame.style.height = said.height + "px"; }
      const post = m => { if (frame.contentWindow) frame.contentWindow.postMessage(m, "*"); };
      // `lights`: the names the file declared it can light (null: no API; `said` null: it never reported, unknown).
      let playingNow;   // what the frame was last told: undefined until the first gate, so that one always goes
      body._anim = { beats: new Set((said && said.beats) || []),
                     lights: said ? (Array.isArray(said.highlights) ? new Set(said.highlights) : null) : undefined,
                     frame,
                     setPlaying(on) { if (on === playingNow) return; playingNow = on; post({ cbAnim: on ? "play" : "pause" }); },
                     restart() { post({ cbAnim: "restart" }); },
                     beat(name) { post({ cbAnim: "beat", name }); },
                     highlight(name) { post({ cbAnim: "highlight", name }); } };
      // The content's size, when it outgrows the box: only from THIS frame's window (animSize), and let go once the
      // frame is gone (a redraw makes a new iframe and a new listener).
      const onSize = e => {
        if (!frame.isConnected) { removeEventListener("message", onSize); return; }
        const r = animSize(e, frame.contentWindow);
        if (!r) return;
        frame.style.width = r.width + "px"; frame.style.height = r.height + "px";
        relayoutSoon();
      };
      addEventListener("message", onSize);
      relayoutSoon();
      setTimeout(() => gateAnims(), 0);   // once its card is in place: off screen, it stops at once
    } else if (msg.kind === "live") {
      // A LIVE FRAME (JJ: "Command Bridge only holds the ability to render a live frame and the
      // communication channel and protocol back through it"; "the frame itself should be self-contained into a single
      // thing"). Its own folder's page, served under a CSP that gives it no network (live.PAGE_CSP), in an iframe
      // SANDBOXED to scripts: no same-origin, so its code cannot reach this page, its token or its routes. It talks
      // to us only through the channel (liveMessage). Unlike an animation it takes clicks: it is something he uses.
      // A new version only re-sends the data into the same iframe; a page edit (a new `src`) reloads it.
      let c = null;
      try { c = JSON.parse(String(msg.content || "")); } catch (_) { c = null; }
      if (!c || typeof c.src !== "string") {
        body.innerHTML = "<pre></pre>";
        body.firstChild.textContent = (msg.file || msg.id) + " is not a readable live frame";
        return body.firstChild.textContent;
      }
      const src = withSession(c.src);
      let frame = body.querySelector(":scope > iframe.live");
      if (!frame || frame.dataset.src !== src) {
        frame = document.createElement("iframe");
        frame.className = "live";
        frame.setAttribute("sandbox", "allow-scripts");
        // NO CAMERA, NO MIC, whatever this origin was allowed (vela 2026-11-18 14:23), as for an animation
        frame.allow = "camera 'none'; microphone 'none'; display-capture 'none'";
        frame.dataset.src = src;
        const size = Array.isArray(c.size) ? c.size : [1200, 750];
        frame.style.width = size[0] + "px"; frame.style.height = size[1] + "px";
        frame.addEventListener("load", () => liveSend(frame));
        body.replaceChildren(frame);
        frame.src = src;
      }
      frame.dataset.lane = msg.lane || live;
      frame.dataset.frame = msg.id;
      frame.dataset.version = String(c.version || 0);
      frame._live = { data: c.data || {}, version: c.version || 0 };
      liveSend(frame);
      relayoutSoon();
    } else {
      body.innerHTML = "";
    }
    unshrink(body, msg.kind);
    highlight(body);
    addCodeCopy(body, msg.kind);
  }

  // ---- THE LIVE FRAME CHANNEL (live.py; vela 12:28) ----------------------------------------------------------------
  // In: {type: "cb-live-data", data, version, viewport} on load and on every new version. Out: {type: "cb-live-act",
  // action, args, version} and {type: "cb-live-size", width, height}, taken ONLY from a live iframe's own window, and
  // the lane and frame are that iframe's, never the message's: a frame cannot act as another. An act is relayed to
  // /live/tap with this page's token; the server pins, caps and versions it. The reply goes back as cb-live-result.
  function liveSend(frame) {
    const s = frame._live;
    if (!s || !frame.contentWindow) return;
    const r = view.getBoundingClientRect();
    const viewport = { width: Math.round(r.width), height: Math.round(r.height) };
    frame.dataset.viewportSent = viewport.width + "x" + viewport.height;
    try {
      frame.contentWindow.postMessage({ type: "cb-live-data", data: s.data, version: s.version, viewport }, "*");
    } catch (_) {}
  }
  // A frame that loaded while the canvas was hidden was told a 0x0 viewport, and a frame told one size keeps sizing
  // itself to it: when the canvas opens or its viewport changes, each live frame told another size hears the real one.
  function liveResend() {
    const r = view.getBoundingClientRect();
    const now = Math.round(r.width) + "x" + Math.round(r.height);
    for (const frame of document.querySelectorAll("iframe.live")) {
      if (frame._live && frame.dataset.viewportSent !== now) liveSend(frame);
    }
  }
  // Pure, so the test runs it: what a message from a frame means, or null.
  // `focus`: {active: document.activeElement, now: performance.now(), has: document.hasFocus()}, for the step keys.
  function liveMessage(ev, frames, token, parentToken, focus) {
    const d = ev && ev.data;
    if (!d || typeof d !== "object" || !["cb-live-act", "cb-live-size", "cb-live-key"].includes(d.type)) return null;
    const frame = [...frames].find(f => f.contentWindow && ev.source && f.contentWindow === ev.source);
    if (!frame) return null;
    // Left / Right with focus inside the frame (live.LIVE_KIT; vela 12:43): those two only, so a frame faking one can
    // move the camera between frames and nothing more.
    // And only while that frame has the keyboard, at no more than a hand's pace (mizar on bef8eae, vela 13:06): a frame
    // acting on its own could otherwise post keys with none pressed and walk his camera through the lane.
    if (d.type === "cb-live-key") {
      const KEY_MIN_MS = 250;
      // activeElement stays on the iframe after the keyboard leaves this window, so the document must have it too.
      if (!focus || !focus.has || focus.active !== frame) return null;
      const dir = d.key === "ArrowLeft" ? -1 : d.key === "ArrowRight" ? 1 : 0;
      if (!dir || focus.now - Number(frame.dataset.keyAt || -1e9) < KEY_MIN_MS) return null;
      frame.dataset.keyAt = String(focus.now);
      return { kind: "step", dir };
    }
    if (d.type === "cb-live-size") {
      const w = Number(d.width), h = Number(d.height);
      if (!(w > 0 && h > 0)) return null;
      const out = { kind: "size", width: Math.round(Math.min(4000, Math.max(200, w))),
                    height: Math.round(Math.min(4000, Math.max(120, h))) };
      // Its smallest text, in its own CSS px (vela 13:57): the canvas cannot read inside the iframe, and the
      // legibility floor (minFontPx, containsWhole) needs it to choose between showing it whole and fit-width.
      const f = Number(d.min_font);
      if (f > 0) out.min_font = Math.min(72, Math.max(6, f));
      return out;
    }
    const action = d.action, args = d.args;
    if (typeof action !== "string" || !action || action.length > 80 || !args || typeof args !== "object"
        || Array.isArray(args)) return null;
    const tok = token || parentToken || "";
    let url = withSession("/live/tap");
    if (tok) url += (url.indexOf("?") < 0 ? "?" : "&") + "token=" + encodeURIComponent(tok);
    const body = { lane: frame.dataset.lane, frame: frame.dataset.frame, action, args };
    const ver = Number.isInteger(d.version) ? d.version : parseInt(frame.dataset.version || "", 10);
    if (!isNaN(ver)) body.version = ver;
    return { kind: "act", url, body };
  }
  addEventListener("message", (e) => {
    const frames = document.querySelectorAll("iframe.live");
    let parentSearch = "";
    try { parentSearch = window.parent !== window ? window.parent.location.search : ""; } catch (_) {}
    const r = liveMessage(e, frames, new URLSearchParams(location.search).get("token") || "",
                          new URLSearchParams(parentSearch).get("token") || "",
                          { active: document.activeElement, now: performance.now(), has: document.hasFocus() });
    if (!r) return;
    const frame = [...frames].find(f => f.contentWindow === e.source);
    if (r.kind === "step") { stepFrame(r.dir); return; }
    if (r.kind === "size") {
      frame.style.width = r.width + "px"; frame.style.height = r.height + "px";
      if (r.min_font) frame.dataset.minFont = String(r.min_font); else delete frame.dataset.minFont;
      relayoutSoon();
      return;
    }
    const reply = (m) => { try { e.source.postMessage(Object.assign({ type: "cb-live-result" }, m), "*"); } catch (_) {} };
    fetch(r.url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(r.body) })
      .then(res => res.json().catch(() => ({})))
      .then(out => reply({ ok: Boolean(out.ok), error: out.error || null, version: out.version ?? null,
                           data: out.data ?? null }))
      .catch(() => reply({ ok: false, error: { code: "unreachable", message: "Couldn\\u2019t reach the server" } }));
  });

  // Belt and braces for the image drag: an <img> inside an html frame isn't created by paint(), so
  // stop any native drag that starts inside a card (Firefox ignores -webkit-user-drag).
  document.addEventListener("dragstart", e => { if (e.target.closest && e.target.closest(".card[data-frame]")) e.preventDefault(); }, true);

  // ---- copy buttons (JJ) ------------------------------------------------------------
  // "content" copies what the agent wrote — the frame's SOURCE (markdown, mermaid, html, svg, json,
  // text), which is what pastes usefully elsewhere — or, for an image frame, the picture itself.
  // "path" copies the full path of the file the frame renders.
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (_) {}
    // Fallback for a context without the async clipboard (an iframe policy, plain http off-box).
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    let ok = false; try { ok = document.execCommand("copy"); } catch (_) {}
    ta.remove(); return ok;
  }
  async function copyImage(url) {
    try {
      const blob = await (await fetch(url)).blob();
      let png = blob;
      if (blob.type !== "image/png") {   // the clipboard takes PNG everywhere; convert anything else
        const bmp = await createImageBitmap(blob);
        const cv = document.createElement("canvas"); cv.width = bmp.width; cv.height = bmp.height;
        cv.getContext("2d").drawImage(bmp, 0, 0);
        png = await new Promise(res => cv.toBlob(res, "image/png"));
      }
      await navigator.clipboard.write([new ClipboardItem({ "image/png": png })]);
      return true;
    } catch (_) { return copyText(new URL(url, location.href).href); }
  }
  function flash(btn, ok) {
    const was = btn.textContent;
    btn.textContent = ok ? "copied" : "failed"; btn.classList.toggle("done", ok);
    setTimeout(() => { btn.textContent = was; btn.classList.remove("done"); }, 1200);
  }
  function addCopyTools(bar, c) {
    const tools = document.createElement("span");
    tools.className = "tools";
    const mk = (label, title, fn) => {
      const b = document.createElement("button");
      b.type = "button"; b.textContent = label; b.title = title;
      // Stop the press from starting a pan or a frame drag on the card underneath.
      b.addEventListener("pointerdown", e => e.stopPropagation());
      b.addEventListener("click", async e => { e.stopPropagation(); flash(b, await fn()); });
      tools.appendChild(b);
    };
    mk("copy", "Copy this frame's content", () => {
      const m = c.src || {};
      return m.kind === "image" ? copyImage(withSession(String(m.content || ""))) : copyText(String(m.content ?? ""));
    });
    if (c.path) mk("path", "Copy the path of this frame's file", () => copyText(c.path));
    const m = c.src || {};
    if (m.kind === "markdown" && m.file) {
      const b = document.createElement("button");
      b.type = "button"; b.textContent = "edit"; b.title = "Edit this frame's markdown here";
      b.addEventListener("pointerdown", e => e.stopPropagation());
      b.addEventListener("click", e => { e.stopPropagation(); openEditor(c); });
      tools.appendChild(b);
    }
    bar.appendChild(tools);
  }

  // ---- EDIT IN PLACE (JJ: "It'd be great if we could edit right in the canvas."; then, a
  // plain markdown text box). The frame's source in a text box under its title bar; Save (or Ctrl+S) writes his text
  // over the frame's file through /frame-edit, which refuses if the agent changed the file while he typed (his text
  // stays in the box) and tells the lane that owns the frame. Cancel, or Esc with nothing changed, puts the frame back.
  function openEditor(c) {
    if (c.el.querySelector(":scope > .editor")) return;
    if (reading === c.el) stopReading();
    // His hand is on the canvas: no look follows its card, or replays, while he edits (review finding 9).
    tellTouched(); cancelFlight(); handCancelsLook("edit"); looksDone();
    const m = c.src || {};
    const base = String(m.content ?? "");
    const ed = document.createElement("div");
    ed.className = "editor";
    const ta = document.createElement("textarea");
    ta.value = base; ta.spellcheck = true;
    const row = document.createElement("div"); row.className = "row";
    const btn = (label, cls, fn) => {
      const b = document.createElement("button");
      b.type = "button"; b.textContent = label; if (cls) b.className = cls;
      b.addEventListener("click", e => { e.stopPropagation(); fn(); });
      row.appendChild(b); return b;
    };
    const msg = document.createElement("span"); msg.className = "msg";
    let force = false, saving = false;
    const save = async () => {
      if (saving || c.orphan) return;                 // one save in flight at a time (review finding 8)
      saving = true; saveBtn.disabled = true;
      try { await saveOnce(); } finally { saving = false; saveBtn.disabled = !!c.orphan; }
    };
    const saveOnce = async () => {
      msg.textContent = "saving…";
      let r, body = {};
      try {
        // With this page's token, as a live frame's tap carries it (/live/tap): /frame-edit is the voice server's
        // route, which takes the token, not the canvas's own.
        let parentSearch = "";
        try { parentSearch = window.parent !== window ? window.parent.location.search : ""; } catch (_) {}
        const tok = new URLSearchParams(location.search).get("token") || new URLSearchParams(parentSearch).get("token") || "";
        let url = withSession("/frame-edit");
        if (tok) url += (url.indexOf("?") < 0 ? "?" : "&") + "token=" + encodeURIComponent(tok);
        r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ lane: m.lane || live, id: m.id, base, text: ta.value, force }) });
        body = await r.json().catch(() => ({}));
      } catch (err) { msg.textContent = "not saved: " + String(err && err.message || err); return; }
      if (r.ok) { closeEditor(c, ta.value); return; }
      if (body.code === "conflict") {
        force = true;
        saveBtn.textContent = "save anyway";
        msg.textContent = "The agent changed this frame while you edited. Your text is still here: save anyway, or cancel.";
        return;
      }
      msg.textContent = "not saved: " + (body.error || ("HTTP " + r.status));
    };
    const saveBtn = btn("save", "save", save);
    btn("cancel", "", () => closeEditor(c, null));
    row.appendChild(msg);
    ed.append(ta, row);
    // For drop(): a removed frame must not take his unsaved text with it (review finding 2).
    ed._dirty = () => ta.value !== base;
    ed._orphaned = () => {
      c.orphan = true;
      saveBtn.disabled = true;
      msg.textContent = "This frame was removed from the lane. Copy your text before you cancel.";
    };
    // ...and it came back (rewritten, unhidden, or a reconnect's sync): editable again, and a save is checked against
    // the file as it is now, so the agent's new version is never overwritten silently (second review, finding 1).
    ed._revived = () => {
      c.orphan = false;
      saveBtn.disabled = false;
      msg.textContent = "The frame is back. Saving checks your text against its current file.";
    };
    // Not a pan, not a zoom, not a frame drag: the editor is his.
    ed.addEventListener("pointerdown", e => e.stopPropagation());
    ta.addEventListener("keydown", e => {
      if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) { e.preventDefault(); save(); return; }
      if (e.key === "Escape") {
        if (ta.value === base) closeEditor(c, null);
        else msg.textContent = "Unsaved changes: save, or cancel to drop them.";
      }
    });
    c.body.style.display = "none";
    c.body.after(ed);
    ta.focus();
    relayoutSoon();
  }
  function closeEditor(c, saved) {
    const ed = c.el.querySelector(":scope > .editor");
    if (ed) ed.remove();
    c.body.style.display = "";
    // A frame removed while he edited goes now that its editor is closed.
    if (c.orphan) { c.orphan = false; drop(c.src.id, c.src.lane); return; }
    // Show what he saved at once; the watcher's re-render of the file follows with the same text.
    if (saved !== null && c.src) { c.src = { ...c.src, content: saved }; paint(c.body, c.src); }
    // A re-render that came while the body was hidden waited as `pending` (a diagram can't lay out unseen): draw it now
    // (review finding 3: after Cancel a frame showed "diagram renders when this lane is on screen").
    else if (c.pending) { const p = c.pending; c.pending = null; place(p); }
    relayoutSoon();
  }

  // A COPY BUTTON ON EVERY CODE BLOCK (JJ: "Whenever there is code in a frame in Command
  // Bridge, I would like that code section to have a copy button as well"), prompted by a `winget
  // upgrade` line magnus put on a frame for him to run: the frame's own copy takes the whole source.
  // Copies the block's text and nothing else. A plain text frame is one block, which the frame's own
  // copy already covers; a mermaid block is drawn as a diagram, not shown as code.
  function addCodeCopy(body, kind) {
    if (kind === "text") return;
    for (const pre of body.querySelectorAll("pre")) {
      if (pre.querySelector(":scope > button.codecopy") || pre.closest(".md-mermaid")) continue;
      const code = pre.querySelector(":scope > code");
      if (code && code.classList.contains("language-mermaid")) continue;
      const b = document.createElement("button");
      b.type = "button"; b.className = "codecopy"; b.textContent = "copy"; b.title = "Copy this code";
      b.addEventListener("pointerdown", e => e.stopPropagation());   // not a pan, not a frame drag
      b.addEventListener("click", async e => {
        e.stopPropagation();
        let text;
        if (code) text = code.textContent;
        else { const c = pre.cloneNode(true); c.querySelector("button.codecopy").remove(); text = c.textContent; }
        // Without the trailing newline a fenced block carries: pasted into a terminal, it would run.
        flash(b, await copyText(text.replace(/\\r?\\n$/, "")));
      });
      pre.appendChild(b);
    }
  }

  // Frames whose rendering needs real layout (mermaid, alone or fenced inside markdown).
  function needsLayout(msg) {
    return msg.kind === "mermaid" ||
      (msg.kind === "markdown" && /```\\s*mermaid/.test(String(msg.content || "")));
  }
  // A DIAGRAM'S SYNTAX, CHECKED WITHOUT DRAWING IT (atlas, 2026-10-06, with JJ's go: a frame that failed
  // to parse was never reported to the agent that wrote it). Drawing waits until the lane is on screen
  // (see place()), and with the canvas closed — the fleet home — that is never, so the error JJ later saw
  // had reached nobody. `mermaid.parse` needs no layout, so the verdict is reported the moment the frame
  // arrives. Covers a `.mmd` frame and every ```mermaid block in a markdown one; null when all parse.
  async function diagramSyntaxError(msg) {
    await CB_LIBS.settled;
    if (!window.mermaid) return null;   // no verdict without the parser: a CDN outage is not the agent's error
    const blocks = msg.kind === "mermaid" ? [String(msg.content || "")]
      : [...String(msg.content || "").matchAll(/```\\s*mermaid\\s*\\n([\\s\\S]*?)```/g)].map((m) => m[1]);
    for (const src of blocks) {
      try { await mermaid.parse(src); }
      catch (err) { return String(err && err.message || err); }
    }
    return null;
  }
  function reportRendered(lane, id, error, pending, anim) {
    // Fire-and-forget — the surface still works if the server never learns. `pending`: only PARSED,
    // not drawn (2026-10-15) — mermaid.parse accepts a `%%` comment above `---` front matter that
    // mermaid.render then rejects, so a parse pass is not "it rendered", and `say` must not read it so.
    // `anim`: an animation that reported in carries what it can light (null: no API) and its beats, so a point
    // into it can tell the agent what it lit or why not (the server's `_anim_inside`).
    const names = anim && anim.lights !== undefined
      ? { highlights: anim.lights ? [...anim.lights] : null, beats: [...anim.beats] } : {};
    fetch(withSession("/rendered"), { method: "POST", headers: { "Content-Type": "application/json" },
                         body: JSON.stringify({ lane, id, error: error || null,
                                                pending: Boolean(pending && !error), ...names }) }).catch(() => {});
  }
  // Paint any deferred diagram on the LIVE lane now that it can be measured (see place()).
  async function repaintPending() {
    for (const c of (cards || new Map()).values()) {
      if (!c.pending || !c.body.getClientRects().length) continue;
      const msg = c.pending;
      c.pending = null;
      await place(msg);
    }
  }

  // A LIBRARY THAT DID NOT LOAD IS NOT THE FRAME'S FAULT. Which ones this frame cannot be drawn without, right
  // now. Without them it shows its source and says why, is reported as not drawn yet (never as an error: the
  // agent that drew it did nothing wrong), and is drawn properly the moment they land (repaintDegraded).
  function libsLackedBy(msg) {
    const need = msg.kind === "mermaid" ? ["mermaid"]
      : msg.kind === "vega" ? ["vegaEmbed"]
      : msg.kind === "markdown" ? (needsLayout(msg) ? ["marked", "mermaid"] : ["marked"])
      : [];
    return need.filter(name => !window[name]);
  }
  const SOURCE_SHOWN = 20000;
  function showSource(c, msg, lacking) {
    c.body.innerHTML = '<div class="libnote"></div><pre class="md"></pre>';
    c.body.firstChild.textContent = "Showing the source: " + lacking.join(" and ")
      + " didn't load. It is asked for again on its own, and this frame draws when it arrives.";
    // Enough to read, not the whole frame: his largest is 2.75 MB, and laying that out as text can hold this
    // thread for longer than the frame is worth while it waits to be drawn properly.
    const source = typeof msg.content === "string" ? msg.content : JSON.stringify(msg.content, null, 2);
    c.body.lastChild.textContent = source.length > SOURCE_SHOWN ? source.slice(0, SOURCE_SHOWN) + "\\n…" : source;
    c.degraded = msg;
  }
  async function repaintDegraded() {
    let drew = false;
    for (const canvas of canvases.values()) {
      for (const c of [...canvas.cards.values()]) {
        // A diagram on a hidden lane got no verdict while the parser was away. Its agent is owed one.
        if (c.parseOwed && c.pending && window.mermaid) {
          c.parseOwed = false;
          reportRendered(c.pending.lane || "main", c.pending.id || "main", await diagramSyntaxError(c.pending), true);
        }
        if (c.degraded && !libsLackedBy(c.degraded).length) { await place(c.degraded); drew = true; }
      }
    }
    // A point sent while its frame showed source found nothing to light. It can now.
    if (drew && lastPointed) point(lastPointed);
  }
  // Told once per load, and once on recovery, so the timing log can answer "did a library fail for that page?"
  let libsReported = false, libsTimer = null;
  function reportLibs() {
    const missing = CB_LIBS.missing();
    if (missing.length && !libsReported && CB_LIBS.done) {
      libsReported = true;
      reportTrouble({ what: "libs_missing", missing });
    } else if (!missing.length && libsReported) {
      libsReported = false;
      reportTrouble({ what: "libs_recovered" });
    }
  }
  function reportTrouble(body) {
    fetch(withSession("/canvas/page-trouble"), { method: "POST", headers: { "Content-Type": "application/json" },
                                                 body: JSON.stringify(body) }).catch(() => {});
  }
  window.addEventListener("cb-libs", () => {
    initMermaid();
    reportLibs();
    clearTimeout(libsTimer);        // several scripts land together: one repaint pass
    libsTimer = setTimeout(repaintDegraded, 150);
  });

  async function place(msg) {
    const lane = msg.lane || "main";
    const canvas = canvasFor(lane);
    const known = canvas.cards;
    const id = msg.id || "main";
    frameArrived(lane, id);
    views.delete(chartKey(lane, id));    // this version's rows wait for this version's chart, not the old one
    let c = known.get(id);
    if (!c) {
      const el = document.createElement("div");
      el.className = "card";
      el.dataset.frame = id;
      el.dataset.kind = msg.kind || "";
      el.innerHTML = '<div class="bar"></div><div class="body"></div>';
      canvasFor(msg.lane || live).el.appendChild(el);
      c = { el, body: el.querySelector(".body"), at: null };
      watchDetails(c);   // the <details> he opens or closes keep his state through every repaint
      known.set(id, c);
      canvas.order.push(id);
      RO.observe(el);   // re-pack when this card's content finishes rendering (see relayoutSoon)
    }
    if (msg.at) c.at = msg.at;
    if (msg.updated) c.updated = msg.updated;   // spec 022: which frame is the latest edit
    // Scale is how the canvas carries IMPORTANCE. A frame rendered at 2x is
    // readable at the zoom level where a 1x frame beside it is not, so the
    // summary is what you take in from the overview and the full text is what
    // you lean in for. Zoom level becomes the reading order.
    // Zoom the BODY, not the card. `zoom` reports an element's own offsetWidth
    // in its pre-zoom coordinate space, so zooming the card made the packer
    // measure it unscaled and lay the next frame straight on top of it. Zoom
    // the body and the card's box grows around it honestly.
    c.body.style.zoom = msg.scale && Number(msg.scale) > 0 ? String(msg.scale) : "";
    // The bar carries the frame's AGE beside its name. On a canvas that never
    // forgets, "what am I looking at" and "is this still true" are different
    // questions, and only the first one was answerable before.
    // Set on EVERY render, not just creation: re-placing an id can change
    // the kind, and a stale `data-kind` would cap a diagram's width again.
    c.el.dataset.kind = msg.kind || "";
    const bar = c.el.querySelector(".bar");
    bar.textContent = msg.title || id;
    if (msg.created) {
      c.created = msg.created * 1000;
      const age = document.createElement("span");
      age.className = "age";
      bar.appendChild(age);
    }
    c.src = msg; c.path = msg.path || msg.file || "";
    if (c.orphan) {                                   // a frame removed while he edited is back
      const ed = c.el.querySelector(":scope > .editor");
      if (ed && ed._revived) ed._revived(); else c.orphan = false;
    }
    if (msg.kind !== "ink") addCopyTools(bar, c);
    paintAges();
    // A background lane must be invisible until it raises a hand — so it does
    // not touch the title, the count, or the camera.
    if (lane === live) {
      title.textContent = msg.title || id;
      paintEmpty();   // not left to layout: a closed canvas's iframe runs no animation frame
      requestAnimationFrame(() => layout("frame"));
    }
    // A DIAGRAM IS NOT DRAWN WHILE IT CANNOT BE SEEN (JJ: "after opening the canvas … the
    // mermaid inside the markdown frame is not rendering"). mermaid lays text out with real
    // measurements, and inside a display:none lane — or the whole canvas iframe before it is opened —
    // there are none, so it throws "Could not find a suitable point for the given distance" and the
    // frame shows the error instead of the diagram. Defer it: keep the message on the card and paint it
    // the moment its lane is visible (repaintPending, from useLane and from the canvas being shown).
    if (needsLayout(msg) && !c.body.getClientRects().length) {
      reportRendered(lane, id, await diagramSyntaxError(msg), true);   // known now, even unseen
      c.parseOwed = !window.mermaid;
      c.pending = msg;
      c.body.innerHTML = '<pre class="md"></pre>';
      c.body.firstChild.textContent = "diagram renders when this lane is on screen";
      c.ver = null;                                     // nothing of any version is drawn: no reading is of one
      return;
    }
    c.pending = null;
    c.degraded = null;
    // The first load gets its moment, so an ordinary page does not flash each frame's source. A frame waits only
    // for what it needs: a markdown frame has no reason to wait on mermaid. A newer version of this frame may
    // have arrived during that wait, and it paints instead.
    if (!CB_LIBS.done && libsLackedBy(msg).length) {
      await new Promise(resolve => {
        const ready = () => {
          if (!CB_LIBS.done && libsLackedBy(msg).length) return;
          window.removeEventListener("cb-libs", ready);
          resolve();
        };
        window.addEventListener("cb-libs", ready);
      });
      if (c.src !== msg) return;
    }
    const lacking = libsLackedBy(msg);
    let renderError = null;
    if (lacking.length) showSource(c, msg, lacking);
    else {
      // A corrupt file can define the name and throw when called: that is the library's failure, not the frame's.
      try { renderError = await paint(c.body, msg); }
      catch (_) { showSource(c, msg, [msg.kind + "'s library"]); lacking.push(msg.kind); }
      restoreDetails(c.body, c.touched);
    }
    c.el.dataset.painted = "1";   // a look waiting for this card frames it only once it is drawn
    c.ver = msg.ver;              // the version now drawn: only from here is a reading of this card a reading of it
    if (needsLayout(msg) || msg.kind === "vega" || msg.kind === "anim") {
      // Report the render outcome for a diagram frame REGARDLESS of live lane (JJ), so
      // the drawing agent learns it FAILED instead of seeing a silent "ok" on a blank frame. null
      // clears a prior failure on a good re-render. Markdown with ```mermaid blocks counts too: its
      // error was returned by paint() and then dropped here (2026-10-06).
      reportRendered(lane, id, renderError, lacking.length > 0, msg.kind === "anim" ? c.body._anim : null);
    }
    if (lane === live) requestAnimationFrame(() => layout("drawn"));
    paintLanes();
  }

  // A <details> HE OPENED OR CLOSED KEEPS HIS STATE THROUGH ITS FRAME'S REPAINT (vela: the tasks
  // board's "Show N more" snapped shut under him on every refresh of the live frame; found on 441022b: one the markup
  // ships open that he closed snapped open again). Only HIS toggles are kept (vela): every <details> he never
  // touched follows the markup, so an agent that opens a section to draw his eye still can. His toggle is a click on
  // the <details>'s own <summary> (Enter/Space on it click too) that changed `open`; a script setting `open`, ours
  // after a repaint included, is never recorded. Keyed by the element's `data-key`, else its place among the frame's
  // <details>. Any frame's <details>, not only the board's.
  function detailsKey(body, d) {
    return d.dataset.key || "#" + [...body.querySelectorAll("details")].indexOf(d);
  }
  function watchDetails(c) {
    c.touched = new Map();
    c.body.addEventListener("click", (e) => {
      const s = e.target.closest ? e.target.closest("summary") : null;
      const d = s ? s.parentElement : null;
      if (!d || d.tagName !== "DETAILS" || d.querySelector(":scope > summary") !== s) return;
      const was = d.open, key = detailsKey(c.body, d);
      // the toggle is the click's default action, done by the time this runs; a prevented click changes nothing
      setTimeout(() => { if (d.open !== was) c.touched.set(key, d.open); }, 0);
    }, true);
  }
  function restoreDetails(body, state) {
    if (!state.size) return;
    [...body.querySelectorAll("details")].forEach((d, i) => {
      const k = d.dataset.key || "#" + i;
      if (state.has(k)) d.open = state.get(k);
    });
  }

  function drop(id, lane) {
    const canvas = canvasFor(lane || live);
    const c = canvas.cards.get(id);
    if (!c) return;
    const name = lane || live;
    const showing = name === live && portReady();
    const onScreen = showing && cardOnScreen(c.el);
    const reading = onScreen && viewAim() === id;
    // HIS UNSAVED EDIT OUTLIVES THE FRAME (review of f79d329, finding 2): the agent renamed or deleted the file, or the
    // 24-hour filter hid it, while he typed. The card stays with his text and says so; closing the editor drops it.
    const ed = c.el.querySelector(":scope > .editor");
    if (ed && ed._dirty && ed._dirty()) { ed._orphaned(); return; }
    try { RO.unobserve(c.el); } catch (_) {}
    c.el.remove();
    canvas.cards.delete(id);
    frameArrived(lane || live, id);   // removed while still owed: it is not coming, so it is not awaited
    views.delete(chartKey(lane || live, id));
    rowsWaiting.delete(chartKey(lane || live, id));
    const i = canvas.order.indexOf(id);
    if (i >= 0) canvas.order.splice(i, 1);
    if (name === live) layout("remove");
    // THE FRAME HE WAS LOOKING AT WENT AWAY (deleted, or the 24-hour filter): the view it left is empty, with
    // other frames on the lane (the verifier, s6-expired.png), and nothing would ever move it. So it lands on
    // what is left, when that was the frame the camera was brought to, or it was on screen and nothing else now
    // is. Otherwise nothing moves: edits never move the camera, and a blank he panned to himself is his. Out of
    // sight it waits to be seen.
    if (reading) landOnLatest();
    else if (onScreen) landIfBlank();
    else if (!showing && aims[name] && aims[name].id === id) canvas.landWhenSeen = true;
  }
  function landOnLatest() {
    const latest = latestCardId();
    if (latest) autoFocus(latest);
  }
  function cardOnScreen(el) {
    const p = view.getBoundingClientRect(), b = el.getBoundingClientRect();
    return b.right > p.left && b.left < p.right && b.bottom > p.top && b.top < p.bottom;
  }
  function landIfBlank() {
    for (const { el } of cards.values()) if (cardOnScreen(el)) return;
    landOnLatest();
  }
  function landIfLeftBlank() {
    const c = canvases.get(live);
    if (!c || !c.landWhenSeen || !portReady()) return;
    c.landWhenSeen = false;
    landIfBlank();
  }

  function clearAll(lane) {
    const name = lane || live;
    const canvas = canvasFor(name);
    // HIS UNSAVED EDIT SURVIVES A CLEAR too, as it survives drop() (second review, finding 3): the card stays, orphaned.
    const keep = [];
    for (const [id, c] of canvas.cards) {
      const ed = c.el.querySelector(":scope > .editor");
      if (ed && ed._dirty && ed._dirty()) { ed._orphaned(); keep.push([id, c]); }
    }
    canvas.el.innerHTML = "";
    canvas.cards.clear();
    canvas.order.length = 0;
    for (const [id, c] of keep) { canvas.el.appendChild(c.el); canvas.cards.set(id, c); canvas.order.push(id); }
    owed.delete(name);
    canvas.cam = { x: 0, y: 0, k: 1 };
    if (name === live) {
      cam = { x: 0, y: 0, k: 1 };
      apply(true);
      layout("clear");
      title.textContent = "waiting for the agent…";
    }
    paintLanes();
  }

  function highlight(root) {
    if (!window.hljs) return;
    root.querySelectorAll("pre code").forEach(el => {
      try { hljs.highlightElement(el); } catch (_) { /* unknown language */ }
    });
  }

  function unshrink(root, kind) {
    // Mermaid stamps width="100%" and an inline max-width on its <svg>, which
    // makes the drawing track its container instead of having a size of its
    // own. Give it back its intrinsic size from the viewBox, or the layout has
    // nothing real to measure.
    // ONLY an svg mermaid made, or an svg frame that gives no size of its own. It used to take the FIRST svg of
    // ANY frame, so an html frame's own `<svg width="588" height="562" viewBox="600 40 900 860">` lost its
    // width and height and was drawn at 900x860 (regulus, the overlay frames, worked around
    // with `width:588px!important`). An author's size is the author's call.
    let svg = null;
    if (kind === "mermaid") svg = root.querySelector(":scope > svg");
    else if (kind === "markdown") svg = root.querySelector(".md-mermaid > svg");
    else if (kind === "svg" || kind === "ink") {
      // A percentage is not a size: `width="100%"` is the stamp mermaid (and an mmdc export) puts on its svg, and
      // inside a card sized to its content it resolves to nothing.
      const own = root.querySelector(":scope > svg");
      const sized = a => { const v = own.getAttribute(a); return v != null && !/%\\s*$/.test(v); };
      if (own && !sized("width") && !sized("height")) svg = own;
    }
    if (!svg) return;
    svg.removeAttribute("width");
    svg.removeAttribute("height");
    svg.style.maxWidth = "none";
    const vb = svg.viewBox && svg.viewBox.baseVal;
    if (vb && vb.width && vb.height) {
      svg.style.width = vb.width + "px";
      svg.style.height = vb.height + "px";
    }
  }

  // ---- frame age --------------------------------------------------------

  // Relative, not absolute: "14:03" makes you do the subtraction, and the only
  // thing anyone wants from this is how stale the frame is.
  function ago(ms) {
    const s = Math.max(0, (Date.now() - ms) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    const d = Math.round(s / 86400);
    return d === 1 ? "yesterday" : d + "d ago";
  }

  function paintAges() {
    for (const canvas of canvases.values()) {
      for (const c of canvas.cards.values()) {
        const el = c.el.querySelector(".age");
        if (el && c.created) el.textContent = ago(c.created);
      }
    }
  }

  // A canvas left open all day would otherwise still say "just now" at dusk.
  setInterval(paintAges, 30000);

  // ---- the pointer ------------------------------------------------------

  function cardEl(id) {
    if (!id) return null;
    return stage.querySelector(`[data-frame="${CSS.escape(String(id).replace(/^[#.]/, ""))}"]`);
  }

  // The frame the camera was last brought to. THE CAMERA TAKES PRECEDENCE OVER
  // HIGHLIGHTING (JJ): "you should always have a scene or a frame
  // focused before highlighting" — so the focused frame is the search SCOPE,
  // not just the view. On a canvas of five diagrams a bare `VT` matched a
  // subgraph in a flowchart the camera was nowhere near, and the highlight
  // landed off screen where it could not possibly help.
  let focused = null;

  // AN ANIMATION STARTS OVER WHEN HIS VIEW LANDS ON IT (JJ: "I have been flicking back and
  // forth between them and they just continue playing what they were playing." · "the animation should start playing,
  // or restart playing, as soon as I flick into them, as soon as we focus them, either you or me through the arrows").
  // Every change of the focused frame goes through here: his arrows and links, the landing when he opens the canvas,
  // an agent's look and say --show. Only a CHANGE restarts (a repeated `point --look` already restarts through
  // restartAnimation). A point at <frame>:<beat> seeks its beat instead, so a beat asked of that frame a moment ago
  // is left alone (`beatAsked`, set by point).
  let beatAsked = { frame: null, at: 0 };
  function setFocused(id) {
    const prev = focused;
    focused = id;
    if (!id || id === prev) return;
    if (beatAsked.frame === id && performance.now() - beatAsked.at < 1500) return;
    const card = cardEl(id);
    const body = card && card.querySelector(":scope > .body");
    if (body && body._anim) body._anim.restart();
  }

  // A STEP in a sequence diagram is not one element — it is a number, a label
  // and an arrow, drawn as three siblings with no shared parent. Highlighting
  // just the number is what `point seq:.sequenceNumber` gives you, and JJ's
  // words for that were: "I would expect the full step to be highlighted,
  // including the number, the label and the arrow."
  //
  // Mermaid emits each class in message order, so the Nth of each belongs to
  // step N. That is the only relationship available — there is no grouping in
  // the markup to hang this on.
  // Point at PROSE by what it says: `road:text:persistence` finds the bullet
  // about persistence. Selectors reach a diagram's nodes by name, but a
  // markdown frame has nothing to name — an agent would have to count list
  // items and hope the document has not changed since it wrote them.
  //
  // The SMALLEST match wins. Every ancestor up to the card also contains the
  // string, so the largest match is always the whole frame — which is the one
  // answer that is never useful.
  function textEl(root, needle) {
    const want = String(needle).toLowerCase().trim();
    if (!want) return null;
    const hits = [...root.querySelectorAll(
      "li, p, h1, h2, h3, h4, h5, td, th, code, blockquote, text, tspan, span, div")]
      .filter(n => (n.textContent || "").toLowerCase().includes(want));
    hits.sort((a, b) => (a.textContent || "").length - (b.textContent || "").length);
    return hits[0] || null;
  }

  function stepEls(root, n) {
    const i = Math.max(0, n - 1);
    const nth = sel => [...root.querySelectorAll(sel)][i];
    return [nth(".sequenceNumber"),
            nth(".messageText"),
            // Lines alternate messageLine0/messageLine1, so they have to be
            // collected together to stay in document order.
            nth('[class*="messageLine"]')].filter(Boolean);
  }

  // AN ARROW BY WHAT IT SAYS (JJ: pointing must reach the ARROWS of a sequence diagram).
  // A message has no id or alias to name it, only its label, so `point "push: the turn"` (or a
  // prefix of it, or its slug `push-the-turn`) finds the message whose label it is and returns the
  // whole step — number, label and arrow — the same three elements `step:N` lights. An exact label
  // (or slug) beats a prefix, a prefix beats a substring; `exact` asks for the first kind only.
  function slug(s) {
    return String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  }
  function messageEls(root, needle, exact) {
    const texts = [...root.querySelectorAll(".messageText")];
    if (!texts.length) return [];
    const want = String(needle || "").toLowerCase().trim(), ws = slug(needle);
    if (!want) return [];
    const label = n => (n.textContent || "").toLowerCase().trim();
    const tiers = [n => label(n) === want || (ws && slug(label(n)) === ws)];
    if (!exact) tiers.push(n => label(n).startsWith(want) || (ws && slug(label(n)).startsWith(ws)),
                           n => label(n).includes(want) || (ws && slug(label(n)).includes(ws)));
    for (const ok of tiers) {
      const i = texts.findIndex(ok);
      if (i >= 0) return stepEls(root, i + 1);
    }
    return [];
  }
  // A BEAT OF AN ANIMATION (2026-10-23): `<frame>:<beat>` names a moment the file declared in
  // `window.beats`. It resolves to the frame's card (there is nothing inside a sandboxed iframe to
  // light), and `point` seeks the animation there. Returns the animation's handle, or null.
  function animBeat(host, name) {
    const body = host && host.querySelector(":scope > .body");
    const a = body && body._anim;
    return a && a.beats.has(name) ? a : null;
  }
  function beatOf(selector) {
    const scoped = String(selector || "").match(/^([^: ]+):(.+)$/);
    const a = scoped && animBeat(cardEl(scoped[1]), scoped[2]);
    return a ? { anim: a, name: scoped[2], frame: scoped[1] } : null;
  }
  // A NAME THE ANIMATION CAN LIGHT (vela's design, 2026-11-19 15:38): `frame:name` when the file declared `name` in
  // `window.highlights`; an unscoped `#name` or `name` only when nothing in the DOM answers it (the DOM always wins),
  // looked up in the live lane's animations, the focused frame first. The frame paints its own emphasis.
  function animLight(host, name) {
    const body = host && host.querySelector(":scope > .body");
    const a = body && body._anim;
    return a && a.lights && a.lights.has(name) ? a : null;
  }
  function lightOf(selector, domEls) {
    const s = String(selector || "");
    const scoped = s.match(/^([^: ]+):(.+)$/);
    if (scoped) {
      const host = cardEl(scoped[1]), a = animLight(host, scoped[2]);
      return a ? { anim: a, name: scoped[2], frame: scoped[1], host } : null;
    }
    if (domEls.length || !/^[#.]?[A-Za-z0-9_-]+$/.test(s)) return null;
    const name = s.replace(/^[#.]/, "");
    const cs = [...canvasFor(live).cards.entries()].sort((x, y) => (y[0] === focused) - (x[0] === focused));
    for (const [id, c] of cs) {
      const a = animLight(c.el, name);
      if (a) return { anim: a, name, frame: id, host: c.el };
    }
    return null;
  }

  // Where an unscoped name is looked for first: the frame the camera is on, then the whole canvas.
  function searchRoots() {
    const home = focused && cardEl(focused);
    return home ? [home, stage] : [stage];
  }

  // Everything a selector matches. `point` highlights all of them; callers that
  // need a single element for the camera take the first.
  function findEls(selector) {
    if (!selector) return [];
    const scoped = String(selector).match(/^([^: ]+):(.+)$/);
    if (scoped) {
      const host = cardEl(scoped[1]);
      if (host) {
        if (animBeat(host, scoped[2]) || animLight(host, scoped[2])) return [host];
        const step = scoped[2].match(/^step:([0-9]+)$/);
        if (step) return stepEls(host, Number(step[1]));
        const txt = scoped[2].match(/^text:(.+)$/);
        if (txt) { const t = textEl(host, txt[1]); return t ? [t] : []; }
        const m = messageEls(host, scoped[2], true);
        if (m.length) return m;
        const one = findIn(host, scoped[2]);
        if (one) return [one];
        return messageEls(host, scoped[2], false);
      }
    }
    // A frame id, a node id or a participant alias first; an arrow's exact label before any fuzzy
    // id match could steal it; a partial label last.
    const card = liveCardEl(String(selector).replace(/^[#.]/, "")) || cardEl(selector);
    if (card) return [card];
    for (const root of searchRoots()) {
      const m = messageEls(root, selector, true);
      if (m.length) return m;
    }
    const el = findDomEl(selector);
    if (el) return [el];
    for (const root of searchRoots()) {
      const m = messageEls(root, selector, false);
      if (m.length) return m;
    }
    return [];
  }

  function findDomEl(selector) {
    if (!selector) return null;

    // `frame:selector` scopes explicitly, and beats every heuristic below.
    const scoped = String(selector).match(/^([^: ]+):(.+)$/);
    if (scoped) {
      const host = cardEl(scoped[1]);
      if (host) {
        if (animBeat(host, scoped[2]) || animLight(host, scoped[2])) return host;
        const step = scoped[2].match(/^step:([0-9]+)$/);
        if (step) return stepEls(host, Number(step[1]))[0] || null;
        return findIn(host, scoped[2]) || null;
      }
    }

    // A frame id wins: `point costs` means that card, not something inside one. The LIVE lane's card
    // first: `cardEl` searches every lane, and a hidden lane holding the same id answers with a
    // zero-size box the camera cannot move to (spec 037).
    const card = liveCardEl(String(selector).replace(/^[#.]/, "")) || cardEl(selector);
    if (card) return card;

    // Then the focused frame, before anything else on the canvas.
    const home = focused && cardEl(focused);
    if (home) {
      const hit = findIn(home, selector);
      if (hit) return hit;
    }
    return findIn(stage, selector);
  }
  // For the CAMERA: the DOM first; with nothing there, a name an animation declared it can light is that animation's
  // card. Not used by findEls, whose empty answer is how `point` knows the DOM did not answer (see lightOf).
  function findEl(selector) {
    const hit = findDomEl(selector);
    if (hit) return hit;
    const l = lightOf(selector, []);
    return l ? l.host : null;
  }

  function findIn(root, selector) {
    // A BARE NAME IS A NAME, NEVER A TAG. `point A` meant the participant aliased A; handed to
    // querySelector it is the TAG selector `a`, which matched a link in some markdown frame and lit
    // that instead (live, 2026-10-21, the night of a demo). Only something that LOOKS like CSS —
    // `#id`, `.class`, `[attr]`, a combinator — goes to querySelector; a bare word goes by name below.
    if (!/^[A-Za-z_][\\w-]*$/.test(String(selector))) {
      try {
        const exact = root.querySelector(selector);
        if (exact) return exact;
      } catch (_) { /* an agent-authored selector can be malformed */ }
    }

    // Otherwise resolve a mermaid id. Mermaid names a node "flowchart-FR-6" and
    // the EDGE ending at it "L_AG_FR_0", so a plain substring match finds the
    // arrow. Nodes first, and a whole-segment match beats a substring, or
    // pointing at "FR" would also match a node called "FRAME".
    const bare = selector.replace(/^[#.]/, "");
    const seg = id => (id || "").split(/[-_]/);
    const nodes = [...root.querySelectorAll("g.node, .node")];
    const hit = nodes.find(n => seg(n.id).includes(bare))
             || nodes.find(n => (n.id || "").includes(bare));
    if (hit) return hit;

    // Exclude EDGES so a subgraph CONTAINER wins its name. Mermaid v11 prefixes
    // every id with `mermaid-<ts>-`, so the edge `gate-->kept` is
    // `mermaid-<ts>-L_gate_kept_0` (doesn't start with "L") with class
    // `flowchart-link` (not `edgePath`) — it slipped BOTH old filters, sat earlier
    // in the DOM than the `...-kept` cluster, and `point kept` hit the arrow, not
    // the box (JJ). Drop `flowchart-link` and any `L_`-segment id too.
    const rest = [...root.querySelectorAll("[id]")].filter(
      n => !/^L[-_]/.test(n.id) && !/(?:^|[-_])L[-_]/.test(n.id)
        && !n.classList.contains("edgePath") && !n.classList.contains("flowchart-link"));

    // Sequence diagrams name their parts differently: a participant's id is
    // `actor0` / `root-0`, and the ALIAS you wrote lives in `data-id` and
    // `name`. Prefer the participant BOX over its life-line — highlighting a
    // 0.5px vertical rule is technically correct and invisible.
    const named = [...root.querySelectorAll(
      `[data-id="${CSS.escape(bare)}"], [name="${CSS.escape(bare)}"]`)];
    const exactNamed =
         named.find(n => (n.dataset.type || n.dataset.et || "").includes("participant"))
      || named.find(n => n.tagName.toLowerCase() !== "line")
      || named[0];

    // 🔴 EXACTNESS BEFORE PROXIMITY, and the order here is the whole fix.
    // The canvas holds every frame at once, so a SUBSTRING id match can win in
    // a diagram the camera is nowhere near. `point VT` hit the `VT` subgraph of
    // another flowchart, and `point K` hit a node called `KOK` — both landed
    // off screen while the sequence diagram sat there unhighlighted. Same shape
    // as the original edge-vs-node bug: a fuzzy match beating an exact one.
    return rest.find(n => n.id === bare)
        || rest.find(n => seg(n.id).includes(bare))
        || exactNamed
        || rest.find(n => n.id.includes(bare))
        || null;
  }

  let lastPointed = "";     // what repaintDegraded lights again once a frame can be pointed into
  let litAnim = null;       // the animation lighting something inside itself, cleared before the next point
  function point(selector) {
    lastPointed = selector;
    // Clear the previous pointer first: two things lit at once is exactly the
    // strobe-light failure the research warned about.
    // ONLY WHAT THE PAGE MADE (mizar on 5b0aa27, vela 2026-11-18 11:35): a frame's own `.pointed` and `.halo` are
    // its business, so the page clears what it marked `data-cb-pointed` and the halo straight under the stage. It
    // never adds or removes a `pointed` class at all: the attribute is the whole mark (mizar's nit on 7086f8b).
    if (litAnim) { litAnim.highlight(null); litAnim = null; }
    stage.querySelectorAll("[data-cb-pointed]").forEach(n => n.removeAttribute("data-cb-pointed"));
    stage.querySelectorAll(":scope > .halo").forEach(n => n.remove());
    let els = findEls(selector);
    // Inside an animation the FRAME paints the emphasis, so its card gets no ring (a ring would light the whole frame).
    const lit = lightOf(selector, els);
    if (lit) { lit.anim.highlight(lit.name); litAnim = lit.anim; els = els.filter(el => el !== lit.host); }
    if (els.length > 1) halo(els);        // one box around the group
    else els.forEach(el => el.setAttribute("data-cb-pointed", ""));
    // A beat mark is how narration drives an animation: one path for `point`, a `cue` and a say's marks.
    const b = beatOf(selector);
    if (b) { beatAsked = { frame: b.frame, at: performance.now() }; b.anim.beat(b.name); }
  }

  // Draw a single rectangle over the combined bounds of several elements.
  // Positioned in STAGE space, so it survives panning and zooming like any
  // other card: client rects come back in screen pixels, and dividing by the
  // camera scale is what puts them back into the coordinate system the stage
  // is drawn in.
  function halo(els) {
    const s = stage.getBoundingClientRect();
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const el of els) {
      const r = el.getBoundingClientRect();
      if (!r.width && !r.height) continue;   // an empty label contributes nothing
      x0 = Math.min(x0, r.left); y0 = Math.min(y0, r.top);
      x1 = Math.max(x1, r.right); y1 = Math.max(y1, r.bottom);
    }
    if (!isFinite(x0)) return;
    const pad = 7;
    const d = document.createElement("div");
    d.className = "halo";
    d.style.left   = ((x0 - s.left) / cam.k - pad) + "px";
    d.style.top    = ((y0 - s.top)  / cam.k - pad) + "px";
    d.style.width  = ((x1 - x0) / cam.k + pad * 2) + "px";
    d.style.height = ((y1 - y0) / cam.k + pad * 2) + "px";
    stage.appendChild(d);
  }

  // A cue is one clip's worth of highlights, timed against the speech. The
  // timers live here rather than in the sender so the network jitter stays
  // OUTSIDE the sentence: one event arrives, and every mark after it fires
  // from the local clock.
  let cueTimers = [];
  // MARKS RUN ON THEIR CLIP'S CLOCK, NOT THE CUE'S ARRIVAL (2026-11-10). A say's cue used to start its
  // timers the moment it reached this page, but the clip it rides starts later, after its lead and any clip
  // ahead of it: measured in saymargin, every [point:] lit about 0.8 s before its word (1.25 s on a cold
  // run), and a cue queued behind another clip fired during THAT one. A cue that names its clip now waits for
  // that clip's start on his speaker (the shell's clipStarted, forwarded by the parent as `cb-clip`), or, if
  // it started already, catches up by how long ago; a clip that never plays (cut before it starts, expired,
  // the orb off) never fires its marks, and a clip cut mid-way stops them. A cue with no clip (the `cue` verb)
  // runs from arrival, as before.
  var cueClip = null;                  // the clip whose marks are running
  const clipStarts = new Map();        // clip id -> performance.now() when it started on his speaker
  const cueForClip = new Map();        // clip id -> marks waiting for that clip to start
  const clipEnds = new Map();          // clip id -> true once it ended: a cue arriving after that never fires
  const CLIP_MEMORY = 24;              // both maps keep only this many: a clip that never plays leaves nothing growing
  function remember(map, key, value) {
    map.delete(key);
    map.set(key, value);
    while (map.size > CLIP_MEMORY) map.delete(map.keys().next().value);
  }
  function startCueOnClip(clip, marks) {
    // ITS WORDS ARE OVER (mizar, 2026-11-10): a cue arriving after its clip ended lit the last mark ~300 ms
    // after the speech, since every mark read as just past. A mark after the words is wrong, so none.
    if (clipEnds.has(clip)) return;
    const at = clipStarts.get(clip);
    if (at === undefined) { remember(cueForClip, clip, marks); return; }   // not started yet: it waits
    runCue(marks, (performance.now() - at) / 1000, clip);
  }
  function onClipStarted(clip) {
    remember(clipStarts, clip, performance.now());
    const marks = cueForClip.get(clip);
    if (marks) { cueForClip.delete(clip); runCue(marks, 0, clip); }
  }
  function onClipEnded(clip) {
    remember(clipEnds, clip, true);        // a cue that arrives after this never fires
    cueForClip.delete(clip);               // ended before its cue came: it never fires
    if (cueClip === clip) cancelCue();     // cut mid-way: what is left of its marks never fires
  }

  // lane -> a schedule waiting for that lane to go live. The held-clip case:
  // a background agent's clip plays BY ITSELF the moment he switches to it, and
  // the agent gets no event at that instant — so the timers have to be sitting
  // here already, not requested when the switch happens.
  const armed = new Map();

  function cancelCue() {
    cueTimers.forEach(clearTimeout);
    cueTimers = [];
    cueClip = null;
  }

  function fireArmed(lane) {
    const msg = armed.get(lane);
    if (!msg) return;
    armed.delete(lane);
    // Bring the camera FIRST and let it travel during the lead-in, so the frame
    // is settled before the first word lands on it.
    if (msg.look) {
      const el = cardEl(msg.look) || findEl(msg.look);
      // Scope follows the camera here too, and it matters more on this path:
      // an armed cue runs while the agent is not live and cannot correct a
      // mark that resolved into the wrong frame.
      if (cardEl(msg.look)) setFocused(msg.look);
      rememberExplicit(el, 80);
      if (el) zoomTo(el, 80, true);
    }
    // Marks are offsets into the AUDIO, so the clock starts when the audio does, not when the lane moved:
    // a cue that names its clip waits for that clip's start. `lead_ms` is the older path's lead-in.
    if (msg.clip) startCueOnClip(String(msg.clip), msg.marks);
    else if (msg.lead_ms > 0) setTimeout(() => runCue(msg.marks), msg.lead_ms);
    else runCue(msg.marks);
  }

  // `elapsed`: seconds of the clip already played when its marks start (a cue that arrived after its clip
  // began). Marks already past light the latest of them at once; the rest keep their place in the speech.
  function runCue(marks, elapsed = 0, clip = null) {
    // A second cue during a running one would put the pointer in two places —
    // the strobe-light failure again, just spread over time.
    cancelCue();
    cueClip = clip;
    let past = null;
    (marks || []).forEach(mk => {
      const ms = (Math.max(0, Number(mk.at) || 0) - elapsed) * 1000;
      if (ms <= 0) { past = mk; return; }
      cueTimers.push(setTimeout(() => point(mk.selector), ms));
    });
    if (past) point(past.selector);
  }

  // ---- the stream -------------------------------------------------------

  // The page upgrades itself. Content never needs a refresh — that is what the
  // stream is for — but a change to THIS script would, and being told to reload
  // is exactly the thing this surface exists to avoid. So the server announces
  // the version it serves and an older page replaces itself. The stream
  // reconnects on its own after a restart, so it fires untouched.
  const PAGE_VERSION = "__VERSION__";
  const STREAM_RETRY_MS = 1000, STREAM_RETRY_MAX_MS = 30000;   // a dropped or refused stream: again, doubling
  // No BYTE for this long means a connection that hung. The server writes a keep-alive every 15 s when it has
  // nothing else to say, so this is three missed in a row, and a slow frame still trickling in is progress.
  const STREAM_STALL_MS = 45000, STREAM_STALL_MAX_MS = 180000;
  const LOST_AFTER_MS = 1500;   // a dropped stream that is back by then was never worth telling him about
  const STREAM_HOLD_MS = 3000;  // how long the first stream waits on the libraries: under a second here

  useLane("main");   // binds `cards`/`order` before the first event arrives

  // `?shot=<ms>` is one-shot mode, used by `command-bridge shot`. A headless
  // browser waits for the page to finish loading before it captures, and an
  // open stream means it never does — so in this mode we render, settle,
  // then CLOSE the stream, which is what lets the capture fire and the browser
  // exit. Nothing else about the page changes.
  const SHOT = new URLSearchParams(location.search).get("shot");
  // `?lane=<name>` pins THIS page to one lane, for capture only. An agent
  // that is not live cannot photograph its own canvas otherwise: the page
  // renders whoever holds the floor, so a background agent gets someone
  // else's drawing — or an empty canvas it may read as its own render
  // having failed. Pinning is LOCAL: the server's live lane never moves,
  // and nothing changes on his screen. Only honoured in shot mode, so it
  // can never become a way to take the floor.
  const PIN = SHOT !== null
    ? new URLSearchParams(location.search).get("lane") : null;

  // THE STREAM ALWAYS COMES BACK, AND IT IS READ AS BYTES. EventSource hides what recovery needs: a refused
  // connection (any non-200) closes it for good with nothing on the page to say so, a hung one never errors, a
  // keep-alive comment never reaches JS, and a frame shows no sign of life until its last byte, so an idle page
  // could not tell a quiet stream from a dead one, nor a slow 2 MB frame from a hung one. Reading the response
  // ourselves makes every case one path, and needs nothing new from the server: any byte is life. The event
  // format and the handlers below are unchanged. Anything that needs the server's truth gets it again from the
  // fresh stream's `sync`.
  const es = (function stream() {
    const handlers = new Map();
    const TICK_MS = STREAM_STALL_MS / 4;
    let ctrl = null, retryT = null, closed = false, delay = STREAM_RETRY_MS, stall = STREAM_STALL_MS;
    let openedAt = 0, lastByteAt = 0, lastTick = performance.now();
    // Why the next connect is a reconnect, and since when the stream has been down: the server stamps both
    // (`canvas_stream_open`, G3, vela). Null on the first connect, and again once one opens.
    let reconnectWhy = null, downSince = 0;
    function deliver(block) {
      let name = "message";
      const data = [];
      for (const line of block.split("\\n")) {      // doubled backslashes: PAGE is a Python string
        if (line.startsWith("event: ")) name = line.slice(7);
        else if (line.startsWith("data: ")) data.push(line.slice(6));
      }
      if (!data.length) return;      // a keep-alive: it has already done its job by arriving
      const e = { data: data.join("\\n") };
      for (const fn of handlers.get(name) || []) {
        try {
          const r = fn(e);
          if (r && r.catch) r.catch(err => handlerThrew(name, err));
        } catch (err) { handlerThrew(name, err); }
      }
    }
    function dropped() {
      if (!reconnectWhy) { reconnectWhy = "dropped"; downSince = performance.now(); }
      if (api.onerror) api.onerror();
      // A stream that lived a while was fine and has just ended. One that dies straight after opening must not
      // turn into a whole replay every second.
      if (performance.now() - openedAt > STREAM_STALL_MS) delay = STREAM_RETRY_MS;
      retryT = setTimeout(connect, delay);
      delay = Math.min(delay * 2, STREAM_RETRY_MAX_MS);
    }
    async function connect() {
      clearTimeout(retryT);
      if (ctrl) ctrl.abort();
      const mine = ctrl = new AbortController();
      openedAt = lastByteAt = performance.now();
      let url = withSession("/events");
      // ITS PAGE'S VIEW, so the page's answer to a camera move clears this stream too (canvas.silent_streams): the
      // shell's own stream carries it, and without it here every live page showed as silent. The view alone, never
      // the load: the server counts a view's streams by view and load to tell when a page has gone.
      const pv = typeof pageView === "function" ? pageView() : null;   // (the stream's code also runs alone in tests)
      if (pv) url += (url.indexOf("?") < 0 ? "?" : "&") + "view=" + encodeURIComponent(pv);
      if (reconnectWhy) url += (url.indexOf("?") < 0 ? "?" : "&") + "reconnect=" + reconnectWhy
                               + "&down_ms=" + Math.round(performance.now() - downSince);
      try {
        const resp = await fetch(url, { signal: mine.signal, cache: "no-store",
                                        headers: { Accept: "text/event-stream" } });
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        reconnectWhy = null;
        if (api.onopen) api.onopen();
        const reader = resp.body.getReader();
        const text = new TextDecoder();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          lastByteAt = performance.now();
          let from = Math.max(0, buf.length - 1);    // a big frame arrives in many chunks: don't rescan them all
          buf += text.decode(value, { stream: true });
          let end;
          while ((end = buf.indexOf("\\n\\n", from)) >= 0) {
            deliver(buf.slice(0, end));
            buf = buf.slice(end + 2);
            from = 0;
          }
        }
      } catch (_) { /* refused, cut or aborted: below says which */ }
      if (mine === ctrl && !closed) dropped();
    }
    const api = {
      onopen: null, onerror: null,
      addEventListener(name, fn) { handlers.set(name, [...(handlers.get(name) || []), fn]); },
      close() { closed = true; clearTimeout(retryT); if (ctrl) ctrl.abort(); },
      // BACK FROM AWAY, AT ONCE (the minimize bug, vela 2026-11-18 21:40): a retry waiting out its backoff (up to
      // STREAM_RETRY_MAX_MS) or a stream Android cut without a word would leave the frame he is shown behind for
      // up to half a minute. Reopened now; the fresh stream's `sync` brings the page up to date.
      kick() {
        if (closed) return;
        delay = STREAM_RETRY_MS;
        stall = STREAM_STALL_MS;
        connect();
      },
      // On a timer. Each stall waits longer before the next, because each reopen is a whole replay.
      checkStall() {
        const now = performance.now();
        const asleep = now - lastTick > TICK_MS * 3;
        lastTick = now;
        if (closed) return;
        // A suspended tab or a frozen timer: the silence was ours, not the connection's.
        if (asleep) { lastByteAt = now; return; }
        if (now - openedAt > stall * 2 && now - lastByteAt < stall) stall = STREAM_STALL_MS;
        if (now - lastByteAt > stall) {
          if (!reconnectWhy) { reconnectWhy = "stalled"; downSince = lastByteAt; }
          stall = Math.min(stall * 2, STREAM_STALL_MAX_MS);
          if (api.onerror) api.onerror();
          connect();
        }
      },
    };
    if (SHOT === null) setInterval(api.checkStall, TICK_MS);
    // The libraries get a head start (see CB_LIBS), never a veto: a stalled one holds this up by STREAM_HOLD_MS.
    Promise.race([CB_LIBS.settled, new Promise(r => setTimeout(r, STREAM_HOLD_MS))]).then(() => { if (!closed) connect(); });
    return api;
  })();
  // THE PAGE CAME BACK: the stream is reopened at once if it was down, or if the page was away long enough that
  // Android may have cut it silently (a minimized app's network goes). A glance away and back costs nothing.
  const RESUME_KICK_AFTER_MS = 5000;
  let hiddenAt = null;
  function resumed(force) {
    const away = hiddenAt === null ? 0 : performance.now() - hiddenAt;
    hiddenAt = null;
    if (SHOT !== null) return;
    if (force || away > RESUME_KICK_AFTER_MS || link !== "open") es.kick();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") { if (hiddenAt === null) hiddenAt = performance.now(); }
    else resumed(false);
  });
  window.addEventListener("pageshow", e => { if (e.persisted) resumed(true); });
  document.addEventListener("resume", () => resumed(true));
  // A handler that throws must not take the stream with it. `sync` is the one nothing can draw without.
  let troubleTold = false;
  function handlerThrew(name, err) {
    console.error("canvas: the " + name + " handler threw", err);
    if (!troubleTold) { troubleTold = true; reportTrouble({ what: "handler_threw" }); }
    if (name === "sync" && window.CB_CANVAS_FAILED) window.CB_CANVAS_FAILED();
  }
  // AN ANIMATION STARTS OVER WHEN THE CAMERA IS BROUGHT TO IT (2026-10-23), so the narration an agent
  // speaks after `point <id> --look` lines up with its first frame instead of landing mid-loop. Its
  // own listeners beside the camera's: restarting is not a camera concern.
  function restartAnimation(sel) {
    if (beatOf(sel)) return;              // `point <frame>:<beat> --look` seeks the beat instead
    const el = cardEl(sel) || (findEls(sel)[0] || null);
    const card = el && el.closest(".card[data-frame]");
    const body = card && card.querySelector(".body");
    if (body && body._anim) body._anim.restart();
  }
  es.addEventListener("point", e => {
    const msg = JSON.parse(e.data);
    if (msg.replay) return;   // a reconnect's catch-up is not him being brought to it now
    if (msg.look && (!msg.lane || msg.lane === live)) restartAnimation(msg.selector);
  });
  es.addEventListener("look", e => {
    const msg = JSON.parse(e.data);
    if (msg.replay) return;
    if (msg.id && (!msg.lane || msg.lane === live)) restartAnimation(msg.id);
  });
  if (SHOT !== null) {
    // Hold the LOAD EVENT open until the frames have arrived and rendered.
    // `/settle` is an empty script the server answers slowly, and a pending
    // script blocks load — so the headless shutter fires after it, every time,
    // rather than racing the stream. Then close the stream so the browser can
    // finish and exit.
    const settle = Math.max(200, Number(SHOT) || 2500);

    // Framing happens HERE, not via a server `look`, because a capture may be
    // pinned to a lane that is not live — and a camera verb from a background
    // lane is refused, correctly. This is local to the capture page.
    //
    // Both `?look=` and `?point=` (spec 020) POLL for their target rather than firing once at a
    // fixed fraction of `settle`. A busy lane (several other frames already on it, real magnus
    // evidence 2026-09-16) means the just-drawn frame's card can exist before its CONTENTS finish
    // rendering — a mermaid diagram lays out asynchronously — so a single fixed-time shot at the
    // target gambled on a race it does not always win: `point` fired before the node existed, found
    // nothing, and applied no highlight at all. Polling applies each one the MOMENT it resolves.
    // The deadline is `settle * 2`, not `settle`: `shot.capture` (the Python caller) waits ONE
    // `settle` window for `/settle` to answer before `load` fires, THEN — with no `wait_selector`,
    // which a `?point=` target never has (there is no plain CSS selector for a fuzzy mermaid-node
    // match) — waits a SECOND full `settle_ms` after load before the shutter actually fires. Polling
    // to only one `settle` window (this render's earlier bug) gives up a whole window before the
    // picture is even taken. The very last attempt at the deadline still runs unconditionally — so a
    // genuinely bad selector still reports itself honestly (no highlight), rather than the poll
    // just going quiet forever; and once the browser is torn down for the screenshot, the poll's
    // timers simply stop firing, so there is no cost to a generous bound.
    const shotDeadline = performance.now() + Math.max(600, settle * 2);
    const WANT = new URLSearchParams(location.search).get("look");
    if (WANT) {
      const tryLook = () => {
        // `focused` is set on every attempt, not only a resolving one: `point` (below) scopes ITS
        // OWN search to `cardEl(focused)` FIRST (`findEl`'s "the focused frame, before anything
        // else on the canvas" rule) — the card usually exists well before its contents finish
        // rendering, so setting this early is what lets a `[point:]` mark resolve against the
        // FRAME JUST DRAWN instead of matching some unrelated node elsewhere on a busy canvas
        // (the second, compounding half of the same live failure: an unscoped stage-wide search).
        setFocused(WANT);
        const el = cardEl(WANT) || findEl(WANT);
        // A card exists before its library lands, and the packing that follows its real size moves it: framing
        // it now leaves the camera on the empty space where it was. The deadline still takes whatever there is.
        const card = el && el.closest(".card[data-frame]");
        const drawn = !card || card.dataset.painted || performance.now() >= shotDeadline;
        if (el && drawn) { zoomTo(el, 80, false); return; }   // no flight: the shutter is not waiting
        if (performance.now() < shotDeadline) setTimeout(tryLook, 100);
      };
      setTimeout(tryLook, 200);
    }

    // `?point=<selector>` (spec 020): apply ONE highlight LOCALLY, for the verify capture only.
    // Same reasoning as `?look=` above — a `point` from a background lane is refused server-side
    // (live-lane-only), and this render may be pinned to a lane that is not live. Calling the
    // page's own `point()` directly never touches the server's `_point` state or fans an SSE event,
    // so it cannot be seen by anyone else and cannot fight a highlight already showing for real.
    // Starts after `look` above so `focused` is already scoped by the time this searches.
    const WANT_POINT = new URLSearchParams(location.search).get("point");
    if (WANT_POINT) {
      const tryPoint = () => {
        if (findEls(WANT_POINT).length) { point(WANT_POINT); return; }
        if (performance.now() < shotDeadline) { setTimeout(tryPoint, 100); return; }
        point(WANT_POINT);   // last attempt regardless — an honest empty point, not silence
      };
      setTimeout(tryPoint, 300);
    }

    const hold = document.createElement("script");
    hold.src = "/settle?ms=" + settle;
    hold.onload = hold.onerror = () => {
      try { es.close(); } catch (_) {}
    };
    document.head.appendChild(hold);
  }
  let lostT = null, streamOpened = false;
  es.onopen = () => {
    clearTimeout(lostT);
    lostT = null;
    dot.classList.add("live");
    link = "open";
    paintEmpty();
    if (streamOpened) CB_LIBS.load();     // a reconnect: ask again for whatever failed, see CB_LIBS
    streamOpened = true;
  };
  // What was known about the lane may be out of date from here: the next `sync` says. "Lost" is only claimed if
  // it lasts. A document going away has its stream cut under it, which is not the server being down, and a
  // reload or re-point flashed "Can't reach the server" over a server that was fine; the timer dies with it.
  es.onerror = () => {
    dot.classList.remove("live"); synced = false; paintEmpty();
    if (lostT === null) lostT = setTimeout(() => { link = "lost"; paintEmpty(); }, LOST_AFTER_MS);
  };
  es.addEventListener("version", e => {
    if (JSON.parse(e.data).version !== PAGE_VERSION) location.reload();
  });
  // A pushed `reload` (POST /reload, spec 013) re-runs THIS iframe's JS in place. The canvas owns
  // its own reload the same way it owns the version self-reload above — because the audio shell
  // around it must NEVER reload for a canvas change, or the audio blips. `location.reload()` here
  // reloads only this iframe, so a page.py edit costs nothing audible. A `ui`-targeted event is the
  // one to skip: the UI frame that holds this iframe is reloading and recreates it anyway (spec 023).
  // A `page` (shell) change waits for the orb to go off, so this reloads now rather than wait for it.
  es.addEventListener("reload", e => {
    let target = "canvas";
    try { target = (JSON.parse(e.data || "{}").target) || "canvas"; } catch (_) {}
    if (target !== "ui") location.reload();
  });
  es.addEventListener("frame", async e => {
    const msg = JSON.parse(e.data);
    const lane = msg.lane || "main";
    if (msg.id === SEQUENCE_ID) {           // the lane's arrow order, never a card
      sequences.set(lane, parseSequence(msg.content));
      const o = owed.get(lane); if (o) o.delete(SEQUENCE_ID);
      if (lane === live) paintSteps();
      return;
    }
    await place(msg);
    refreshEmbeds(msg, lane);
    applyFileVersions(lane, msg.id);
    // AN EDIT NEVER MOVES THE CAMERA (JJ: "remove the feature … that makes the
    // camera move whenever there are edits on a frame. I think the way to move the camera is through
    // pointing"). Spec 022 flew here on every edit, and a lone frame was re-fitted on every save; now
    // only `point --look`, `say --show` and a click on a frame link move it. A lane he has never
    // framed still lands on its frames once they size (relayoutSoon's untouched-camera rule).
  });
  es.addEventListener("file", e => {
    try { refreshFile(JSON.parse(e.data)); } catch (_) {}
  });
  es.addEventListener("relayout", e => onRelayout(JSON.parse(e.data)));
  es.addEventListener("sync", e => {
    // The server just told us what it believes in. Anything we are still
    // showing that it does not know about survived a server restart and is now
    // unaddressable — drop it rather than display a frame nobody can `look` at.
    // The camera is left alone: a reconnect must not move the view.
    const msg = JSON.parse(e.data);
    // This tab's first word from the server: a look made before it is not one it missed (see `looks`).
    if (looks.from === null && Number.isFinite(msg.now)) { looks.from = msg.now; keepLooks(); }
    hands.clear();
    for (const [lane, h] of Object.entries(msg.hands || {})) hands.set(lane, h);
    // What the replay right after this will carry, so the empty state can tell "not yet" from "nothing".
    owed.clear();
    for (const [lane, all] of Object.entries(msg.lanes || {})) {
      const ids = all.filter(id => id !== SEQUENCE_ID);   // the arrow order is not a card to wait for
      if (!all.includes(SEQUENCE_ID)) sequences.delete(lane);
      const keep = new Set(ids);
      const canvas = canvasFor(lane);
      canvas.hidden = (msg.hidden || {})[lane] || 0;
      for (const id of [...canvas.cards.keys()]) if (!keep.has(id)) drop(id, lane);
      const coming = ids.filter(id => !canvas.cards.has(id));
      if (coming.length) owed.set(lane, new Set(coming));
    }
    synced = true;
    const want = PIN || msg.live;
    if (want && want !== live) useLane(want); else paintLanes();
    // A capture's shutter waits for this: the lane on screen once the pin applied (shot.ready_selector), never a
    // page still connecting (regulus: a 390x844 shot of "Connecting to the canvas…" on lane main)
    if (SHOT !== null) document.documentElement.dataset.shotLane = live;
    paintEmpty();
    // This document got as far as drawing, so the watchdog's count of failed starts is done with.
    if (new URLSearchParams(location.search).has("boot")) {
      const u = new URL(location.href);
      u.searchParams.delete("boot");
      history.replaceState(null, "", u.href);
    }
  });
  es.addEventListener("rows", e => {
    // The cheap update: no markup crosses the wire, only the rows. They follow their frame on the stream and can
    // beat its chart being drawn, or the library it needs, so they wait for it: a chart's data is not droppable.
    const msg = JSON.parse(e.data);
    const key = chartKey(msg.lane, msg.id);
    const view = views.get(key);
    if (view && window.vega) return applyRows(view, msg);
    const waiting = msg.remove_all ? [] : (rowsWaiting.get(key) || []);
    waiting.push(msg);
    rowsWaiting.set(key, waiting);
  });
  es.addEventListener("remove", e => {
    const m = JSON.parse(e.data);
    if (m.id === SEQUENCE_ID) { sequences.delete(m.lane || "main"); if ((m.lane || "main") === live) paintSteps(); return; }
    drop(m.id, m.lane);
  });
  es.addEventListener("hidden", e => {            // how many this lane holds back: see `layout`
    const m = JSON.parse(e.data);
    canvasFor(m.lane).hidden = m.count;
    if (m.lane === live) layout("hidden");
  });
  es.addEventListener("clear", e => clearAll(JSON.parse(e.data).lane));
  es.addEventListener("raise", e => {
    const m = JSON.parse(e.data);
    if (m.lane === live) return;           // it has the floor; a hand is noise
    hands.set(m.lane, { count: m.count, why: m.why });
    canvasFor(m.lane);
    paintLanes();
  });
  es.addEventListener("switch", e => {
    if (PIN) return;                 // pinned for a capture; the floor is not ours
    useLane(JSON.parse(e.data).lane);
  });
  // ---- inspect ----------------------------------------------------------
  // The page answers a structured question about a selector, so an agent can
  // ask "did this resolve, and can he see it" for ~50 tokens of JSON instead
  // of ~1500 as an image. Most of what screenshots were used for here was
  // never a visual question — it was this one.
  es.addEventListener("inspect", e => {
    const msg = JSON.parse(e.data);
    const port = view.getBoundingClientRect();
    const els = findEls(msg.selector);
    const seen = r => r.right > port.left && r.left < port.right &&
                      r.bottom > port.top && r.top < port.bottom;
    const card = n => { const c = n.closest ? n.closest("[data-frame]") : null;
                        return c ? c.dataset.frame : null; };
    fetch(withSession("/inspected"), {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        id: msg.id,
        live: live,
        resolved: els.length,
        elements: els.slice(0, 8).map(n => {
          const r = n.getBoundingClientRect();
          return {
            tag: n.tagName.toLowerCase(),
            el_id: n.id || null,
            data_id: (n.dataset && n.dataset.id) || null,
            cls: (n.getAttribute("class") || "").slice(0, 80) || null,
            frame: card(n),
            pointed: n.hasAttribute("data-cb-pointed"),
            visible: seen(r),
            text: (n.textContent || "").trim().slice(0, 60) || null,
          };
        }),
        halo: !!stage.querySelector(":scope > .halo"),
        focused: focused,
        // What each animation on the live lane can light and seek to, so an agent can see the names it may point at.
        animations: [...canvasFor(live).cards.entries()].filter(([, c]) => c.body && c.body._anim).map(([id, c]) => ({
          frame: id, beats: [...c.body._anim.beats],
          highlights: c.body._anim.lights ? [...c.body._anim.lights] : null })),
      }),
    }).catch(() => {});
  });

  es.addEventListener("cue", e => {
    const msg = JSON.parse(e.data);
    if (msg.cancel) { armed.delete(msg.lane); cancelCue(); point(""); return; }
    // An ARMED cue is the one message a background lane may send: it is stored,
    // not run, so the server's usual "not live" refusal does not apply.
    if (msg.arm) {
      armed.set(msg.lane, msg);
      if (msg.lane === live) fireArmed(msg.lane);   // already here: just go
      return;
    }
    if (msg.lane && msg.lane !== live) return;  // server already refused it
    dropLook("cue");      // a cue is a newer gesture than a look still waiting for its frame
    if (msg.clip) { cancelCue(); startCueOnClip(String(msg.clip), msg.marks); return; }   // its clip's clock
    const held = clipLeadUntil - Date.now();
    if (held > 0) { cancelCue(); cueTimers.push(setTimeout(() => runCue(msg.marks), held)); }
    else runCue(msg.marks);
  });
  es.addEventListener("point", e => onPointMsg(JSON.parse(e.data)));
  function onPointMsg(msg) {
    if (msg.lane && msg.lane !== live) {  // server already refused it
      if (msg.zoom || msg.look) reportLook(lookReq(msg, "point"), "other_lane");
      return;
    }
    if (msg.replay && !replayIsNews(msg)) {   // seen, or his hand moved since: his view stays his
      if (msg.at && (msg.zoom || msg.look)) reportLook(lookReq(msg, "point"), "replay_skipped");
      return;
    }
    if (msg.at) lookSent(msg);
    // A plain `point` is a deliberate override, so it wins over a schedule
    // still running — otherwise the next mark would yank the highlight back.
    cancelCue();
    dropLook(msg.replay ? "replay" : "point");   // a newer point supersedes one still waiting for its frame
    point(msg.selector);
    // Pointing and moving the camera are one gesture when asked for together:
    // a highlight outside the viewport is a reference with no referent.
    if (msg.zoom || msg.look) {
      explicitCamera(msg.replay ? "replay" : "point");
      lookOrWait(msg.selector, POINT_LOOK, false, lookReq(msg, "point"));
    }
  }
  es.addEventListener("look", e => onLookMsg(JSON.parse(e.data)));
  function onLookMsg(msg) {
    if (msg.lane && msg.lane !== live) {  // server already refused it
      reportLook(lookReq(msg, "look"), "other_lane");
      return;
    }
    if (msg.replay && !replayIsNews(msg)) {   // seen, or his hand moved since: his view stays his
      if (msg.at) reportLook(lookReq(msg, "look"), "replay_skipped");
      return;
    }
    if (msg.at) lookSent(msg);
    explicitCamera(msg.replay ? "replay" : "look");
    // `look --all` is a deliberate step back to the whole canvas, so it drops
    // the scope with the view: nothing is focused, and a selector may match
    // anywhere again.
    if (msg.all || !msg.id) { setFocused(null); fit(true); reportLook(lookReq(msg, "look"), "framed", { whole: true }); looksDone(); return; }
    // The camera and the search scope move together (lookAt sets `focused`). This is the rule:
    // focus a frame, THEN highlight inside it. A frame not drawn yet is waited for.
    lookOrWait(msg.id, LOOK, false, lookReq(msg, "look"));
  }
  // BACK TO THE FRONT, THE LAST LOOK COMES WITH IT (JJ, the Android app minimized: "I had
  // command bridge minimized and the frame didn't move"). A look sent while the page was away reached a stream
  // that had died there (no answer from the page, ever; it landed 30 s later, on the reconnect's replay) or a
  // page frozen mid-run. So a page coming back asks for its live lane's last camera move at once and runs it
  // under the replay rules: only if it is news, never over his own pan. Coming back is the tab turning visible,
  // a return from the page cache, or this timer finding a gap no running page has (a frozen WebView fires no
  // visibilitychange, and its timers stop and restart where they were).
  const FROZEN_GAP_MS = 5000;
  function wokeAfterFreeze(prev, now) { return now - prev > FROZEN_GAP_MS; }
  // A WebView can turn visible before its network is back (the verifier), so a failed ask is tried
  // again, CATCH_UP_TRIES in all, CATCH_UP_RETRY_MS apart, while the page stays visible.
  const CATCH_UP_TRIES = 4, CATCH_UP_RETRY_MS = 2000;
  let lookCatchUpBusy = false;
  function catchUpLook(left) {
    if (lookCatchUpBusy || document.hidden) return;
    left = typeof left === "number" ? left : CATCH_UP_TRIES - 1;
    lookCatchUpBusy = true;
    fetch(withSession("/canvas/last-look"), { cache: "no-store" }).then(r => r.json()).then(d => {
      lookCatchUpBusy = false;
      if (!d || !d.payload || !d.payload.replay) return;
      if (d.event === "point") onPointMsg(d.payload);
      else if (d.event === "look") onLookMsg(d.payload);
    }).catch(() => {
      lookCatchUpBusy = false;
      if (left > 0) setTimeout(() => catchUpLook(left - 1), CATCH_UP_RETRY_MS);
    });
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) catchUpLook(); });
  window.addEventListener("pageshow", e => { if (e.persisted) catchUpLook(); });
  let frozenTick = Date.now();
  setInterval(() => {
    const now = Date.now();
    if (wokeAfterFreeze(frozenTick, now)) catchUpLook();
    frozenTick = now;
  }, 1000);
  es.addEventListener("zoom", e => {
    const msg = JSON.parse(e.data);
    if (msg.lane && msg.lane !== live) return;  // server already refused it
    explicitCamera("zoom");
    if (msg.selector) {
      const el = findEl(msg.selector);
      if (el) zoomTo(el);
    } else if (msg.scale === "fit" || msg.scale == null) {
      fit(true);
    } else {
      const port = view.getBoundingClientRect();
      const k = Math.max(0.05, Math.min(6, Number(msg.scale)));
      cam.x = port.width / 2 - (port.width / 2 - cam.x) * (k / cam.k);
      cam.y = port.height / 2 - (port.height / 2 - cam.y) * (k / cam.k);
      cam.k = k;
      apply(true);
    }
  });
  // A settled camera is reported so `status` can answer "what can he see?".
  stage.addEventListener("transitionend", report);
  // The watchdog above stands down only here: everything before this line ran.
  window.CB_CANVAS_UP = true;
</script>
"""


# A link to a frame is read with the SAME extension table the folder watcher uses to turn a file into
# a frame, so `applications.md` and `costs.vl.json` resolve to their ids and the two cannot drift.
PAGE = PAGE.replace("__FRAME_EXTS__", json.dumps([ext for ext, _ in KINDS]))

# An image in a markdown frame whose file is one of the sidecar media types becomes a player (`mediaFromImages`), read
# from the SAME table the server serves them by, so a type it serves always plays and the two cannot drift.
PAGE = PAGE.replace("__MEDIA_EXTS__", json.dumps({ext: mime.split("/")[0] for ext, mime in MEDIA_TYPES.items()}))

# The camera's contain/width-fit choice uses the say gate's own legibility floor, so the zoom `look`
# lands on and the verdict the gate reads cannot disagree (JJ).
PAGE = PAGE.replace("__READABLE_PX__", json.dumps(CANVAS_READABLE_PX))
PAGE = PAGE.replace("__CB_DEFAULT_SESSION__", DEFAULT_SESSION)

# How the canvas recovers, in ms. Here rather than in config.py on purpose: `command-bridge reload` re-imports
# only this module, so a constant added to config.py would make that reload fail until a restart, and this page
# exists to land without one. None of these is a setting anyone would turn.
for _name, _ms in {
    "LIB_WAIT_MS": 8000,            # no progress on the first load for this long: frames show their source. A big
                                    # board has been measured holding this thread for over 6 s
    "LIB_STALL_MS": 15000,          # no byte of a library for this long: its connection is dead, let it go
    "LIB_RETRY_MS": 1000,           # a library that failed is asked for again this soon, doubling each time it
    "LIB_RETRY_MAX_MS": 15000,      # fails again, to this: a cause gone is healed within one interval
    "BOOT_RETRY_MS": 6000,          # the canvas script has not finished: reload this iframe, doubling
    "BOOT_TRIES": 3,                # 6, 12, 24 s, then it stops and tells him to refresh
}.items():
    PAGE = PAGE.replace(f"__{_name}__", str(_ms))

# Hashed with the placeholder still in it, so the value is stable across
# restarts and changes exactly when the page's code changes.
PAGE_VERSION = hashlib.sha256(PAGE.encode()).hexdigest()[:12]


def render() -> str:
    """The page, with its version and the server's clock at serving stamped in (`looks.from`, see SERVED_AT)."""
    return PAGE.replace("__VERSION__", PAGE_VERSION).replace("__SERVED_AT__", repr(time.time()))
