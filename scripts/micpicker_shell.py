"""The mic picker through the REAL shell and UI frame, against an isolated server.

Why this exists: `devicepills.py` loads `web/index.html` on its own with a stubbed `enumerateDevices`, so it
cannot see what the browser does between the shell and the frame it makes. Measured here first (red): Chrome
gives the UI frame its OWN deviceIds for the same microphone, so the picker, built from the frame's enumeration,
stored an id the shell's `getUserMedia` did not know. The shell fell back to the default and deleted the pick:
no choice in the picker ever moved capture. The frame is also denied the microphone, so a real Chrome may give
it fewer rows or no labels, which would hide the picker outright. The fix lists from the shell (`cbShell
.enumerateDevices`); this proves it end to end.

What it does: a real `serve` on ISOLATED 127.0.0.1:8810 (scratch COMMAND_BRIDGE_DIR and HOME, never 8765),
headless Chromium (below normal, GPU process lowered) with Chrome's fake devices (three audio inputs,
auto-granted), the shell at `/`, capture started by the power control in the frame. Cases:

  * fresh       — the picker lists every input the SHELL lists; picking another moves capture to it, and the
                  stored pick is a shell id; reloading keeps capture on it and the picker on screen with every
                  input (a remembered pick that is not the default never leaves him without a picker).
  * blind_frame — the frame's own `enumerateDevices` returns nothing: the picker still lists the shell's inputs.
  * stale       — a remembered micId that no longer exists: capture falls back, and the picker is on screen with
                  every input.
  * logged      — the server stamped `page_devices` with counts and yes-or-no only: no label, no id.

Run: `python scripts/micpicker_shell.py` (browser slot only). Exit 0 = PASS.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

import browser_low
import harness_voice
from pagesplit import ui_frame

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get("MICPICKER_PORT", "8810"))
TOKEN = "probe"
SESSION = "micpicker"
ALIASES = ("default", "communications")
assert PORT != 8765, "never the live server"

fails: list[str] = []


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail else ""))
    if not ok:
        fails.append(label)
    return ok


ENUM = """async () => (await navigator.mediaDevices.enumerateDevices())
  .filter(d => d.kind === 'audioinput').map(d => ({id: d.deviceId, label: d.label}))"""
TRACK = "() => { const s = window.cbShell && window.cbShell.state.micStream; return s ? s.getAudioTracks()[0].label : null; }"
PICKER = """() => { const pick = document.getElementById('micpick'), sel = document.getElementById('mic');
  return {hidden: pick.hidden, options: Array.from(sel.options).map(o => o.textContent)}; }"""
# The frame's own enumeration made blind, in the UI frame only: the picker must not depend on it.
BLIND = """if (location.pathname === '/ui' && navigator.mediaDevices) {
  navigator.mediaDevices.enumerateDevices = async () => [];
}"""


def wait_for_health(server: subprocess.Popen, limit_s: int = 180) -> None:
    deadline = time.time() + limit_s
    while time.time() < deadline:
        if server.poll() is not None:
            raise SystemExit(f"the server exited before it was healthy (code {server.returncode})")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=2) as r:
                if json.loads(r.read().decode() or "{}").get("ok"):
                    return
        except Exception:
            pass
        time.sleep(0.5)
    raise SystemExit(f"the server was not healthy within {limit_s}s")


def port_free() -> bool:
    import psutil
    return not any(c.laddr and c.laddr.port == PORT and c.status == psutil.CONN_LISTEN
                   for c in psutil.net_connections("tcp"))


def stop_tree(server: subprocess.Popen) -> None:
    """Stop the server AND everything it started: the venv's python.exe is a launcher, so its pid is not the
    interpreter holding the port and the models. Then wait for the port to free, so the next run can bind."""
    import psutil
    try:
        procs = [psutil.Process(server.pid)] + psutil.Process(server.pid).children(recursive=True)
    except psutil.NoSuchProcess:
        procs = []
    for pr in reversed(procs):           # the children first, then the launcher
        try:
            pr.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(procs, timeout=20)
    for pr in alive:
        try:
            pr.kill()
        except psutil.NoSuchProcess:
            pass
    deadline = time.time() + 30
    while time.time() < deadline and not port_free():
        time.sleep(0.5)
    print(f"stopped {len(procs)} processes; port {PORT} {'free' if port_free() else 'STILL HELD'}")


def open_started(ctx):
    top = ctx.new_page()
    top.goto(f"http://127.0.0.1:{PORT}/?token={TOKEN}", wait_until="load")
    frame = ui_frame(top)
    frame.click("#power")
    top.wait_for_function("() => window.__voiceTunnel && window.__voiceTunnel.framesSent > 3", timeout=30000)
    top.wait_for_function(
        "() => { const f = document.getElementById('ui').contentDocument;"
        "        return f && f.getElementById('mic') && f.getElementById('mic').options.length > 0; }",
        timeout=15000)
    time.sleep(0.5)
    return top, frame


def real_labels(rows):
    return sorted(d["label"] for d in rows if d["id"] not in ALIASES)


def picker_reals(picker, shell_rows):
    """The picker's options that are real devices (an alias row repeats one of them)."""
    alias_labels = {d["label"] for d in shell_rows if d["id"] in ALIASES}
    return sorted(o for o in picker["options"] if o not in alias_labels)


def case_fresh(browser) -> None:
    ctx = browser.new_context()
    top, frame = open_started(ctx)
    shell_rows = top.evaluate(ENUM)
    reals = real_labels(shell_rows)
    check(len(reals) >= 2, "setup: the shell lists two or more real microphones", f"{reals}")
    picker = frame.evaluate(PICKER)
    check(picker["hidden"] is False, "fresh: the mic picker is on screen", f"{picker}")
    check(picker_reals(picker, shell_rows) == reals, "fresh: the picker lists every input the shell lists",
          f"picker {picker['options']} vs shell {reals}")
    before = top.evaluate(TRACK)
    target = next((lab for lab in reals if lab != before), None)
    frame.select_option("#mic", label=target)
    try:
        top.wait_for_function(f"() => ({TRACK})() === {json.dumps(target)}", timeout=15000)
    except Exception:
        pass
    after = top.evaluate(TRACK)
    stored = top.evaluate("() => localStorage.getItem('command-bridge.micId')")
    shell_id = next((d["id"] for d in shell_rows if d["label"] == target), None)
    check(after == target, "fresh: picking a microphone moves capture to it",
          f"picked {target!r}, capturing on {after!r}, errors {top.evaluate('() => window.__voiceTunnel.errors.slice(-3)')}")
    check(stored == shell_id, "fresh: the stored pick is the shell's id for it", f"stored {stored!r}")
    # A DEVICE CHANGE in the shell rebuilds the picker: empty it, fire the shell's own event, see it come back.
    frame.evaluate("() => { document.getElementById('mic').innerHTML = ''; }")
    top.evaluate("() => navigator.mediaDevices.dispatchEvent(new Event('devicechange'))")
    try:
        frame.wait_for_function("() => document.getElementById('mic').options.length > 0", timeout=8000)
    except Exception:
        pass
    check(len(frame.evaluate(PICKER)["options"]) == len(shell_rows),
          "devicechange: the shell's event rebuilds the picker", f"{frame.evaluate(PICKER)['options']}")
    # A REMEMBERED pick that is not the default: a new page starts on it and still offers every input.
    top.reload(wait_until="load")
    frame = ui_frame(top)
    probe = top.evaluate("""async (id) => {
      const ids = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'audioinput').map(d => d.deviceId);
      try { const s = await navigator.mediaDevices.getUserMedia({audio: {deviceId: {exact: id}}});
            const l = s.getAudioTracks()[0].label; s.getTracks().forEach(t => t.stop()); return {ok: l, listed: ids.includes(id), ids}; }
      catch (e) { return {err: e.name + ': ' + e.message + ' ' + (e.constraint || ''), listed: ids.includes(id), ids}; } }""", stored)
    print("reload probe:", json.dumps(probe))
    frame.click("#power")
    top.wait_for_function("() => window.__voiceTunnel && window.__voiceTunnel.framesSent > 3", timeout=30000)
    time.sleep(1.0)
    again = top.evaluate(TRACK)
    picker = frame.evaluate(PICKER)
    check(again == target, "remembered: a new page captures on the remembered pick",
          f"capturing on {again!r}, micId {top.evaluate('() => localStorage.getItem(`command-bridge.micId`)')!r}, "
          f"constraints {top.evaluate('() => window.__voiceTunnel.constraints')}, "
          f"running {top.evaluate('() => window.cbShell.state.running')}, "
          f"errors {top.evaluate('() => window.__voiceTunnel.errors.slice(-4)')}")
    check(picker["hidden"] is False and picker_reals(picker, shell_rows) == reals,
          "remembered: the picker is on screen with every input", f"{picker}")
    ctx.close()


def case_blind_frame(browser) -> None:
    ctx = browser.new_context()
    ctx.add_init_script(BLIND)
    top, frame = open_started(ctx)
    check(frame.evaluate(ENUM) == [], "blind_frame: setup, the frame's own enumeration returns nothing")
    shell_rows = top.evaluate(ENUM)
    picker = frame.evaluate(PICKER)
    check(picker["hidden"] is False and picker_reals(picker, shell_rows) == real_labels(shell_rows),
          "blind_frame: the picker still lists every input the shell lists", f"{picker}")
    ctx.close()


def case_stale(browser) -> None:
    ctx = browser.new_context()
    ctx.add_init_script("try { localStorage.setItem('command-bridge.micId', 'gone-' + 'droidcam'); } catch (e) {}")
    top, frame = open_started(ctx)
    shell_rows = top.evaluate(ENUM)
    picker = frame.evaluate(PICKER)
    check(top.evaluate(TRACK) is not None, "stale: capture started anyway (on the default)")
    check(picker["hidden"] is False and picker_reals(picker, shell_rows) == real_labels(shell_rows),
          "stale: a remembered mic that is gone leaves the picker on screen with every input", f"{picker}")
    ctx.close()


SINK_LABEL = """async () => { const c = window.cbShell && window.cbShell.state.ctx;
  if (!c) return null; const id = c.sinkId || '';
  const o = (await navigator.mediaDevices.enumerateDevices()).find(d => d.kind === 'audiooutput' && d.deviceId === id);
  return o ? o.label : (id === '' ? '(default)' : '(unknown id)'); }"""


def restart_page(top):
    top.reload(wait_until="load")
    frame = ui_frame(top)
    frame.click("#power")
    top.wait_for_function("() => window.__voiceTunnel && window.__voiceTunnel.framesSent > 3", timeout=30000)
    time.sleep(1.0)
    return frame


def case_speaker(browser) -> None:
    """A speaker pick moves the route, and survives a re-salt by its label (a reload here re-salts every id)."""
    ctx = browser.new_context()
    top, frame = open_started(ctx)
    outs = top.evaluate("async () => (await navigator.mediaDevices.enumerateDevices())"
                        ".filter(d => d.kind === 'audiooutput').map(d => ({id: d.deviceId, label: d.label}))")
    target = next((d["label"] for d in outs if d["id"] not in ALIASES and d["label"]), None)
    shown = frame.evaluate("() => !document.getElementById('spkpick').hidden")
    if not check(bool(target) and shown, "speaker: setup, the speaker picker is on screen with a real speaker",
                 f"{outs} shown={shown}"):
        ctx.close()
        return
    frame.select_option("#spk", label=target)
    time.sleep(1.0)
    check(top.evaluate(SINK_LABEL) == target, "speaker: picking a speaker routes to it", f"{top.evaluate(SINK_LABEL)!r}")
    restart_page(top)
    check(top.evaluate(SINK_LABEL) == target, "speaker: after a re-salt the remembered speaker is found by its label",
          f"routed to {top.evaluate(SINK_LABEL)!r}, why {top.evaluate('() => window.__voiceTunnel.sink.why')!r}, "
          f"errors {top.evaluate('() => window.__voiceTunnel.errors.slice(-3)')}")
    ctx.close()


# Chrome's fake devices carry no shared groupId, so the headset picker never appears. In the SHELL only (the
# frame lists through it), pair input N with output N by label, as a real headset's two halves are paired.
PAIRED = """if (location.pathname === '/' && navigator.mediaDevices) {
  const real = navigator.mediaDevices.enumerateDevices.bind(navigator.mediaDevices);
  navigator.mediaDevices.enumerateDevices = async () => (await real()).map(d => ({
    deviceId: d.deviceId, kind: d.kind, label: d.label,
    groupId: 'g:' + d.label.replace(/Input|Output/g, '').trim(), toJSON() { return this; } }));
}"""


def case_headset(browser) -> None:
    """The headset picker moves both halves, remembers both labels, and a re-salt finds both by name."""
    ctx = browser.new_context()
    ctx.add_init_script(PAIRED)
    top, frame = open_started(ctx)
    frame.wait_for_function("() => !document.getElementById('devpick').hidden", timeout=10000)
    opts = frame.evaluate("() => Array.from(document.getElementById('dev').options).map(o => o.textContent)")
    target = next((o for o in opts if o.strip().endswith("2")), None)
    if not check(bool(target), "headset: setup, the headset picker lists the paired devices", f"{opts}"):
        ctx.close()
        return
    frame.select_option("#dev", label=target)
    try:
        top.wait_for_function(f"() => ({TRACK})() === 'Fake Audio Input 2'", timeout=15000)
    except Exception:
        pass
    stored = top.evaluate("() => [localStorage.getItem('command-bridge.micLabel'), localStorage.getItem('command-bridge.sinkLabel')]")
    check(top.evaluate(TRACK) == "Fake Audio Input 2", "headset: a pick moves capture to its input",
          f"capturing on {top.evaluate(TRACK)!r}")
    check(stored[0] == "Fake Audio Input 2" and bool(stored[1]) and stored[1].endswith("2"),
          "headset: both halves remember their labels", f"{stored}")
    restart_page(top)
    check(top.evaluate(TRACK) == "Fake Audio Input 2", "headset: after a re-salt capture is back on its input",
          f"capturing on {top.evaluate(TRACK)!r}")
    check(top.evaluate(SINK_LABEL) == stored[1], "headset: after a re-salt the speaker half is found by its label",
          f"routed to {top.evaluate(SINK_LABEL)!r}")
    ctx.close()


def case_logged(session_dir: pathlib.Path, labels: list[str]) -> None:
    log = session_dir / f"{SESSION}.timing.jsonl"
    rows = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("stage") == "page_devices":
                rows.append(r)
    check(bool(rows), "logged: the server stamped page_devices", f"{len(rows)} rows in {log}")
    shown = [r for r in rows if r.get("picker_shown") is True and r.get("inputs", 0) >= 2 and r.get("labelled") is True]
    check(bool(shown), "logged: a stamp says the picker is shown, with the input count", json.dumps(rows[-1:]))
    text = "\n".join(json.dumps(r) for r in rows)
    check(not any(lab and lab in text for lab in labels), "logged: no device label in any page_devices stamp")


def main() -> int:
    iso_home = tempfile.mkdtemp(prefix="cb-micpicker-home-")
    cb_dir = pathlib.Path(tempfile.mkdtemp(prefix="cb-micpicker-"))
    env = dict(os.environ, COMMAND_BRIDGE_DIR=str(cb_dir),
               **harness_voice.env(), USERPROFILE=iso_home, HOME=iso_home, HOMEPATH=iso_home)
    server = subprocess.Popen(
        [sys.executable, f"{ROOT}/bin/command-bridge-run.py", "serve",
         "--session", SESSION, "--port", str(PORT), "--token", TOKEN],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    print(f"server pid {server.pid} on {PORT}, dir {cb_dir}")
    labels: list[str] = []
    try:
        wait_for_health(server)
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = browser_low.launch(p, args=[
                "--use-fake-device-for-media-stream",
                "--use-fake-ui-for-media-stream",
                "--autoplay-policy=no-user-gesture-required",
            ])
            labels = ["Fake Default Audio Input", "Fake Audio Input 1", "Fake Audio Input 2"]
            for case in (case_fresh, case_blind_frame, case_stale, case_speaker, case_headset):
                try:
                    case(browser)
                except Exception as exc:
                    check(False, f"{case.__name__} ran to the end", repr(exc)[:300])
            browser.close()
        case_logged(cb_dir, labels)   # a server with COMMAND_BRIDGE_DIR set keeps <session>.timing.jsonl at its top
    finally:
        stop_tree(server)
    print("RESULT:", "PASS" if not fails else f"FAIL ({len(fails)}): " + "; ".join(fails))
    return 0 if not fails else 1


if __name__ == "__main__":
    sys.exit(main())
