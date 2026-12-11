"""A browser test skips only when Playwright could not start a browser (tests/no_chromium.py).

The case it exists for: a NameError around a launch read as "no chromium" and hid three tests on every machine
(e86d2c9 to 3ca7ea3). No browser is launched here.
"""
import ast
import pathlib

import pytest

from tests.no_chromium import no_chromium

pw = pytest.importorskip("playwright.sync_api")


def test_playwrights_own_error_is_a_skip():
    with pytest.raises(pytest.skip.Exception, match="no chromium: Executable doesn't exist"):
        no_chromium(pw.Error("Executable doesn't exist"))


def test_any_other_error_fails_the_test_instead_of_skipping():
    # NOT pytest.raises(NameError): a helper that skipped on any error raises pytest's skip, a BaseException that
    # pytest.raises(NameError) lets through, so this test would itself be skipped and hide the very bug it guards
    # (the plant of dbc901c: the helper planted to skip on anything, and the suite stayed green).
    try:
        no_chromium(NameError("name 'browser_low' is not defined"))
    except NameError:
        pass
    except pytest.skip.Exception:
        pytest.fail("a NameError was skipped as no chromium")
    else:
        pytest.fail("no_chromium returned instead of raising")


BROAD = {"Exception", "BaseException"}


def _broad(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    names = [] if t is None else [t] if not isinstance(t, ast.Tuple) else list(t.elts)
    return t is None or any(isinstance(n, ast.Name) and n.id in BROAD for n in names)


def _skips(body: list[ast.stmt]) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "skip"
               and isinstance(n.func.value, ast.Name) and n.func.value.id == "pytest"
               for s in body for n in ast.walk(s))


def test_no_test_skips_on_any_exception():
    """No `except Exception` (or broader) in a test calls pytest.skip, whatever its message says: a skip belongs to the
    one error it means (Playwright's, through no_chromium; a render timeout, by pw.TimeoutError), so a new test can't
    bring the broad skip back under other wording (the pre-read of dbc901c)."""
    here = pathlib.Path(__file__).parent
    found = [f"{p.name}:{h.lineno}" for p in sorted(here.glob("*.py")) if p.name != "no_chromium.py"
             for h in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
             if isinstance(h, ast.ExceptHandler) and _broad(h) and _skips(h.body)]
    assert found == []
