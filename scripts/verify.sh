#!/usr/bin/env bash
# Source-only checks. No refresh, hospital fetch, model call or publication.
#
# THIS IS THE ONE GATE BATTERY (INVENTORY G0). `npm run predeploy` runs the
# network copy-truth audit and then this script, so the deploy path cannot pass
# while verify is red and the two lists cannot drift apart. There is no GitHub
# Actions CI (fa6142a), so nothing else runs these. A test file that is not
# reached from here is an orphan; scripts/check_gate_coverage.py (first step
# below) fails the battery when one exists.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
VERIFY_PYTHON="${HOSPITAL_LEDGER_TEST_PYTHON:-python3}"
# `step` queues a check; `run_steps` below runs them side by side, slowest first. Serial, the same list took
# 117 s on 4 processors (2027-01-01). Plain lines still run one after the other.
source scripts/verify_steps.sh
# Fingerprint tracked files now; compared again at the end of the battery.
TREE_BEFORE="$(bash scripts/tracked_tree_fingerprint.sh)"
TREE_FILES_BEFORE="$(bash scripts/tracked_tree_fingerprint.sh --files)"
# Before the queue, alone: it fails when the committed public/faq-island.js is stale, and `npm run build`
# in the queue rewrites that file.
npm run test:faq
step "$VERIFY_PYTHON" scripts/check_gate_coverage.py
# Identity admission (INVENTORY M2): no similarity matching in identity paths, no raw
# ACCEPT verdict outside hl_admission. tests/test_admission.py (unittest discover below)
# holds the frozen known-wrong pairs.
step "$VERIFY_PYTHON" scripts/check_identity_invariants.py
# Prose -> enforcement (docs-audit pilot 2026-12-11): R2 no-delete, predeploy copy-truth,
# Claim shape/anchoring, doc-router integrity. These were AGENTS.md/CLAUDE.md sentences.
step "$VERIFY_PYTHON" scripts/check_doc_invariants.py
step "$VERIFY_PYTHON" -m unittest discover -s tests -p 'test_*.py' -v
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_fixes.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_chunk.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_concurrency.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_holds.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_reparse.py
step "$VERIFY_PYTHON" ops/wave/test_lessons_gate.py
step "$VERIFY_PYTHON" ops/wave/test_gate_hook_integration.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_status.py
step "$VERIFY_PYTHON" ops/wave/test_hl_wave_watchdog.py
step "$VERIFY_PYTHON" scripts/test_mrf_parse_charge_history.py
# Regression tests that shipped with past fixes but ran in no gate until G0:
# web-asset guard (8a45aaa, CCN 150042), parser layouts (c302ab1), short-body
# resume (e25340d / 3169846), edge fetch, source-updated, self-heal.
step "$VERIFY_PYTHON" scripts/test_mrf_parse_guard.py
step "$VERIFY_PYTHON" scripts/test_mrf_parse_decompile.py
step "$VERIFY_PYTHON" scripts/test_r2_put_get.py
step "$VERIFY_PYTHON" scripts/test_build_aggregates.py
step "$VERIFY_PYTHON" scripts/test_hl_r2_guard.py
step "$VERIFY_PYTHON" scripts/test_hl_edge.py
step "$VERIFY_PYTHON" scripts/test_harvest_edge_guard.py
step "$VERIFY_PYTHON" scripts/test_harvest_edge_leg.py
step "$VERIFY_PYTHON" scripts/test_hl_edge_resume.py
step "$VERIFY_PYTHON" scripts/test_hl_offvm.py
step "$VERIFY_PYTHON" scripts/test_harvest_shared_tokens.py
step "$VERIFY_PYTHON" scripts/test_harvest_verify_stream.py
step "$VERIFY_PYTHON" scripts/test_source_updated.py
# 100151 (2026-12-29): a 3.6 GB canonical needed 17 GB to json.load. Large ones are read item by item, by
# the same slim_parsed.py. (The hl-slim kernel, on the Mini only, refuses this version and Python does the work.)
step "$VERIFY_PYTHON" scripts/test_canonical_stream.py
step "$VERIFY_PYTHON" scripts/test_find_missing_blocklist.py
step "$VERIFY_PYTHON" scripts/test_hl_self_heal.py
step "$VERIFY_PYTHON" ops/probe/test_state.py
step "$VERIFY_PYTHON" ops/probe/test_detect.py
step "$VERIFY_PYTHON" ops/probe/test_monitor.py
step "$VERIFY_PYTHON" ops/probe/test_consume.py
step "$VERIFY_PYTHON" ops/probe/test_cloud.py
step "$VERIFY_PYTHON" ops/probe/test_build_ingest.py
step "$VERIFY_PYTHON" ops/probe/test_daytona_publish.py
# Re-run of live pages (2026-12-29): a loss is held, an older file never passes, the old page is saved first.
step "$VERIFY_PYTHON" ops/probe/test_reparse.py
step "$VERIFY_PYTHON" ops/probe/test_fetch_mini.py
# One disk limit for everything Hospital Ledger writes on its host (2027-01-02): a full disk puts work off, it loses none.
step "$VERIFY_PYTHON" ops/probe/test_hl_disk.py
# Discovery intake and follow-main (2026-12-29): promotions reach the universe without replacing a URL,
# unreadable data fails closed; a deployed copy follows main or keeps the last good one.
step "$VERIFY_PYTHON" ops/probe/test_discovery_bridge.py
# Restore preflight (2026-12-28): the guard is asked per CCN before the upload; only a stored denied pair,
# not listed, gate-passed and with 500 rows or more is exempted from the row/date comparison.
step "$VERIFY_PYTHON" ops/probe/test_restore_preflight.py
# Identity (070028, 2026-12-27): a planted wrong-hospital file is classed wrong and refused by the
# live-write guard; the hospital's own file passes. The guard half is scripts/test_hl_r2_guard.py.
step "$VERIFY_PYTHON" ops/probe/test_identity.py
# A denied pair listed again by a publisher without the guard: alerted, taken down; unreadable = alert only.
step "$VERIFY_PYTHON" ops/probe/test_denied_live.py
step node ops/probe/test_publish_worker.mjs
# Weekly counts rebuild off the VM: unjudged files keep their record, holds, resume, manifest last.
step "$VERIFY_PYTHON" ops/probe/test_counts_refresh.py
# Was predeploy-only: red on pristine HEAD for weeks before anyone deployed (d930135).
step "$VERIFY_PYTHON" scripts/csp_audit.py
step npm run lint:observability
step "$VERIFY_PYTHON" -m py_compile scripts/tune_ingest_workers.py scripts/ingest_capacity.py \
  scripts/coverage_closeout.py scripts/full_standardize.py scripts/batch_ingest.py scripts/retry_failed_ingest.py
step shasum -a 256 ops/wave/vm_wave.py pipeline/vm_wave.py
step cmp ops/wave/vm_wave.py pipeline/vm_wave.py
step npm run typecheck
step npm run test:fetch-proxy
step npm run test:submissions
step node --test tests/client-ux.test.js
# build = test:site-data, build:faq-island, vite build, then the browser harness on the built Worker.
step npm run build
run_steps
# Dependency audit gate (replaces the bare `npm audit --audit-level=low`).
#
# Tolerated advisory — exactly one, named, with reason:
#   GHSA-fc5q-39xc-vjpf (picomatch, high, ReDoS via repeated extglobs).
#   GitHub's advisory record: affects picomatch <= 4.0.7 — every released
#   version (4.0.7 is the latest) — with NO patched version in existence.
#   picomatch is a build-time-only transitive dependency (vite/vitest
#   file globbing); it is never shipped to or executed by the site, and
#   the flaw needs attacker-supplied glob patterns, which this build
#   never accepts. Tolerance approved by Barklee 2026-11-17 to unblock
#   CI. REMOVE it as soon as a patched picomatch ships and the lockfile
#   is bumped past it.
# Every other advisory, at any severity, fails the gate — the same
# strictness --audit-level=low enforced. The gate fails closed when the
# audit report cannot be produced or parsed.
AUDIT_JSON="$(mktemp)"
trap 'rm -f "$AUDIT_JSON" "$STEP_QUEUE"' EXIT
npm audit --json > "$AUDIT_JSON" || true
"$VERIFY_PYTHON" - "$AUDIT_JSON" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as fh:
        report = json.load(fh)
except Exception as exc:
    print(f"audit gate: cannot parse npm audit report: {exc}", file=sys.stderr)
    sys.exit(1)
vulns = report.get("vulnerabilities")
if not isinstance(vulns, dict):
    print("audit gate: npm audit report has no vulnerabilities map; failing closed",
          file=sys.stderr)
    sys.exit(1)
TOLERATED = {"GHSA-fc5q-39xc-vjpf"}
found, tolerated = {}, {}
for pkg, entry in vulns.items():
    for via in entry.get("via", []):
        if isinstance(via, dict):
            url = via.get("url", "")
            ghsa = url.rstrip("/").rsplit("/", 1)[-1] if url else "?"
            bucket = tolerated if ghsa in TOLERATED else found
            bucket[ghsa] = (pkg, via.get("severity", "?"), via.get("title", ""))
for ghsa, (pkg, sev, title) in sorted(tolerated.items()):
    print(f"audit gate: TOLERATED {ghsa} in {pkg} ({sev}): {title}"
          " — see the note above this gate in verify.sh")
if found:
    for ghsa, (pkg, sev, title) in sorted(found.items()):
        print(f"audit gate: FAIL {ghsa} in {pkg} ({sev}): {title}", file=sys.stderr)
    sys.exit(1)
print("audit gate: no non-tolerated advisories")
PYEOF
# Hermeticity: the battery must leave tracked files exactly as it found them.
TREE_AFTER="$(bash scripts/tracked_tree_fingerprint.sh)"
if [ "$TREE_BEFORE" = "UNMEASURED" ]; then
  echo "tree check: UNMEASURED (not a git work tree) - not counted as a pass" >&2
elif [ "$TREE_BEFORE" != "$TREE_AFTER" ]; then
  echo "tree check: FAIL - the battery changed tracked files (a test is writing to the repo):" >&2
  diff <(echo "$TREE_FILES_BEFORE") <(bash scripts/tracked_tree_fingerprint.sh --files) >&2 || true
  exit 1
else
  echo "tree check: PASS - tracked files unchanged by the battery"
fi
