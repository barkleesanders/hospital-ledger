"""ops/probe/daytona_reparse.py: a failed sandbox shard must exit 1, not NameError.

main() ends with sys.exit(1) when any shard reports an "error"; the caller then
builds the whole batch locally. That line once ran without `sys` imported, so a
failed shard raised NameError instead of the exit code the caller checks.

These tests stub one(), so no Daytona sandbox is created and nothing touches the
network.
"""
import importlib.util
import json
import os
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "ops", "probe", "daytona_reparse.py")


def _load():
    spec = importlib.util.spec_from_file_location("daytona_reparse_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _no_subprocess(*a, **k):
    raise AssertionError("daytona_reparse tried to run a subprocess (sandbox) in a test")


def _setup(tmp_path, monkeypatch, result):
    mod = _load()
    here = tmp_path / "here"
    here.mkdir()
    for n in ("reparse.py", "mini_consume.py", "normhash.py"):
        (here / n).write_text("# stub\n")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "hl-ingest.x86_64").write_text("stub\n")
    aliases = tmp_path / "header_aliases.json"
    aliases.write_text("{}\n")
    run = tmp_path / "run"
    run.mkdir()
    (run / "jobs.json").write_text(json.dumps([{"ccn": "010001", "total": 10}]))

    calls = []

    def fake_one(i, jobs, run_dir, app, validate, srcdir):
        calls.append(i)
        return dict({"sandbox": i, "jobs": len(jobs)}, **result)

    monkeypatch.setattr(mod, "HERE", str(here))
    monkeypatch.setattr(mod, "LIB", str(lib))
    monkeypatch.setattr(mod, "one", fake_one)
    monkeypatch.setattr(mod.subprocess, "run", _no_subprocess)
    monkeypatch.setattr(sys, "argv", ["daytona_reparse.py", str(run),
                                      "--sandboxes", "1", "--aliases", str(aliases)])
    return mod, run, calls


def test_failed_shard_exits_1(tmp_path, monkeypatch):
    mod, run, calls = _setup(tmp_path, monkeypatch, {"error": "dt create rc=1: boom"})
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 1
    assert calls == [0]
    out = json.loads((run / "daytona.json").read_text())
    assert out["sandboxes"][0]["error"] == "dt create rc=1: boom"


def test_clean_run_returns_normally(tmp_path, monkeypatch):
    mod, run, calls = _setup(tmp_path, monkeypatch, {"run_s": 1.0})
    assert mod.main() is None
    assert calls == [0]
    out = json.loads((run / "daytona.json").read_text())
    assert "error" not in out["sandboxes"][0]
