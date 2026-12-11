"""EVERY SCRIPT THAT LAUNCHES A BROWSER THROUGH browser_low IMPORTS IT. A codemod that put `import browser_low` into each
script once landed the line inside a module docstring, where it imports nothing: the script read fine and raised
NameError the first time it launched Chromium. Parsed, never run: no browser, no server."""
import ast
import pathlib

SCRIPTS = pathlib.Path(__file__).resolve().parents[1] / "scripts"


def _uses_and_imports(path: pathlib.Path) -> tuple[bool, bool]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    uses = any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "browser_low"
               for n in ast.walk(tree))
    # `import browser_low`, `from command_bridge import browser_low`, or either `as browser_low`: a name bound by import
    imports = any(isinstance(n, (ast.Import, ast.ImportFrom))
                  and any((a.asname or a.name.split(".")[0]) == "browser_low" or a.asname == "browser_low"
                          or (isinstance(n, ast.ImportFrom) and a.name == "browser_low") for a in n.names)
                  for n in ast.walk(tree))
    return uses, imports


def test_a_script_that_calls_browser_low_imports_it():
    missing = []
    for p in sorted(SCRIPTS.rglob("*.py")):
        uses, imports = _uses_and_imports(p)
        if uses and not imports:
            missing.append(p.name)
    assert missing == [], f"calls browser_low.* with no import of it: {missing}"


def test_the_scan_sees_an_import_inside_a_docstring_as_no_import(tmp_path):
    p = tmp_path / "s.py"
    p.write_text('"""Doc.\n\nimport browser_low\n"""\nbrowser_low.launch(None)\n', encoding="utf-8")
    assert _uses_and_imports(p) == (True, False)
    p.write_text('"""Doc."""\nimport browser_low\nbrowser_low.launch(None)\n', encoding="utf-8")
    assert _uses_and_imports(p) == (True, True)
