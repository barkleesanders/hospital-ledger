#!/usr/bin/env python3
"""Self-training gate for the Hospital Ledger wave driver (2026-10-26,
Barklee-directed: "a wave literally cannot close without its lessons
landing in the skill").

Design contract (mirrors the skill's autonomy doctrine):
- The DATA plane is never blocked. note_run() is called from hl_wave's
  terminal record functions inside a try/except and swallows its own
  errors too; a broken gate can never stall a parse or a publish.
- CLOSURE is what is gated. Every completed wave, every chunk, and every
  transport-deferred wave registers a lessons DEBT here. A run counts as
  closed only when its debt is discharged, and discharge is mechanical:
  this module appends the run's SKILL-LESSON lines to the skill's
  Campaign lessons log itself, so "the lessons landed" is a filesystem
  fact, not a claim in a report.

Usage:
  hl_lessons_gate.py status
  hl_lessons_gate.py discharge <run_id> <lessons_file>
  hl_lessons_gate.py note <record_json_file>   (manual/testing)

The real skill is a registry skill, so discharge stages the registry head,
appends and publishes through skills-append-publish.sh. A refused publish
exits 2 and the debt stays owed. HL_APPEND_DRY=1 publishes nothing.

Lessons file format: one or more lines starting with "SKILL-LESSON:".
A no-lessons run discharges with a single line
"SKILL-LESSON: none -- <reason of at least a few words>". A wave or deferred
run that taught nothing must cite its own counts in that reason, and a
test-fixture reason never discharges a run.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEBT_PATH = Path(os.environ.get("HL_LESSONS_DEBT", HERE / "hl_lessons_debt.json"))
SKILL_PATH = Path(os.environ.get(
    "HL_SKILL_PATH",
    "/home/hatch/workspace/custom-skills/"
    "local-autoresearch-hospital-ledger/SKILL.md"))
SKILL_ANCHOR = "\n## Available connectors"
# The skill lives in the registry: an append that is not published forks the
# skill. So the real log is written by stage + append + publish, never by
# editing the workspace copy. HL_SKILL_PATH (tests, manual) keeps the file write.
SKILL_NAME = "autoresearch-hospital-ledger"
APPEND_PUBLISH = Path(os.environ.get(
    "HL_APPEND_PUBLISH",
    Path.home() / "tools/agentprofile/skills-append-publish.sh"))


def _publish_block(block):
    """Append `block` above the anchor in the registry head and publish.

    Raises ValueError when not published; the caller keeps the debt owed.
    """
    dry = os.environ.get("HL_APPEND_DRY") == "1"
    with tempfile.TemporaryDirectory() as tmp:
        lines = Path(tmp) / "lines"
        lines.write_text(block)
        cmd = ["bash", str(APPEND_PUBLISH), SKILL_NAME, str(lines),
               "--before", SKILL_ANCHOR.strip()]
        try:
            res = subprocess.run(cmd + (["--dry-run"] if dry else []),
                                 capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=900)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ValueError(f"APPEND-PUBLISH FAILED, debt stays owed: {e}")
    if res.returncode != 0:
        tail = (res.stderr.strip() or res.stdout.strip())[-600:]
        raise ValueError("APPEND-PUBLISH FAILED (exit "
                         f"{res.returncode}), debt stays owed: {tail}")
    return dry


def _load_debt():
    try:
        d = json.loads(DEBT_PATH.read_text())
        if isinstance(d, dict) and isinstance(d.get("runs"), dict):
            return d
    except (OSError, ValueError):
        pass
    return {"runs": {}}


def _save_debt(d):
    tmp = DEBT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=1))
    os.replace(tmp, DEBT_PATH)


def run_id_for(rec):
    ts = str(rec.get("ts", "?"))
    wave = rec.get("wave")
    if wave == "chunk":
        ccns = ",".join(rec.get("ccns") or [])
        return f"chunk:{ts}:{ccns}"
    if isinstance(wave, int):
        return f"wave-{wave}:{ts}"
    return f"{wave}:{ts}"


def note_run(rec):
    """Register a lessons debt for a terminal wave/chunk record.

    Returns the run_id, or None on any problem. NEVER raises.
    """
    try:
        rid = run_id_for(rec)
        d = _load_debt()
        if rid not in d["runs"]:
            counts = {}
            for key in ("checked", "resolved", "changed"):
                if isinstance(rec.get(key), int):
                    counts[key] = rec[key]
            pub = rec.get("published_ccns")
            if isinstance(pub, list):
                counts["published"] = len(pub)
            elif isinstance(rec.get("published"), int):
                counts["published"] = rec["published"]
            d["runs"][rid] = {
                "run_id": rid,
                "ts": rec.get("ts"),
                "wave": rec.get("wave"),
                "ccns": rec.get("ccns") or rec.get("updated_ccns") or [],
                "counts": counts,
                "status": "owed",
            }
            _save_debt(d)
        return rid
    except Exception:
        return None


def open_debts():
    d = _load_debt()
    return [r for r in d["runs"].values() if r.get("status") == "owed"]


_FIXTURE_NONE = re.compile(r"none\s*--\s*test[- ]fixture", re.IGNORECASE)
_COUNT_KEYS = ("checked", "resolved", "changed", "published")


def _read_lessons(path, entry=None):
    lines = []
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if line.startswith("SKILL-LESSON:"):
            lines.append(line)
    if not lines:
        raise ValueError("no SKILL-LESSON: lines in lessons file")
    bodies = []
    for line in lines:
        body = line[len("SKILL-LESSON:"):].strip()
        bodies.append(body)
        if _FIXTURE_NONE.search(body):
            raise ValueError(
                "test-fixture 'none' lessons never discharge a real run: "
                f"{line!r}")
        if body.lower().startswith("none") and len(body) < 16:
            raise ValueError(
                "a 'none' lesson needs a real reason: "
                "'SKILL-LESSON: none -- <why this run taught nothing>'")
        if len(body) < 8:
            raise ValueError(f"lesson too thin to be a lesson: {line!r}")
    # A wave-/deferred- run whose only lessons begin
    # "none" must cite that run's own counts in the reason.
    if entry is not None:
        rid = str(entry.get("run_id", ""))
        if (rid.startswith(("wave-", "deferred-"))
                and all(b.lower().startswith("none") for b in bodies)):
            counts = entry.get("counts") or {}
            reason = " ".join(bodies)
            cited = any(
                re.search(rf"\b{key}\b\D{{0,3}}{value}\b"
                          rf"|\b{value}\b\D{{0,3}}{key}\b",
                          reason, re.IGNORECASE)
                for key, value in counts.items() if key in _COUNT_KEYS)
            if not cited:
                raise ValueError(
                    f"{rid}: a 'none' discharge for a wave/deferred run "
                    "must name the run's own counts (checked/resolved/"
                    f"changed/published; record has {counts or 'none on file'})"
                    " in the reason, e.g. 'SKILL-LESSON: none -- "
                    "12 checked, 0 changed'")
    return lines


def discharge(run_id, lessons_file):
    """Append the run's lessons to the skill and clear its debt.

    Idempotent: discharging an already-discharged run is a no-op that
    reports so (the skill is never appended twice for one run).
    """
    d = _load_debt()
    entry = d["runs"].get(run_id)
    if entry is None:
        raise KeyError(f"unknown run_id {run_id!r} (see: status)")
    if entry.get("status") == "discharged":
        return f"{run_id}: already discharged at {entry.get('discharged_at')}"
    lessons = _read_lessons(lessons_file, entry)
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    block = (f"\n- {date}: Lessons for run {run_id} "
             f"(discharged via hl_lessons_gate).\n"
             + "".join(f"  {line}\n" for line in lessons))
    if os.environ.get("HL_SKILL_PATH"):
        skill = SKILL_PATH.read_text()
        if SKILL_ANCHOR not in skill:
            raise ValueError("skill anchor '## Available connectors' not found; "
                             "refusing to append blindly")
        SKILL_PATH.write_text(
            skill.replace(SKILL_ANCHOR, block + SKILL_ANCHOR, 1))
    elif _publish_block(block):
        return f"{run_id}: DRY-RUN OK, nothing published, debt still owed"
    entry["status"] = "discharged"
    entry["discharged_at"] = datetime.now(timezone.utc).isoformat()
    entry["lessons"] = lessons
    _save_debt(d)
    return (f"{run_id}: discharged; {len(lessons)} lesson(s) appended to "
            f"{SKILL_PATH.name}")


def main(argv):
    if len(argv) >= 2 and argv[1] == "status":
        owed = open_debts()
        print(f"open lessons debts: {len(owed)}")
        for r in owed:
            print(f"  OWED {r['run_id']}")
        return 0
    if len(argv) == 4 and argv[1] == "discharge":
        try:
            print(discharge(argv[2], argv[3]))
        except (KeyError, ValueError, OSError) as e:
            print(f"discharge FAILED: {e}", file=sys.stderr)
            return 2
        return 0
    if len(argv) == 3 and argv[1] == "note":
        rec = json.loads(Path(argv[2]).read_text())
        print(note_run(rec))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
