"""command-bridge — a command bridge between a phone browser and the agent that started it."""

# 🔴 BEFORE ANY IMPORT THAT COULD LOAD NUMPY: numpy's OpenBLAS reserves one 32 MB buffer per worker thread the moment
# numpy loads, one per logical CPU (20 on his machine: 640 MB of commit, about 1 MB ever touched; found by the census
# in scripts/kokoro_mem_probe.py). Commit is what runs out when the machine stalls. The server's heavy maths runs in onnxruntime, not
# BLAS, so a few BLAS threads are enough (BLAS_THREADS, chosen by timing the server's numpy paths). setdefault: an
# explicit OPENBLAS_NUM_THREADS in the environment still wins. Every entry point imports this package first.
import os as _os

BLAS_THREADS = "2"     # scripts/blas_paths_bench.py: 1 thread made vision.dhash 8.5 pct slower; 2 slowed no path
_os.environ.setdefault("OPENBLAS_NUM_THREADS", BLAS_THREADS)

from importlib.metadata import PackageNotFoundError  # noqa: E402
from importlib.metadata import version as _pkg_version  # noqa: E402

try:
    __version__ = _pkg_version("command-bridge")
except PackageNotFoundError:      # a source tree that was never installed
    __version__ = "0.0.0+source"

__all__ = ["__version__"]

# READ FROM PACKAGE METADATA, never hardcoded. This was a literal string, and it drifted the
# first time it could: `pip install command-bridge` fetched 0.1.1 while `describe` reported 0.1.0,
# so the tool misreported itself to the one caller that parses it. `describe` is a contract an
# agent reads, and a wrong version there is worse than a missing one — it is a confident answer
# that sends someone to the wrong changelog.
#
# pyproject.toml is now the single source (NFR3), and the release workflow already refuses to
# build when the git tag disagrees with it. One number, checked at the one place it can be wrong.
#
# The fallback covers running from a clone that was never `pip install -e`'d. It is deliberately
# not a guess at the real version: `0.0.0+source` is obviously not a release, where a stale
# hardcoded number looks exactly like one.
