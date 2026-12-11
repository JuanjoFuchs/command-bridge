"""The companion's start command, run under this: its stderr read for its whole life, and only its end handed back.

`python companion_run.py <argv...>` runs `argv`, says its pid on its own stdout as it starts it, drains its stderr keeping
only the last `EXIT_TEXT_MAX` characters, and once it exits writes that end to its own stderr and exits with its code. companion.py starts every start command this way
and reads that end once this exits (A START THAT SAYS NO).

WHY A PROCESS OF ITS OWN, NOT A THREAD IN THE SERVER (mizar, F1; vela): with the server reading the start
command's stderr itself, the pipe's reading end died with the server. A start command that IS the long-running app (a
node, not serve.ps1, which hands off and exits) kept writing to a pipe nobody read after a Command Bridge restart, and its
next write failed with EPIPE. A running process's stderr can't be swapped for another handle from outside, so the reader
has to live as long as the child: this process does. The server's pipe is only this one's, written once at the end, and a
server gone by then is passed by. A process the child starts that inherits its stderr and outlives it isn't covered:
serve.ps1 starts its node with its own handles and a log.

STDLIB ONLY, and run by its path, not as a module: it must start with no package import (no `.env`, no config).
"""
from __future__ import annotations

import subprocess
import sys
import threading
from typing import Any

EXIT_TEXT_MAX = 400
"""The end of a failed start's stderr kept for its alert, in characters."""
DRAIN_SETTLE_S = 2.0
"""After the start command exits, how long to wait for its stderr's end before taking the tail there is (a grandchild
still holding the pipe would keep it open: the drain goes on discarding, the hand-back doesn't wait)."""
NOT_STARTED_EXIT = 127
"""The command couldn't be started at all (not found, not executable): the shells' own code for it."""


class Tail:
    """A child's stderr drained for its whole life, keeping its last `EXIT_TEXT_MAX` characters (bytes held: at most
    four times that). `done` is set at the pipe's end."""

    def __init__(self, pipe: Any) -> None:
        self.buf, self.done = b"", threading.Event()
        self.thread = threading.Thread(target=self._drain, args=(pipe,), daemon=True, name="companion-stderr")
        self.thread.start()

    def _drain(self, pipe: Any) -> None:
        try:
            while True:
                chunk = pipe.read1(4096) if hasattr(pipe, "read1") else pipe.read(4096)
                if not chunk:
                    break
                self.buf = (self.buf + chunk)[-4 * EXIT_TEXT_MAX:]
        except Exception:  # noqa: BLE001 — a closed or broken pipe ends the drain
            pass
        finally:
            self.done.set()
            try:
                pipe.close()
            except Exception:  # noqa: BLE001
                pass

    def text(self) -> str:
        return self.buf.decode("utf-8", "replace").strip()[-EXIT_TEXT_MAX:]


def run(argv: list[str], out: Any, pid_out: Any = None) -> int:
    """Run `argv` to its end, its stderr drained here; write the end of it to `out` (bytes) and return its exit code.
    `pid_out`: told the child's pid, one line, as it starts, then closed (vela, R1: the server's `pid` is the start
    command's, not this runner's); nothing when it can't start. Writing to either never raises: the server that reads
    them may be gone."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except OSError as exc:
        _hand_back(pid_out, "")
        _hand_back(out, f"can't start {argv[0] if argv else '(nothing)'}: {exc}")
        return NOT_STARTED_EXIT
    _hand_back(pid_out, f"{proc.pid}\n")
    tail = Tail(proc.stderr)
    code = proc.wait()
    tail.done.wait(DRAIN_SETTLE_S)
    _hand_back(out, tail.text())
    # (a signal's negative code as a shell gives it, so it reads as a failure through any exit status)
    return code if code >= 0 else 128 - code


def _hand_back(out: Any, text: str) -> None:
    if out is None:
        return
    try:
        out.write(text.encode("utf-8", "replace"))
        out.flush()
    except Exception:  # noqa: BLE001 — nobody reads it any more (a Command Bridge restart): nothing to tell
        pass
    finally:                 # (closed even then, so nothing unwritten is flushed again at exit)
        try:
            out.close()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:], sys.stderr.buffer, sys.stdout.buffer))
