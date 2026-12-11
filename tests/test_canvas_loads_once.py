"""A page load loads its canvas once, not twice (web/index.html `setActiveSession`, `adoptSessions`).

The canvas iframe starts on `/canvas?embed=1`, the default session. The socket's `ready` names the session
and can arrive before `GET /session` has said which session is the default; `setActiveSession` then could not
tell that the iframe was already right, and re-pointed it: a second `/canvas` load, a second `/events` stream
and a second replay of every frame, on what is most likely every load (the shell's socket is up first).
A non-default session must still end on its own canvas, whichever answer comes first.

The page's own functions run under node (skipped without it), with a stub iframe that counts `src` writes.
"""
import json
import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
INDEX = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str, prefix: str = "function") -> str:
    start = src.index(f"{prefix} {name}(")
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _line(src: str, prefix: str) -> str:
    start = src.index(prefix)
    return src[start:src.index("\n", start)]


_SIM = r"""
const writes = [];
const sc = { set src(v) { writes.push(v); } };
const document = { getElementById: (id) => id === "sharecanvas" ? sc : null, documentElement: { dataset: {} } };
const window = { dispatchEvent() {} };
class CustomEvent { constructor(n, d) { this.n = n; this.d = d; } }
function adoptLogSession() {}
function applySessions() {}
function enteredSession() {}
let sessionApi = null, sessionList = [];
const location = { search: "?token=t" };
// The clock in hand: `elapse()` fires every timer that is still set, as if its time had come.
let timers = [];
function setTimeout(fn) { timers.push(fn); return timers.length; }
function clearTimeout(id) { if (id) timers[id - 1] = null; }
function elapse() { const due = timers; timers = []; for (const fn of due) if (fn) fn(); }
// GET /session: "hang" never settles, "missing" is a 404, or a body to answer with.
let sessionReply = "hang";
function fetch() {
  if (sessionReply === "hang") return new Promise(() => {});
  if (sessionReply === "missing") return Promise.resolve({ ok: false, json: async () => ({}) });
  return Promise.resolve({ ok: true, json: async () => sessionReply });
}
const settle = () => new Promise(r => setImmediate(r));
""" + "\n".join([_line(INDEX, "let activeSession = "), _line(INDEX, "let sessionDefault = "),
                  _line(INDEX, "let pointedSession = "), _line(INDEX, "const ON_DEFAULT = "),
                  _line(INDEX, "const SESSION_WAIT_MS = ")]
                 + [_fn(INDEX, n) for n in ("canvasSrc", "setActiveSession", "settleDefaultCanvas",
                                            "adoptSessions")]
                 + [_fn(INDEX, "loadSessions", "async function")])


def _writes(steps: str) -> list:
    assert NODE is not None
    prog = (_SIM + "\n(async () => {\n" + steps + "\nawait settle();\n"
            "process.stdout.write(JSON.stringify(writes));\n})();")
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20, check=True)
    return json.loads(out.stdout)


@needs_node
def test_the_default_session_named_by_the_socket_first_loads_the_canvas_once():
    w = _writes("""
      setActiveSession("main");                                  // the socket's ready, before /session
      adoptSessions({ sessions: [{ name: "main" }], default: "main", active: "main" });
    """)
    assert w == []


@needs_node
def test_the_default_session_named_by_session_first_loads_the_canvas_once():
    w = _writes("""
      adoptSessions({ sessions: [{ name: "main" }], default: "main", active: "main" });
      setActiveSession("main");
    """)
    assert w == []


@needs_node
def test_a_non_default_session_named_by_the_socket_first_ends_on_its_own_canvas():
    w = _writes("""
      setActiveSession("demo");                                  // the socket's ready, before /session
      adoptSessions({ sessions: [{ name: "main" }, { name: "demo" }], default: "main", active: "demo" });
    """)
    assert len(w) == 1 and "session=demo" in w[0]


@needs_node
def test_a_non_default_session_named_by_session_first_ends_on_its_own_canvas():
    w = _writes("""
      adoptSessions({ sessions: [{ name: "main" }, { name: "demo" }], default: "main", active: "demo" });
    """)
    assert len(w) == 1 and "session=demo" in w[0]


@needs_node
def test_with_session_missing_a_non_default_session_still_gets_its_canvas():
    w = _writes("""
      sessionReply = "missing";
      const loading = loadSessions();
      setActiveSession("demo");                                  // the socket's ready
      await loading;
    """)
    assert len(w) == 1 and "session=demo" in w[0]


@needs_node
def test_with_session_hanging_a_non_default_session_still_gets_its_canvas():
    # mizar, 2026-11-10: a /session that never answers and never fails (likelier over the phone tunnel)
    # left the iframe on the default's canvas for good, where the old code re-pointed at once.
    w = _writes("""
      sessionReply = "hang";
      loadSessions();
      setActiveSession("demo");                                  // the socket's ready
      await settle();
      elapse();                                                  // SESSION_WAIT_MS passes
    """)
    assert len(w) == 1 and "session=demo" in w[0]


@needs_node
def test_a_session_answer_that_lands_in_time_cancels_the_wait():
    w = _writes("""
      sessionReply = { sessions: [{ name: "main" }], default: "main", active: "main" };
      const loading = loadSessions();
      setActiveSession("main");
      await loading;
      elapse();                                                  // nothing left to fire
    """)
    assert w == []


@needs_node
def test_a_later_switch_still_re_points_the_canvas():
    w = _writes("""
      setActiveSession("main");
      adoptSessions({ sessions: [{ name: "main" }, { name: "demo" }], default: "main", active: "main" });
      setActiveSession("demo");
      setActiveSession("main");
    """)
    assert len(w) == 2 and "session=demo" in w[0] and "session=main" in w[1]
