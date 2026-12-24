"""Nothing may reach PyPI without the suite passing first.

CI was red for five consecutive pushes across four releases and every one of them published
anyway. Not because anybody overrode anything — because CI triggers on `push: branches` and the
release workflow triggers on `push: tags`, so they are two unrelated runs and neither can see the
other. The tag was sufficient on its own.

PyPI has no unpublish. That makes this the one gate in the project where "we will notice" is not
an acceptable control, so it is asserted here rather than trusted to a convention.
"""
import os
import subprocess
import sys

import pytest

yaml = pytest.importorskip("yaml", reason="PyYAML is a dev dependency")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RELEASE = os.path.join(ROOT, ".github", "workflows", "release.yml")


@pytest.fixture(scope="module")
def workflow():
    if not os.path.exists(RELEASE):
        pytest.skip("no release workflow in this checkout")
    with open(RELEASE, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _publishing_jobs(workflow):
    """Any job that talks to an index. Found by what it runs, not by name — a renamed job must
    not slip out from under this."""
    out = {}
    for name, job in workflow.get("jobs", {}).items():
        blob = str(job)
        if "pypa/gh-action-pypi-publish" in blob or "twine upload" in blob or "npm publish" in blob:
            out[name] = job
    return out


def test_the_release_workflow_runs_the_tests(workflow):
    jobs = workflow.get("jobs", {})
    assert "test" in jobs, "the release workflow must run the suite itself"
    steps = str(jobs["test"])
    assert "pytest" in steps, "a gate that does not run pytest is not a gate"
    assert "ruff" in steps, "lint too — CI's red runs included lint failures"


def test_every_publishing_job_waits_for_the_tests(workflow):
    """THE REGRESSION. A publish step with no `needs: test` above it is the exact configuration
    that shipped four releases on a red suite."""
    publishers = _publishing_jobs(workflow)
    assert publishers, "no publishing job found — has this workflow been restructured?"

    jobs = workflow.get("jobs", {})
    for name, job in publishers.items():
        needs = job.get("needs") or []
        if isinstance(needs, str):
            needs = [needs]
        # Either it waits on the gate directly or on something that does. One hop is all this
        # project's graph has ever been.
        chain = set(needs)
        for dep in list(needs):
            dep_needs = jobs.get(dep, {}).get("needs") or []
            chain.update([dep_needs] if isinstance(dep_needs, str) else dep_needs)
        assert "test" in chain, f"job `{name}` can publish without the suite passing"


def _needs(job):
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else needs


def test_every_publishing_job_waits_for_the_windows_bundle(workflow):
    """PyPI has no unpublish, so a bundle that doesn't start stops the release before anything is public."""
    for name, job in _publishing_jobs(workflow).items():
        assert "build-windows-bundle" in _needs(job), f"job `{name}` can publish before the Windows bundle is proven"
    assert _needs(workflow["jobs"]["create-release"]) == list(_publishing_jobs(workflow))


def test_the_windows_bundle_is_started_before_it_is_zipped(workflow):
    steps = [str(s.get("run", "")) for s in workflow["jobs"]["build-windows-bundle"]["steps"]]
    at = {what: next(i for i, s in enumerate(steps) if what in s) for what in ("PyInstaller", "bundle_smoke.py", "Compress-Archive")}
    assert at["PyInstaller"] < at["bundle_smoke.py"] < at["Compress-Archive"]
    assert not any("|| true" in s for s in steps if "bundle_smoke.py" in s)


def test_the_windows_bundle_takes_the_files_our_page_and_its_engines_open(workflow):
    """PyInstaller never packs a file a package opens itself unless the package is named."""
    build = next(str(s["run"]) for s in workflow["jobs"]["build-windows-bundle"]["steps"] if "PyInstaller" in str(s.get("run")))
    for package in ("command_bridge", "faster_whisper", "kokoro_onnx", "piper_tts"):
        assert f"--collect-data {package} " in build
    assert "--collect-all espeakng_loader " in build           # (a library of its own beside its data)


def test_the_windows_bundle_is_made_to_speak_with_each_voice_it_holds(workflow):
    said = next(str(s["run"]) for s in workflow["jobs"]["build-windows-bundle"]["steps"] if "bundle_smoke.py" in str(s.get("run")))
    assert "--speak kokoro" in said and "--speak piper" in said


def test_only_the_publishing_job_may_ask_for_the_publishing_identity(workflow):
    """`id-token: write` is what PyPI trusts. No other job has it, nor the whole workflow, nor by `write-all`."""
    may = {name for name, job in workflow["jobs"].items()
           if job.get("permissions") == "write-all" or (job.get("permissions") or {}).get("id-token") == "write"}
    assert may == set(_publishing_jobs(workflow)) == {"publish"}
    assert workflow["permissions"] == {"contents": "read"}, "what a job that names no permissions of its own gets"


def _step(workflow, job, has):
    (step,) = [s for s in workflow["jobs"][job]["steps"] if has in str(s.get("run"))]
    return step


@pytest.mark.skipif(sys.platform != "linux", reason="the two steps run on ubuntu, with its sha256sum")
@pytest.mark.parametrize("change, passes", [
    (None, True), ("replaced", False), ("added", False), ("missing", False), ("no sums", False)])
def test_what_is_published_is_what_was_built(workflow, tmp_path, change, passes):
    """The workflow's own two steps: the sums written by the build, then checked on what the publishing job was handed."""
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in ("a-1.0.tar.gz", "a-1.0-py3-none-any.whl"):
        (dist / name).write_bytes(name.encode())
    out = tmp_path / "out"

    def sh(step, **env):
        return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], **env}).returncode
    assert sh(_step(workflow, "build-packages", "sha256sum"), GITHUB_OUTPUT=str(out)) == 0
    assert workflow["jobs"]["build-packages"]["outputs"]["sums"] == "${{ steps.sums.outputs.sums }}"
    first, *sums, last = out.read_text(encoding="utf-8").splitlines()
    assert first == f"sums<<{last}" and len(sums) == 2
    if change == "replaced":
        (dist / "a-1.0.tar.gz").write_bytes(b"other")
    elif change == "added":
        (dist / "b-1.0.tar.gz").write_bytes(b"other")
    elif change == "missing":
        (dist / "a-1.0.tar.gz").unlink()
    check = _step(workflow, "publish", "sha256sum")
    assert check["env"]["SUMS"] == "${{ needs.build-packages.outputs.sums }}"
    assert (sh(check, SUMS="" if change == "no sums" else "\n".join(sums)) == 0) is passes
    steps = [str(s.get("run") or s.get("uses")) for s in workflow["jobs"]["publish"]["steps"]]
    assert steps.index(check["run"]) < next(i for i, s in enumerate(steps) if "gh-action-pypi-publish" in s)
