---
id: "041"
title: Speech to text on the GPU — fp32 Parakeet on CUDA, a clean fall back to the CPU
status: done
evidence: "audit 2026-11-13 (procyon; ACs checked against code, tests not run): built in 7a08c3b; AC1 pinned in tests/test_asr_gpu.py. Outstanding: AC2 live re-measurement after install not recorded"
blocked_by: []
blocks: []
---

# Speech to text on the GPU — fp32 Parakeet on CUDA, a clean fall back to the CPU

## Overview

JJ, 2026-10-09: *"right now the speech to text is slow ... if we move it to the GPU, I'd be looking for
something that transcribes faster ... Can we make it faster now?"* Stage 2 of
Command Bridge STT - GPU and Accuracy Research. Goal: less time from the end of his speech to the
final turn text, with no accuracy loss.

## Measured first (2026-10-09)

**Where the time goes today** (468 turns in today's timing log, from `utterance_end` to `turn_logged`):
end → transcribed p50 392 ms / p95 3.2 s / max 10 s; transcribed → logged p50 206 ms / p95 835 ms; end →
logged p50 0.70 s / p95 3.4 s. **Before** `utterance_end` is the endpoint wait: 84% of turns close
`model-early`, which needs at least `TURN_MIN_SILENCE_MS` = 800 ms of silence (re-asked every 600 ms),
the rest 1.5-3 s. **So at the median the endpoint (≥0.8 s) costs more than the decode (0.39 s) and no
GPU changes it; the decode is the TAIL.**

**Decode on his own audio** (`sessions/dev.wav`, 342 s of his mic, cut into 21 turns by the server's
own `UtteranceBuffer`; same turns, separate processes):

| model / provider | p50 | p95 | max | RTF | on the GPU? |
|---|---|---|---|---|---|
| int8 / cpu (today) | 515 ms | 1374 ms | 2341 ms | 0.087 | — |
| int8 / cuda | 487 ms | 994 ms | 1927 ms | 0.076 | yes, barely faster: CUDA runs no int8 integer matmuls |
| fp16 export / cuda | 172 ms | 269 ms | 657 ms | 0.024 | yes, but **20 of 21 turns empty or `<unk>`** (fp16 overflow; the same export is correct on the CPU) |
| **fp32 (fp16 export upcast) / cuda** | **127 ms** | **184 ms** | **261 ms** | **0.0175** | **yes** (nvidia-smi lists the process) |

**Accuracy, fp32/cuda vs int8/cpu:** 4 word edits in 309 words (1.3%), the rest punctuation and case.
Whisper small.en as an independent third judge sides with fp32 on two words ("something that, **you
know**, transcribes faster" — int8 dropped them), with int8 on one ("its weight" vs "weights"), and with
neither on "is there a way no/not um". Same or better.

**The traps found, all fixed or guarded:**
- The sherpa CUDA wheel bundles onnxruntime **1.24**; Kokoro's onnxruntime-gpu is **1.22**. Both name
  `onnxruntime_providers_shared.dll`, so with Kokoro loaded first sherpa's CUDA provider "Failed to load
  shared library". Fix: onnxruntime-gpu **1.24.4** for both.
- On 1.24, Kokoro SILENTLY ran on the CPU (933 ms vs 373 ms) unless the nvidia-* DLL folders are on the
  search path before the CUDA session. With them, Kokoro on 1.24 is **bit-identical** to 1.22 (same
  audio hashes) at the same latency. `config.add_cuda_dll_dirs()` does it once, in Kokoro's CUDA load
  and in the ASR's.
- The CPU sherpa wheel ACCEPTS `provider="cuda"` and silently runs on the CPU, and in the server
  nvidia-smi cannot tell (Kokoro already makes the process a GPU app). The build is checked instead:
  no `onnxruntime_providers_cuda.dll` in sherpa's lib → the int8 CPU model and a note.

## Functional requirements

- **FR1** `COMMAND_BRIDGE_ASR_PROVIDER=cuda` loads Parakeet on CUDA from
  `models/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-fp32` (built by `scripts/parakeet_fp32.py` from the
  published fp16 export), never the fp16 model. `cpu` (the default) is unchanged: the int8 model.
- **FR2** Any CUDA failure (CPU-only wheel, provider fails to load) falls back to the CPU int8 model,
  never a dead ASR; `Recognizer.provider_effective` / `provider_note` and the serve log say so.
- **FR3** Model files are found by precision (int8, fp32, fp16).
- **FR4** Hotwords stay off (they force modified_beam_search, which hallucinates on TDT).

## Install (server stopped — Windows locks the loaded DLLs)

```
venv\Scripts\python -m pip uninstall -y sherpa-onnx sherpa-onnx-core
venv\Scripts\python -m pip install --no-deps models\wheels\sherpa_onnx-1.13.7+cuda12.cudnn9-cp311-cp311-win_amd64.whl
venv\Scripts\python -m pip install --no-deps models\wheels\onnxruntime_gpu-1.24.4-cp311-cp311-win_amd64.whl
command-bridge config set COMMAND_BRIDGE_ASR_PROVIDER cuda
```

Rollback: `config set COMMAND_BRIDGE_ASR_PROVIDER cpu` alone is enough (the CPU int8 path is unchanged);
to restore the old packages, `pip install sherpa-onnx==1.13.7 onnxruntime-gpu==1.22.0`.

## Acceptance criteria

- **AC1** `tests/test_asr_gpu.py`: precision lookup; cuda picks fp32 and never fp16; a CUDA load failure
  and a CPU-only build both fall back to the CPU with a reason; cpu untouched (red before, green after).
- **AC2** The measurements above, re-run on the live server after install: p50/p95 decode from the
  timing log's `utterance_end` → `transcribed`, and Kokoro's device still `gpu`.

## Logged for later (not fixed here)

Agent names misrecognised: "Sirius" → "serious"/"series" (~7 hits in dev.jsonl; today's recording has
"It got it right this time. Serious."), "Rigel" → "regal". For a contextual-biasing pass; hotwords are
NOT the answer on this model (they force modified_beam_search).
