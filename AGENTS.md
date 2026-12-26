# hospital-ledger — agent router

Canonical source is this repo, branch `main`; every other copy is a mirror or
deploy target. Track work in `bd` (`bd prime` for the workflow).

## Gates (run before you call anything done)

- `bash scripts/verify.sh` is the only battery (no CI). Python suites need
  `requirements.txt`; point `HOSPITAL_LEDGER_TEST_PYTHON` at an interpreter that has it.
- `npm run predeploy` = `scripts/predeploy_audit.py` (live copy-truth) + verify.
  On a numeric FAIL run `python3 scripts/predeploy_audit.py --fix`, then re-run.
  After a deploy, `npm run audit:copy:live` and `npm run audit:sitemap:live` (every sitemap URL
  returns 200, no redirects) must pass before you report done.
- New number in `README.md` or `src/routes/`: add a `Claim` to `CLAIMS` in
  `scripts/predeploy_audit.py` (shape and anchoring are checked for you). A figure that
  changes with each data publish is never hardcoded: link the live `/data/summary.json`
  field (`LIVE_ONLY` in the same script fails the audit on a number).
- Enforced, so not repeated here: `scripts/check_doc_invariants.py`
  (R2_NO_DELETE, PREDEPLOY_COPY, CLAIM_SHAPE, CLAIM_ANCHORED, DOC_ROUTER),
  `scripts/check_gate_coverage.py`, `scripts/check_identity_invariants.py`,
  and `cmp ops/wave/vm_wave.py pipeline/vm_wave.py` in `scripts/verify.sh`.

## Ops boundaries this repo cannot check

- The Muse daily wave runs VM copies (`hidden_files/hl_wave.py`,
  `hidden_files/vm_wave.py`); re-copy them byte-for-byte from `ops/wave/` after any edit.
- Ground truth is R2 (`meta/summary.json`, `meta/manifest.json` is the publish
  receipt), never a local bundle; local `public/data/` is an offline fallback only.
- Hospital fetches go through the edge proxy (`scripts/hl_edge.py`); never
  publish a partial generation; the publish lock fails closed (contention parks
  CCNs for the retry job — not an escalation).
- The VM pipeline is unpacked from `hospital-ledger-pipeline.tar.gz` + `.sha256`:
  rebuild and re-sha it whenever `ops/` or `scripts/` change.

## Docs

- `ops/current-pipeline.md` — how the refresh pipeline runs today and the
  failure modes that shaped it. `ops/edge-fetch.md` — edge fetch design.
- `WEBMCP.md` — WebMCP tools, beacon, origin-trial registrations (expire 2027-03-29).
- `mcp/README.md` — the read-only MCP server + CLI.
- `skills/README.md` — operating skills; public editions synced from the
  maintainer's registry, so change them upstream, not here.
- `README.md` (public front door; its numbers are gated) and `CHANGELOG.md`.
- `ARTIFACTS-PRIMARY.md` — git transport: Cloudflare Artifacts is primary, GitHub a mirror.
- `scripts/fairness/build_fairness.py` — builds the fairness-layer shards
  (`public/data/fairness/`) from federal sources; `/fairness-methodology` reads its meta.
- `scripts/fap/build_fap.py` — builds the financial-assistance shards
  (`public/data/fap/`) and the bundled state-law table (`src/lib/fap-state-law.json`)
  from the cleaned pilot CSV merged with the Schedule H bulk ingest
  (`--schedule-h`; pilot values win, Schedule H fills criteria/links/AGB)
  + hand-encoded state law; badge gate in `src/lib/fap.ts`.
