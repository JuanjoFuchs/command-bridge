"""Skip a browser test only when Playwright itself could not start a browser; any other error fails the test.

Every browser test used to catch `Exception` around its launch and skip as "no chromium". That turned a NameError into
a skip: e86d2c9 put test_look_reads_documents.py's browser_low import inside its docstring, and its three tests skipped
on every machine until a Linux cloud run read the skip message (fixed in 3ca7ea3). A missing or mismatched browser
raises Playwright's `Error` ("Executable doesn't exist"), the one case that means this machine has no browser.
"""
from __future__ import annotations

from typing import NoReturn

import pytest


def no_chromium(exc: BaseException) -> NoReturn:
    """Call from the `except` around a browser launch: skips on Playwright's own error, re-raises anything else."""
    from playwright.sync_api import Error  # the same class async_api exports

    if isinstance(exc, Error):
        pytest.skip(f"no chromium: {exc}")
    raise exc
