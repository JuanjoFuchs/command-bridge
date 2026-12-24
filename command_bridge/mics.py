"""WHOSE MICROPHONE IS ON, one answer per connected client (status `capturing`, `mic_held_by`, `seconds_since_audio`).

One flag for everybody was set by whoever spoke last and cleared only when the last client left, so it stayed true with
every microphone off: the app let its go without a word, and an idle page kept the flag alive. Here each client answers for
itself and its answer leaves with it. A page says `capturing`; the app reports `mic`.

🔴 IT NEVER ERRS THE OTHER WAY. Audio is proof of a microphone, whatever its client last said: a client whose audio
arrives counts as holding one, and past UNCLAIMED_S that is reported (`frame` answers True once a stretch). The frames
still on their way when a client lets go are not that: they stop within LET_GO_S.

Pure: no socket and no clock of its own; the server hands in both."""
from __future__ import annotations

from typing import Any

LET_GO_S = 2.0
"""How long after a client said its microphone is off a frame of its may still be one sent before that."""
UNCLAIMED_S = 2.0
"""How long audio may arrive from a client that never said its microphone is on before it is reported; also how recent its
last frame must be to count as arriving."""


class Mics:
    def __init__(self) -> None:
        self.said: dict[int, tuple[Any, bool, float]] = {}      # client -> (it, on, when it said so)
        self.heard: dict[int, tuple[Any, float, float, bool]] = {}   # unclaimed audio -> (it, first, last, reported)
        self.audio_at: float | None = None                      # the last frame from anyone, dropped or not

    def says(self, client: Any, on: bool, now: float) -> bool:
        """The client's own word. Returns whether its microphone was on by its word before."""
        was = self.said.get(id(client))
        self.said[id(client)] = (client, bool(on), now)
        self.heard.pop(id(client), None)
        return bool(was and was[1])

    def gone(self, client: Any) -> None:
        self.said.pop(id(client), None)
        self.heard.pop(id(client), None)

    def frame(self, client: Any, now: float) -> bool:
        """One audio frame arrived. True when this client's audio has gone unclaimed long enough to report, once."""
        self.audio_at = now
        said = self.said.get(id(client))
        if client is None or (said and (said[1] or now - said[2] < LET_GO_S)):
            return False
        _, first, last, told = self.heard.get(id(client), (client, now, now, False))
        if now - last >= UNCLAIMED_S:
            first, told = now, False
        due = not told and now - first >= UNCLAIMED_S
        self.heard[id(client)] = (client, first, now, told or due)
        return due

    def unclaimed(self, now: float) -> list[Any]:
        """Clients whose audio is arriving though they never said, or no longer say, that their microphone is on."""
        return [c for c, _, last, _ in self.heard.values() if now - last < UNCLAIMED_S]

    def holders(self, now: float) -> list[Any]:
        """Every client with a microphone on: by its word, or by its audio."""
        return [c for c, on, _ in self.said.values() if on] + self.unclaimed(now)
