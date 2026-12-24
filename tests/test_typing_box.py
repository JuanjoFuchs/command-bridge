"""Typing to an agent from his page: a keyboard button opens a one-line box, and the line goes as his turn.

His three calls, on the frame that put them to him: the box lives behind a keyboard button, so the page stays clear for
frames; typed text always goes to the agent he is on (TYPED_MOVES_LANE stays False, tests/test_typed_turn.py); and
typing works while muted or with the orb off, since typing is not audio (TYPED_WHILE_MUTED_OR_OFF True).

The UI frame draws the box; the shell owns the socket, so the shell sends the line (`cbShell.sendTyped`) and the
server's answer comes back through the frame's own message handler (`typed_ack`, `typed_refused`). The functions run
under node (skipped without it); the page itself is driven in a browser by scripts/layout.py.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from command_bridge import config

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "command_bridge" / "web" / "index.html").read_text(encoding="utf-8")
SHELL = (ROOT / "command_bridge" / "web" / "shell.html").read_text(encoding="utf-8")
SERVER = (ROOT / "command_bridge" / "server.py").read_text(encoding="utf-8")
NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node not on PATH")


def _fn(src: str, name: str) -> str:
    start = src.rindex("\n", 0, src.index(f"function {name}(")) + 1
    return src[start:src.index("\n  }\n", start) + len("\n  }")]


def _node(prog: str):
    out = subprocess.run([NODE, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _tag(id_: str) -> str:
    m = re.search(r'<[a-z]+[^>]*\bid="%s"[^>]*>' % id_, PAGE)
    assert m, f"no element #{id_} on the page"
    return m.group(0)


def test_the_shipped_rule_is_typing_goes_through_while_muted_or_off():
    assert config.TYPED_WHILE_MUTED_OR_OFF is True
    assert config.TYPED_MOVES_LANE is False


def test_a_keyboard_button_in_the_controls_row_opens_a_box_that_starts_closed():
    controls = PAGE[PAGE.index('<div id="controls">'):PAGE.index("<!-- WHERE THE AUDIO IS GOING")]
    assert 'id="typebtn"' in controls, "the keyboard button sits in the controls row"
    btn = _tag("typebtn")
    assert 'aria-controls="typebox"' in btn and 'aria-expanded="false"' in btn and "aria-label=" in btn
    box = _tag("typebox")
    assert box.startswith("<form") and " hidden" in box, "the box is closed until he opens it"
    inp = _tag("typein")
    assert f'maxlength="{config.TYPED_TURN_MAX_CHARS}"' in inp, "the page holds him to the server's own limit"
    css = PAGE[PAGE.index("  #typein {"):]
    assert "flex:1 1 0;" in css[:css.index("}")], "at its own width the input pushes Send to a second row while it sends"


@needs_node
def test_the_shell_sends_the_line_on_the_socket_and_says_when_it_could_not():
    fn = _fn(SHELL, "sendTyped")
    got = _node(fn + """
      const sent = [];
      let ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) };
      const WebSocket = { OPEN: 1 };
      const ok = sendTyped("can you read this", 3);
      ws = { readyState: 3, send: (s) => {} };   // a closed WebSocket drops a send without a word
      const down = sendTyped("lost", 4);
      ws = null;
      const none = sendTyped("lost", 5);
      console.log(JSON.stringify({ sent, ok, down, none }));
    """.replace("let ws", "var ws"))
    assert len(got["sent"]) == 1 and isinstance(got["sent"][0].pop("sent_at"), (int, float)), \
        "the page's send time goes with the line (tests/test_typed_once.py)"
    assert got["sent"] == [{"type": "typed", "text": "can you read this", "ref": "3"}], "the server echoes a string ref"
    assert got["ok"] is True and got["down"] is False and got["none"] is False
    assert re.search(r"cbShell\s*=\s*\{[\s\S]*\bsendTyped\b", SHELL), "the UI frame reaches it through cbShell"


@needs_node
def test_every_refusal_the_server_can_send_has_words_for_him():
    codes = sorted(set(re.findall(r'return await refuse\("([a-z_]+)"', SERVER[SERVER.index("async def _on_typed("):
                                                                            SERVER.index("async def _on_control(")])))
    assert {"muted", "orb_off", "too_long", "empty", "ambiguous_lane"} <= set(codes)
    fn = _fn(PAGE, "typedRefusalText")
    got = _node(fn + f"console.log(JSON.stringify({json.dumps(codes)}.map(c => [c, typedRefusalText(c, {{}})])));")
    for code, text in got:
        assert text and len(text) < 90, (code, text)
        assert "_" not in code or code not in text, f"a code shown raw: {code}"
    unknown = _node(fn + 'console.log(JSON.stringify(typedRefusalText("brand_new", {})));')
    assert unknown and "brand_new" not in unknown


# The page side of a send, run under node: the page's own send and reply functions, the shell's own sendTyped on a
# socket that records what goes on the wire, and a clock in hand.
_PAGE_SIM = """
const posted = [];
var ws = { readyState: 1, send: (s) => posted.push(s) };
const WebSocket = { OPEN: 1 };
let timers = [];
function setTimeout(fn) { timers.push(fn); return timers.length; }
function clearTimeout(t) { if (t) timers[t - 1] = null; }
function fire() { const due = timers; timers = []; for (const fn of due) if (fn) fn(); }
const $typein = { value: "" }, $typestate = { textContent: "" };
const $typesend = { disabled: false, attrs: {}, setAttribute(k, v) { this.attrs[k] = v; } };
const TYPED_PAGE = "";
function keepTyped() {}                                       // tests/test_unsent_line.py
let typedRef = 0, typedWaiting = null, typedClear = null, typedTimer = 0, typedHeld = false, typedText = "";
"""


def _page_sim(steps: str):
    fns = [_fn(SHELL, "sendTyped")] + [_fn(PAGE, n) for n in ("typedRefusalText", "setTypeState", "holdTypedSend",
                                                             "onTypedReply", "sendTypedLine")]
    const = PAGE[PAGE.index("const TYPED_CONFIRM_MS"):]
    const = const[:const.index("\n")]
    prog = _PAGE_SIM + const + "\n" + "\n".join(fns) + "\nconst SH = { sendTyped };\n" + steps
    return _node(prog)


@needs_node
def test_a_line_from_the_page_comes_back_to_the_box_through_the_real_server(tmp_path, monkeypatch):
    """The seam itself: what the page puts on the wire, through the server's own handler, back into the box. A ref
    the server could not echo would leave the box unable to tell this line's answer from another's."""
    import asyncio

    from command_bridge import server

    wire = _page_sim('$typein.value = "check the deploy"; sendTypedLine(); console.log(JSON.stringify(posted));')
    assert len(wire) == 1
    monkeypatch.setenv("COMMAND_BRIDGE_DIR", str(tmp_path))
    st = server.TunnelState("t", token=None)
    st.consumed_cursor, st.muted, st.channel_open, st.liaisons = -1, False, True, {}

    class Sock:
        def __init__(self):
            self.sent = []

        async def send_json(self, obj):
            self.sent.append(obj)
    ws = Sock()
    st.clients.add(ws)
    st.client_net[ws] = {"path": "this_machine", "front": None}
    asyncio.run(server._on_control(st, json.dumps({"type": "hello", "sample_rate": 16000, "streams": True}), ws))
    ws.sent.clear()
    asyncio.run(server._on_control(st, wire[0], ws))
    reply = next(m for m in ws.sent if m.get("type") in ("typed_ack", "typed_refused"))
    assert reply["type"] == "typed_ack" and "ref" in reply, reply
    got = _page_sim('$typein.value = "check the deploy"; sendTypedLine();'
                    f' onTypedReply({json.dumps(reply)});'
                    ' console.log(JSON.stringify({ state: $typestate.textContent, left: $typein.value }));')
    # Went: the box empties and no toast stays ("Sending…" cleared); his bubble is the confirmation.
    assert got["state"] == "" and got["left"] == "", got


@needs_node
def test_a_page_started_again_never_sends_a_ref_it_used_before():
    """The shell, and so the id the server knows this page by, outlives a reload of the page inside it. The server takes
    a ref it has seen from that id for the same line again: a first line after a reload was acked and went nowhere."""
    line = PAGE[PAGE.index("  const TYPED_PAGE = "):]
    started = _PAGE_SIM.replace('const TYPED_PAGE = "";', line[:line.index("\n")])
    assert started != _PAGE_SIM
    send = _fn(SHELL, "sendTyped") + "".join(_fn(PAGE, n) for n in ("setTypeState", "holdTypedSend", "sendTypedLine"))
    refs = []
    for _ in range(3):
        refs += _node(started + "const TYPED_CONFIRM_MS = 1;" + send + """
          const SH = { sendTyped };
          for (const text of ["one", "two"]) { holdTypedSend(false); $typein.value = text; sendTypedLine(); }
          console.log(JSON.stringify(posted.map((m) => JSON.parse(m).ref)));
        """)
    assert len(set(refs)) == 6, refs
    assert all(isinstance(r, str) and len(r) <= 40 for r in refs), "a longer ref is not echoed by the server"


@needs_node
def test_a_reply_that_never_comes_says_not_confirmed_and_keeps_his_text():
    got = _page_sim("""
      $typein.value = "is anyone there"; sendTypedLine();
      const sending = $typestate.textContent;
      fire();                                                  // TYPED_CONFIRM_MS pass with no answer
      const late = $typestate.textContent, kept = $typein.value;
      onTypedReply({ type: "typed_ack", ref: "1", lane: "magnus" });   // ...and the answer arrives after all
      console.log(JSON.stringify({ sending, late, kept, after: $typestate.textContent, box: $typein.value }));
    """)
    assert got["sending"].startswith("Sending")
    assert got["late"] == "Not confirmed. Send again?" and got["kept"] == "is anyone there"
    assert got["after"] == "" and got["box"] == "", "a late answer still lands: the warning goes and the box empties"


@needs_node
def test_an_answer_to_an_earlier_line_never_speaks_for_the_one_now_sent():
    """A second line after the first went unanswered: the first's late answer arrives while the second waits; it must
    not read as Sent, and the second's own answer is the one that counts."""
    got = _page_sim("""
      $typein.value = "first"; sendTypedLine();
      fire();                                                  // no answer within TYPED_CONFIRM_MS: released
      $typein.value = "second"; sendTypedLine();
      onTypedReply({ type: "typed_ack", ref: "1", lane: "magnus" });
      const after_first = $typestate.textContent;
      onTypedReply({ type: "typed_refused", ref: "2", code: "muted" });
      console.log(JSON.stringify({ after_first, after_second: $typestate.textContent, kept: $typein.value,
                                   sends: posted.length }));
    """)
    assert got["sends"] == 2
    assert got["after_first"].startswith("Sending"), got
    assert got["after_second"] == "Not sent: you're muted." and got["kept"] == "second", got


@needs_node
def test_sending_again_while_it_waits_sends_nothing_and_the_wait_running_out_releases_it():
    """One line went out four times while the box read "Sending…" over a slow path (tests/test_typed_once.py)."""
    got = _page_sim("""
      $typein.value = "I am on the phone"; sendTypedLine();
      const held = [$typesend.disabled, $typesend.attrs["aria-busy"]];
      sendTypedLine(); sendTypedLine(); sendTypedLine();
      const sends_held = posted.length;
      fire();
      const released = $typesend.disabled, kept = $typein.value;
      sendTypedLine();
      console.log(JSON.stringify({ held, sends_held, released, kept, sends_after: posted.length }));
    """)
    assert got["held"] == [True, "true"] and got["sends_held"] == 1, got
    assert got["released"] is False and got["kept"] == "I am on the phone", "his text is never stuck"
    assert got["sends_after"] == 2, "once released, he can send it again"


@needs_node
def test_an_unconfirmed_line_sent_again_unchanged_keeps_its_ref_and_an_edited_one_does_not():
    """The server answers a ref it already logged with the first turn (tests/test_reconnect_whole.py), so a line whose
    answer a dropped path ate is one turn however often he sends it again; a changed line is a new send."""
    got = _page_sim("""
      $typein.value = "I am on the phone"; sendTypedLine();
      fire();                                                  // no answer: "Not confirmed. Send again?"
      sendTypedLine();                                         // the same words again
      fire();
      $typein.value = "I am on the phone now"; sendTypedLine();
      console.log(JSON.stringify(posted.map(s => JSON.parse(s).ref)));
    """)
    assert got == ["1", "1", "2"]


@needs_node
def test_the_answer_releases_the_send_button():
    got = _page_sim("""
      $typein.value = "yes"; sendTypedLine();
      onTypedReply({ type: "typed_ack", ref: "1", lane: "magnus" });
      console.log(JSON.stringify({ disabled: $typesend.disabled, busy: $typesend.attrs["aria-busy"] }));
    """)
    assert got == {"disabled": False, "busy": "false"}


def test_the_server_answer_reaches_the_box():
    handler = PAGE[PAGE.index("  async function onMessage(ev) {"):]
    handler = handler[:handler.index("\n  }\n")]
    assert re.search(r'msg\.type === "typed_ack" \|\| msg\.type === "typed_refused"\) \{\s*onTypedReply\(msg\)', handler)
