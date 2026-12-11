"""tnitab's phone cases (the owner: "I have always only used TNI from within Command Bridge", in the Android app on his
phone): the browser's phone page, and the app's own, opened as the app opens it (spec 032 `native`, spec 033 FR8 its
version, spec 034 FR7 its path) in an Android WebView. No browser, no server: the cases the run will take."""
import importlib.util
import os
import re
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("tnitab", os.path.join(ROOT, "scripts", "tnitab.py"))
assert _spec is not None and _spec.loader is not None
tnitab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tnitab)


APP_SRC = os.path.join(ROOT, "android", "app", "src", "main", "java", "dev", "commandbridge", "companion")


def app_load_url_keys() -> list[str]:
    """The query parameters the real app opens the page with, read from its own loadUrl line (MainActivity.kt)."""
    with open(os.path.join(APP_SRC, "MainActivity.kt"), encoding="utf-8") as f:
        lines = [ln for ln in f if "loadUrl(" in ln and "native=1" in ln]
    assert len(lines) == 1, f"MainActivity.kt's page loadUrl line: found {len(lines)}"
    return re.findall(r"[?&](\w+)=", lines[0])


def test_the_app_case_opens_the_page_as_the_app_does():
    cases = {c[0]: c for c in tnitab.PHONE_CASES}
    _, query, agent, native = cases["app"]
    q = urllib.parse.parse_qs(query.lstrip("?"))
    # (every parameter the app sends, and only those, beside the token every page here takes: an app that adds one turns
    # this red, so the harness learns it)
    assert sorted(k for k in q if k != "token") == sorted(app_load_url_keys())
    assert q["token"] == [tnitab.TOKEN] and q["native"] == ["1"] and q["path"] == ["home"]
    with open(os.path.join(ROOT, "android", "app", "build.gradle.kts"), encoding="utf-8") as f:
        version = re.search(r'versionName = "([\d.]+)"', f.read())
    assert version is not None and q["app"] == [version.group(1)]     # (the version the app itself reports)
    with open(os.path.join(APP_SRC, "Primitives.kt"), encoding="utf-8") as f:
        protocol = re.search(r"const val PROTOCOL = (\d+)", f.read())
    assert protocol is not None and q["prims"] == [protocol.group(1)]
    # (the version is the one the page shows beside its title: a plain dotted one)
    assert all(p.isdigit() for p in tnitab.APP_VERSION.split("."))
    # (an Android WebView says so in its user agent: Android, and `; wv)`)
    assert "Android" in agent and "; wv)" in agent and "Mobile" in agent
    assert native is True


def test_the_browser_phone_case_stays_a_browser_page():
    cases = {c[0]: c for c in tnitab.PHONE_CASES}
    _, query, agent, native = cases["phone"]
    assert urllib.parse.parse_qs(query.lstrip("?")) == {"token": [tnitab.TOKEN]}
    assert agent is None and native is False


def test_each_case_has_its_own_still():
    assert len({c[0] for c in tnitab.PHONE_CASES}) == len(tnitab.PHONE_CASES) == 2
