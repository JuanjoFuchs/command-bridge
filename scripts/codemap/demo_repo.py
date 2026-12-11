"""A generated repo for the code map's tests and shots (rigs read generated data only): a made-up shop with a base
commit, one commit in the "session", an uncommitted edit deep in a long file, and a new file. No file, name or line of
anyone's real work.

    make(root) -> (paths edited in the session, the session's start)
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

T0 = 1_700_000_000

PRICING = '"""Prices."""\nTAX = 8\n\n\ndef with_tax(x):\n    return x + x * TAX // 100\n' + "".join(
    f"\n\ndef helper{i}(x):\n    return x + {i}\n" for i in range(30))
CART = '"""A cart."""\nfrom shop.pricing import TAX\n\n\ndef total(lines):\n    return sum(lines)\n'
COUPONS = "from shop.cart import total\n\n\ndef off(lines):\n    return total(lines) - 1\n"


def git(root: Path, *args: str, at: int | None = None) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    if at is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{at} +0000"
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True, env=env).stdout


def make(root: Path) -> tuple[list[str], float]:
    """Build the repo in `root` (created). Returns the files the session edited, newest first, and its start."""
    (root / "shop").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "shop" / "__init__.py").write_text("", encoding="utf-8")
    (root / "shop" / "pricing.py").write_text(PRICING, encoding="utf-8")
    (root / "shop" / "cart.py").write_text(CART, encoding="utf-8")
    (root / "README.md").write_text("shop\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "base", at=T0)
    # the session starts at T0 + 100: it commits one change to cart.py ...
    (root / "shop" / "cart.py").write_text(CART.replace(
        "from shop.pricing import TAX", "from shop.pricing import TAX, with_tax").replace(
        "    return sum(lines)", "    return with_tax(sum(lines))"), encoding="utf-8")
    git(root, "commit", "-qam", "cart uses with_tax", at=T0 + 200)
    # ... then leaves pricing.py edited (one line changed in a long file) and a new file, uncommitted
    (root / "shop" / "pricing.py").write_text(PRICING.replace("TAX = 8", "TAX = 9"), encoding="utf-8")
    (root / "shop" / "coupons.py").write_text(COUPONS, encoding="utf-8")
    edited = ["shop/coupons.py", "shop/pricing.py", "shop/cart.py"]
    return [os.path.normpath(str(root / p)).replace("\\", "/") for p in edited], T0 + 100
