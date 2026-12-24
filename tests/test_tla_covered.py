"""The TLA+ model goes stale loudly: tla/covered.json holds a hash of each server function a model action stands for,
and this fails, naming the functions, when that code changed after the model was last checked against it.

Light: reads files and parses them, no server, no TLC.
"""
import ast
import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("tla_covered", os.path.join(ROOT, "scripts", "tla_covered.py"))
assert _spec and _spec.loader
tc = importlib.util.module_from_spec(_spec)      # by path: the repo's tla/ folder would shadow a plain import
_spec.loader.exec_module(tc)


def test_the_code_the_model_covers_has_not_changed_since_it_was_synced():
    res = tc.check(tc.load())
    names = ", ".join(f"{c['file']}:{c['function']}" for c in res["changed"] + res["missing"])
    assert res["ok"], f"changed since the model was last synced: {names}. {res.get('remedy')}"


def test_every_server_function_the_model_names_is_covered_or_left_out_with_a_reason():
    model = open(os.path.join(ROOT, "tla", "ClipQueue.tla"), encoding="utf-8").read()
    server = ast.parse(open(os.path.join(ROOT, "command_bridge", "server.py"), encoding="utf-8").read())
    defined = {n.name for n in ast.walk(server) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # a name the model cites: snake_case with an inner underscore, or a private one-word name (`_speak`); a prose word
    # has neither, and only names server.py defines count
    cited = set(re.findall(r"\b(_[a-z][a-z0-9_]*|[a-z][a-z0-9]*_[a-z0-9_]+)\b", model)) & defined
    covered = tc.load()
    listed = set(covered["functions"]["command_bridge/server.py"])
    left_out = {k.split(":", 1)[1] for k in covered["left_out"]}
    assert cited - listed - left_out == set()
    assert listed <= defined, "covered.json names a function server.py doesn't define"


BASE = '''
def f(x):
    """What f does."""
    # a comment
    return x + 1
'''


def test_a_docstring_or_comment_edit_is_not_drift():
    edited = BASE.replace("What f does.", "What f does, said better.").replace("# a comment", "# another")
    assert tc.function_hashes(BASE, ["f"]) == tc.function_hashes(edited, ["f"])


def test_a_code_edit_is_drift():
    assert tc.function_hashes(BASE, ["f"]) != tc.function_hashes(BASE.replace("x + 1", "x + 2"), ["f"])


def test_the_hash_is_the_same_on_every_python():
    """Taken from `ast.unparse` it was not, and the check above went red on 3.10 with no code changed. The code here has
    what the versions print or hold differently: quotes inside an f-string, a tuple in a return, a `u` string, an empty
    list, a constant None, a type's brackets. The hash is written down, so each version is held to the others'."""
    code = """
def f(a, *b: int, c: "dict[str, int] | None" = None, **d) -> tuple[int, ...]:
    x = f"{a['k']!r:>{c}} it's {d}" 'and "so"'
    with open(a) as g, open(x) as h:
        y = [*b, u"u", [], None, -1, 1e10, b"b", ...]
    return *y, lambda: (yield)
"""
    assert tc.function_hashes(code, ["f"]) == {"f": "30d5b8f377d884f9"}
    for was, now in (("None, -1", "None, 1"), ("[], None", "None"), ("*b: int", "*b: str"), ("!r", "!s")):
        assert tc.function_hashes(code.replace(was, now), ["f"]) != {"f": "30d5b8f377d884f9"}, (was, now)


def test_a_nested_docstring_edit_is_not_drift_and_a_nested_code_edit_is():
    src = 'def f():\n    def g():\n        """g."""\n        return 1\n    return g\n'
    assert tc.function_hashes(src, ["f"]) == tc.function_hashes(src.replace('"""g."""', '"""g, again."""'), ["f"])
    assert tc.function_hashes(src, ["f"]) != tc.function_hashes(src.replace("return 1", "return 2"), ["f"])


def test_check_names_a_changed_and_a_missing_function():
    covered = {"model": "tla/M.tla", "functions": {
        "a.py": {"f": tc.function_hashes(BASE, ["f"])["f"], "gone": "0" * 16}}}
    res = tc.check(covered, read=lambda path, rev: BASE.replace("x + 1", "x - 1"))
    assert res["ok"] is False
    assert res["changed"] == [{"file": "a.py", "function": "f"}]
    assert res["missing"] == [{"file": "a.py", "function": "gone"}]
    assert "record" in res["remedy"]


def test_check_passes_on_unchanged_code():
    covered = {"model": "tla/M.tla", "functions": {"a.py": tc.function_hashes(BASE, ["f"])}}
    assert tc.check(covered, read=lambda path, rev: BASE)["ok"] is True


PAGE = """
  const a = 1;
  // about it
  async function take(msg) {
    if (msg.id) return "http://x";   // a reason
    return a;
  }
  function other() { return 2; }
"""


def test_a_page_functions_comments_and_spacing_are_not_drift_and_its_code_is():
    was = tc.page_function_hashes(PAGE, ["take", "other", "gone"])
    assert was["gone"] is None and was["take"] and was["other"] and was["take"] != was["other"]
    same = PAGE.replace("// a reason", "// another one").replace("    return a;", "      return a;\n    // the end")
    assert tc.page_function_hashes(same, ["take"])["take"] == was["take"]
    for old, new in (("return a", "return b"), ("http://x", "http://y")):
        assert tc.page_function_hashes(PAGE.replace(old, new), ["take"])["take"] != was["take"]
    assert tc.page_function_hashes(PAGE.replace("return 2", "return 3"), ["take", "other"]) == {
        "take": was["take"], "other": tc.page_function_hashes(PAGE.replace("return 2", "return 3"), ["other"])["other"]}


def test_every_page_function_the_model_names_is_covered():
    model = open(os.path.join(ROOT, "tla", "ClipQueue.tla"), encoding="utf-8").read()
    page = open(os.path.join(ROOT, "command_bridge", "web", "shell.html"), encoding="utf-8").read()
    named = {n for n in re.findall(r"\b([a-z]+[A-Z]\w+)\b", model) if re.search(rf"function {n}\(", page)}
    assert {"refuseHeard", "refuseHeld", "dropHalfReply"} <= named
    assert named <= set(tc.load()["functions"]["command_bridge/web/shell.html"])


def test_two_definitions_of_one_name_are_refused():
    with pytest.raises(ValueError, match="defined 2 times"):
        tc.function_hashes(BASE + BASE, ["f"])
