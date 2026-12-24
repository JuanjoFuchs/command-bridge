"""Every name the page scripts use is defined (scripts/page_names.py): the pages as they are, then the reader itself."""
import importlib.util
import pathlib
import shutil

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("page_names", ROOT / "scripts" / "page_names.py")
assert _spec and _spec.loader
page_names = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(page_names)
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH")


def _names(js: str, path: str = "x.html") -> list[str]:
    return [b.get("name") or "error" for b in page_names.undefined(page_names.pages(path, f"<script>{js}</script>"))]


@needs_node
def test_every_name_the_page_scripts_use_is_defined(capsys):
    assert page_names.main([]) == 0, capsys.readouterr().out


def test_every_file_with_a_page_script_is_read():
    """Found by its script tag, or named for having none: a file whose scripts were missed would read as clean."""
    read = {f for f in page_names.files(False)
            if page_names.pages(f, (ROOT / f).read_text(encoding="utf-8"))}
    assert read == {"command_bridge/canvas/page.py", "command_bridge/frame_page_template.html", "command_bridge/live.py",
                    "command_bridge/meeting.py", "command_bridge/server.py", "command_bridge/web/index.html",
                    "command_bridge/web/pair.html", "command_bridge/web/shell.html"}


@needs_node
def test_a_name_only_another_script_has_is_found_with_its_line():
    """The fault it was written for: the first script's `token` sits inside a function, out of the second one's reach."""
    html = "<script>\n(() => { const token = 1; use(token); function use() {} })();\n</script>\n<script>\n\nfetch(token);\n</script>"
    assert page_names.undefined(page_names.pages("x.html", html)) == [{"page": "x.html", "line": 6, "name": "token"}]


@needs_node
@pytest.mark.parametrize("js, missing", [
    ("{ const a = 1; } a;", ["a"]),
    ("function f() { var a; } a;", ["a"]),
    ("for (const a of []) {} a;", ["a"]),
    ("try {} catch (a) {} a;", ["a"]),
    ("(a => 0); a;", ["a"]),
    ("const f = function g() {}; g();", ["g"]),
    ("x = { key: a, [b]: 1 }; var x;", ["a", "b"]),
    ("a = 1;", ["a"]),
    ("var o = {}; o[a]; o.b;", ["a"]),
    ("const p = '<script>go(' + ')</scr' + 'ipt>';", ["go"]),
    ("function (", ["error"]),
])
def test_what_is_out_of_reach_is_found(js, missing):
    assert _names(js) == missing


@needs_node
@pytest.mark.parametrize("js", [
    "f(); function f() { return arguments.length + later; } var later;",
    "const { a, b: { c = a }, ...d } = {}, [e, , g] = []; a; c; d; e; g;",
    "function f(a, { b = a } = {}, ...c) { return b + c; }",
    "switch (1) { case 1: let a = 2; default: a; }",
    "class A { static #n = 1; m() { return new A().#n; } }",
    "out: for (;;) { break out; }",
    "if (typeof maybe !== 'undefined') window.maybe;",
    "window.late = 1; late;",
    "setTimeout(() => {}, __RETRY_MS__);",
    "const o = { key: 1, short: 2 }; o.key; document.title;",
])
def test_what_is_in_reach_is_not(js):
    assert _names(js) == []


def test_without_node_it_refuses(monkeypatch, capsys):
    monkeypatch.setattr(page_names.shutil, "which", lambda _: None)
    assert page_names.main([]) == 2
    assert "node is not on PATH" in capsys.readouterr().out


@needs_node
def test_the_hook_reads_what_is_staged(monkeypatch, capsys):
    def git(*args):
        return "command_bridge/web/pair.html\0command_bridge/web/vendor/x/y.html\0docs/z.html\0" if args[0] == "diff" \
            else "<script>\nnowhere();\n</script>"
    monkeypatch.setattr(page_names, "_git", git)
    assert page_names.main(["--staged"]) == 1
    assert capsys.readouterr().out == "command_bridge/web/pair.html:2: `nowhere` is defined nowhere this script can see\n"
    assert "scripts/page_names.py --staged || exit 1" in (ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")
