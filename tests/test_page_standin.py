"""A test's stand-in for the page that lacks a name the page now uses says so, with every name at once.

Three merges went red in one day because a stand-in missed a new name of shell.html, each found one name at a time."""
import subprocess

import pytest

from tests import page_standin as ps
from tests import test_reconnect_page as reconnect

PIECES = "\n".join(reconnect._fn(n) for n in ("openSocket", "reopenIfDead", "scheduleReconnect", "reconnect"))


def _names(js):
    return {g.split(" ")[0] for g in ps.missing(js)}


def test_the_merge_that_went_red_is_named_whole():
    """The three names one merge missed, and who uses them."""
    assert {"dropHalfReply", "playingClipId", "halfClipId"} <= _names(PIECES)
    stood = PIECES + "\nconst dropHalfReply = () => {}, playingClipId = null; let halfClipId;"
    assert not {"dropHalfReply", "playingClipId", "halfClipId"} & _names(stood)
    assert any(g.startswith("dropHalfReply (used by ") for g in ps.missing(PIECES))


def test_node_is_not_run_on_a_stand_in_with_a_gap():
    with pytest.raises(AssertionError, match=r"test_page_standin\.py's stand-in .*halfClipId"):
        subprocess.run(["node", "-e", PIECES])
    with pytest.raises(AssertionError, match="halfClipId"):
        subprocess.run(["/usr/bin/node", "-"], input=PIECES)


def test_a_recorded_gap_passes_and_a_new_one_in_the_same_file_does_not(monkeypatch):
    names = _names(PIECES)
    monkeypatch.setitem(ps.NEVER_REACHED, "test_x.py", " ".join(names))
    ps.refuse_gaps(PIECES, "test_x.py")
    monkeypatch.setitem(ps.NEVER_REACHED, "test_x.py", " ".join(names - {"halfClipId"}))
    with pytest.raises(AssertionError, match="lacks 1 name"):
        ps.refuse_gaps(PIECES, "test_x.py")


@pytest.fixture
def page(monkeypatch, tmp_path):
    def make(script):
        (tmp_path / "p.html").write_text(f"<script>\n{script}\n</script>", encoding="utf-8")
        monkeypatch.setattr(ps, "WEB", tmp_path)
        monkeypatch.setattr(ps, "PAGES", ("p.html",))
        ps._page.cache_clear()
    yield make
    ps._page.cache_clear()


def _piece(body):
    return "function f(arg) {\n    " + body + "\n  }"


TOP = "  let alpha = 1, beta;\n  const gamma = () => {};\n  function delta() {}\n  "


@pytest.mark.parametrize("body, lacks", [
    ("return alpha + beta;", {"alpha", "beta"}), ("gamma(); delta();", {"gamma", "delta"}),
    ("return `x ${alpha} beta`;", {"alpha"}), ("return `${`${beta}` + { a: 1 }.a}` + gamma;", {"beta", "gamma"}),
    ("return arg.alpha;", set()), ("return { alpha: 1 };", set()), ("return 'alpha' + \"beta\"; // gamma", set()),
    ("return /alpha'/.test(arg) ? delta : 0;", {"delta"}), ("const alpha = 2; return alpha;", set()),
    ("return ((alpha) => alpha)(1);", set()), ("return unknown;", set()),
    ("const u = `ws:" + "//${arg}/x`;\n    return alpha;", {"alpha"}), ("// it's\n    return alpha;", {"alpha"}),
    ("return arg / 2 + alpha / 3;", {"alpha"}), ("return { ...alpha };", {"alpha"}),
])
def test_what_counts_as_a_use(page, body, lacks):
    piece = _piece(body)
    page(TOP + piece)
    assert _names(piece) == lacks


@pytest.mark.parametrize("stood", ["let alpha;", "const x = 1, alpha = 2;", "var { alpha } = {};", "function alpha() {}",
                                   "globalThis.alpha = 1;", "class alpha {}", "const { a: alpha } = {};"])
def test_each_way_a_stand_in_declares_a_name(page, stood):
    piece = _piece("return alpha;")
    page(TOP + piece)
    assert _names(piece) == {"alpha"} and _names(stood + "\n" + piece) == set()


def test_a_script_with_none_of_the_pages_functions_is_left_alone():
    assert ps.missing("console.log(playingClipId)") == []


def test_every_recorded_file_is_there():
    here = ps.Path(__file__).parent
    assert [f for f in ps.NEVER_REACHED if not (here / f).exists()] == []


def test_the_files_that_run_the_page_are_marked(request):
    marked = {i.path.name for i in request.session.items if i.get_closest_marker("page_script")}
    assert "test_reconnect_page.py" not in marked or request.node.get_closest_marker("page_script")
    assert request.node.get_closest_marker("page_script")
