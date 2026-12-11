"""config.herdr_exe resolves herdr once per setting, isolation and PATH, not on every pane list and pane read.

`shutil.which` walks PATH with a disk check per folder; a profile of the running server found those checks among its
busy samples. A kept path that has gone from disk is looked up again; an isolated run still never reaches PATH's herdr.
"""
from command_bridge import config


def _counting_which(monkeypatch, answer):
    calls = []

    def which(name, *a, **k):
        calls.append(name)
        return answer
    monkeypatch.setattr(config.shutil, "which", which)
    return calls


def test_it_resolves_once_while_nothing_changes(monkeypatch, tmp_path):
    exe = tmp_path / "herdr.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "isolated", lambda: False)
    monkeypatch.setattr(config, "_live_setting", lambda name: "")
    calls = _counting_which(monkeypatch, str(exe))
    assert [config.herdr_exe() for _ in range(5)] == [str(exe)] * 5
    assert calls == ["herdr"]


def test_a_new_path_or_setting_resolves_again(monkeypatch, tmp_path):
    exe = tmp_path / "herdr.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "isolated", lambda: False)
    setting = {"v": ""}
    monkeypatch.setattr(config, "_live_setting", lambda name: setting["v"])
    calls = _counting_which(monkeypatch, str(exe))
    config.herdr_exe()
    monkeypatch.setenv("PATH", "C:/somewhere/else")
    config.herdr_exe()
    setting["v"] = "my-herdr"
    config.herdr_exe()
    assert calls == ["herdr", "herdr", "my-herdr"]


def test_a_kept_path_gone_from_disk_is_looked_up_again(monkeypatch, tmp_path):
    exe = tmp_path / "herdr.exe"
    exe.write_text("", encoding="utf-8")
    monkeypatch.setattr(config, "isolated", lambda: False)
    monkeypatch.setattr(config, "_live_setting", lambda name: "")
    calls = _counting_which(monkeypatch, str(exe))
    config.herdr_exe()
    exe.unlink()
    config.herdr_exe()
    assert len(calls) == 2


def test_an_answer_kept_while_live_is_never_handed_to_an_isolated_run(monkeypatch, tmp_path):
    """Same setting, same PATH, the process now isolated: the kept PATH herdr must not come back (his live agents)."""
    exe = tmp_path / "herdr.exe"
    exe.write_text("", encoding="utf-8")
    iso = {"v": False}
    monkeypatch.setattr(config, "isolated", lambda: iso["v"])
    monkeypatch.setattr(config, "_live_setting", lambda name: "")
    _counting_which(monkeypatch, str(exe))
    assert config.herdr_exe() == str(exe)
    iso["v"] = True
    assert config.herdr_exe() is None


def test_an_isolated_run_still_gets_none_and_never_asks_path(monkeypatch):
    monkeypatch.setattr(config, "isolated", lambda: True)
    monkeypatch.setattr(config, "_live_setting", lambda name: "")
    calls = _counting_which(monkeypatch, "C:/real/herdr.exe")
    assert config.herdr_exe() is None and config.herdr_exe() is None
    assert calls == []
