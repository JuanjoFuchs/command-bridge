"""The one way a rig in scripts/ binds a server to a FIXED port: alone, never sharing a port someone else holds.

http.server's ThreadingHTTPServer (and HTTPServer) set allow_reuse_address, and on Windows SO_REUSEADDR lets a second
socket bind a port another listener already holds, silently: a rig could serve, or read, another agent's page on a
shared scratch port and call it its own. ExclusiveServer binds with reuse off and SO_EXCLUSIVEADDRUSE on, so a held
port is an OSError before any browser starts. A rig on port 0 needs none of this (the system hands out a free port);
tests/test_rig_bind.py fails on any stock server in scripts/ given another port.

usage (from a script in scripts/, which has this folder on sys.path):
    import rig_bind
    srv = rig_bind.serve_dir(folder, port)          # a static folder, on its own thread
    srv = rig_bind.ExclusiveServer(("127.0.0.1", port), Handler)
"""
from __future__ import annotations

import functools
import http.server
import os
import socket
import threading


class ExclusiveServer(http.server.ThreadingHTTPServer):
    """A threaded HTTP server that refuses a port someone else holds, instead of sharing it."""
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self) -> None:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:                           # Windows: no other socket may bind this address
            self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
        super().server_bind()


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    """A static handler that keeps the rig's output to what the rig prints."""
    def log_message(self, format, *args):  # noqa: A002 — the base class's own name
        pass


def serve_dir(directory: os.PathLike | str, port: int, host: str = "127.0.0.1") -> ExclusiveServer:
    """Serve `directory` on `host:port` (0: a free port, read it from `server_address`), on a daemon thread. The
    caller stops it with `shutdown()` and `server_close()`."""
    srv = ExclusiveServer((host, port), functools.partial(QuietHandler, directory=str(directory)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
