"""The bracket stills rig (scripts/bracket_stills.py): a port someone else holds is refused, never shared; the
canvas route answers an empty page and any other missing file is recorded as a failure. Below-normal browsers are
test_browser_low's guard: this script launches through browser_low like every other."""
import importlib.util
import pathlib
import socket

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "bracket_stills.py"
spec = importlib.util.spec_from_file_location("bracket_stills", SCRIPT)
assert spec and spec.loader
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)


def test_a_port_another_listener_holds_is_refused_not_shared():
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # the way the stock http.server binds
    held.bind(("127.0.0.1", 0))
    held.listen(1)
    port = held.getsockname()[1]
    try:
        with pytest.raises(OSError):
            srv = bs.ExclusiveServer(("127.0.0.1", port), bs.QuietHandler)
            srv.server_close()
    finally:
        held.close()


def test_the_canvas_route_answers_an_empty_page_and_any_other_missing_path_is_recorded():
    """The mock page's canvas pane loads /canvas from the voice server; a static rig answers it, so no 404 panel is
    drawn into a still, and the page is transparent with a color-scheme, or a dark still gets a white panel. The
    server feeds the mock draws nothing from stay 404 uncounted; any other missing path is recorded and fails the run."""
    import urllib.error
    import urllib.request
    bs.MISSING.clear()
    srv = bs.serve(0)
    try:
        port = srv.server_address[1]
        r = urllib.request.urlopen(f"http://127.0.0.1:{port}/canvas?embed=1&session=main", timeout=10)
        body = r.read()
        assert r.status == 200 and b"canvas" in body
        assert b'name="color-scheme"' in body and b"background:transparent" in body
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/index.html", timeout=10).status == 200
        for path in ("/events?session=main", "/history?mock=brackets", "/nope.js"):
            with pytest.raises(urllib.error.HTTPError):
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10)
        assert bs.MISSING == ["/nope.js"]
    finally:
        srv.shutdown()
        srv.server_close()
        bs.MISSING.clear()


def test_the_server_binds_with_reuse_off():
    assert bs.ExclusiveServer.allow_reuse_address is False
