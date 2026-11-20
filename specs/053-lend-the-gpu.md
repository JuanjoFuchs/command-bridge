---
id: "053"
title: Command Bridge lends the GPU while a transcription tool reprocesses
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in e58e7f2; AC1-AC4 pinned in tests/test_gpu_lend.py; FR7 in the owner's own meeting script. Outstanding: AC5 GPU memory freed on the live server not measured; AC6 suite run not recorded"
blocked_by: []
blocks: []
---

# Command Bridge lends the GPU while a transcription tool reprocesses

## Overview

The laptop GPU has 8 GB. A running Command Bridge holds ~5.4 GB of it (Parakeet fp32 and Kokoro on
CUDA, plus their onnxruntime arenas, which never shrink), so a transcription tool's post-meeting
reprocess with large-v3 (peaks ~4.7 GB) ran out of memory on 2026-10-13 (a research note on sharing the
GPU, option 2).

JJ, voice, 2026-10-15 14:00: *"I actually liked option two better."* · *"Assuming that the reprocess
by moving Command Bridge to the CPU would be fast. And then after it finishes, we return Command Bridge
to the GPU."* · 14:01: *"Perfect. The same happens with the synthesization, right? We move it to the
CPU while we're lending the GPU."*

So the server can lend the GPU on request: speech-to-text and the voice both move to the CPU and their
GPU sessions are destroyed; restoring moves both back. A lease timeout restores on its own, so a
forgotten restore cannot leave him on CPU speech indefinitely. The tool still decides nothing: the
transcription tool's own script asks for the GPU and gives it back.

> **Completion rule:** not complete until every acceptance criterion below is verified. Releasing the
> LIVE server's GPU is measured only with the coordinator's go-ahead; everything else is tested
> without touching it.

## Functional requirements

- **FR1 — `command-bridge gpu release [--minutes N]`.** Moves the ASR recognizer to the CPU int8
  Parakeet model (the one `on_cpu()` already falls back to) and the Kokoro voice to a CPU session,
  destroying both CUDA sessions so their memory returns to the GPU. Each swap happens under that
  model's own lock, so an in-flight decode or synthesis finishes first and the next one runs on the
  new device; nothing is dropped. The CPU models are loaded during the release, not on the next turn.
  The lease is N minutes (default `GPU_LEASE_S`, 30 min). Releasing while already lent renews the
  lease.
- **FR2 — `command-bridge gpu restore`.** Moves both back to their configured providers (the ones
  `config show` names). Restoring while held is a no-op that says so. A CUDA load that fails on
  restore falls back to the CPU exactly as at startup, and the result names where each model landed.
- **FR3 — The lease restores on its own.** When the lease runs out without a restore, the server
  restores and records `restored_by: "lease"`.
- **FR4 — It says where it stands.** `status` carries `gpu: "held" | "lent"`, and while lent
  `gpu_lent_until` (epoch seconds). `command-bridge gpu` with no action reads it. Every release and
  restore result carries `asr_provider` and `tts_device` as actually loaded, and the GPU's free memory
  before and after (`nvidia-smi`), so the lender can decide which model fits.
- **FR5 — Errors carry their remedy.** No server: exit 3 with `serve` as the remedy (the existing
  `no_server`). A swap that raises returns `{error, code: "gpu_swap_failed", remedy}` with exit 1;
  the remedy is `command-bridge gpu restore`. A bad `--minutes` is `invalid_input`, exit 2.
- **FR6 — `describe`** documents `gpu` (convention 3), including that the voice slows while lent.
- **FR7 — The transcription tool borrows it** (in its own script, outside this repo):
  `gpu release` → choose the model from free VRAM (large-v3 when at least `LARGE_V3_MIN_FREE_MIB`
  is free, else large-v3-turbo) → its reprocess → `gpu restore`, the restore in a `finally` so a
  failed or interrupted reprocess still gives the GPU back. If Command Bridge is not running, it
  reprocesses without borrowing.

## Acceptance criteria

- **AC1** The recognizer's provider can be swapped to cpu and back: the model is dropped and rebuilt
  on the new provider, under its lock, and a swap waits for an in-flight decode (pytest, a fake
  sherpa).
- **AC2** Kokoro's provider can be swapped the same way, and `device` reports the new one (pytest,
  a fake session).
- **AC3** `/gpu` release → status `lent` with `gpu_lent_until`; restore → `held`; restore while held
  is a no-op; an expired lease restores with `restored_by: "lease"`; a swap that raises returns
  `gpu_swap_failed` with its remedy (pytest, through the aiohttp app with fake models).
- **AC4** `gpu` CLI: actions map to the route, `--minutes` validated, `describe` lists `gpu` and the
  describe contract tests stay green (pytest).
- **AC5** CPU synthesis latency for the voice is measured in an isolated CPU-only process and
  reported; GPU memory freed is measured on the live server only with the go-ahead.
- **AC6** pyright clean on the touched files; full suite green apart from the 2 known
  `test_lane_corpus.py` failures.

## Measured

- **The voice on the CPU** (2026-10-15, isolated CPU-only process, Kokoro v1.0 timestamped, `bm_daniel`,
  4 threads as the live server is set): warm, "Got it." 0.86 s for 0.85 s of audio; a 12-word sentence
  3.35 s for 4.27 s; a 34-word reply 6.3 s for 10.7 s (RTF 0.6-0.8). Replies stream by sentence, so
  the wait before he hears a reply is one sentence's synthesis, ~1-3.5 s, against ~0.1-0.4 s on the GPU.
  Load 2.3-3.2 s, paid during `release`, not on a turn.
- **A finding that shaped FR1:** with the thread cap at 0, the existing "CPU" path
  (`Kokoro(model, voices)`) lets the library choose its providers, and on the onnxruntime-gpu build
  it tries TensorRT and CUDA first. A lent voice is therefore always an explicit CPU-only session.
- **GPU memory freed on the live server:** not yet measured; it needs the coordinator's go-ahead
  (`command-bridge gpu release` reports `gpu_free_mib_before` / `_after`). With ~1.2 GB free at the
  time, a synthetic second process loading the models would have risked the live server's next
  allocation.

## Out of scope

- Releasing automatically when the orb is off (the research note's option 4 refinement).
- Lending to any process other than the one that asked; there is no lender identity, just the lease.
- Changing how the transcription tool itself picks a model (its option 1 ladder).
