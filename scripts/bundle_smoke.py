"""Start a built Command Bridge and fetch its page, as someone who unzipped the bundle would: exit 0 when it all answers.

    python scripts/bundle_smoke.py [--limit 120] [--speak kokoro --models DIR] -- dist/command-bridge/command-bridge.exe

Why: a bundle that built, and whose `describe` and `doctor` answer, can still hold none of the files Command Bridge opens
itself (the page, the libraries it draws with), and then `serve` fails or shows an error page. release.yml runs this on the
bundle before anything is published.

It runs `serve` on a free port of this machine, from an empty folder and with no settings, models or voice of this
machine's, so what answers is the bundle and nothing beside it. The server must come up within --limit seconds, then give
the page (`/`), the interface inside it (`/ui`), and every script in this checkout's command_bridge/web/vendor, byte for
byte. Anything else prints what went wrong and the server's own output, exit 1. The server is stopped either way.

`--speak` (once per voice: kokoro, piper) starts it again with that voice and has it say a line. A voice package opens
files of its own that a bundle can lack: one missing stops `serve` or the first `say`, and nothing before that shows it.
The program itself downloads the voice's model into --models, where a second run finds it.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "command_bridge" / "web"
PAGES = {"/": b'id="ui"', "/ui": b'id="typebox"'}
"""What each page must hold: the frame the shell loads the interface in, and the interface's typing box."""


def get(url: str, timeout: float = 20) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


VOICES = {"kokoro": "kokoro", "piper": "voice"}
"""Each voice `--speak` tries, and what `download` calls its model."""


def environment(home: str, voice: str = "none", models: str | None = None) -> dict[str, str]:
    """This machine's environment without a Command Bridge setting in it, its own state in `home`, and no agents program."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("COMMAND_BRIDGE_")}
    return {**env, "COMMAND_BRIDGE_HOME": home, "COMMAND_BRIDGE_DIR": os.path.join(home, "sessions"),
            "COMMAND_BRIDGE_ENV_FILE": os.path.join(home, "settings.env"),
            "COMMAND_BRIDGE_TTS": voice, "COMMAND_BRIDGE_AGENTS_CMD": "tni-agents-never-started-by-a-smoke-test",
            **({"COMMAND_BRIDGE_MODELS_DIR": os.path.abspath(models)} if models else {})}


def wrong(url: str, server: subprocess.Popen, limit: float, web: Path) -> str | None:
    """What is wrong with the server at `url`, or None."""
    end = time.monotonic() + limit
    while True:
        if server.poll() is not None:
            return f"serve stopped by itself, exit {server.returncode}"
        try:
            get(f"{url}/health", timeout=5)
            break
        except OSError:
            if time.monotonic() > end:
                return f"serve did not answer within {limit:g} s"
            time.sleep(0.5)
    scripts = {f"/vendor/{p.relative_to(web / 'vendor').as_posix()}": p.read_bytes() for p in sorted((web / "vendor").rglob("*.js"))}
    if not scripts:
        return f"no script under {web / 'vendor'} to ask for"
    for path in (*PAGES, *scripts):
        try:
            got = get(url + path)
        except OSError as e:
            return f"{path}: {e}"
        if path in PAGES and PAGES[path] not in got:
            return f"{path} does not hold {PAGES[path].decode()}"
        if path in scripts and got != scripts[path]:
            return f"{path} is not the script in {web}"
    print(f"ok: {', '.join(PAGES)} and {len(scripts)} scripts")
    return None


def ask(program: list[str], words: list[str], env: dict[str, str], limit: float) -> tuple[dict, str | None]:
    """What the program's own command `words` answers, and what is wrong with the answer, or None."""
    try:
        done = subprocess.run([*program, *words], env=env, cwd=env["COMMAND_BRIDGE_HOME"], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=limit)
    except subprocess.TimeoutExpired:
        return {}, f"`{words[0]}` did not end within {limit:g} s"
    lines = [line for line in done.stdout.splitlines() if line.startswith("{")]
    try:
        answer = json.loads(lines[-1])
    except (IndexError, ValueError):
        return {}, f"`{words[0]}` gave no answer, exit {done.returncode}: {(done.stdout + done.stderr)[-600:]}"
    return answer, f"`{words[0]}`: {answer['error']}" if answer.get("error") else None


def mute(program: list[str], env: dict[str, str], voice: str) -> str | None:
    """What keeps the server's `voice` from saying a line, or None. (No page is open, so the line is made and then held.)"""
    answer, problem = ask(program, ["say", "--session", "smoke", "--lane", "assistant", "Hello. The voice works."], env, 120)
    if problem or not answer.get("spoke"):
        return f"{voice}: {problem or f'`say` answered {answer}'}"
    print(f"ok: {voice} speaks")
    return None


def smoke(command: list[str], limit: float, web: Path = WEB, voice: str = "none", models: str | None = None) -> int:
    program = [os.path.abspath(shutil.which(command[0]) or command[0]), *command[1:]]
    home = tempfile.mkdtemp(prefix="cb-smoke-")
    env = environment(home, voice, models)
    if voice != "none":
        _, problem = ask(program, ["download", VOICES[voice]], env, 900)
        if problem:
            print(f"FAILED: {voice}: {problem}")
            shutil.rmtree(home, ignore_errors=True)
            return 1
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = os.path.join(home, "serve.log")
    with open(log, "wb") as out:
        server = subprocess.Popen([*program, "serve", "--session", "smoke", "--port", str(port), "--token", "smoke"],
                                  cwd=home, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        try:
            problem = wrong(f"http://127.0.0.1:{port}", server, limit, web)
            if not problem and voice != "none":
                problem = mute(program, env, voice)
        finally:
            server.terminate()
            try:
                server.wait(15)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(15)
    if problem:
        print(f"FAILED: {problem}\n--- what serve printed ---")
        print(Path(log).read_text(encoding="utf-8", errors="replace")[-6000:])
    shutil.rmtree(home, ignore_errors=True)
    return 1 if problem else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--limit", type=float, default=120, help="seconds the server has to come up (default 120)")
    ap.add_argument("--speak", action="append", default=[], choices=sorted(VOICES), help="also say a line with this voice")
    ap.add_argument("--models", help="where the voices' models are, or go (default: a folder of its own, thrown away)")
    ap.add_argument("command", nargs="+", help="the built program, after --")
    a = ap.parse_args(argv)
    return max([smoke(a.command, a.limit), *(smoke(a.command, a.limit, voice=v, models=a.models) for v in a.speak)])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
