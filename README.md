# command-bridge

[![CI](https://img.shields.io/github/actions/workflow/status/JuanjoFuchs/command-bridge/ci.yml?branch=main&label=CI)](https://github.com/JuanjoFuchs/command-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/actions/workflow/status/JuanjoFuchs/command-bridge/release.yml?label=Release)](https://github.com/JuanjoFuchs/command-bridge/actions/workflows/release.yml)
[![PyPI](https://img.shields.io/pypi/v/command-bridge)](https://pypi.org/project/command-bridge/)
[![Python](https://img.shields.io/pypi/pyversions/command-bridge)](https://pypi.org/project/command-bridge/)
[![GitHub Release](https://img.shields.io/github/v/release/JuanjoFuchs/command-bridge)](https://github.com/JuanjoFuchs/command-bridge/releases)
[![PyPI downloads](https://img.shields.io/pepy/dt/command-bridge?label=pypi%20downloads)](https://pepy.tech/project/command-bridge)
[![GitHub downloads](https://img.shields.io/github/downloads/JuanjoFuchs/command-bridge/total?label=github%20downloads)](https://github.com/JuanjoFuchs/command-bridge/releases)
[![License](https://img.shields.io/github/license/JuanjoFuchs/command-bridge)](LICENSE)

**Website: [command-bridge.juanjofuchs.com](https://command-bridge.juanjofuchs.com)** shows what it does and how it came about.

Or tell your agent to install it:

```text
Read https://command-bridge.juanjofuchs.com/install.md and follow it to install and start Command Bridge for me.
```

**Talk to your coding agent from your phone.** One command opens a page any phone browser can
load — or pair the optional Android app — and carries audio both ways.

I wanted my own Jarvis: to drive my coding agents by voice while out of the house, without handing
my screen or my speech to a third party. So the premise is deliberately small — **a local CLI, so
if your agent can run bash, it can talk to you.** No server to host, no account, no API key.

Speech recognition and speech synthesis both run on your own machine, and the CLI is **fully
self-describing**: your agent installs it and immediately knows how to drive it, without an MCP
server or a doc you have to keep in sync. One caveat, and it is a browser rule rather than a
choice: to use this from outside your own network you will want Tailscale or ngrok, because a
phone will not give a web page a microphone over plain http.

## Watch it work

https://github.com/user-attachments/assets/3da24122-e4d5-4661-9d06-1386f7a8bdcc

Talking to a team of Claude Code agents by voice: ask for the roster, bring agents up, see the board
of what each one is on, and watch one explain a blog post with a diagram it points at box by box.

## Quick start

One command installs it straight from this repo, with every engine and no account (or
[from PyPI](#install), if you already use pipx or uv):

```bash
curl -fsSL https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/install.sh | bash
```

On Windows, in PowerShell:

```powershell
irm https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/install.ps1 | iex
```

It finds Python, clones the repo into `~/command-bridge`, builds a private virtualenv beside it,
and installs command-bridge with its neural engines — nothing touches your system Python. Put
`<repo>/bin` on your PATH and `command-bridge` works from anywhere. Then paste this to your coding
agent:

> Run `command-bridge describe` and follow it end to end: install anything missing, start command-bridge
> under your own name, give me the URL to open on my phone, and then stay in `watch` so you can
> hear me.

That is the whole handoff. Your agent downloads the models, starts the server and hands you back a
URL. Open it on your phone, tap once, and say *"hey Claude, can you hear me?"*

Needs **Python 3.10+ on PATH**. The installer builds a private environment inside the checkout and
touches nothing else on your machine — removing that one directory removes all of it.

**Windows and Linux are supported.** macOS is not tested or supported yet; contributions to add it
are welcome.

**The one thing your agent cannot do for you:** a phone needs HTTPS to reach a microphone at all,
so a plain LAN address gives *no microphone* rather than a broken one. Front the port with a
tunnel — `ngrok http 8765` is the smallest, and `command-bridge status` detects it — and use the
https address it prints. Your agent will tell you when this applies, and `status.phone.exposure`
tells you what it costs.

Everything runs on your machine. **No GPU needed. No account. No speech API.**

Would rather drive it yourself? [Use it](#use-it) is the manual path.

## Why one line is enough

Point the agent at `describe` before anything else — the line above does exactly that:

```bash
command-bridge describe     # the whole contract, as JSON
```

That one call is the entire onboarding — no MCP server, no daemon, no separate documentation to
keep in sync. It returns the loop to run, the turn schema, every command and argument, the exit
codes, and the two rules an agent gets wrong first: **`watch` blocks**, so an agent not sitting in
it has left you talking to nobody; and **one thought arrives as several turns**, so answering the
first one answers the wrong question. Every command also returns a `next` field telling the agent
what to do at the moment it applies, rather than in a document it read once.

`describe` is generated from the same source as the behaviour, so it cannot drift from the tool
the way a README can. When something is wrong, `command-bridge doctor` says what and hands back the
command that fixes it — read its `degraded` list even when `ok` is true, because a machine can
have a neural voice and a fast recognizer sitting on disk while this process uses neither.

That claim gets tested the only way it can be: hand an agent a fresh install, nothing but
`command-bridge describe`, and ask it to reach the best configuration the machine allows. Several
releases have come out of watching where those runs got stuck.

The wedge is borrowed from [agent-mail][am].

[am]: https://github.com/JuanjoFuchs/agent-mail-cli

## What this is

The tool holds no model and makes no decisions. It turns your speech into lines in a log and text
into speech; the agent that started it does the thinking. That is why it works with **any** agent
— Claude Code, Codex and Grok have each driven it unchanged.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/docs/architecture-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/docs/architecture-light.svg">
  <img alt="One spoken turn. You speak into a phone browser; command-bridge runs a wake gate and speech recognition and writes a line to a log; your agent reads that line with watch --since, reasons, and calls say; command-bridge synthesizes the reply and you hear it. Everything runs on your machine." src="https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/docs/architecture-light.svg">
</picture>

The cursor is what makes the split safe. `watch --since <cursor>` blocks until a turn lands and
returns everything after the cursor, so nothing you said is dropped while the agent spends thirty
seconds thinking about the last thing.

## Install

Three ways in, and they all install the same tool: from PyPI, with the install script straight from
this repository, or — on Windows without Python — as a zip from GitHub Releases.

### From PyPI

```bash
pipx install "command-bridge[all]"
# or
uv tool install "command-bridge[all]"
```

`[all]` brings the runtime for every engine — Parakeet, Piper, Kokoro, the voiceprint and turn
detection — and `command-bridge setup` then fetches the models. A bare `pipx install command-bridge`
is the small floor, whisper and the system voice, and `command-bridge doctor` names the extra to add
when you want more. Either tool puts `command-bridge` on your PATH in its own isolated environment.

### One line, from this repository

```bash
curl -fsSL https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/install.sh | bash   # Linux
```

```powershell
irm https://raw.githubusercontent.com/JuanjoFuchs/command-bridge/main/install.ps1 | iex          # Windows
```

The installer finds Python 3.10+, clones the repo (into `~/command-bridge`, or wherever `CB_DIR`
points), builds a private virtualenv beside it, and installs the package with every engine. It runs
the same whether piped or from a checkout (`./install.sh` / `.\install.ps1`), and reruns cleanly to
update. Nothing touches your system Python, and deleting the checkout removes all of it.

### Windows, without Python

Each [release](https://github.com/JuanjoFuchs/command-bridge/releases) carries
`command-bridge-<version>-windows-x64.zip`: the whole tool with every engine, frozen, no Python
needed. Unzip it anywhere and put that folder on your PATH. It is unsigned PyInstaller output, so
Windows Defender may flag it on first run.

### By hand

```bash
git clone https://github.com/JuanjoFuchs/command-bridge.git
cd command-bridge
python -m venv venv
venv/bin/python -m pip install -e ".[all]"      # venv/Scripts/python.exe on Windows
export PATH="$PWD/bin:$PATH"                     # then `command-bridge` works from anywhere
```

### Better voice and better recognition

The one-line install already includes every engine. `command-bridge setup` then downloads all of
the models in one command — or fetch them individually:

```bash
command-bridge download asr          # Parakeet — 8x faster than whisper, more accurate
command-bridge download voice        # a neural voice instead of the robotic one
command-bridge download voiceprint   # learns your voice, so the wake phrase becomes optional
command-bridge download turn         # ends your turn when you SOUND finished, not on a timer
command-bridge download --list       # what is available, what you already have
```

Two independent things are involved and having one does not get you the other: the **extras**
supply the engines, the **downloads** supply the models. `command-bridge doctor` says which of them
this process is actually using, which is not always the best one present.

Models are downloaded, never bundled — a Parakeet checkpoint is 631 MB and would make the package
unusable on a slow connection.

## Use it

The manual path, if you would rather not hand the whole thing to an agent. Start command-bridge with
**your agent's own name**, and put its page somewhere your phone can reach.

```bash
command-bridge serve --wake claude          # or codex, grok, whatever is driving
```

Your phone needs HTTPS to reach a microphone at all — that is a browser rule, and a plain LAN
address like `http://192.0.2.20:8765` gives **no microphone**, not a broken one. Front the port
with an https tunnel. The smallest is ngrok, which `command-bridge status` detects on its own:

```bash
ngrok http 8765
```

`tailscale serve --bg 8765` works too and needs `command-bridge config set
COMMAND_BRIDGE_ALLOW_CIDRS 100.64.0.0/10` — but it takes over the device's DNS through MagicDNS,
system-wide, which can break a corporate VPN on the same machine. Anything else (cloudflared, a
reverse proxy) is invisible to this tool, so tell it: `command-bridge config set
COMMAND_BRIDGE_PUBLIC_URL <https url>`.

> **Read this before you open a tunnel.** A forwarder connects from `127.0.0.1`, so everything it
> relays arrives as a loopback peer and passes `COMMAND_BRIDGE_ALLOW_CIDRS` unconditionally. While
> a tunnel is up that allowlist filters *nothing*, and the token in the URL is the only gate on a
> live microphone — so treat that URL as a credential, set `COMMAND_BRIDGE_TOKEN` yourself rather
> than letting it be regenerated each restart, and take the tunnel down when you are done.
> `command-bridge status` reports all of this under `phone.exposure`; `command-bridge doctor` warns
> when the only gate is a token nobody chose.

Then, from the agent's side, this is the whole loop:

```bash
command-bridge watch --since -1   # BLOCKS until you speak; returns turns + a cursor
command-bridge say   "All green." # speaks back
command-bridge watch --since 7    # always resume from the cursor you were given
```

With no `--session` every call goes to the default session, `main` (`dev`, its name before, is still
accepted as an alias; the first `serve` renames `sessions/dev.*` to `main.*` once).

### Saying its name

The summons is a greeting plus a name: *"hey claude"*, *"hi codex"*, *"ok grok"*. **The greeting
is always required**, which is what makes any name safe — `grok` is an English verb and `cursor`
is a word you say constantly, but nobody says "hey grok" by accident.

```bash
command-bridge wake --name codex     # change it, live, no restart
```

Once the voiceprint knows you, you are addressed **without saying anything**.

### Interrupting it

Start talking while it is speaking and it stops — but **only for your voice**. The voiceprint has
to agree before a reply is cut off, so the television, someone else in the room, and the agent's
own voice coming back through your speakers all leave it talking.

That last one is not a corner case. Without echo cancellation a reply leaks into the microphone on
almost any device, and "the agent interrupts itself" is the default failure. Measured here: the
owner's voice scores 0.23 against a 0.15 threshold, the agent's own voice scores **0.000**.

Needs `command-bridge download voiceprint` and a voice it has learned. Without one it stays quiet
rather than guessing, because a bridge that stops whenever the room makes a noise is worse than
one you cannot interrupt.

### Knowing when you have finished

By default a turn ends after a fixed silence — 1.5 seconds. That number is a compromise: shorter
cuts you off while you are still thinking, longer makes every quick question wait for nothing.

`command-bridge download turn` replaces it with [Smart Turn v3.2][st] (8 MB, CPU, BSD-2-Clause),
which listens to *how* the sentence ended. A finished question closes early; a trailing "I was
thinking that maybe we could…" gets more room. It runs once at each pause, not continuously, and
if it is not installed the timer works exactly as it always has.

[st]: https://github.com/pipecat-ai/smart-turn

## Requirements

**No GPU needed.** Every model here runs on the CPU by default, and speech recognition and the neural
voice can use a graphics card. Measured on a 20-core desktop CPU:

| | Memory | Disk | Speech recognition |
|---|---|---|---|
| **Minimum** — system voice + `whisper base.en` | 219 MB | ~150 MB | usable |
| **Recommended** — Parakeet + neural voice + voiceprint | ~1.0 GB | 788 MB | **RTF 0.11** — 7.4 s of speech in 0.85 s |

- **Python 3.10+** on PATH — except for the Windows zip, which carries its own.
- **A phone browser.** Android Chrome is what this is tested on. The tab must stay in the
  foreground — background recording needs the optional Android app, built from `android/`. On your home
  Wi-Fi the app needs no tunnel: install the `lan` extra (`pip install "command-bridge[lan]"`), start with
  `command-bridge serve --lan`, and pair the app once. That link is https, by a certificate the app learns then.
- **HTTPS to the phone**, via Tailscale or any tunnel. See [Privacy](#privacy).
- A slower CPU raises the real-time factor but does not break anything; the recognizer runs
  faster than real time with a lot of headroom.

## Privacy

Speech recognition, synthesis, the voiceprint, and every turn of the transcript stay on your
machine. There is no account and nothing is sent to a speech API.

Command Bridge keeps the audio of your spoken turns on your machine for 14 days, so misheard words can be replayed
and checked. To turn this off and delete it, run `command-bridge config set COMMAND_BRIDGE_KEEP_TURN_AUDIO 0`.

**The transport is your choice and they are not equivalent.** Tailscale terminates TLS on your
own device, so nobody else can decrypt the audio. An ngrok or Cloudflare tunnel terminates it at
the vendor's edge — which puts the plaintext of everything you say on a machine you do not
control. Sometimes that is the only thing that works, and it is still a trade worth making
knowingly. If you expose it publicly, put real authentication in front of it: the built-in CIDR
allowlist cannot help you there, because a tunnel forwards from localhost and every request
therefore arrives from an allowed peer.

Your files are plain files. `command-bridge config path` says where. The voiceprint is a
192-dimension centroid — speech cannot be reconstructed from it.

## Settings

```bash
command-bridge config show           # every setting, its value, and where it came from
command-bridge rate --speed 1.4      # talk faster — applies now and every session after
command-bridge timing                # where the time actually went, per exchange
```

Precedence is **process env > settings file > built-in default**. `.env.example` documents every
variable.

## Development

```bash
python -m venv venv
venv/Scripts/python -m pip install -e ".[dev,all]"

venv/Scripts/python -m pytest tests/ -q     # unit tests, no mic and no model
venv/Scripts/python scripts/e2e.py          # the pipeline, through a real browser
venv/Scripts/python scripts/layout.py       # page geometry, at five viewports
venv/Scripts/python scripts/channel.py      # the orb, mute and the speaking signal
venv/Scripts/python scripts/diagram.py      # regenerate the diagram above, both themes
```

| Path | What |
|---|---|
| `command_bridge/` | store, asr, wake, tts, voiceprint, security, server, cli, config |
| `command_bridge/web/index.html` | the phone client, self-contained, no build step |
| `docs/` | the README diagram, generated by `scripts/diagram.py` |
| `specs/` | one numbered spec per unit of work; `specs/voice-tunnel/` holds the earlier series (002 packaging) |
| `ai-docs/reference/` | security model, turn-log contract, browser constraints |

## License

MIT.
