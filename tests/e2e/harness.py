"""The harness the baseline end-to-end suite drives: a real server, the real CLI, a fake page.

* `Bridge` starts `fake_serve.py serve` as a SUBPROCESS on a free port with `--token probe`, in a
  scratch directory that stands in for COMMAND_BRIDGE_DIR, HOME and LOCALAPPDATA, so it can never touch
  the live server on 8765 or its sessions. A subprocess, not an app in this process, because a
  graceful `stop --restart` ends the server with SIGTERM to its own pid.
* `Bridge.cli(...)` runs `python -m command_bridge ...` — the console-script entry point, as an
  agent does — and parses the JSON it prints.
* `Page` is the phone: one `/ws` socket that says `hello`, opens the channel, records every clip
  the server sends it and answers `played`, and SPEAKS by streaming PCM frames into the server's
  real audio path (segmenter -> recognizer -> wake gate -> lane routing -> turn log). The only
  thing scripted is what the recognizer hears; see `fake_serve.py`.
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from typing import Any

import aiohttp
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
LAUNCHER = os.path.join(HERE, "fake_serve.py")
TOKEN = "probe"
SESSION = "e2e"
SR = 16000


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port != 8765, "never the live server's port"
    return port


def pcm_utterance(seconds: float = 0.8) -> bytes:
    """Room tone, a loud tone the energy segmenter reads as speech, then enough room tone to close
    the turn on the silence timer. Deterministic: a fixed seed and fixed lengths."""
    rng = np.random.default_rng(7)
    lead = rng.normal(0, 0.001, int(SR * 1.2))
    t = np.arange(int(SR * seconds)) / SR
    voice = 0.3 * np.sin(2 * np.pi * 220 * t)
    tail = rng.normal(0, 0.001, int(SR * 2.0))
    audio = np.concatenate([lead, voice, tail]).astype(np.float32)
    return (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()


class Bridge:
    def __init__(self, root: str) -> None:
        self.root = root
        self.dir = os.path.join(root, "sessions")
        os.makedirs(self.dir, exist_ok=True)
        self.port = free_port()
        self.proc: subprocess.Popen | None = None
        self.background: list[Background] = []
        self.logs: list = []
        self.env = dict(os.environ)
        for k in [k for k in self.env if k.startswith("COMMAND_BRIDGE_")]:
            del self.env[k]
        self.env.update({
            "PYTHONPATH": ROOT,
            "PYTHONUTF8": "1",
            "COMMAND_BRIDGE_DIR": self.dir,
            "COMMAND_BRIDGE_ENV_FILE": os.path.join(root, "no-such.env"),
            "COMMAND_BRIDGE_WAKE_NAME": "claude",
            "COMMAND_BRIDGE_TURN_DETECT": "0",
            "COMMAND_BRIDGE_ASR_COMMIT_PAUSE_MS": "0",
            "COMMAND_BRIDGE_TTS_STREAM": "0",
            "USERPROFILE": root,
            "HOME": root,
            "LOCALAPPDATA": os.path.join(root, "localappdata"),
        })

    # ------------------------------------------------------------------ server

    def start(self) -> None:
        log = open(os.path.join(self.root, f"serve-{int(time.time() * 1000)}.log"), "w")
        self.logs.append(log)
        self.proc = subprocess.Popen(
            [sys.executable, LAUNCHER, "serve", "--session", SESSION, "--port", str(self.port),
             "--token", TOKEN],
            cwd=self.root, env=self.env, stdout=log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited {self.proc.returncode}; see {log.name}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/health", timeout=1):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("server never became healthy")

    def wait_exit(self, timeout: float = 30) -> int:
        assert self.proc is not None
        return self.proc.wait(timeout=timeout)

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)

    # ------------------------------------------------------------------ CLI

    def _argv(self, args: tuple[str, ...]) -> list[str]:
        # `--session` right after the verb: `lane --session e2e add codex` is the only order the
        # nested `lane` parser accepts, and every other verb takes it there too.
        return [sys.executable, "-m", "command_bridge", args[0], "--session", SESSION, *args[1:]]

    def cli(self, *args: str, timeout: float = 30) -> dict[str, Any]:
        out = subprocess.run(self._argv(args), cwd=self.root, env=self.env, capture_output=True,
                             text=True, encoding="utf-8", timeout=timeout)
        return _parse(out.stdout, out.stderr, out.returncode)

    def cli_bg(self, *args: str) -> Background:
        bg = Background(subprocess.Popen(
            self._argv(args), cwd=self.root, env=self.env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8"))
        self.background.append(bg)
        return bg

    def wait_watching(self, *lanes: str, timeout: float = 15) -> None:
        """Block until the server reports an open `watch` on every one of `lanes`."""
        deadline = time.monotonic() + timeout
        seen: list = []
        while time.monotonic() < deadline:
            seen = self.cli("lane", "list").get("watching_lanes") or []
            if all(lane in seen for lane in lanes):
                return
            time.sleep(0.1)
        raise AssertionError(f"watches never opened on {lanes}; watching_lanes={seen}")

    def close(self) -> None:
        for bg in self.background:
            bg.kill()
        self.kill()
        for log in self.logs:
            log.close()

    def script(self, *lines: str) -> None:
        """What the recognizer will 'hear' for the next utterance(s)."""
        with open(os.path.join(self.dir, "asr-script.txt"), "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(line + "\n")

    def turn_count(self) -> int:
        path = os.path.join(self.dir, f"{SESSION}.jsonl")
        if not os.path.exists(path):
            return 0
        with open(path, encoding="utf-8") as fh:
            return sum(1 for line in fh if line.strip())


def _parse(stdout: str, stderr: str, rc: int) -> dict[str, Any]:
    text = (stdout or "").strip() or (stderr or "").strip()
    data: Any
    try:
        data = json.loads(text) if text else {}
    except json.JSONDecodeError:
        data = {"_raw": text}
    if not isinstance(data, dict):
        data = {"_value": data}
    data["_rc"] = rc
    return data


class Background:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc

    def done(self) -> bool:
        return self.proc.poll() is not None

    def result(self, timeout: float = 30) -> dict[str, Any]:
        out, err = self.proc.communicate(timeout=timeout)
        return _parse(out, err, self.proc.returncode)

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate(timeout=10)


class Page:
    """The phone page, reduced to its socket."""

    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge
        self.messages: list[dict[str, Any]] = []
        self.clips: list[dict[str, Any]] = []      # audio headers, in arrival order
        self._lock = threading.Lock()
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self._ws: Any = None
        self._session: aiohttp.ClientSession | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(15):
            raise RuntimeError("page never connected")

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._main())

    async def _main(self) -> None:
        self._session = aiohttp.ClientSession()
        url = f"http://127.0.0.1:{self.bridge.port}/ws?token={TOKEN}"
        self._ws = await self._session.ws_connect(url)
        await self._ws.send_json({"type": "hello", "sample_rate": SR})
        await self._ws.send_json({"type": "channel", "value": True})
        await self._ws.send_json({"type": "capturing", "value": True})
        self._ready.set()
        async for msg in self._ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                data = json.loads(msg.data)
                with self._lock:
                    self.messages.append(data)
                    if data.get("type") == "audio_header":
                        self.clips.append(data)
                if data.get("type") == "audio_header" and data.get("id"):
                    await self._ws.send_json({"type": "played", "id": data["id"]})
            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                break
        await self._session.close()

    def _call(self, coro, timeout: float = 30):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    def speak(self, text: str, timeout: float = 15) -> dict[str, Any]:
        """Say `text` into the microphone and return the turn the server logged for it."""
        before = self.bridge.turn_count()
        self.bridge.script(text)
        pcm = pcm_utterance()

        async def send() -> None:
            step = SR // 10 * 2              # 100 ms of 16-bit frames
            for i in range(0, len(pcm), step):
                await self._ws.send_bytes(pcm[i:i + step])

        self._call(send())
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.bridge.turn_count() > before:
                path = os.path.join(self.bridge.dir, f"{SESSION}.jsonl")
                with open(path, encoding="utf-8") as fh:
                    return json.loads([ln for ln in fh if ln.strip()][-1])
            time.sleep(0.05)
        raise AssertionError(f"no turn was logged for {text!r}")

    def orb(self, on: bool) -> None:
        """Turn the orb on or off, as his tap on the power button does: the page's `channel` message."""
        self._call(self._ws.send_json({"type": "channel", "value": on}))

    def clip_texts(self) -> list[str]:
        with self._lock:
            return [c.get("text", "") for c in self.clips]

    def wait_clip(self, text: str, timeout: float = 15) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(text in t for t in self.clip_texts()):
                return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        # A socket the server already closed (a restart) has ended the loop thread; there is
        # nothing left to close, and scheduling onto a stopped loop would only time out.
        if self._thread.is_alive() and self._ws is not None:
            try:
                self._call(self._ws.close(), timeout=5)
            except Exception:
                pass
        self._thread.join(timeout=5)
