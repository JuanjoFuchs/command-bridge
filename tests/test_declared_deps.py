"""Every package the code imports is one a fresh install gets: declared in pyproject, as a dependency or an extra.

vela: psutil is imported by command_bridge (companion.port_holder) and declared nowhere, so it
worked only in a venv that happened to carry it. pyproject's own comments record the same defect twice before
(kokoro-onnx, and `turn` before 0.2.1: "a backend and its extra land in one commit"). This reads every import in the
package, so the next one is caught when it lands, not on a clean install.
"""
import ast
import pathlib
import re
import sys

import pytest

tomllib = pytest.importorskip("tomllib")     # 3.11+; the package supports 3.10, where this check is skipped

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "command_bridge"

# import name -> distributions that provide it, where the two names differ
DIST = {"faster_whisper": {"faster-whisper"}, "kokoro_onnx": {"kokoro-onnx"}, "sherpa_onnx": {"sherpa-onnx"},
        "onnxruntime": {"onnxruntime", "onnxruntime-gpu"}, "piper": {"piper-tts"}}
# imported directly, guaranteed by a declared dependency that requires it: (provider, why)
TRANSITIVE = {"yarl": ("aiohttp", "aiohttp requires yarl; server.py builds its URLs")}
# imported only as a fallback behind a declared dependency, never needed on a fresh install: module -> (files, why)
FALLBACK = {"pip": ({"launcher.py"}, "pip's vendored distlib, tried only when the declared distlib is missing (a "
                                     "checkout installed before it was declared); the same reason as in "
                                     "test_remedies_are_real")}


def _imports() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for f in PKG.rglob("*.py"):
        for n in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(n, ast.Import):
                names = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.level == 0 and n.module:
                names = [n.module]
            else:
                continue
            for m in names:
                top = m.split(".")[0]
                if top not in sys.stdlib_module_names and top not in ("command_bridge", "__future__"):
                    out.setdefault(top, set()).add(f.relative_to(PKG).as_posix())
    return out


def _declared() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    reqs = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        reqs += extra
    return {re.split(r"[<>=!~;\[ ]", r, maxsplit=1)[0].strip().lower() for r in reqs}


def test_every_import_is_declared_as_a_dependency_or_an_extra():
    declared = _declared()
    missing = {}
    for mod, files in _imports().items():
        dists = DIST.get(mod, {mod.replace("_", "-").lower()})
        if dists & declared:
            continue
        if mod in TRANSITIVE and TRANSITIVE[mod][0] in declared:
            continue
        if mod in FALLBACK and files <= FALLBACK[mod][0]:
            continue
        missing[mod] = sorted(files)
    assert not missing, f"imported but declared nowhere in pyproject (a fresh install lacks them): {missing}"


def test_psutil_is_a_core_dependency():
    """Not an extra: the companion watch runs on every serve, so every install needs it (vela)."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert any(re.match(r"psutil\b", d) for d in project["dependencies"]), project["dependencies"]
    assert re.search(r"^psutil\b", (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.M)
