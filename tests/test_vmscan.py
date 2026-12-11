"""scripts/vmscan.py: what a live process's committed memory is made of, read without pausing it.

The summary is pure, so made-up regions pin its arithmetic; one scan of this test's own process (Windows only)
proves the walk reads a real address space. No server, no browser, no model.
"""
import importlib.util
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("vmscan", os.path.join(ROOT, "scripts", "vmscan.py"))
assert _spec and _spec.loader
vm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vm)

MiB = 1024 * 1024
C, R = vm.MEM_COMMIT, vm.MEM_RESERVE
P, IMG, M = vm.MEM_PRIVATE, vm.MEM_IMAGE, vm.MEM_MAPPED


def _r(alloc, size_mib, state=C, kind=P):
    return {"base": alloc, "alloc_base": alloc, "size": int(size_mib * MiB), "state": state, "type": kind}


ROWS = [
    *[_r(0x1000_0000 + i * 0x0400_0000, 64) for i in range(3)],     # three untouched 64 MiB pool blocks
    _r(0x9000_0000, 4), _r(0x9000_0000, 12, state=R),                # a heap: 4 committed of a 16 MiB span
    _r(0xA000_0000, 0.25),                                           # a small buffer
    _r(0xE000_0000, 32),                                             # an array between the bucket edges
    _r(0xB000_0000, 100, kind=IMG),                                  # a DLL: not private commit
    _r(0xC000_0000, 2, kind=M),                                      # a mapped file
    _r(0xD000_0000, 1000, state=R),                                  # reserved only, never committed
]


def test_totals_split_private_image_mapped_and_reserved():
    s = vm.summarize(ROWS)
    assert s["totals_mib"] == {"private_commit": 228, "image_commit": 100, "mapped_commit": 2,
                               "private_reserved_only": 1012}


def test_private_commit_by_allocation_size():
    s = vm.summarize(ROWS)
    assert s["private_commit_by_allocation_mib"] == {"<1": 0, "1-16": 4, "16-256": 224, ">=256": 0}
    assert s["allocations"] == 6, "only allocations with something committed"


def test_a_pool_in_fixed_blocks_shows_as_its_common_size():
    s = vm.summarize(ROWS)
    assert s["common_sizes_mib"][0] == {"mib": 64.0, "count": 3}


def test_top_is_biggest_first_with_its_span():
    s = vm.summarize(ROWS, top=5)
    assert [t["commit_mib"] for t in s["top"]] == [64.0, 64.0, 64.0, 32.0, 4.0]
    heap = s["top"][4]
    assert heap["span_mib"] == 16.0 and heap["regions"] == 1


@pytest.mark.skipif(sys.platform != "win32", reason="VirtualQueryEx is Windows")
def test_a_real_scan_of_this_process_reads_its_own_memory():
    s = vm.summarize(vm.regions(os.getpid()))
    assert s["totals_mib"]["private_commit"] > 1 and s["totals_mib"]["image_commit"] > 1   # python's own DLLs


def test_the_gpu_counters_take_this_pid_s_instances_only():
    """`pid_1220*` also matched pid 12200's and 1220x's instances and summed their memory."""
    import fnmatch
    paths = vm.gpu_counter_paths(1220)
    assert paths == ["\\GPU Process Memory(pid_1220_*)\\Dedicated Usage",
                     "\\GPU Process Memory(pid_1220_*)\\Shared Usage"]
    pattern = paths[0].split("(")[1].split(")")[0]
    assert fnmatch.fnmatch("pid_1220_luid_0x00000000_0x0000D1C5_phys_0", pattern)
    assert not fnmatch.fnmatch("pid_12200_luid_0x00000000_0x0000D1C5_phys_0", pattern)
    assert not fnmatch.fnmatch("pid_12201_luid_0x00000000_0x0000D1C5_phys_0", pattern)


def test_gpu_mib_asks_windows_for_those_paths_and_sums_what_answers(monkeypatch):
    seen = {}

    def run(cmd, **_):
        seen["q"] = cmd[-1]
        return type("R", (), {"stdout": "dedicated usage=2097152\nshared usage=1048576\n"})()
    monkeypatch.setattr(vm.subprocess, "run", run)
    assert vm.gpu_mib(1220) == {"dedicated": 2, "shared": 1}
    assert all(f"'{p}'" in seen["q"] for p in vm.gpu_counter_paths(1220)) and "pid_1220*" not in seen["q"]


def test_main_needs_a_pid_or_server_and_never_guesses_the_server(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows")
    monkeypatch.setattr(vm, "server_pid", lambda: pytest.fail("no pid and no --server must not look the server up"))
    with pytest.raises(SystemExit) as e:
        vm.main([])
    assert e.value.code == 2                                         # argparse's usage error
