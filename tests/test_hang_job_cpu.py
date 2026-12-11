"""The hang alarm's background-job gap (vela): a lane whose background job of its own is a
script waiting with no limit (the 40-minute hang) was given an hour, so it never fired. Now a job found among the
processes (by start time, command name and script) whose tree used under JOB_IDLE_CPU_S over the 15 minutes is a hang
at 15 minutes; a busy job, one not found, or one found twice keeps the hour. A faked process table; no machine read.
"""
import pytest

from command_bridge import alerts, config, jobcpu, server


@pytest.fixture(autouse=True)
def _fresh_seen():
    """Each test reads the machine as a first tick would: nothing kept from another test's processes."""
    jobcpu._SEEN.clear()
    yield
    jobcpu._SEEN.clear()

T0 = 1_000_000.0
JOB = {"tool": "Bash", "command": "python", "sub": None, "target": "scripts/save_check.py",
       "rel": "scripts/save_check.py", "t": T0}     # TNI's job fields (regulus: t is the call's own record time)
WRAP = ("C:\\Program Files\\Git\\bin\\bash.exe -c \"source /c/x/snapshot.sh && eval 'python "
        "scripts/save_check.py --cohort a' < /dev/null\"")


def _proc(pid, ppid, created, cmdline, cpu=0.0):
    return {"pid": pid, "ppid": ppid, "created": created, "cmdline": cmdline, "cpu_s": cpu}


def _table(cpu=0.0, created=T0 + 0.4):
    return [_proc(1, 0, T0 - 5000, "claude.exe --session-id abc"),
            _proc(10, 99, created, WRAP),                                   # the harness's shell (its parent gone)
            _proc(11, 10, created + 0.1, WRAP.replace("bin\\bash", "usr\\bin\\bash")),   # the bash it runs
            _proc(12, 11, created + 1.3, "python scripts/save_check.py --cohort a", cpu),  # the script itself
            _proc(20, 1, T0 - 10, "python other.py")]                      # a stranger


# ---------------------------------------------------------------------- finding the job's process
def test_the_topmost_match_is_the_job_and_its_tree_is_everything_under_it():
    m = jobcpu.match(JOB, _table())
    assert m == {"state": "matched", "root": 10, "pids": [10, 11, 12]}


def test_a_process_started_outside_the_slack_is_not_the_job():
    assert jobcpu.match(JOB, _table(created=T0 + config.JOB_MATCH_SLACK_S + 1))["state"] == "unmatched"


def test_the_same_command_on_another_script_is_not_the_job():
    other = [_proc(30, 99, T0 + 0.2, "bash -c \"python scripts/other.py\"")]
    assert jobcpu.match(JOB, other)["state"] == "unmatched"


def test_two_separate_matches_are_ambiguous_and_name_both():
    twice = _table() + [_proc(40, 98, T0 + 0.9, WRAP)]
    assert jobcpu.match(JOB, twice) == {"state": "ambiguous", "roots": [10, 40]}


def test_a_job_record_without_a_time_or_a_command_is_unknown():
    assert jobcpu.match({**JOB, "t": None}, _table())["state"] == "unknown"
    assert jobcpu.match({"tool": "Bash", "t": T0}, _table())["state"] == "unknown"


def test_quotes_and_backslashes_the_harness_adds_do_not_hide_the_script():
    quoted = [_proc(50, 99, T0 + 0.5, "bash -c \"eval '\\\"python\\\" \\\"D:\\\\x\\\\scripts\\\\save_check.py\\\"'\"")]
    assert jobcpu.match({**JOB, "target": "D:\\x\\scripts\\save_check.py"}, quoted)["state"] == "matched"


def test_tree_cpu_counts_only_the_trees_processes():
    assert jobcpu.tree_cpu([10, 11, 12], _table(cpu=7.5)) == 7.5


# ---------------------------------------------------------------------- the rule
LIAISONS = {"vela": ["atlas"]}


def _tick(tracker, now, cpu_rows, jobs=1, progress=T0):
    inputs = {"atlas": {"state": "working", "progress": progress, "jobs": jobs, "pane": "p1", "job_cpu": cpu_rows},
              "vela": {"state": "idle"}}
    return [a for a in alerts.evaluate(tracker, LIAISONS, ["vela", "atlas"], inputs, now, 1e9, 1e9, 1e9,
                                       hang_s=900.0, hang_job_s=3600.0) if a["kind"] == "lane_hung"]


def _row(cpu, state="matched"):
    return [{"key": "k", "state": state, **({"cpu": cpu} if state == "matched" else {})}]


def test_a_job_that_burns_nothing_is_a_hang_at_15_minutes_not_an_hour():
    tr = alerts.Tracker()
    assert _tick(tr, T0, _row({10: 0.0, 12: 0.2})) == []
    assert _tick(tr, T0 + 600, _row({10: 0.0, 12: 0.4})) == []
    hung = _tick(tr, T0 + 960, _row({10: 0.0, 12: 0.5}))
    assert len(hung) == 1 and "CPU" in hung[0]["text"] and "waiting, not working" in hung[0]["next"]


def test_a_busy_job_keeps_the_hour():
    tr = alerts.Tracker()
    for i, now in enumerate((T0, T0 + 600, T0 + 960)):
        assert _tick(tr, now, _row({12: 40.0 * i})) == []
    assert len(_tick(tr, T0 + 3600, _row({12: 200.0}))) == 1          # the hour still catches a hung busy job


def test_an_ambiguous_or_unfound_or_unknown_job_keeps_the_hour():
    for state in ("ambiguous", "unmatched", "unknown"):
        tr = alerts.Tracker()
        for now in (T0, T0 + 600, T0 + 960):
            assert _tick(tr, now, _row(None, state=state)) == [], state
        assert len(_tick(tr, T0 + 3600, _row(None, state=state))) == 1, state


def test_an_old_tni_with_no_job_rows_keeps_the_hour():
    tr = alerts.Tracker()
    assert _tick(tr, T0 + 960, None) == []
    assert len(_tick(tr, T0 + 3600, None)) == 1


def test_one_busy_job_beside_an_idle_one_keeps_the_hour():
    tr = alerts.Tracker()
    for i, now in enumerate((T0, T0 + 600, T0 + 960)):
        rows = [{"key": "a", "state": "matched", "cpu": {1: 0.0}}, {"key": "b", "state": "matched", "cpu": {2: 30.0 * i}}]
        assert _tick(tr, now, rows, jobs=2) == []


def test_a_job_watched_for_less_than_the_window_is_not_judged_yet():
    tr = alerts.Tracker()
    assert _tick(tr, T0 + 500, _row({12: 0.0})) == []
    assert _tick(tr, T0 + 960, _row({12: 0.0})) == []                  # no sample old enough: the hour stands


def test_a_busy_child_that_ended_still_counts_its_work():
    """The tree's total falls when a busy child exits; per pid, its work in the window still counts."""
    tr = alerts.Tracker()
    assert _tick(tr, T0, _row({10: 0.0, 13: 0.0})) == []
    assert _tick(tr, T0 + 600, _row({10: 0.0, 13: 80.0})) == []
    assert _tick(tr, T0 + 960, _row({10: 0.0})) == []                  # 13 ended after 80 s of CPU: busy, not hung


def test_the_threshold_is_five_cpu_seconds_and_the_slack_two():
    assert config.JOB_IDLE_CPU_S == 5.0 and config.JOB_MATCH_SLACK_S == 2.0


# ---------------------------------------------------------------------- the server's half
def test_the_alarm_reads_each_lanes_jobs_and_nothing_else():
    """(Waits never reach here: TNI keeps a watch, away_wait.py and a Monitor out of jobs, regulus.)"""
    doc = {"agents": [{"lane": "atlas", "jobs": [JOB, "junk"]}, {"lane": "vela", "jobs": []}, "junk"]}
    assert server._alarm_jobs(doc) == {"atlas": [JOB], "vela": []}
    assert server._alarm_jobs(None) == {}


def test_an_ambiguous_match_is_stamped_once_and_carries_no_cpu(monkeypatch):
    got = []
    monkeypatch.setattr(server.timing, "stamp", lambda session, stage, **f: got.append((stage, f)))
    monkeypatch.setattr(server, "_JOB_AMBIGUOUS_TOLD", set())
    twice = _table() + [_proc(40, 98, T0 + 0.9, WRAP)]
    for _ in range(2):
        rows = server._job_cpu_rows({"atlas": [JOB]}, "main", procs=twice)
        assert rows == {"atlas": [{"key": server._job_key(JOB), "state": "ambiguous"}]}
    assert [s for s, _ in got] == ["job_match_ambiguous"] and got[0][1]["roots"] == [10, 40]


def test_a_found_job_carries_each_pids_cpu_live_too(monkeypatch):
    """The live path (no `procs`): the lazy table and the per-tree CPU read give the same row as a full table."""
    fake = _FakePsutil(_table(cpu=3.0) + _crowd())
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    rows = server._job_cpu_rows({"atlas": [JOB]}, "main")
    assert rows == {"atlas": [{"key": server._job_key(JOB), "state": "matched", "cpu": {10: 0.0, 11: 0.0, 12: 3.0}}]}
    assert fake.cpu_read == {10, 11, 12}, "CPU is read for the matched tree alone"


# ---------------------------------------------------------------------- reading the machine, as little as it can be
class _FakeProc:
    def __init__(self, row, fake):
        self.pid, self._row, self._fake = row["pid"], row, fake
        self.info = {"create_time": row["created"]}

    def create_time(self):
        return self._row["created"]

    def ppid(self):
        self._fake.ppid_read.add(self.pid)
        if self._row.get("ppid_denied"):
            raise self._fake.AccessDenied()
        return self._row["ppid"]

    def cmdline(self):
        self._fake.cmdline_read.add(self.pid)
        if self._row.get("denied"):
            raise self._fake.AccessDenied()
        return self._row["cmdline"].split(" ")

    def cpu_times(self):
        self._fake.cpu_read.add(self.pid)
        return type("T", (), {"user": self._row["cpu_s"], "system": 0.0})()


class _FakePsutil:
    """psutil's surface jobcpu reads, over a table, counting every per-process read."""
    class Error(Exception):
        pass

    class NoSuchProcess(Error):
        pass

    class AccessDenied(Error):
        pass

    def __init__(self, table):
        self.table = {r["pid"]: r for r in table}
        self.ppid_read, self.cmdline_read, self.cpu_read = set(), set(), set()

    def process_iter(self, attrs=None):
        return [_FakeProc(r, self) for r in self.table.values()]

    def Process(self, pid):
        if pid not in self.table:
            raise self.NoSuchProcess()
        return _FakeProc(self.table[pid], self)


def _crowd():
    """The rest of the machine: long-lived processes from before the job, one denied to us."""
    return [{**_proc(1000 + i, 4, T0 - 3600 - i, f"svchost.exe -k n{i}", cpu=99.0), "denied": i == 0} for i in range(50)]


def test_the_table_reads_cmdline_only_inside_the_slack_ppid_only_since_the_job_and_no_cpu(monkeypatch):
    fake = _FakePsutil(_table() + _crowd() + [_proc(60, 12, T0 + 30, "node child.js")])
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    table = jobcpu.snapshot([JOB])
    assert fake.cmdline_read == {10, 11, 12}, "only a process born within the slack of the job can be it"
    assert fake.ppid_read == {10, 11, 12, 60}, "only a process born since the job can be in its tree"
    assert fake.cpu_read == set(), "no process's CPU before the match"
    assert {r["pid"] for r in table} == set(fake.table), "every process stays in the table"
    m = jobcpu.match(JOB, table)
    assert m == {"state": "matched", "root": 10, "pids": [10, 11, 12, 60]}, "a child born later is in the tree"


def test_the_lazy_table_matches_as_the_full_one_does(monkeypatch):
    """Every match verdict the full table gives, the lazy one gives: matched, outside the slack, another script,
    ambiguous."""
    cases = [_table(), _table(created=T0 + config.JOB_MATCH_SLACK_S + 1),
             [_proc(30, 99, T0 + 0.2, "bash -c \"python scripts/other.py\"")], _table() + [_proc(40, 98, T0 + 0.9, WRAP)]]
    for full in cases:
        fake = _FakePsutil(full + _crowd())
        monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
        assert jobcpu.match(JOB, jobcpu.snapshot([JOB])) == jobcpu.match(JOB, full + _crowd())


def test_a_process_s_parent_and_command_line_are_read_once_for_its_life(monkeypatch):
    """Every tick read the parent of every process born since the job again, about 0.2 s of the tick's CPU while a
    job ran (the denied ones about 25 ms each). Neither changes while the process lives."""
    fake = _FakePsutil(_table() + _crowd() + [_proc(60, 12, T0 + 30, "node child.js")])
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    first = jobcpu.snapshot([JOB])
    fake.ppid_read.clear()
    fake.cmdline_read.clear()
    second = jobcpu.snapshot([JOB])
    assert fake.ppid_read == set() and fake.cmdline_read == set(), "the next tick reads neither again"
    assert first == second and jobcpu.match(JOB, second)["state"] == "matched"


def test_the_parents_come_from_one_machine_map_per_read(monkeypatch):
    """On Windows psutil's ppid() builds the whole machine's parent map for every call, about 25 ms each: with many
    new processes a tick still read 0.2 s. One map per table read, the same parents."""
    fake = _FakePsutil(_table() + _crowd() + [_proc(60, 12, T0 + 30, "node child.js")])
    maps = []
    fake._psplatform = type("P", (), {"ppid_map": staticmethod(   # type: ignore[attr-defined]
        lambda: maps.append(1) or {pid: r["ppid"] for pid, r in fake.table.items()})})
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    table = jobcpu.snapshot([JOB])
    assert len(maps) == 1 and fake.ppid_read == set(), "one map, no per-process parent read"
    assert jobcpu.match(JOB, table) == {"state": "matched", "root": 10, "pids": [10, 11, 12, 60]}
    jobcpu.snapshot([JOB])
    assert len(maps) == 1, "nothing new since: no map at all"


def test_a_denied_read_is_kept_too_not_tried_every_tick(monkeypatch):
    """The processes psutil can't open were the slow reads, about 25 ms each: a denied answer stays denied for the
    process's life, so it is kept like any other (zosma's E3)."""
    fake = _FakePsutil(_table() + [{**_proc(70, 12, T0 + 0.5, "secret.exe"), "ppid_denied": True, "denied": True}])
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    first = {r["pid"]: r for r in jobcpu.snapshot([JOB])}
    assert 70 in fake.ppid_read and 70 in fake.cmdline_read and first[70]["ppid"] is None
    fake.ppid_read.clear()
    fake.cmdline_read.clear()
    jobcpu.snapshot([JOB])
    assert 70 not in fake.ppid_read and 70 not in fake.cmdline_read, "denied once, not asked again"


def test_a_reused_pid_is_a_new_process_and_is_read_afresh(monkeypatch):
    fake = _FakePsutil(_table())
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    jobcpu.snapshot([JOB])
    fake.table[12] = _proc(12, 1, T0 + 50, "python unrelated.py")          # 12 ended; its pid went to another
    fake.ppid_read.clear()
    table = {r["pid"]: r for r in jobcpu.snapshot([JOB])}
    assert 12 in fake.ppid_read and table[12]["ppid"] == 1, "another create time: not the old process's parent"


def test_a_gone_process_is_dropped_and_a_new_job_reads_a_command_line_it_did_not_need_before(monkeypatch):
    fake = _FakePsutil(_table() + [_proc(60, 12, T0 + 30, "node child.js")])
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    jobcpu.snapshot([JOB])
    assert 60 not in fake.cmdline_read, "born outside the first job's slack"
    later = {**JOB, "target": "child.js", "command": "node", "t": T0 + 30}
    del fake.table[11]
    jobcpu.snapshot([JOB, later])
    assert 60 in fake.cmdline_read, "inside the new job's slack: read now"
    assert not [k for k in jobcpu._SEEN if k[0] == 11], "a process gone is not kept"


def test_no_job_with_a_time_reads_nothing(monkeypatch):
    fake = _FakePsutil(_table() + _crowd())
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    assert jobcpu.snapshot([{**JOB, "t": None}]) == []
    assert not (fake.ppid_read or fake.cmdline_read or fake.cpu_read)


def test_cpu_of_skips_a_gone_or_reused_pid(monkeypatch):
    fake = _FakePsutil(_table(cpu=3.0))
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    rows = [{"pid": 12, "created": T0 + 0.4 + 1.3}, {"pid": 11, "created": 5.0}, {"pid": 777, "created": T0}]
    assert jobcpu.cpu_of(rows) == {12: 3.0}, "11 is another process now (create time), 777 is gone"


def test_a_found_job_carries_each_pids_cpu():
    rows = server._job_cpu_rows({"atlas": [JOB]}, "main", procs=_table(cpu=3.0))
    assert rows == {"atlas": [{"key": server._job_key(JOB), "state": "matched", "cpu": {10: 0.0, 11: 0.0, 12: 3.0}}]}
