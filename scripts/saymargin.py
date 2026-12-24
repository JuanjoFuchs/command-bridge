"""How long before the first word is a `say --show` frame on his screen? Measured on the real page.

JJ: *"You didn't focus the frame, so I didn't understand what you were saying."* A say that
carries a frame has to land it first, and no unit test can see that: the camera is a CSS flight in an
iframe, the word is an AudioBufferSource in the shell. This drives the real CLI against a real server and
a real headless page, samples the camera every 16 ms inside the canvas frame, stamps every audio start in
the shell, and reports, per scenario and per run:

    margin_ms   first word minus the moment the camera stopped moving on its final position
                (positive: settled before he heard anything)
    on_ms       first word minus the moment 90% of the frame was inside the canvas's view

The first word is the audio start plus the buffer's leading silence. Scenarios:

    closed      canvas closed
    other       canvas open on another frame
    inview      the frame is already where the camera is
    held        said off-lane, then he switches back
    marks       inline [point:] marks (also: skew_ms, the mark's light against its word)
    verify      --verify
    queued      queued behind another clip that is still playing
    hidden_*    a frame hidden for age, with the canvas closed or open on another frame

`--synth-ms N` swaps synthesis for a tone after N ms, for the fast path a CPU engine can't reach.

ISOLATED: its own COMMAND_BRIDGE_DIR and port (default 8786, never 8765), token `probe`. Run it from the
checkout you want to measure; it drives that checkout's `bin/command-bridge-run.py`.

    <venv python> scripts/saymargin.py [--runs 5] [--out FILE] [--tts kokoro|sapi|piper] [--only closed,other]
"""
from __future__ import annotations

import argparse
import ctypes
import json
import math
import os
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low
import harness_voice

from command_bridge import config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
LANE, BG = "marg", "margbg"
FIRST = "Here is the frame I wanted you to look at, and it is the one that matters most right now."
MARKED = "Here is the frame I wanted you to look at, and [point:#mk]this box is the one that matters."
LONG = ("This first clip is about something else entirely and it runs for several seconds so that the "
        "next clip has to wait for it to finish before it can start playing on the speaker.")

INIT = r"""(() => {
  if (window === window.top && window.AudioBufferSourceNode) {
    window.__starts = [];
    const orig = AudioBufferSourceNode.prototype.start;
    AudioBufferSourceNode.prototype.start = function (...a) {
      const b = this.buffer; let lead = 0;
      if (b) {
        const d = b.getChannelData(0); let i = 0;
        while (i < d.length && Math.abs(d[i]) < 0.02) i++;
        lead = i / b.sampleRate * 1000;
      }
      const vt = window.__voiceTunnel;
      window.__starts.push({ t: Date.now(), lead, dur: b ? b.duration : 0,
                             played: vt && vt.played ? vt.played.length : 0 });
      return orig.apply(this, a);
    };
  }
  if (location.pathname === '/canvas') {
    window.__samples = []; window.__target = null;
    setInterval(() => {
      const id = window.__target;
      if (!id) return;
      const stage = document.getElementById('stage'), view = document.getElementById('view');
      const c = document.querySelector(`.card[data-frame="${id}"]`);
      if (!stage || !view) return;
      const v = view.getBoundingClientRect();
      let vis = 0;
      if (c && v.width > 0) {
        const r = c.getBoundingClientRect();
        const w = Math.max(0, Math.min(r.right, v.right) - Math.max(r.left, v.left));
        const h = Math.max(0, Math.min(r.bottom, v.bottom) - Math.max(r.top, v.top));
        vis = r.width * r.height > 0 ? (w * h) / (r.width * r.height) : 0;
      }
      const m = new DOMMatrix(getComputedStyle(stage).transform);
      window.__samples.push([Date.now(), v.width > 0 ? 1 : 0, vis, m.a, m.e, m.f,
                             document.querySelectorAll('#mk[data-cb-pointed]').length]);
    }, 16);
  }
})();"""


def analyse(samples: list[list[float]], word: float) -> dict:
    """The final camera is the last sample. Landed = just after the last sample that is not on it."""
    if not samples:
        return {"error": "no samples"}
    final = samples[-1]
    landed = samples[0][0]
    for s in samples:
        off = (not s[1] or abs(s[3] - final[3]) > 0.005 or abs(s[4] - final[4]) > 2 or abs(s[5] - final[5]) > 2)
        if off:
            landed = s[0]
    on = next((s[0] for s in samples if s[1] and s[2] >= 0.9), None)
    lit = next((s[0] for s in samples if s[6] > 0), None)
    return {"margin_ms": round(word - landed), "on_ms": round(word - on) if on else None,
            "final_vis": round(final[2], 2), "open_at_end": bool(final[1]),
            "lit_at": lit}


class Rig:
    def __init__(self, port: int, tts: str, synth_ms: int | None = None) -> None:
        self.port, self.base = port, f"http://127.0.0.1:{port}"
        self.dir = tempfile.mkdtemp(prefix="cb-saymargin-")
        self.env = dict(os.environ, COMMAND_BRIDGE_DIR=self.dir, **harness_voice.env())
        self.env["COMMAND_BRIDGE_TTS"] = tts
        if tts == "kokoro":
            self.env.update(COMMAND_BRIDGE_MODELS_DIR=os.environ.get(
                "COMMAND_BRIDGE_MODELS_DIR", config.models_dir()),
                COMMAND_BRIDGE_TTS_PROVIDER="cpu", COMMAND_BRIDGE_KOKORO_VOICE="bm_daniel")
        cmd = ([sys.executable, os.path.abspath(__file__), "--serve-stub", str(port), str(synth_ms)]
               if synth_ms is not None else
               [sys.executable, RUN, "serve", "--port", str(port), "--token", "probe"])
        self.server = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)

    def cli(self, *a: str, wait_s: float | None = None) -> dict:
        # `watch --timeout` is retired (returns `retired_flag` at once); a bounded watch sets the
        # COMMAND_BRIDGE_WATCH_MAX_S ceiling instead (round 3).
        env = self.env if wait_s is None else {**self.env, "COMMAND_BRIDGE_WATCH_MAX_S": str(wait_s)}
        out = subprocess.run([sys.executable, RUN, *a], capture_output=True, text=True, env=env, timeout=180)
        try:
            return json.loads(out.stdout)
        except ValueError:
            return {"raw": out.stdout[-400:], "err": out.stderr[-400:]}

    def unread_turn(self, lane: str) -> None:
        """A turn he finished that the agent never read, in the log the server reads."""
        code = ("import sys, time; from command_bridge import config, store; t = time.time(); "
                "store.append_turn(session=config.DEFAULT_SESSION, text='wait, one more thing', t_start=t, "
                f"t_end=t, addressed=True, reason='probe', lane={lane!r}, stamp_lane=True)")
        subprocess.run([sys.executable, "-c", code], env=self.env, cwd=ROOT, check=True, timeout=60)

    def status(self, lane: str) -> dict:
        with urllib.request.urlopen(f"{self.base}/canvas/status?lane={lane}&token=probe", timeout=10) as r:
            return json.loads(r.read())

    def up(self) -> None:
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/status?token=probe", timeout=3):
                    return
            except OSError:
                time.sleep(0.5)
        raise SystemExit("server did not come up")

    def draw(self, lane: str, fid: str, inner: str = "", age_s: float = 0.0) -> None:
        folder = self.status(lane)["folder"]
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, fid + ".html")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(f'<div style="width:520px;height:320px;background:#cde;font-size:22px">{fid} {inner}</div>')
        if age_s:      # hidden for age: not on his page until something shows it
            then = time.time() - age_s
            os.utime(path, (then, then))

    def down(self) -> None:
        self.cli("stop")
        try:
            self.server.wait(15)
        except subprocess.TimeoutExpired:
            self.server.terminate()


def serve_stub(port: str, synth_ms: str) -> int:
    """The checkout's real server with synthesis replaced by a tone after `synth_ms`: the live GPU's first
    piece takes a fraction of what CPU kokoro does, and that is where a look and its clip are closest."""
    sys.path.insert(0, ROOT)
    from command_bridge import tts
    from command_bridge.cli import main as cb
    rate, wait = 24000, int(synth_ms) / 1000

    def tone(seconds: float) -> bytes:
        return struct.pack("<%dh" % int(seconds * rate),
                           *(int(9000 * math.sin(2 * math.pi * 220 * i / rate)) for i in range(int(seconds * rate))))

    def length(text: str) -> float:
        return max(0.6, 0.06 * len(text))

    def timed(text, backend=None, voice=None, speed=None, pause=None, timings=False):
        time.sleep(wait)
        words = text.split()
        step = length(text) / max(1, len(words))
        return tone(length(text)), rate, ({"words": [{"w": w, "t": round(i * step, 3)} for i, w in enumerate(words)],
                                           "aligned": True} if timings else None)

    def plain(text, backend=None, voice=None, speed=None, pause=None):
        return timed(text)[:2]

    def stream(text, voice=None, speed=None, pause=None):
        time.sleep(wait)
        for _ in range(3):
            yield tone(length(text) / 3), rate
    tts.synthesize_timed, tts.synthesize, tts.synthesize_stream = timed, plain, stream
    return cb(["serve", "--port", port, "--token", "probe"])


def main() -> int:
    if len(sys.argv) == 4 and sys.argv[1] == "--serve-stub":
        return serve_stub(sys.argv[2], sys.argv[3])
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--port", type=int, default=8786)
    ap.add_argument("--tts", default="kokoro" if os.name == "nt" else "piper")
    ap.add_argument("--out", default="")
    ap.add_argument("--only", default="")
    ap.add_argument("--synth-ms", type=int, default=None,
                    help="replace synthesis with a tone after this many ms, for the fast path")
    ap.add_argument("--refusals", action="store_true",
                    help="instead of margins: does a refused say leave the real page as it was?")
    ap.add_argument("--shot", default="", help="write a PNG of the page after the last run here")
    args = ap.parse_args()
    if args.port in (8765, 8790, 8792):
        raise SystemExit("that port is not a scratch server")
    try:     # BELOW_NORMAL, inherited by the server and the browser: this is JJ's working machine
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)  # type: ignore[attr-defined]
    except AttributeError:
        pass
    from playwright.sync_api import sync_playwright

    rig = Rig(args.port, args.tts, args.synth_ms)
    results: dict[str, list[dict]] = {}
    try:
        rig.up()
        rig.cli("lane", "add", LANE)
        rig.cli("lane", "add", BG)
        rig.cli("lane", "switch", LANE)
        rig.draw(LANE, "fa", '<span id="mk" style="font-size:22px">box</span>')
        rig.draw(LANE, "fb")
        rig.draw(LANE, "fc")
        rig.draw(BG, "fh")
        for name in ("closed", "open"):      # one per run: showing it brings it back for good
            for i in range(args.runs):
                # A real document, not a box: painting and sizing it is what a returning frame's look waits on.
                rig.draw(LANE, f"old{name}{i}", "<p>a returning frame's long paragraph</p>" * 1500, age_s=2 * 86400)
        time.sleep(2.5)
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                              "--autoplay-policy=no-user-gesture-required"])
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(INIT)
            page.goto(f"{rig.base}/?token=probe", wait_until="load")
            page.wait_for_timeout(1500)
            ui = next(f for f in page.frames if "/ui" in f.url)
            ui.evaluate("() => document.getElementById('power').click()")   # the orb was retired; this is the session control
            ui.wait_for_function("() => window.__voiceTunnel && window.__voiceTunnel.connected === true", timeout=30000)
            ui.evaluate("() => window.__voiceTunnel.signal('muted', true)")
            page.wait_for_timeout(1000)
            canvas = next(f for f in page.frames if "/canvas" in f.url)

            def begin(target: str) -> None:
                canvas.evaluate("(t) => { window.__samples = []; window.__target = t; }", target)
                page.evaluate("() => { window.__starts = []; }")

            def collect(after_played: int = -1, settle_s: float = 2.0) -> tuple[dict | None, list]:
                end = time.time() + 30
                word = None
                while time.time() < end:
                    starts = page.evaluate("() => window.__starts")
                    real = [s for s in starts if s["dur"] >= 0.5 and s["played"] > after_played]
                    if real:
                        word = real[0]
                        break
                    page.wait_for_timeout(50)
                if word is None:
                    return None, []
                page.wait_for_timeout(int(settle_s * 1000))
                return word, canvas.evaluate("() => window.__samples")

            def wait_quiet() -> None:
                # Whatever is playing has finished: no audio start in the last while.
                n = -1
                for _ in range(60):
                    now = page.evaluate("() => window.__voiceTunnel.played.length")
                    if now == n:
                        return
                    n = now
                    page.wait_for_timeout(700)

            def one(name: str, run: int = 0) -> dict:
                wait_quiet()
                rig.cli("lane", "switch", LANE)
                rig.cli("canvas", "close", "--lane", LANE)
                rig.cli("point", "--lane", LANE, "")   # a highlight persists, and the last run's reads as this one's
                page.wait_for_timeout(500)
                target = "fa"
                if name == "other":
                    rig.cli("point", "--lane", LANE, "fb", "--look")
                    page.wait_for_timeout(1800)
                elif name == "inview":
                    rig.cli("point", "--lane", LANE, "fa", "--look")
                    page.wait_for_timeout(1800)
                if name in ("hidden_closed", "hidden_open"):
                    if name == "hidden_open":
                        rig.cli("point", "--lane", LANE, "fb", "--look")
                        page.wait_for_timeout(1800)
                    fid = f"old{name.split('_')[1]}{run}"
                    begin(fid)
                    out = rig.cli("say", "--lane", LANE, "--show", fid, FIRST)
                    word, samples = collect()
                    return score(name, word, samples, out)
                if name == "held":
                    target = "fh"
                    out = rig.cli("say", "--lane", BG, "--show", "fh", FIRST)
                    begin(target)
                    page.wait_for_timeout(300)
                    rig.cli("lane", "switch", BG)
                elif name == "queued":
                    rig.cli("point", "--lane", LANE, "fb", "--look")
                    page.wait_for_timeout(1800)
                    before = page.evaluate("() => window.__voiceTunnel.played.length")
                    rig.cli("say", "--lane", LANE, LONG)
                    begin(target)
                    out = rig.cli("say", "--lane", LANE, "--show", "fa", FIRST)
                    word, samples = collect(after_played=before)
                    return score(name, word, samples, out)
                else:
                    begin(target)
                    cmd = ["say", "--lane", LANE, "--show", "fa"]
                    if name == "verify":
                        cmd.append("--verify")
                    cmd.append(MARKED if name == "marks" else FIRST)
                    out = rig.cli(*cmd)
                    if name == "held":
                        pass
                if name == "held":
                    word, samples = collect()
                    return score(name, word, samples, out)
                # THE WINDOW HAS TO REACH THE MARK (2026-11-10). Sampling stopped 2 s after the audio began,
                # and the mark sits on "this box", about 2.4 s in: a mark lit ON its word fell outside the
                # window and read as never lit; only a mark lit early could be measured at all.
                last_at = max([float(mk.get("at") or 0) for mk in
                               ((out.get("deixis") or {}).get("canvas") or {}).get("marks") or []] or [0.0])
                word, samples = collect(settle_s=max(2.0, last_at + 1.5))
                return score(name, word, samples, out)

            def score(name: str, word: dict | None, samples: list, out: dict) -> dict:
                if word is None:
                    return {"error": "no word", "out": {k: out.get(k) for k in ("error", "code", "raw", "err")}}
                t = word["t"] + word["lead"]
                r = analyse(samples, t)
                lit = r.pop("lit_at")
                if name == "marks":
                    at = None
                    for mk in ((out.get("deixis") or {}).get("canvas") or {}).get("marks") or []:
                        at = mk.get("at")
                    r["deixis"] = {k: v for k, v in (out.get("deixis") or {}).items() if k != "canvas"}
                    if lit and at is not None:
                        r["skew_ms"] = round(lit - (word["t"] + at * 1000))
                r["lead_ms"] = round(word["lead"])
                return r

            def board_now() -> dict:
                """What he sees: is the canvas open, and how much of each frame is in its view."""
                return {"open": ui.evaluate("() => document.body.classList.contains('canvasopen')"),
                        **canvas.evaluate("""() => {
                            const v = document.getElementById('view').getBoundingClientRect();
                            const out = {};
                            for (const id of ['fa', 'fb']) {
                              const c = document.querySelector(`.card[data-frame="${id}"]`);
                              if (!c || !v.width) { out[id] = 0; continue; }
                              const r = c.getBoundingClientRect();
                              const w = Math.max(0, Math.min(r.right, v.right) - Math.max(r.left, v.left));
                              const h = Math.max(0, Math.min(r.bottom, v.bottom) - Math.max(r.top, v.top));
                              out[id] = Math.round(100 * w * h / (r.width * r.height));
                            }
                            return out; }""")}

            def refusal(start: str, why: str, lane: str = LANE) -> dict:
                """A refused say on the real page: the board before it, and 1.5 s after."""
                wait_quiet()
                rig.cli("lane", "switch", LANE)
                rig.cli("canvas", "close", "--lane", LANE)
                page.wait_for_timeout(500)
                if start == "open":
                    rig.cli("point", "--lane", LANE, "fb", "--look")
                    page.wait_for_timeout(1800)
                show = "fbad" if why == "frame_not_landing" else ("fh" if lane == BG else "fa")
                if why == "unread_turns":
                    rig.unread_turn(lane)
                if why == "user_speaking":
                    ui.evaluate("""() => { const d = window.__voiceTunnel;
                        d.signal('muted', false); d.signal('capturing', true); d.signal('speaking', true);
                        d.pushAudio(600); window.__pump = setInterval(() => d.pushAudio(200), 150); }""")
                    page.wait_for_timeout(500)
                before = board_now()
                out = rig.cli("say", "--lane", lane, "--show", show, FIRST)
                page.wait_for_timeout(1500)
                after = board_now()
                if why == "user_speaking":
                    ui.evaluate("""() => { clearInterval(window.__pump); const d = window.__voiceTunnel;
                        d.signal('speaking', false); d.signal('muted', true); }""")
                    page.wait_for_timeout(1500)
                    # Whatever the segmenter made of the pump is a turn nobody is answering.
                    rig.cli("watch", "--json", "--lane", LANE, "--since", "0", wait_s=1)
                return {"start": start, "lane": lane, "code": out.get("code") or "spoken",
                        "before": before, "after": after, "unchanged": before == after}

            if args.refusals:
                rig.draw(LANE, "fbad", "<script>document.title = 1</script>")
                page.wait_for_timeout(2500)
                rows = []
                for start in ("closed", "open"):
                    for why, lane in (("unread_turns", LANE), ("user_speaking", LANE),
                                      ("frame_not_landing", LANE), ("unread_turns", BG)):
                        r = refusal(start, why, lane)
                        rows.append(r)
                        print(json.dumps(r), flush=True)
                results["refusals"] = rows
            wanted = [s for s in ("closed", "other", "inview", "held", "marks", "verify", "queued",
                                  "hidden_closed", "hidden_open")
                      if (not args.only or s in args.only.split(",")) and not args.refusals]
            for name in wanted:
                results[name] = []
                for i in range(args.runs):
                    r = one(name, i)
                    results[name].append(r)
                    print(name, i, json.dumps(r), flush=True)
            if args.shot:
                page.screenshot(path=args.shot)
            page.close()
            browser.close()
    finally:
        rig.down()
    print()
    print(f"{'scenario':10} {'margin ms (per run)':38} median  {'on ms median':14}")
    for name, rows in results.items():
        if name == "refusals":
            continue
        ms = [r["margin_ms"] for r in rows if "margin_ms" in r]
        on = [r["on_ms"] for r in rows if r.get("on_ms") is not None]
        print(f"{name:10} {str(ms):38} {statistics.median(ms) if ms else '-':>6}  "
              f"{statistics.median(on) if on else '-'}")
        skew = [r["skew_ms"] for r in rows if "skew_ms" in r]
        if skew:
            print(f"{'':10} mark skew ms {skew}")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
