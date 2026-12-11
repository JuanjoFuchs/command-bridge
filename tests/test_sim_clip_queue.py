"""The clip-queue simulation (scripts/sim_clip_queue.py): a seed is a timeline, and the same seed is the same timeline.

The simulation is a research tool first (step 4 of the TLA+ trial), so its findings live in its report, not here.
What a test can hold is what makes those findings usable: a seed replays exactly, so a violation it reports can be
traced and handed to a fix as `--seed N --trace`.
"""
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("sim_clip_queue", os.path.join(ROOT, "scripts", "sim_clip_queue.py"))
assert _spec and _spec.loader
sim = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sim)


def test_the_same_seed_replays_the_same_timeline():
    a, b = sim.one(3, False), sim.one(3, False)
    assert a.lines and a.digest() == b.digest()


def test_different_seeds_are_different_worlds():
    assert sim.one(3, False).digest() != sim.one(4, False).digest()


def test_every_clip_said_is_judged():
    s = sim.one(5, True)
    assert s.said, "the world said something"
    judged = {cid for rule, cid, _ in s.violations if rule == "1"}
    for cid, info in s.said.items():
        assert info["dropped"] or s.full[cid] or cid in s.cut or cid in judged, cid
