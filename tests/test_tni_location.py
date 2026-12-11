"""A redirect from Tokens Not Included keeps its target behind `/tni/` (server.tni_location), pure.

The colony tab proxies TNI under `/tni/`, and the proxy used to drop `Location`, so a 3xx from TNI reached the
browser with nowhere to go. Every target is put under the prefix and resolved, as the browser will resolve it,
against the path the browser asked for; it is sent only if where it lands is still under `/tni/`. Anything that
would send CB's origin to another host, or to CB's own paths, is never sent. The proxy's wiring is held through the
real app in test_tni_proxy.py.
"""
import pytest

from command_bridge.server import TNI_PREFIX, tni_location

UP = "http://127.0.0.1:8790"


@pytest.mark.parametrize("at, loc, want", [
    ("/tni/", "./?agents=demo-work", "/tni/?agents=demo-work"),
    ("/tni/", "?agents=demo-work", "/tni/?agents=demo-work"),
    ("/tni/", "art/x.webp", "/tni/art/x.webp"),
    ("/tni/x", "#top", "/tni/x#top"),
    ("/tni/a/b", "../c", "/tni/c"),
    ("/tni/a/b", "./c/../d", "/tni/a/d"),
])
def test_a_relative_target_lands_where_the_browser_would_resolve_it(at, loc, want):
    assert tni_location(loc, UP, at) == want


@pytest.mark.parametrize("loc, want", [
    ("/", "/tni/"),
    ("/?agents=demo-work", "/tni/?agents=demo-work"),
    ("/art/x.webp", "/tni/art/x.webp"),
    ("/world?agents=a&lapse=4#f", "/tni/world?agents=a&lapse=4#f"),
])
def test_a_rooted_target_moves_under_the_prefix(loc, want):
    assert tni_location(loc, UP, "/tni/") == want
    assert want.startswith(TNI_PREFIX)


@pytest.mark.parametrize("loc, want", [
    ("http://127.0.0.1:8790/?agents=demo-work", "/tni/?agents=demo-work"),
    ("HTTP://127.0.0.1:8790/art/x.webp", "/tni/art/x.webp"),
    ("http://127.0.0.1:8790", "/tni/"),
    # (G2: a // path on TNI's own origin is a path, not a host: it stays under the prefix)
    ("http://127.0.0.1:8790//evil.example/x", "/tni/evil.example/x"),
])
def test_a_target_on_tnis_own_origin_moves_under_the_prefix(loc, want):
    assert tni_location(loc, UP, "/tni/") == want


# G1 (mizar): a target that climbs out of the prefix lands on Command Bridge's own paths
@pytest.mark.parametrize("at, loc", [
    ("/tni/a/b", "../../api/status"),
    ("/tni/", "../status"),
    ("/tni/", "/../status"),
    ("/tni/", "http://127.0.0.1:8790/../status"),
    ("/tni/a/b", "%2e%2e/%2e%2e/status"),          # an encoded dot, which a browser decodes before resolving
    ("/tni/a/b", "%2E%2E/%2E%2E/status"),
])
def test_a_target_that_leaves_the_prefix_is_never_sent(at, loc):
    assert tni_location(loc, UP, at) is None


@pytest.mark.parametrize("loc", [
    "http://evil.example/",            # another host
    "https://127.0.0.1:8790/",         # another scheme, same host
    "http://127.0.0.1:8791/",          # another port
    "//evil.example/x",                # protocol-relative
    "/\\evil.example/x",               # a backslash a browser reads as a slash
    "\\\\evil.example/x",
    "javascript:alert(1)",             # another scheme altogether
    "/x\r\nSet-Cookie: a=b",           # a control character
    "",
    "   ",
])
def test_a_target_off_tni_is_never_sent(loc):
    assert tni_location(loc, UP, "/tni/") is None
