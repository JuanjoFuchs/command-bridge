"""A rig that binds a fixed port binds it alone: scripts/rig_bind.py, and a scan that no rig slips past it.

http.server's ThreadingHTTPServer (and HTTPServer) set allow_reuse_address, and on Windows SO_REUSEADDR lets a second
socket bind a port another listener already holds, silently; the scratch ports are shared between agents' rigs. A rig
on port 0 is safe (the system hands out a free port), and socketserver.TCPServer leaves reuse off; the one exposure
was tnitab, on a fixed --port with reuse on. rig_bind.ExclusiveServer binds with reuse off and SO_EXCLUSIVEADDRUSE on,
so a held port is an error before any browser starts. The scan fails on any stock server in scripts/ given a port
that is not the literal 0, so the next rig cannot reintroduce it.
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib
import socket

import pytest

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
STOCK = {"HTTPServer", "ThreadingHTTPServer", "TCPServer", "ThreadingTCPServer"}


def _load():
    spec = importlib.util.spec_from_file_location("rig_bind", SCRIPTS / "rig_bind.py")
    assert spec and spec.loader
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_a_port_another_listener_holds_is_refused_not_shared():
    rb = _load()
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # the way the stock http.server binds
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    port = held.getsockname()[1]
    try:
        with pytest.raises(OSError):
            srv = rb.ExclusiveServer(("127.0.0.1", port), rb.QuietHandler)
            srv.server_close()
    finally:
        held.close()
    assert rb.ExclusiveServer.allow_reuse_address is False


def test_a_port_the_rig_holds_cannot_be_taken_by_a_later_socket_that_asks_for_reuse():
    """The other direction: with reuse on, a later socket that sets SO_REUSEADDR binds the port the rig is serving
    on, and requests can land on either. Reuse off is what refuses it here (measured on Windows 11: refused with or
    without SO_EXCLUSIVEADDRUSE); the exclusive option stays as the documented guard against another account."""
    rb = _load()
    srv = rb.ExclusiveServer(("127.0.0.1", 0), rb.QuietHandler)
    port = srv.server_address[1]
    later = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        later.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            later.bind(("127.0.0.1", port))
    finally:
        later.close()
        srv.server_close()


def test_serve_dir_serves_a_folder_on_a_free_port_and_stops(tmp_path):
    import urllib.request
    rb = _load()
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")
    import threading
    srv = rb.serve_dir(tmp_path, 0)
    try:
        port = srv.server_address[1]
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/a.txt", timeout=3).read() == b"hello"
    finally:
        # shutdown() waits for serve_forever to notice; a server that never started serving would hold it forever
        stopper = threading.Thread(target=srv.shutdown, daemon=True)
        stopper.start()
        stopper.join(5)
        srv.server_close()
        assert not stopper.is_alive(), "serve_dir never started serving: shutdown() had nothing to stop"


def _fixed_port_stock_servers(path: pathlib.Path) -> list[str]:
    """Each stock server built with an address whose port is not the literal 0."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name not in STOCK:
            continue
        addr = node.args[0]
        port = addr.elts[1] if isinstance(addr, ast.Tuple) and len(addr.elts) == 2 else None
        if not (isinstance(port, ast.Constant) and port.value == 0):
            out.append(f"{path.name}:{node.lineno} {name}")
    return out


def test_no_rig_binds_a_fixed_port_except_through_rig_bind():
    offenders = [hit for p in sorted(SCRIPTS.glob("*.py")) if p.name != "rig_bind.py"
                 for hit in _fixed_port_stock_servers(p)]
    assert not offenders, ("a stock server on a fixed port can share a held one on Windows; "
                           "use rig_bind.ExclusiveServer: " + ", ".join(offenders))


def test_the_scan_sees_a_fixed_port_and_lets_port_zero_pass(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import http.server\nsrv = http.server.ThreadingHTTPServer(('127.0.0.1', port), H)\n",
                   encoding="utf-8")
    ok = tmp_path / "ok.py"
    ok.write_text("import socketserver\nsrv = socketserver.TCPServer(('127.0.0.1', 0), H)\n", encoding="utf-8")
    assert _fixed_port_stock_servers(bad) == ["bad.py:2 ThreadingHTTPServer"]
    assert _fixed_port_stock_servers(ok) == []
