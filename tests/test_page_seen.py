"""Every open UI page reports the signature it runs, so whether his page has a change can be READ.

magnus, 2026-10-29 15:46, after a restart and a reload that answered `target: canvas`: "Tell me whether his
open page now runs the colony code ... and how I can verify it myself next time. Don't claim it until
you've seen his page's own version." Nothing reported it: `reload`'s `version` is the canvas page's, and
a fresh headless page always runs what's on disk. Now each UI page posts its stamp, and `status` lists
them with `current`, a comparison against the signature on disk.
"""
import asyncio
import json
import pathlib
import shutil
import subprocess

import pytest

from command_bridge import server
from command_bridge.canvas import aio


class _Req:
    def __init__(self, state, body, remote="192.0.2.77"):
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
    assert pages["192.0.2.77"]["current"] is False and pages["192.0.2.77"]["ui_sig"] == "old0000000000000"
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
    html = (pathlib.Path(aio.__file__).resolve().parents[1] / "web" / "index.html").read_text(encoding="utf-8")
    assert "/page/seen" in html


def _seen(st, token=None, **kw):
    req = _Req(st, {"ui_sig": aio.page_signature(aio.UI_PAGE)}, remote="127.0.0.1", **kw)
    req.query = {"token": token} if token else {}
    assert asyncio.run(server.handle_page_seen(req)).status == 200


def test_a_page_with_an_old_key_is_refused_and_not_current(monkeypatch, tmp_path):
    """It still reports over a key change, on this computer, though nothing it asks is answered."""
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token="new-key")
    _seen(st, "old-key")
    _seen(st, "new-key")
    pages = st.snapshot()["pages"]
    assert sorted((p.get("refused"), p["current"]) for p in pages if p.get("refused")) == [(True, False)]
    assert [p["current"] for p in pages if not p.get("refused")] == [True], "the same browser's working page is its own"
    now = server.time.time()
    monkeypatch.setattr(server.time, "time", lambda: now + server.PAGE_REFUSED_S + 1)
    assert [p.get("refused") for p in st.snapshot()["pages"]] == [None], "the closed one leaves soon"


def test_a_page_that_sends_no_key_is_not_called_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token="new-key")
    _seen(st)
    assert [("refused" in p, p["current"]) for p in st.snapshot()["pages"]] == [(False, True)]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")
@pytest.mark.parametrize("query, posted", [("?token=a%20key", ["/page/seen?token=a%20key"]), ("", ["/page/seen"]),
                                           ("?mock=1", [])])
def test_the_ui_page_reports_with_its_key_and_the_rest_of_its_script_runs(query, posted):
    """The page's last script, run whole, alone in its scope as in a browser. It named the page script's own `token`,
    which it can't see: it threw there, so the page reported nothing and never opened its event stream, while a test
    that read the line in the source passed."""
    html = (pathlib.Path(aio.__file__).resolve().parents[1] / "web" / "index.html").read_text(encoding="utf-8")
    script = html[html.rindex("<script>") + len("<script>"):html.rindex("</script>")]
    page = r"""
      const vm = require("vm"), posts = [], streams = [], heard = [];
      class EventSource { constructor(u) { streams.push(u); } addEventListener(n) { heard.push(n); } close() {} }
      const window = { addEventListener() {}, dispatchEvent() {} };
      const box = { window, EventSource, URLSearchParams, URL, CustomEvent: class {}, setInterval() {}, setTimeout() {},
                    clearTimeout() {}, location: { search: QUERY, href: "http://h/ui" + QUERY },
                    document: { documentElement: { dataset: {} }, getElementById: () => null },
                    fetch: u => { posts.push(u); return Promise.resolve(); } };
      vm.runInNewContext(SCRIPT, box);
      console.log(JSON.stringify({ posts, streams, reload: heard.includes("reload") }));
    """
    prog = f"const QUERY = {json.dumps(query)}, SCRIPT = {json.dumps(script)};\n{page}"
    out = subprocess.run(["node", "-"], input=prog, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr[-600:]
    assert json.loads(out.stdout) == {"posts": posted, "streams": ["/events"], "reload": True}
