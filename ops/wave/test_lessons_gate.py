#!/usr/bin/env python3
"""Tests for hl_lessons_gate (temp files only; never touches live state)."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = Path(tempfile.mkdtemp(prefix="lgate-test-"))
SKILL = TMP / "SKILL.md"
DEBT = TMP / "debt.json"
SKILL.write_text("# Skill\n\n## Campaign lessons log\n\n- 2026-01-01: seed.\n"
                 "\n## Available connectors\n\nnone\n")
os.environ["HL_LESSONS_DEBT"] = str(DEBT)
os.environ["HL_SKILL_PATH"] = str(SKILL)
sys.path.insert(0, str(HERE))
import hl_lessons_gate as g  # noqa: E402

fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


chunk_rec = {"ts": "2026-10-27T00:00:00Z", "wave": "chunk",
             "ccns": ["150089", "150051"]}
rid = g.note_run(chunk_rec)
check("chunk run_id", rid == "chunk:2026-10-27T00:00:00Z:150089,150051")
check("dedup on re-note", g.note_run(chunk_rec) == rid
      and len(g.open_debts()) == 1)
g.note_run({"ts": "2026-10-27T01:00:00Z", "wave": 49, "updated_ccns": ["1"]})
g.note_run({"ts": "2026-10-27T02:00:00Z", "wave": "deferred-3"})
check("three debts", len(g.open_debts()) == 3)

bad = TMP / "bad.md"
bad.write_text("## Skill lessons\nno tagged lines here\n")
try:
    g.discharge(rid, bad)
    check("untagged lessons rejected", False)
except ValueError:
    check("untagged lessons rejected", True)
check("debt survives bad discharge", len(g.open_debts()) == 3)

thin = TMP / "thin.md"
thin.write_text("SKILL-LESSON: none\n")
try:
    g.discharge(rid, thin)
    check("thin 'none' rejected", False)
except ValueError:
    check("thin 'none' rejected", True)

good = TMP / "good.md"
good.write_text("SKILL-LESSON: ZIP-member OOM route -- build canonicals "
                "on the Mini, never a VM chunk reparse.\n")
out = g.discharge(rid, good)
check("discharge ok", "discharged" in out)
text = SKILL.read_text()
check("lesson appended once", text.count("ZIP-member OOM route") == 1)
check("entry names the run", rid in text)
check("debt cleared", len(g.open_debts()) == 2)
out2 = g.discharge(rid, good)
check("re-discharge idempotent", "already discharged" in out2
      and SKILL.read_text().count("ZIP-member OOM route") == 1)

try:
    g.discharge("wave-999:nope", good)
    check("unknown run rejected", False)
except KeyError:
    check("unknown run rejected", True)

DEBT.write_text("{corrupt")
check("note_run survives corrupt debt",
      g.note_run({"ts": "2026-10-27T03:00:00Z", "wave": "chunk",
                  "ccns": ["1"]}) is not None)

r = subprocess.run([sys.executable, str(HERE / "hl_lessons_gate.py"),
                    "status"], capture_output=True, text=True,
                   env={**os.environ})
check("CLI status runs", r.returncode == 0 and "open lessons debts" in r.stdout)

# Publish step (no HL_SKILL_PATH): the append goes through the publish wrapper.
# The wrapper is a stub and HOME is a temp dir, so nothing real is published.
STUB = TMP / "append-publish-stub.sh"
STUB.write_text('printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                'cp "$2" "$STUB_LOG.lines"\n'
                'if [ "$STUB_RC" != 0 ]; then echo "publish REFUSED stale base" >&2; fi\n'
                'exit "$STUB_RC"\n')


def cli(name, stub_rc="0", wrapper=STUB, **extra):
    d = TMP / name
    d.mkdir()
    debt = d / "debt.json"
    debt.write_text(json.dumps(
        {"runs": {"r1": {"run_id": "r1", "status": "owed"}}}))
    before = debt.read_bytes(), SKILL.read_bytes()
    env = {k: v for k, v in os.environ.items()
           if k not in ("HL_SKILL_PATH", "HL_APPEND_DRY")}
    env.update(HOME=str(d), HL_LESSONS_DEBT=str(debt),
               HL_APPEND_PUBLISH=str(wrapper), STUB_RC=stub_rc,
               STUB_LOG=str(d / "calls"), **extra)
    p = subprocess.run([sys.executable, str(HERE / "hl_lessons_gate.py"),
                        "discharge", "r1", str(good)],
                       capture_output=True, text=True, env=env)
    log = d / "calls"
    calls = log.read_text().splitlines() if log.exists() else []
    wrote_nothing = (debt.read_bytes(), SKILL.read_bytes()) == before
    status = json.loads(debt.read_text())["runs"]["r1"]["status"]
    return p, calls, wrote_nothing, status, d


p, calls, clean, status, d = cli("ok")
sent = d / "calls.lines"
check("clean append calls the publish tool", p.returncode == 0
      and len(calls) == 1
      and calls[0].startswith("autoresearch-hospital-ledger ")
      and calls[0].endswith(" --before ## Available connectors")
      and sent.exists() and "ZIP-member OOM route" in sent.read_text())
check("published append discharges the debt", status == "discharged")
p, calls, clean, status, d = cli("refused", stub_rc="3")
check("refused publish exits 2", p.returncode == 2 and len(calls) == 1
      and "APPEND-PUBLISH FAILED" in p.stderr)
check("refused publish writes nothing", clean and status == "owed")
p, calls, clean, status, d = cli("dry", HL_APPEND_DRY="1")
check("dry run publishes nothing", p.returncode == 0 and len(calls) == 1
      and calls[0].endswith(" --dry-run") and "DRY-RUN OK" in p.stdout
      and clean and status == "owed")
p, calls, clean, status, d = cli("missing", wrapper=TMP / "no-such-wrapper.sh")
check("missing wrapper exits 2 and writes nothing", p.returncode == 2
      and "APPEND-PUBLISH FAILED" in p.stderr and clean and status == "owed")

# A "none" lesson must be about this run: fixture reasons are refused, and a
# wave or deferred run cites the counts its own record carries.
DEBT.write_text('{"runs": {}}')
wave = g.note_run({"ts": "2026-10-27T04:00:00Z", "wave": 50, "checked": 12,
                   "changed": 0, "published_ccns": ["1", "2"]})
late = g.note_run({"ts": "2026-10-27T05:00:00Z", "wave": "deferred-4"})
small = g.note_run({"ts": "2026-10-27T06:00:00Z", "wave": "chunk",
                    "ccns": ["3"]})
check("run ids are wave, deferred and chunk", wave.startswith("wave-")
      and late.startswith("deferred-") and small.startswith("chunk"))
check("record counts are stored in the debt", g._load_debt()["runs"][wave]
      .get("counts") == {"checked": 12, "changed": 0, "published": 2})


def refused(name, run, line, say):
    f = TMP / "none.md"
    f.write_text(f"SKILL-LESSON: {line}\n")
    before = SKILL.read_bytes(), DEBT.read_bytes()
    try:
        g.discharge(run, f)
        check(name, False)
    except ValueError as e:
        check(name, say in str(e)
              and (SKILL.read_bytes(), DEBT.read_bytes()) == before)


refused("test-fixture none is refused", small,
        "none -- test fixture run, ignore", "test-fixture")
refused("wave none without counts is refused", wave,
        "none -- routine wave, nothing new to learn", "own counts")
refused("wave none with another run's count is refused", wave,
        "none -- 13 checked, routine wave", "own counts")
refused("deferred none with no counts on file is refused", late,
        "none -- 4 checked, routine pass", "none on file")
cite = TMP / "cite.md"
cite.write_text("SKILL-LESSON: none -- 12 checked, 0 changed, all known\n")
check("wave none citing its counts discharges",
      "discharged" in g.discharge(wave, cite))
check("deferred run with a real lesson discharges",
      "discharged" in g.discharge(late, good))
cite.write_text("SKILL-LESSON: none -- one known hospital, same layout\n")
check("chunk none needs no counts",
      "discharged" in g.discharge(small, cite))

print("FAILURES:", fails if fails else "none")
sys.exit(1 if fails else 0)
