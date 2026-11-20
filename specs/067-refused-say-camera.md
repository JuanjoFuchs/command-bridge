# 067 · A refused `say --show` leaves his board as he left it

**Status:** built on `refused-say-camera` (2026-11-06, vela's builder), written after the build to hold what was decided.

## Why

The verifier, on main: the CLI's look went ahead of `/say`, so a say then refused opened a closed canvas and took the camera off the frame he was on, 100% in view to 0%, with nothing said, including while he was mid-sentence. The rule: only an agent's own moves pull the camera off a pending ruling, and a refused clip is not a move. Agreed by magnus, 2026-11-06 14:42.

## What

- **FR1.** Every refusal `say` has leaves the page as it was: the canvas open or closed, the camera, what counts as shown. On and off the live lane.
- **FR2.** An accepted live `say --show` moves the camera before synthesis, so the frame leads the first word by what the clip takes to make, and the first word waits out what is left of the flight.
- **FR3.** The say gate judges the frame the say names, from what the page has already reported, and the agent can repair and retry.
- **FR4.** `point --look` and a plain `say` are unchanged.

Measure with `scripts/saymargin.py` (`--refusals` for FR1), beside a clean main.

## Accepted, not fixed

Ruled by the coordinator on the verifier's findings, 2026-11-06. Each is known and measured; don't reopen one without new evidence.

- **A clip accepted and then dropped has already moved the camera.** He starts talking during synthesis, or TTS fails, and the look has gone out. Moving the look after synthesis would close it, at 650-915 ms on every show to fix 0.6% of them.
- **One clip over a too-small frame when the canvas is closed.** A closed canvas measures nothing and the page can't know before opening. That clip goes out, `canvas_check` reports it, and the next say is gated.
- **Marks with cues off on a fast synthesis** can land early, because the cue can reach the canvas before the clip's hold does. Live runs with cues on, where this was not seen.
- **An old CLI against the new server, for a say in flight across the restart.** Its look validates and moves nothing, and its `/say` moves the camera as a new CLI's would.
