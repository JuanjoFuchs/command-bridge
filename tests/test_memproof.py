"""scripts/memproof.py: the 6 h memory proof read from a timing log, on made-up stamps (no server, no model)."""
from __future__ import annotations

import importlib.util
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "scripts", f"{name}.py"))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mp = _load("memproof")
BOOT = "b-1"
H = 3600.0


def mem(at_h: float, private: float, gpu: int = 4000) -> dict:
    """A proc_memory row `at_h` hours into the boot (wall and mono kept in step)."""
    s = int(at_h * H)
    return {"stage": "proc_memory", "server_boot": BOOT, "mono": s, "private_mb": private, "gpu_used_mib": gpu,
            "wall": f"2026-12-01T{8 + s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"}


def first_use(at_h: float) -> dict:
    s = int(at_h * H)
    return {"stage": "engine_loaded", "engine": "asr", "phase": "first_use", "server_boot": BOOT, "mono": s,
            "wall": f"2026-12-01T{8 + s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"}


# the voice warms up, a row at 2700, his first speech at 0.25 h loads the recognizer, then rows every half hour
WARM = [mem(0.0, 1300), mem(0.1, 2700)]
SPOKE = WARM + [first_use(0.25)] + [mem(0.3 + i / 2, 6700 + 10 * i) for i in range(13)]   # 0.3 h .. 6.3 h


def test_before_he_has_spoken_the_proof_has_not_started():
    out = mp.proof(BOOT, WARM)
    assert out["verdict"] == "not_started" and out["baseline"] is None
    assert out["detail"] == "no recognizer first use on this boot (he has not spoken)"


def test_a_first_use_with_no_row_after_it_has_not_started():
    out = mp.proof(BOOT, WARM + [first_use(0.25)])
    assert out["verdict"] == "not_started" and out["detail"] == "no proc_memory row after the recognizer's first use yet"


def test_the_baseline_is_the_first_row_after_the_recognizer_never_the_warm_up():
    out = mp.proof(BOOT, SPOKE)
    assert out["baseline"]["private_mib"] == 6700, "not the 2700 row after the voice's warm-up"
    assert out["line_mib"] == 6700 + 2048


def test_a_row_in_the_same_millisecond_but_before_the_load_is_never_the_baseline():
    """mizar: the wall time has whole milliseconds, so a row stamped just before the recognizer's first use, in
    the same millisecond, read as at or after it. The boot's monotonic clock orders them."""
    fu = first_use(0.25)
    early = dict(mem(0.25, 2800), mono=fu["mono"] - 0.0004, wall=fu["wall"])   # same wall, 0.4 ms before the load
    out = mp.proof(BOOT, WARM + [early, fu] + SPOKE[3:])
    assert out["baseline"]["private_mib"] == 6700, "the first row after the load, not the 2800 one before it"


def test_under_the_line_for_6_h_with_the_servers_own_gpu_under_passes():
    out = mp.proof(BOOT, SPOKE, scans(3780, 3790))
    assert out["verdict"] == "pass" and out["hours"] == 6.0 and out["growth_mib"] == 120
    assert out["highest"]["private_mib"] == 6820


def test_under_the_line_for_6_h_with_the_gpu_unmeasured_is_its_own_verdict_never_a_plain_pass():
    """A run whose GPU nobody measured must say so in the verdict itself, not
    leave it in gpu.rule where a reader of the top line never looks."""
    out = mp.proof(BOOT, SPOKE)
    assert out["verdict"] == "pass_gpu_unmeasured" and out["gpu"]["rule"]["verdict"] == "unmeasured"
    assert "GPU unmeasured" in out["detail"]


def test_under_the_line_short_of_6_h_is_still_running():
    out = mp.proof(BOOT, SPOKE[:-1])
    assert out["verdict"] == "running" and out["hours"] == 5.5


def test_a_row_at_the_line_fails_even_before_6_h():
    out = mp.proof(BOOT, SPOKE[:6] + [mem(3.0, 6700 + 2048)])
    assert out["verdict"] == "fail" and "1 row(s) at or over the 8748 MiB line" in out["detail"]


def test_one_mib_under_the_line_does_not_fail():
    assert mp.proof(BOOT, SPOKE + [mem(6.4, 6700 + 2047)], scans(3780, 3790))["verdict"] == "pass"


def test_the_last_hours_slope():
    # rows 5.3 .. 6.3 h: 6800 -> 6820 over 1 h
    assert mp.proof(BOOT, SPOKE)["slope_last_hour_mib_per_h"] == 20


def test_the_slope_is_the_last_hours_alone_not_the_runs():
    """A step early and flat since: the last hour reads 0, where the whole run would read ~333 MiB/h."""
    stamps = WARM + [first_use(0.25), mem(0.3, 6700), mem(1.3, 7700), mem(2.3, 7700), mem(3.3, 7700)]
    assert mp.proof(BOOT, stamps)["slope_last_hour_mib_per_h"] == 0


def test_a_recycle_reports_private_either_side_of_it():
    g = {"stage": "gpu_recycled", "server_boot": BOOT, "mono": int(2.0 * H), "wall": "2026-12-01T10:00:00",
         "why": "grew 2100 MB over the 4000 MB base", "before_mib": 6100, "after_mib": 4100, "base_mib": 4000}
    stamps = sorted(SPOKE + [g], key=lambda s: s["mono"])
    (r,) = mp.proof(BOOT, stamps)["recycles"]
    assert r["gpu_before_mib"] == 6100 and r["gpu_after_mib"] == 4100
    assert (r["private_before_mib"], r["private_after_mib"]) == (6730, 6740)   # the rows at 1.8 h and 2.3 h


def test_a_recycle_before_the_baseline_is_not_the_proofs():
    g = {"stage": "gpu_recycled", "server_boot": BOOT, "mono": int(0.05 * H), "wall": "x", "before_mib": 1, "after_mib": 1}
    assert mp.proof(BOOT, sorted(SPOKE + [g], key=lambda s: s["mono"]))["recycles"] == []


def test_the_scan_pair_gives_each_and_the_change():
    h0 = {"pid": 7, "totals_mib": {"private_commit": 6351}, "gpu_mib": {"dedicated": 3780}}
    h6 = {"pid": 7, "totals_mib": {"private_commit": 6500}, "gpu_mib": {"dedicated": 3700}}
    out = mp.scan_pair(h0, h6)
    assert out["same_process"] and out["private_commit_change_mib"] == 149 and out["gpu_dedicated_change_mib"] == -80
    assert mp.scan_pair(h0, dict(h6, pid=8))["same_process"] is False


def scans(h0_gpu: int, h6_gpu: int, pid6: int = 7) -> dict:
    return mp.scan_pair({"pid": 7, "totals_mib": {"private_commit": 6351}, "gpu_mib": {"dedicated": h0_gpu}},
                        {"pid": pid6, "totals_mib": {"private_commit": 6400}, "gpu_mib": {"dedicated": h6_gpu}})


def test_another_programs_gpu_step_is_listed_with_the_flat_private_beside_it_and_fails_nothing():
    """Boot d54, 09:56 to 09:57: the whole GPU +1894 MiB, the server's private +7. Not the server's, so no fail."""
    stamps = SPOKE[:4] + [mem(1.6, 6730, gpu=4241), mem(1.65, 6737, gpu=4241 + 1894)] + SPOKE[4:]
    stamps = sorted(stamps, key=lambda s: s["mono"])
    out = mp.proof(BOOT, stamps, scans(3780, 3790))      # the server's own GPU flat: its scans say so
    assert out["verdict"] == "pass"
    (step,) = [s for s in out["gpu"]["steps"] if s["gpu_change_mib"] == 1894]
    assert step["private_change_mib"] == 7
    assert out["gpu"]["whole_baseline_mib"] == 4000 and out["gpu"]["whole_highest_mib"] == 4241 + 1894


def test_a_step_under_300_mib_is_not_listed_and_one_of_300_is():
    stamps = WARM + [first_use(0.25), mem(0.3, 6700, gpu=4000), mem(0.8, 6700, gpu=4299)]
    assert mp.proof(BOOT, stamps)["gpu"]["steps"] == []
    stamps[-1:] = [mem(0.8, 6700, gpu=4300)]
    (step,) = mp.proof(BOOT, stamps)["gpu"]["steps"]
    assert step["gpu_change_mib"] == 300 and step["across_gap"] is False


def test_a_step_across_rows_with_no_gpu_reading_is_listed_and_marked_as_spanning_the_gap():
    """A step that straddles a row nvidia-smi didn't answer was dropped, so the
    biggest move of a run could vanish because one row in the middle had no reading."""
    stamps = WARM + [first_use(0.25), mem(0.3, 6700, gpu=4299), dict(mem(0.8, 6700), gpu_used_mib=None),
                     dict(mem(1.3, 6750), gpu_used_mib=None), mem(1.8, 6800, gpu=5000)]
    (step,) = mp.proof(BOOT, stamps)["gpu"]["steps"]
    assert step["gpu_change_mib"] == 701 and step["across_gap"] is True and step["rows_without_gpu"] == 2
    assert step["private_change_mib"] == 100 and (step["from"], step["to"]) == (stamps[3]["wall"], stamps[-1]["wall"])


def test_a_step_after_a_gap_has_closed_is_not_marked_as_spanning_it():
    stamps = WARM + [first_use(0.25), mem(0.3, 6700, gpu=4000), dict(mem(0.8, 6700), gpu_used_mib=None),
                     mem(1.3, 6700, gpu=4100), mem(1.8, 6700, gpu=4500)]
    (step,) = mp.proof(BOOT, stamps)["gpu"]["steps"]
    assert step["gpu_change_mib"] == 400 and step["across_gap"] is False and "rows_without_gpu" not in step


def test_the_servers_own_gpu_grown_2048_fails_with_private_under_the_line():
    out = mp.proof(BOOT, SPOKE, scans(3780, 3780 + 2048))
    assert out["verdict"] == "fail" and out["gpu"]["rule"]["verdict"] == "fail"
    assert out["detail"] == "the server's own GPU grew 2048 MiB, at or over 2048"


def test_the_servers_own_gpu_grown_2047_is_under():
    """Boot d54's own pair was 3780 -> 4832 (+1052): under."""
    out = mp.proof(BOOT, SPOKE, scans(3780, 3780 + 2047))
    assert out["verdict"] == "pass" and out["gpu"]["rule"] == {
        "verdict": "under", "change_mib": 2047, "detail": "the server's own GPU grew 2047 MiB, under 2048"}


def test_the_gpu_rule_is_unmeasured_without_scans_or_across_two_processes():
    assert mp.proof(BOOT, SPOKE)["gpu"]["rule"]["verdict"] == "unmeasured"
    out = mp.proof(BOOT, SPOKE, scans(3780, 9000, pid6=8))
    assert out["gpu"]["rule"]["verdict"] == "unmeasured" and out["verdict"] == "pass_gpu_unmeasured"


# ---- fix 3: the rule reads gpu_own_mib from the log row by row, no vmscan pair needed -----------------------------

def own(rows, values):
    """The rows with `gpu_own_mib` set, one value per row (None = the counter had no reading then)."""
    return [r if v is ... else dict(r, **({"gpu_own_mib": v} if v is not None else {})) for r, v in zip(rows, values, strict=False)]


SPOKE_OWN = WARM + [first_use(0.25)] + own([mem(0.3 + i / 2, 6700 + 10 * i) for i in range(13)],
                                           [None] + [3780 + 10 * i for i in range(12)])


def test_with_own_readings_in_the_log_the_rule_needs_no_scans_and_passes():
    out = mp.proof(BOOT, SPOKE_OWN)
    rule = out["gpu"]["rule"]
    assert out["verdict"] == "pass" and rule["verdict"] == "under" and rule["source"] == "log"
    assert (rule["base_mib"], rule["latest_mib"], rule["readings"]) == (3780, 3890, 12), "base: the first own reading"
    assert rule["base_wall"] == SPOKE_OWN[4]["wall"], "the baseline row had none (the counter still opening)"


def test_any_own_reading_2048_over_its_base_fails_even_if_the_last_comes_back():
    rows = own(SPOKE_OWN[3:], [..., ..., ..., ..., ..., 3780 + 2048, ..., ..., ..., ..., ..., ..., ...])
    out = mp.proof(BOOT, SPOKE_OWN[:3] + rows)
    assert out["verdict"] == "fail" and out["gpu"]["rule"]["verdict"] == "fail"
    assert "2048 over its 3780 MiB base" in out["detail"]


def test_2047_over_is_under():
    rows = own(SPOKE_OWN[3:], [..., ..., ..., ..., ..., 3780 + 2047, ..., ..., ..., ..., ..., ..., ...])
    assert mp.proof(BOOT, SPOKE_OWN[:3] + rows)["gpu"]["rule"]["verdict"] == "under"


def test_the_log_is_read_before_the_scans_and_the_scans_only_without_it():
    out = mp.proof(BOOT, SPOKE_OWN, scans(3780, 3780 + 5000))
    assert out["gpu"]["rule"]["source"] == "log" and out["verdict"] == "pass"
    assert mp.proof(BOOT, SPOKE, scans(3780, 3780 + 5000))["gpu"]["rule"]["verdict"] == "fail"


def test_an_own_counter_that_first_answers_late_says_its_base_is_late_and_the_span_before_unmeasured():
    """When the first own reading comes well after the baseline, the GPU before
    it was never measured; the detail says so rather than reading as a whole run under its line."""
    rows = own([mem(0.3 + i / 2, 6700 + 10 * i) for i in range(13)], [None] * 5 + [3780 + 10 * i for i in range(8)])
    out = mp.proof(BOOT, WARM + [first_use(0.25)] + rows)
    rule = out["gpu"]["rule"]
    assert rule["verdict"] == "under" and rule["late"] == {"rows_unmeasured": 5, "hours": 2.5,
                                                           "from": rows[0]["wall"], "to": rows[5]["wall"]}
    assert "base is late" in rule["detail"] and "2.5 h before it unmeasured" in rule["detail"]
    assert out["verdict"] == "pass_gpu_partly_measured", "the top line says it, not only gpu.rule"
    assert "GPU partly measured" in out["detail"]


def test_one_row_without_an_own_reading_is_the_counter_opening_not_a_late_base():
    """The counter opens on its own thread at boot, so the baseline row may miss it on any boot."""
    out = mp.proof(BOOT, SPOKE_OWN)                    # the baseline row alone has no own reading
    assert "late" not in out["gpu"]["rule"] and out["verdict"] == "pass"
    rows = own([mem(0.3 + i / 2, 6700) for i in range(14)], [None, None] + [3780] * 12)
    out = mp.proof(BOOT, WARM + [first_use(0.25)] + rows)
    assert out["gpu"]["rule"]["late"]["rows_unmeasured"] == 2 and out["verdict"] == "pass_gpu_partly_measured"


def test_a_first_own_reading_on_the_baseline_row_is_not_late():
    rows = own([mem(0.3 + i / 2, 6700) for i in range(3)], [3780, 3790, 3800])
    rule = mp.proof(BOOT, WARM + [first_use(0.25)] + rows)["gpu"]["rule"]
    assert "late" not in rule and "late" not in rule["detail"]


def test_rows_with_no_gpu_reading_before_the_first_one_are_no_gap():
    """A run that opens without nvidia-smi has rows that were never BETWEEN two readings,
    so its first step is not across a gap."""
    stamps = WARM + [first_use(0.25), dict(mem(0.3, 6700), gpu_used_mib=None), dict(mem(0.8, 6700), gpu_used_mib=None),
                     mem(1.3, 6700, gpu=4000), mem(1.8, 6700, gpu=4500)]
    (step,) = mp.proof(BOOT, stamps)["gpu"]["steps"]
    assert step["gpu_change_mib"] == 500 and step["across_gap"] is False and "rows_without_gpu" not in step


def test_an_own_reading_before_the_baseline_is_not_the_rules_base():
    early = dict(WARM[1], gpu_own_mib=1000)          # the warm-up row, before his first speech
    out = mp.proof(BOOT, [WARM[0], early] + SPOKE_OWN[2:])
    assert out["gpu"]["rule"]["base_mib"] == 3780


def test_a_private_fail_keeps_its_own_detail_when_the_gpu_also_fails():
    out = mp.proof(BOOT, SPOKE[:6] + [mem(3.0, 6700 + 2048)], scans(3780, 9000))
    assert out["verdict"] == "fail" and out["detail"].startswith("1 row(s) at or over the 8748 MiB line")


def _log(tmp_path, stamps):
    other = [dict(s, server_boot="old") for s in SPOKE]
    (tmp_path / "s.timing.jsonl").write_text(
        "\n".join(json.dumps(s) for s in other + stamps) + "\n{not json\n", encoding="utf-8")


def test_the_command_reads_the_newest_boot_and_the_scans(tmp_path, capsys):
    _log(tmp_path, SPOKE[:-1])
    h0, h6 = tmp_path / "h0.json", tmp_path / "h6.json"
    h0.write_text(json.dumps({"pid": 7, "totals_mib": {"private_commit": 6351}, "gpu_mib": {"dedicated": 3780}}))
    h6.write_text(json.dumps({"pid": 7, "totals_mib": {"private_commit": 6400}, "gpu_mib": {"dedicated": 3790}}))
    code = mp.main(["--sessions", str(tmp_path), "--session", "s", "--h0", str(h0), "--h6", str(h6)])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["boot"] == BOOT and out["verdict"] == "running"
    assert out["scans"]["private_commit_change_mib"] == 49


def test_the_command_reads_a_named_boot_and_exits_1_on_a_fail(tmp_path, capsys):
    _log(tmp_path, [first_use(0.0), mem(0.1, 5000), mem(1.0, 9000)])
    assert mp.main(["--sessions", str(tmp_path), "--session", "s"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "fail"
    assert mp.main(["--sessions", str(tmp_path), "--session", "s", "--boot", "old"]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"] == "pass_gpu_unmeasured", "no scans: not a plain pass"


def test_the_command_fails_on_the_scans_own_gpu_growth(tmp_path, capsys):
    _log(tmp_path, SPOKE)
    h0, h6 = tmp_path / "h0.json", tmp_path / "h6.json"
    h0.write_text(json.dumps({"pid": 7, "totals_mib": {"private_commit": 6351}, "gpu_mib": {"dedicated": 3780}}))
    h6.write_text(json.dumps({"pid": 7, "totals_mib": {"private_commit": 6400}, "gpu_mib": {"dedicated": 5900}}))
    assert mp.main(["--sessions", str(tmp_path), "--session", "s", "--h0", str(h0), "--h6", str(h6)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["verdict"] == "fail" and out["gpu"]["rule"]["change_mib"] == 2120
