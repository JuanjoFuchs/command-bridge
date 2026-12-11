"""Every open UI page reports the signature it runs, so whether his page has a change can be READ.

magnus, 2026-10-29 15:46, after a restart and a reload that answered `target: canvas`: "Tell me whether his
open page now runs the colony code ... and how I can verify it myself next time. Don't claim it until
you've seen his page's own version." Nothing reported it: `reload`'s `version` is the canvas page's, and
a fresh headless page always runs what's on disk. Now each UI page posts its stamp, and `status` lists
them with `current`, a comparison against the signature on disk.
"""
import asyncio
import json

from command_bridge import server
from command_bridge.canvas import aio


class _Req:
    def __init__(self, state, body, remote="192.168.1.201"):
        self.app = {"state": state}
        self.headers = {"User-Agent": "test"}
        self.query = {}
        self.remote = remote
        self._body = body

    async def json(self):
        return self._body


def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    return server.TunnelState("t", token=None)


def test_a_page_reports_its_signature_and_status_says_whether_it_is_current(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    disk = aio.page_signature(aio.UI_PAGE)
    resp = asyncio.run(server.handle_page_seen(_Req(st, {"ui_sig": "old0000000000000"})))
    assert resp.status == 200
    resp = asyncio.run(server.handle_page_seen(_Req(st, {"ui_sig": disk}, remote="127.0.0.1")))
    pages = {p["from"]: p for p in st.snapshot()["pages"]}
    assert pages["192.168.1.201"]["current"] is False and pages["192.168.1.201"]["ui_sig"] == "old0000000000000"
    assert pages["127.0.0.1"]["current"] is True
    assert all(p["disk_sig"] == disk for p in pages.values())


def test_a_page_that_reports_again_replaces_its_old_entry(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    asyncio.run(server.handle_page_seen(_Req(st, {"ui_sig": "aaaaaaaaaaaaaaaa"})))
    asyncio.run(server.handle_page_seen(_Req(st, {"ui_sig": "bbbbbbbbbbbbbbbb"})))
    assert [p["ui_sig"] for p in st.snapshot()["pages"]] == ["bbbbbbbbbbbbbbbb"]


def test_a_bad_report_is_refused(monkeypatch, tmp_path):
    st = _state(monkeypatch, tmp_path)
    resp = asyncio.run(server.handle_page_seen(_Req(st, {"ui_sig": 5})))
    assert resp.status == 400 and json.loads(resp.body)["code"] == "bad_request"


def test_the_ui_page_reports_itself():
    import pathlib
    html = (pathlib.Path(aio.__file__).resolve().parents[1] / "web" / "index.html").read_text(encoding="utf-8")
    assert "/page/seen" in html
