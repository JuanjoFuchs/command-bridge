"""The tailscale drop, reproduced: an isolated server behind a TCP proxy that can kill a path without closing it.

After a tailscale drop his app sat at "disconnected", clips went to sockets whose path had died, an unheard clip held
every reply behind it, and one typed line became six turns. A real dropped path sends no FIN: the socket stays open
on both ends and nothing arrives. The proxy does exactly that to the connections it already carries (`kill`), or only
to what the server sends (`deafen`, the case where his line arrived and its answer was lost), while every NEW
connection goes through, as after his phone found a new path.

    <python> scripts/reconnect_rig.py [--port 8811] [--proxy 8812] [--only R1,R2,...] [--no-page]

ISOLATED: its own COMMAND_BRIDGE_DIR, the server on --port (never 8765), token `probe`, the system voice, and it stops
the server it started. R4 drives headless Chromium (through scripts/browser_low) through the proxy; --no-page skips it.

  R1  a page back on a new socket replaces its own dead one, and a second tab stays; a clip goes to the live socket only
  R2  a clip sent into a dead path, then a reconnect: it goes again (fresh) and the reply held behind it follows,
      with him muted; the say that waited named the clip it waited behind (R3)
  R4  the page itself, its mic on at silence, its path killed: connected again within RECONNECT_WITHIN_S, no click
  R5  a typed line whose answer was lost, sent again on the new socket with the same ref: one turn
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import harness_voice

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN = os.path.join(ROOT, "bin", "command-bridge-run.py")
RECONNECT_WITHIN_S = 40.0
"""The page calls a socket dead after two visible pings in a row with nothing back (pings every 10 s: 20 to 30 s from
the drop, by where the drop falls between ticks), then the backoff's first retry (0.5 s): 30.5 s at worst, so 40 s is
the bound with room for a loaded machine."""
OLD_AGE_GAP_S = 5.0
"""R1 waits this long between opening tab-1's first socket and killing its path, so that socket's age is at least this
much over the new one's and R1's age bound (the new one's age plus 1 s) can tell the two apart."""
fails: list[str] = []


def check(ok: bool, label: str, detail: object = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"   {detail}" if detail != "" else ""), flush=True)
    if not ok:
        fails.append(label)


class Proxy:
    """127.0.0.1:<listen> -> 127.0.0.1:<target>. `kill()` stops every carried connection both ways, `deafen()` only
    the server-to-client way; neither closes anything. New connections pass."""

    def __init__(self, listen: int, target: int) -> None:
        self.listen, self.target = listen, target
        self.conns: list[dict] = []
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", self.listen)

    async def _accept(self, cr: asyncio.StreamReader, cw: asyncio.StreamWriter) -> None:
        sr, sw = await asyncio.open_connection("127.0.0.1", self.target)
        conn = {"up": True, "down": True, "writers": (cw, sw)}
        self.conns.append(conn)

        async def pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter, way: str) -> None:
            try:
                while True:
                    data = await r.read(65536)
                    if not data:
                        break
                    if conn[way]:
                        w.write(data)
                        await w.drain()
                    # else: dropped on the floor, like a dead path; nothing closes
            except (ConnectionError, OSError):
                pass
            if conn["up"] and conn["down"]:
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.gather(pipe(cr, sw, "up"), pipe(sr, cw, "down"))

    def kill(self) -> None:
        for c in self.conns:
            c["up"] = c["down"] = False

    def deafen(self) -> None:
        for c in self.conns:
            c["down"] = False

    async def stop(self) -> None:
        if self.server:
            self.server.close()
        for c in self.conns:
            for w in c["writers"]:
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass


class Rig:
    """The isolated server. `start()` runs inside the caller's try and `stop()` in its finally, so a server that never
    answers is killed, not left on the port; `stop()` also removes the temp dir (made where TMP points)."""

    def __init__(self, port: int, run: str = RUN, up_s: float = 120.0) -> None:
        self.port, self.base, self.run, self.up_s = port, f"http://127.0.0.1:{port}", run, up_s
        self.dir = tempfile.mkdtemp(prefix="cb-reconnect-")
        # COMMAND_BRIDGE_ENV_FILE is THE settings file: pointed at one that does not exist, no settings are read at all
        self.env = dict(os.environ, COMMAND_BRIDGE_DIR=self.dir, **harness_voice.env(),
                        COMMAND_BRIDGE_ENV_FILE=os.path.join(self.dir, "no-such.env"))
        self.server: subprocess.Popen | None = None

    def start(self) -> None:
        self.server = subprocess.Popen([sys.executable, self.run, "serve", "--port", str(self.port), "--token", "probe"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=self.env)
        deadline = time.time() + self.up_s
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base}/status?token=probe", timeout=3):
                    return
            except OSError:
                time.sleep(0.3)
        raise SystemExit("server did not come up")

    def cli(self, *a: str) -> dict:
        out = subprocess.run([sys.executable, RUN, *a], capture_output=True, text=True, env=self.env, timeout=180)
        try:
            return json.loads(out.stdout)
        except ValueError:
            return {"raw": out.stdout[-400:], "err": out.stderr[-400:], "rc": out.returncode}

    def stamps(self, stage: str) -> list[dict]:
        path = os.path.join(self.dir, "main.timing.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [r for r in (json.loads(x) for x in fh if x.strip()) if r.get("stage") == stage]

    def turns(self) -> list[dict]:
        path = os.path.join(self.dir, "main.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as fh:
            return [json.loads(x) for x in fh if x.strip()]

    def stop(self) -> None:
        if self.server is not None and self.server.poll() is None:
            try:
                self.cli("stop")
            except Exception:  # noqa: BLE001 — a server that never came up cannot be asked
                pass
            if self.server.poll() is None:
                self.server.kill()
            self.server.wait(timeout=30)
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)


def port_free(port: int) -> bool:
    """Nobody holds it. An exclusive bind: on Windows a plain bind can share a port another listener holds."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            s.setsockopt(socket.SOL_SOCKET, excl, 1)
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


class App:
    """A scripted app socket through the proxy: says hello with its instance, receipts every clip it gets unless told
    not to, and keeps every message."""

    def __init__(self, proxy_port: int, instance: str, receipts: bool = True) -> None:
        self.url = f"ws://127.0.0.1:{proxy_port}/ws?token=probe"
        self.instance, self.receipts = instance, receipts
        self.got: list[dict] = []
        self.session = self.ws = self.task = None

    async def open(self) -> App:
        import aiohttp
        self.session = aiohttp.ClientSession()
        self.ws = await self.session.ws_connect(self.url, heartbeat=None, autoping=False)
        await self.ws.send_json({"type": "hello", "sample_rate": 16000, "streams": False, "in_app": True,
                                 "instance": self.instance})
        # The conversation open, as his app's is: the server starts with the channel closed and sends a clip only
        # while it is open, so without this every say waited in `undelivered` and R1 and R2 never saw a clip.
        await self.ws.send_json({"type": "channel", "value": True})
        self.task = asyncio.create_task(self._read())
        return self

    async def _read(self) -> None:
        import aiohttp
        async for m in self.ws:
            if m.type == aiohttp.WSMsgType.TEXT:
                msg = json.loads(m.data)
                self.got.append(msg)
                if msg.get("type") == "audio_header" and self.receipts and msg.get("id"):
                    await self.ws.send_json({"type": "played", "id": msg["id"]})

    def of(self, kind: str) -> list[dict]:
        return [m for m in self.got if m.get("type") == kind]

    def clips(self) -> list[dict]:
        """The reply clips it got. A cue (a raised hand, speaking) is an audio_header too, marked `cue`: not a reply."""
        return [m for m in self.of("audio_header") if not m.get("cue")]

    async def send(self, obj: dict) -> None:
        await self.ws.send_json(obj)

    async def close(self) -> None:
        try:
            if self.task:
                self.task.cancel()
            if self.ws:
                await self.ws.close()
            if self.session:
                await self.session.close()
        except Exception:  # noqa: BLE001
            pass


R_TIMEOUT_S = {"R1": 150.0, "R2": 360.0, "R5": 90.0, "R4": 150.0}
"""Each scenario's hard bound: its own waits plus room (R2 waits up to 60 + 120 + 90 s on purpose). Past it the
scenario fails naming the step it was on, its server is killed, and the next one runs on a fresh server."""
NOW = {"step": ""}


def at(step: str) -> None:
    """The step a scenario is on, printed as it starts, so a hang names itself."""
    NOW["step"] = step
    print(f"    .. {step}", flush=True)


async def acli(rig: Rig, *a: str) -> dict:
    """The CLI off the event loop. A `say` waits for its clip to be taken, and the clip reaches the scripted app only
    through the proxy, which this same loop pumps: called on the loop, the say held the proxy still until its own
    timeout."""
    return await asyncio.to_thread(rig.cli, *a)


async def wait_for(pred, timeout: float, step: float = 0.2) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        await asyncio.sleep(step)
    return bool(pred())


async def r1(rig: Rig, proxy: Proxy) -> None:
    at("R1 open tab-1 and tab-2")
    old = await App(proxy.listen, "tab-1").open()
    other = await App(proxy.listen, "tab-2").open()
    await asyncio.sleep(OLD_AGE_GAP_S)                   # so the dead socket is clearly older than the new one
    at("R1 kill both paths, open tab-1 again")
    proxy.kill()                                         # both paths die, nothing closes
    new_opened = time.time()
    new = await App(proxy.listen, "tab-1").open()
    await asyncio.sleep(1)
    check(any(s.get("instance") == "tab-1" for s in rig.stamps("client_replaced")), "R1 the dead socket of tab-1 is replaced")
    check(not any(s.get("instance") == "tab-2" for s in rig.stamps("client_replaced")), "R1 tab-2 is not replaced")
    before = len(rig.stamps("clip_sent"))
    at("R1 say, wait for clip_sent")
    said = await acli(rig, "say", "--lane", "magnus", "--now", "one clip after the reconnect")
    ok = await wait_for(lambda: len(rig.stamps("clip_sent")) > before, 60)
    sent = rig.stamps("clip_sent")[-1] if ok else {}
    ages = [t.get("since_connect_s", 0) for t in sent.get("to", [])]
    check(ok and len(new.clips()) == 1, "R1 the clip reached the live socket", {"ages": ages, "say": said})
    # ONLY tab-1's live socket: exactly one entry of instance tab-1 in `to`, and it is the young one (the dead one was
    # opened before the kill). tab-2's dead socket may still be listed: it is another page, never replaced by tab-1.
    tab1 = [t for t in sent.get("to", []) if t.get("instance") == "tab-1"]
    young = time.time() - new_opened + 1                 # the dead one is at least OLD_AGE_GAP_S older than this
    check(len(tab1) == 1 and (tab1[0].get("since_connect_s") or 0) <= young,
          "R1 the clip never went to tab-1's dead socket", {"to": sent.get("to"), "young_s": round(young, 1)})
    for a in (old, other, new):
        await a.close()


async def r2(rig: Rig, proxy: Proxy) -> None:
    at("R2 open tab-9 (no receipts), say, then mute")
    app = await App(proxy.listen, "tab-9", receipts=False).open()   # it gets the clip and never says it played
    await asyncio.sleep(1)
    # Said while unmuted, so it goes out into the path that is about to die; he mutes after. A muted session holds a
    # NEW clip, so muting first meant nothing ever went into the dead path.
    said = await acli(rig, "say", "--lane", "magnus", "--now", "the reply that goes into a dead path")
    await wait_for(lambda: bool(app.clips()), 60)
    first_id = (app.clips() or [{}])[0].get("id")
    await acli(rig, "mute", "--lane", "magnus")
    at("R2 kill the path, wait for clip_unheard (up to 120 s)")
    proxy.kill()
    unheard = await wait_for(lambda: any(s.get("id") == first_id for s in rig.stamps("clip_unheard")), 120, 1.0)
    check(unheard, "R2 the clip is marked unheard", {"first": first_id, "say": said})
    at("R3 say behind the unheard clip")
    # A blocking say, not --now: --now is fire-and-forget and returns no id and no held_behind, which R3 reads.
    second = await acli(rig, "say", "--lane", "magnus", "the reply said after it")
    hb = second.get("held_behind") or {}
    check(hb.get("id") == first_id and hb.get("unheard") is True and hb.get("depth") == 2,
          "R3 the say names the unheard clip it waits behind", hb)
    at("R2 reconnect tab-9, wait for both clips")
    back_opened = time.time()
    back = await App(proxy.listen, "tab-9").open()
    await wait_for(lambda: len(back.clips()) >= 2, 90)
    ids = [m.get("id") for m in back.clips()]
    check(ids == [first_id, second.get("id")], "R2 after the reconnect: the unheard clip again, then the one behind it, "
          "in order, with him muted", {"got": ids, "want": [first_id, second.get("id")]})
    # The re-send goes to every live page, in no set order (another tab still connected may be listed first): so the
    # check is the set, as R1's is. Exactly one tab-9 entry, and it is the reconnected socket, not the dead one.
    resent = [s for s in rig.stamps("clip_sent") if s.get("id") == first_id]
    nine = [t for t in (resent[-1].get("to") or []) if t.get("instance") == "tab-9"] if resent else []
    young = time.time() - back_opened + 1                # the dead tab-9 socket was opened before this
    check(len(resent) == 2 and len(nine) == 1 and (nine[0].get("since_connect_s") or 0) <= young,
          "R2 the first is a re-send of the same clip to the new socket, never the dead one",
          {"resent": resent, "young_s": round(young, 1)})
    await acli(rig, "unmute", "--lane", "magnus")
    for a in (app, back):
        await a.close()


async def r5(rig: Rig, proxy: Proxy) -> None:
    at("R5 open tab-5, deafen, type")
    app = await App(proxy.listen, "tab-5").open()
    await asyncio.sleep(1)
    proxy.deafen()                                       # his line goes up; its answer is lost on the way down
    n0 = len(rig.turns())
    await app.send({"type": "typed", "text": "I am on the phone and away", "ref": "1", "sent_at": int(time.time() * 1000)})
    await asyncio.sleep(2)
    at("R5 reconnect, send again, wait for the ack")
    back = await App(proxy.listen, "tab-5").open()
    await back.send({"type": "typed", "text": "I am on the phone and away", "ref": "1", "sent_at": int(time.time() * 1000)})
    acked = await wait_for(lambda: bool(back.of("typed_ack")), 10)
    typed = [t for t in rig.turns()[n0:] if t.get("source") == "typed"]
    check(acked and len(typed) == 1 and back.of("typed_ack")[0].get("duplicate") is True,
          "R5 the same send on the new socket is one turn", {"turns": len(typed), "ack": back.of("typed_ack")[:1]})
    for a in (app, back):
        await a.close()


def r4(rig: Rig, proxy: Proxy, loop: asyncio.AbstractEventLoop) -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import browser_low
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        # WITH A LIVE MIC AT SILENCE: the orb on streams frames the whole time, and a page that counted every frame as
        # "he may be mid-sentence" never called the dead socket dead. Chrome's fake device BEEPS (peak 0.35 measured
        # here), which is speech-level, so it is fed a file of true silence instead.
        import wave
        quiet = os.path.join(rig.dir, "silence.wav")
        with wave.open(quiet, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\0\0" * 48000 * 2)
        b = browser_low.launch(p, args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                                        f"--use-file-for-fake-audio-capture={quiet}"])
        try:
            ctx = b.new_context()
            ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', { get: () => false });")
            pg = ctx.new_page()
            pg.goto(f"http://127.0.0.1:{proxy.listen}/?token=probe", wait_until="load")
            up = pg.wait_for_function("() => window.cbShell && window.cbShell.diag && window.cbShell.diag.connected",
                                      timeout=60000)
            check(bool(up), "R4 the page connects through the proxy")
            pg.wait_for_timeout(1500)
            ui = next(f for f in pg.frames if "/ui" in f.url)
            ui.evaluate("() => (document.getElementById('power') || document.getElementById('orb')).click()")
            sent0 = pg.evaluate("() => window.cbShell.diag.framesSent || 0")
            pg.wait_for_timeout(3000)
            mic = pg.evaluate("() => ({ frames: window.cbShell.diag.framesSent || 0, peak: window.cbShell.diag.peakRms })")
            check(mic["frames"] - sent0 > 10 and (mic["peak"] or 0) < 0.015,
                  "R4 the mic is live and silent before the drop", {"frames": mic["frames"] - sent0, "peak": mic["peak"]})
            at("R4 kill the page's path, wait for it to reconnect by itself")
            before = pg.evaluate("() => window.cbShell.diag.reconnects || 0")
            loop.call_soon_threadsafe(proxy.kill)
            t0 = time.time()
            try:
                pg.wait_for_function(f"() => (window.cbShell.diag.reconnects || 0) > {before} && "
                                     "window.cbShell.diag.connected", timeout=int(RECONNECT_WITHIN_S * 1000))
                took = round(time.time() - t0, 1)
                check(True, f"R4 the page reconnected by itself in {took} s (bound {RECONNECT_WITHIN_S} s)")
            except Exception as exc:  # noqa: BLE001
                check(False, "R4 the page reconnected by itself", str(exc)[:200])
        finally:
            b.close()


async def main_async(a: argparse.Namespace) -> int:
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    rig = Rig(a.port)
    proxy = Proxy(a.proxy, a.port)

    async def fresh() -> None:
        """A new server and proxy after a scenario that timed out: its server is killed, the next starts clean."""
        nonlocal rig, proxy
        await proxy.stop()
        rig.stop()
        rig, proxy = Rig(a.port), Proxy(a.proxy, a.port)
        rig.start()
        await proxy.start()
        await acli(rig, "lane", "add", "magnus")
        await acli(rig, "switch", "magnus")   # magnus LIVE: a say on a lane he is not on is held, never sent

    loop = asyncio.get_running_loop()
    runs: list = [(n, f) for n, f in (("R1", r1), ("R2", r2), ("R5", r5))
            if not only or n in only or (n == "R2" and "R3" in only)]
    if not a.no_page and (not only or "R4" in only):
        runs.append(("R4", None))
    try:
        rig.start()
        await proxy.start()
        await acli(rig, "lane", "add", "magnus")
        await acli(rig, "switch", "magnus")   # magnus LIVE: a say on a lane he is not on is held, never sent
        for name, fn in runs:
            t0 = time.time()
            print(f"START {name}", flush=True)
            NOW["step"] = "start"
            try:
                job = fn(rig, proxy) if fn else loop.run_in_executor(None, r4, rig, proxy, loop)
                await asyncio.wait_for(job, R_TIMEOUT_S[name])
                proxy.conns.clear()
            except asyncio.TimeoutError:
                check(False, f"{name} timed out after {R_TIMEOUT_S[name]:g} s", {"waiting_on": NOW["step"]})
                await fresh()
            print(f"END   {name} {time.time() - t0:.1f} s", flush=True)
    finally:
        await proxy.stop()
        rig.stop()
    print(json.dumps({"ok": not fails, "fails": fails, "dir": rig.dir}))
    return 1 if fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8811)
    ap.add_argument("--proxy", type=int, default=8812)
    ap.add_argument("--only", default="")
    ap.add_argument("--no-page", action="store_true")
    a = ap.parse_args()
    if a.port == 8765 or a.proxy == 8765:
        raise SystemExit("never the live server's port")
    for port in (a.port, a.proxy):                       # both free before anything starts: never drive another server
        if not port_free(port):
            raise SystemExit(f"port {port} is in use: pick free ones in 8810-8819")
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    sys.exit(main())
