# hospital-ledger-refresh — Muse-native counts-tier pipeline

## What this is

The HospitalLedger.com weekly counts refresh, reverse-engineered from
`scripts/refresh_counts.sh` (bundle `195cd51f…`, spec `ops/muse-refresh-task.md`
`c735c242…`) and re-expressed as an agent-driven workflow. Previously the
scheduled job fired one opaque bash command; now the agent executes each phase
explicitly, checks the gate before advancing, and can retry or adapt a single
phase instead of re-running a black box.

**History it replaces:** a mac-mini launchd agent (`com.hospitalledger.refresh`,
Sundays 04:00) ran the FULL tier (`scripts/refresh.sh`: ingest → slim →
aggregates → R2 → `wrangler deploy`). It died in stages — wrangler had no
Cloudflare token under launchd, `mem_guard` SIGKILLed runs, the disk filled,
and the launchd job itself vanished by 2026-09-18. The site was stale from
2026-06-14. The counts tier exists because the parsed corpus only lives on R2
now: this tier re-probes MRF URLs, rebuilds counts, and publishes `meta/*` +
`prices/index.json` to R2, which the Worker serves directly
(`summary_source == "r2"`). No wrangler, no deploy, no git.

## Ownership

- **Muse owns the orchestration** (this skill + the cron body). Patch it freely
  when a phase needs a fix — that is the "update it automatically" part.
- **The operator owns the phase scripts** (`scripts/*.py`) via the pull bundle.
  Script fixes reach the job through the step-0 self-update; never edit
  `scripts/*` to make a check pass.
- **Data**: seed tables + `db/hospital_ledger.db` ship in the bundle.
  Caveat: a self-update re-extracts the bundle's DB copy, so probe history
  becomes whatever the bundle shipped.

## Pipeline contract (the whole thing)

Input: `~/hospital-ledger` (extracted bundle) + `~/hospital-ledger.env`
(R2 creds, mode 600). Output: refreshed `meta/*` + `prices/index.json` on R2
bucket `hl-mrf-parsed`, then the live site's `/api/manifest` reflecting it.

Invariants:
- Probe is `INSERT OR REPLACE` into `mrf_probe` — re-running the probe is safe.
- Never run `build_db.py` — it DROPs `mrf_probe` and erases all probe history.
- Publish order is load-bearing: `prices/index.json`, `meta/hospitals.json`,
  `meta/summary.json`, then `meta/manifest.json` LAST (it flips live
  `generated_at`; everything it describes must already be uploaded).
- `--limit` is a smoke test only; a partial probe must never be published
  (the old script refused this; the native workflow must too).
- Writes go only to `meta/` and `prices/index.json`. Never delete R2 objects.
- `validate_site_data.py --tier counts` must exit 0 before any publish.
- **Adjudication gate — separate from validation, binding on every lane
  (2026-11-12).** Validation proves a file is well-formed and
  identity-consistent; it says nothing about whether the CCN may be
  published. Before ANY publish from a lane this skill governs — the
  Phase 7 counts publish, the daily pricing wave, the publish-retry
  lane — the publish set is checked against the shared holds file
  `~/workspace/hl-fleet/adjudicated_holds.txt`: the ONE source of truth
  for do-not-publish (the fleet skill's Gate 3 is the record of the
  regime). The file is read at publish time; if it cannot be read, the
  publish does not proceed — fail closed, exactly as publish_mini's
  Gate 1 does. A CCN in the file is never published, however cleanly
  its file parses and however well its header matches: a held CCN in a
  wave's changed set is dropped from the publish set and reported; a
  held CCN inside a counts rebuild is a stop-the-publish defect (the
  rebuild's inputs must exclude it — never publish and repair after).
  A winning REJECT verdict (fleet skill Gates 4 and 6 — sticky REJECTs,
  federal exclusion) binds every lane identically: a CCN whose REJECT
  is visible in the run's own registry/verdict inputs is treated as
  held until Barklee's adjudication releases it, whether or not it has
  reached the holds file yet. CCN 150042's quarantine is separate,
  absolute, and equally binding on these lanes. This skill carries NO
  copy of the hold list — a copied list is a stale list by construction;
  holds change only by Barklee's adjudication, recorded per the fleet
  skill's hold-release standard. The pricing wave's own mechanics must
  perform this check before publishing; where the wave's tooling does
  not, the agent running or supervising the wave performs it against
  the changed set before the publish proceeds.
  **The gate binds every WRITE of a publish set, not only the publish
  moment (2026-11-15, tutor).** Any path that records CCNs for later
  publish or retry — an exception handler parking a failed set, a
  deferred/unpublished list in lane state, a pending-publish manifest —
  filters the set against the holds file BEFORE writing it; an
  all-held set records nothing. A publish set read back from any such
  record is filtered again on read: a poisoned or stale record
  (written by older code, by hand, by any lane) never reaches a
  publish, and the strip is logged. (Second founding incident: wave
  65, 2026-11-15 — the publish itself was correctly filtered to
  330154, but the lock-release exception handler parked the UNFILTERED
  changed set, including held federal closures 33016F/33019F, into the
  retry manifest, where a later retry could have published them. The
  wave's park path now filters at the single choke point every park
  funnels through — `hl_wave.py` `drop_held`/`park_for_retry`,
  regression-tested, and sabotage-validated 2026-11-15 with a planted
  poisoned manifest fed to the real retry entry: held CCNs dropped,
  manifest self-cleaned, publish machinery never entered. Any lane
  adding a new deferred-set write adopts the same shape.) (Founding incident:
  pricing wave 62, 2026-11-12, published 31001F — a wave-11e federal
  closure sitting in the holds file — because no text bound this lane
  to it.)

## Native runbook — execute in order, gate each phase

Set up once per run (all commands run with `cd ~/hospital-ledger`):

```bash
ROOT=~/hospital-ledger; cd "$ROOT"
TS="$(date -u +%Y-%m-%dT%H-%M-%SZ)"
LOG="$ROOT/data/refresh_logs/counts-$TS.log"; mkdir -p "$ROOT/data/refresh_logs"
PRODUCER="${HL_PRODUCER:-muse.ai nova}"
OUT="${OUT:-$ROOT/data/site-out}"
CONCURRENCY="${CONCURRENCY:-12}"
# log every phase:
exec > >(tee -a "$LOG") 2>&1
```

### Phase 0 — Self-update (first, every run)
Fetch the bundle pull endpoint (`/pull/pub/hospital-ledger-pipeline.sha256`)
(Bearer `BEARER_SHIM_KEY` from `~/.config/muse-creds/env`; never
paste the key anywhere). If it differs from
the counts-tier goal workspace file `hidden_files/pipeline-sha256.txt`:
download the tarball, `sha256sum`-verify it, `tar --no-same-owner -xzf` over
`~/hospital-ledger`, write the new sha to the watermark file.
(`~/hospital-ledger.env` lives outside the tree — verify its checksum is
unchanged after any re-extract.)

### Phase 1 — Environment
```bash
[ -x .venv/bin/python3 ] || python3 -m venv .venv   # PEP-668-safe; needs python3-venv
export PATH="$ROOT/.venv/bin:$PATH"
.venv/bin/python -c "import httpx" 2>/dev/null || .venv/bin/python -m pip install --quiet "httpx==0.28.1"
# httpx 0.28.1 crashes on IPv6 literals in NO_PROXY (InvalidURL: Invalid port: ':1]'):
strip_ipv6() { printf '%s' "$1" | tr ',' '\n' | grep -v ':' | paste -sd, - ; }
[ -n "${NO_PROXY:-}" ] && export NO_PROXY="$(strip_ipv6 "$NO_PROXY")"
[ -n "${no_proxy:-}" ] && export no_proxy="$(strip_ipv6 "$no_proxy")"
```
Gate: `.venv/bin/python -c "import httpx; print(httpx.__version__)"` prints `0.28.1`.

### Phase 2 — Probe
```bash
.venv/bin/python scripts/probe_mrf_urls.py --all --concurrency "$CONCURRENCY" --run-id "$RUN_ID" --method edge|mini|retry
```
4,335 URLs at the 2026-11-15 run; duration is egress-bound — minutes on
healthy legs, hours when degraded. The runner drives the three methods
in order under one run_id (see the method ladder below). Gate: coverage
is total (answered + skipped == seeded, pending == 0 in the
`mrf_probe_run` ledger), the probe's own `probe complete` line printed,
AND the plausibility check below passes.
Recovery: re-run the phase — the ledger makes it a RESUME, not a
restart (answered items are never re-probed; a kill loses at most one
in-flight chunk) — subject to the failure classes below.

#### Phase 2 failure classes & the saturated-probe rule (2026-11-15, tutor)

- **KILLED-PROBE** — the probe process dies by signal with no traceback
  (the log's last line is a progress line, or the shell reports
  `Killed`). The sender of the signal is UNPROVEN until measured (peak
  RSS, journal/dmesg record captured at failure time): never write a
  mechanism ("OOM", "reaped") into an incident record without the
  discriminating measurement — the fleet's 2026-11-02 precedent proved
  identical silent deaths on this VM were lifecycle reaping, NOT OOM
  (supervised run rc=0 at 36 MB peak RSS). A killed probe is its own
  class in the run record, with the signal/exit recorded — never folded
  into a generic "build/validate failed".
- **FROZEN-SIGNAL** — a progress sub-counter static while the main
  counter advances (attempt 1, 2026-11-15: `alive` pinned at 782 across
  1,400 consecutive probed items). This is the fleet's wedged-controller
  signature generalized to any long probe: name it in the run record.
  A long frozen stretch whose outcomes are transport-class is evidence
  about the transport, not about the hospitals.
- **SATURATED-PROBE — the publish hazard.** Probe outcomes split into
  HTTP answers and transport-class outcomes (status −1/−2: timeout /
  connect / protocol errors). A probe whose transport-class outcomes
  exceed its HTTP answers measured the transport, not the hospitals:
  classify it TRANSPORT-DEAD however it exits — never published, and
  its rows never treated downstream as hospital deaths. A
  `probe complete` line does NOT clear this check; the `by_status`
  breakdown is part of the gate. (2026-11-15: both killed attempts
  carried long transport-saturated stretches; had either run completed,
  every prior gate would have passed it and thousands of false deaths
  would have flowed into the counts build. The kills prevented a bad
  publish by accident, not by design — this rule makes it design.)
- **Instrumentation is part of the phase, not a nicety.** The
  `by_status` breakdown must be printed periodically during the run and
  at ANY exit, success or failure — a diagnostic reachable only on
  success is a concealer. And a probe of this size must persist
  incrementally (per-chunk commit) so a kill resumes instead of
  restarting from zero. **IMPLEMENTED 2026-11-15** under Barklee's
  self-completing-refresh directive (which supersedes, for this fix,
  the bundle-only route and the report-only rule in "When something
  breaks"): `probe_mrf_urls.py` sha256 `e79b4899…` (run ledger
  `mrf_probe_run`, 50-item chunk commits, periodic + on-exit by_status,
  per-item exception containment, advisory preflight) and
  `hl_counts_refresh.sh` sha256 `2203836b…` — the EXECUTING copy is the
  goal's `hidden_files/hl_counts_refresh.sh` (the systemd unit's
  ExecStart); `pipeline/hl_counts_refresh.sh` is byte-identical to it.
  Proven the same day on a scratch DB: a SIGKILLed 40-item probe
  resumed and completed with every pre-kill row byte-identical (no
  re-probe); unanswerable items skipped only after all three methods
  with zero false deaths written; an edge-leg startup timeout caught
  live and fixed in the same pass (preflight is advisory; one method's
  operational failure never aborts the ladder). **Bundle hazard:**
  Phase 0 re-pulls the pipeline bundle when its remote sha changes —
  the next bundle build must fold in these two files at these shas or
  the fix reverts; verify the shas after any bundle change.

#### The method ladder & the skip rule (2026-11-15, Barklee directive)

Phase 2 tries each item by up to **three different methods**, in order:
(1) **edge** — the `hl_edge` Worker fetch
(`HL_FETCH_PROXY=https://hospitalledger.com/api/fetch`), the sanctioned
primary lane (a bare direct probe from the VM is forbidden since the
2026-11-05 approval-card guard; the probe fails closed without
HL_FETCH_PROXY in edge mode, and the runner stops with code 30 if the
unit env loses it); (2) **mini** — the Mac mini's egress (curl over SSH,
batched — the 2026-11-05 guard's own sanctioned fallback); (3) **retry**
— a second edge pass, time-separated by the whole mini pass, eligible
only for items both edge and mini already attempted (transient WAF /
rate-limit windows clear, so a delayed re-ask is a genuinely different
attempt). **Removed 2026-11-15 (approval-card bug, Barklee report):**
the resilient-egress proxy at 127.0.0.1:8899 as method 2 — it is a
CONNECT proxy, so the VM process names every hospital domain to the
gateway and the approval gate cards each first-seen one (~24 cards in
one morning, bursts 11:03–11:13 PT). A lane is card-free only when the
VM process's peer is one fixed already-granted domain (the hl_edge
Worker) or the fetch executes on another machine (the Mini) — see the
fleet skill's CONNECT-proxy trap entry. Never re-add a CONNECT-proxy
or direct method for hospital domains. The
first method to return a real HTTP status answers the item, finally.
A transport-class outcome (−1/−2) is not an answer: the item stays
pending for the next method. An item still unanswered after all three
methods is **SKIPPED**: recorded in the ledger as skipped with its
three methods and attempts, **never written to `mrf_probe` as dead**
(its prior probe row stands — the item keeps its last-known state),
and counted in the run's report (`probe_skipped` in the status file).
A skip is an exhausted no-answer, never a silent drop and never a
hospital death. If a phase completes with **zero answered** (every leg
dead for every item), that is a transport incident, not a data result:
the runner stops with code 30 and it escalates as leg infrastructure —
publishing an all-prior-data refresh would only disguise the outage.

#### Self-improvement on a novel failure (auto-tutor, 2026-11-15)

When a run stops on a failure shape that is **not in the failure
classes above**, the supervising agent does not merely report it: it
runs the AI Tutor loop on the gap in the same pass — classify the
shape (TAC: trigger / amplifier / concealer), make the ONE minimal
skill edit that names the class and its recovery, re-test the edited
text with a fresh-context probe, sync the skill across the board, and
log the iteration in the run record. A shape that is a code defect in
the pipeline itself is fixed via /code under the same directive
(Barklee, 2026-11-15: the refresh "should basically always keep
running and trying to get completed" while "auto improving the
skill") — tested before it ships, never as a way to force a check
through: a `validate_site_data.py` FAIL is still reported as FAIL.
Escalate to Barklee only when the shape survives the tutor loop
unclassified, when the fix would cross a one-way door, or on the
all-legs-dead transport incident above.

### Phase 3 — Enforcement match
```bash
.venv/bin/python scripts/ingest_cms_enforcement.py   # idempotent, reads seed/cms_enforcement.csv
```
Gate: exit 0.

### Phase 4 — Registry + summary
```bash
.venv/bin/python scripts/build_site_data.py   # writes public/data/summary.json + hospitals.json
```
Gate: exit 0; both files newer than phase start.

### Phase 5 — Assemble contract tree
```bash
rm -rf "$OUT"; mkdir -p "$OUT/meta" "$OUT/prices"
cp public/data/summary.json "$OUT/meta/summary.json"
cp public/data/hospitals.json "$OUT/meta/hospitals.json"
cp public/data/prices/index.json "$OUT/prices/index.json"
.venv/bin/python scripts/make_manifest.py "$OUT" --producer "$PRODUCER" --tier counts \
  --note "native refresh $TS"
```
Gate: `$OUT/meta/manifest.json` exists.

### Phase 6 — Validate (the gate)
```bash
.venv/bin/python scripts/validate_site_data.py "$OUT" --tier counts --quiet
```
Gate: exit 0. Then print the two report lines:
```bash
.venv/bin/python -c "import json;print('generated_at:',json.load(open('$OUT/meta/summary.json'))['generated_at'])"
.venv/bin/python -c "import json;d=json.load(open('$OUT/meta/summary.json'));print('compliant:',d['compliant'],'/',d['cms_required_total'],'=',d['compliance_pct'],'%')"
```
On validation failure: report the FAIL lines, STOP — nothing is published.

### Phase 7 — Publish (only on a publish run)
Preconditions: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `R2_ENDPOINT`
set (from `~/hospital-ledger.env`); this is NOT a `--limit` run; the
adjudication gate (Pipeline contract) has run on this publish set in this
run — holds file read at publish time, no held CCN in the rebuilt set.
```bash
export R2_BUCKET="${PARSED_R2_BUCKET:-hl-mrf-parsed}"
.venv/bin/python scripts/r2_put.py --check   # HEAD bucket must be 200
for k in prices/index.json meta/hospitals.json meta/summary.json meta/manifest.json; do
  .venv/bin/python scripts/r2_put.py "$OUT/$k" "$k"   # manifest LAST
done
```
Gate: every upload exits 0. On failure: stop, report which key failed.

### Phase 8 — Live check
Poll `https://hospitalledger.com/api/manifest` (cache-busted) up to 20 × 10 s
until `generated_at` equals the run's and `summary_source == "r2"`.
Gate: match within 200 s. On failure: report last-seen values.

### Phase 8.5 — Copy sync: the copy-truth gate (on EVERY push; also standalone on request)

The counts publish updates DATA only. The site's written copy — README
stats, homepage prose numbers, the procedure carousel — lives in the GitHub
repo's Worker source and drifts silently as the data moves. This phase is
the standing guard (added 2026-11-06 at the operator's direction after the
homepage was found claiming "Cloudflare Pages" and May-era counts).

**Trigger (2026-11-11, forge):** this gate runs on every push that changes
live data or deploys the Worker — this runbook's counts publish, a fleet
publish (a `publish_mini` campaign publish or a daily pricing wave), and
any Worker deploy under `/ship` — whoever ran the push. The pushing lane
invokes the gate in the same work item and records its outcome next to the
push result; a push is not complete until the gate has run. Live counts
move most often under fleet publishes, so the trigger lives with the push,
not with this runbook's calendar.

1. **Run the repo copy audit** in a current checkout of
   `barkleesanders/hospital-ledger` (Mini `~/hl-adv`):
   `npm run audit:copy` (`scripts/predeploy_audit.py`). It verifies README
   and home.tsx claims against live `summary.json` ground truth. On FAIL,
   set each flagged claim to the audit's expected value — the audit's
   numbers come from the data, never hand-pick replacements. A
   `LIVE-ONLY figure hardcoded` FAIL is the exception: remove the number
   and link the live `/data/summary.json` field it names (figures that
   move with every publish are not written into the README). (2026-11-06:
   5 README claims were stale this way — 5,025→5,398 hospitals,
   81,783,100→84,697,056 rows, 17.7M→18.8M CPT rows, 5,040→5,406 index.)
2. **Carousel basis check — basis-aware, never cross-compare.**
   `src/components/ProcedureCarousel.tsx` `PROCEDURE_SLIDES` medians are
   **gross-charge p50** and its min/max are **gross p5/p95**; the procedure
   PAGES headline **cash** stats. Verify each slide's `median` against
   `GET /api/procedure/<code>` → `stats.gross_p50` and `hospitals` against
   `stats.hospital_count`. NEVER "correct" the carousel from page text
   (cash basis) or from raw min/max — a 2026-11-06 audit nearly did exactly
   that; the carousel was right, only its basis was unlabeled (it now
   carries a visible "gross charges, 5th–95th percentile" note). If
   `gross_p50`/`hospital_count` genuinely drift, update medians/counts via
   the repo flow below; p5/p95 await a full-rows source (the cpt-index API
   serves only a top-25 sample per code).
3. **Code-count claims**: the homepage's "N pipeline scripts, ~X lines of
   Python, ~Y lines of TypeScript" is recomputed from the repo, not
   remembered: `find . -name '*.py' -not -path './node_modules/*' -not -path './.git/*'`
   (count + `wc -l`), same for `*.ts`/`*.tsx`. (2026-11-06 measured:
   78 py files / 26,109 LOC; 52 ts+tsx files / 11,958 LOC.)
4. **Ship path for any copy change**: `main` is protected — branch, PR,
   wait for CI (verify 22/24/26, analyze, CodeQL), merge, then deploy from
   the checkout with `npm run deploy` (scripts/deploy.sh) and verify the
   new copy on the live homepage. Precedent: PR #55 (2026-11-06), merge
   `9c25e57`, Worker version `a248e618`. The predeploy gate
   (`npm run predeploy`) must be green first; its harness step needs
   Playwright's chromium headless shell (`npx playwright install chromium`).
5. **Every number, every surface.** `audit:copy`'s named coverage (README +
   home.tsx) is a floor, not the gate. Sweep the remaining copy surfaces —
   about, about-the-numbers, FAQ, the submit page, footer — for figures:
   each must map to a named field of the data of record (`summary.json`,
   `/api/coverage`, the D1 registry read-back, or the live index). A
   figure with no mapping is removed or given one — never carried forward
   from a previous copy pass. A stale claim on a surface the audit does
   not check is still this push's defect: fix it in this push via the
   step-4 ship path, and extend the audit's coverage in the same PR when
   the claim is a recurring figure.
6. **Purpose check.** Read the copy's statements of what the site is and
   does (homepage hero, about page, README lede) against the site as it
   actually behaves today — features shipped or removed, the search
   behaviour, the hospital-submission flow. A statement describing a
   feature that no longer exists, or a purpose description that omits a
   path the site now offers (e.g. hospital submission), is corrected in
   this push like any stale number.
7. **Provenance & limitations check.** Read the copy's method statements
   against the pipeline's actual method (the fleet skill is the record):
   files are discovered from each hospital's own `cms-hpt.txt` pointer,
   fetched from the hospital's own hosting, identity-gated on the file's
   own header, refreshed by the daily pricing waves and the weekly
   harvest. Copy may not claim a check the pipeline does not run. Then
   read the limitation statements against the CURRENT measured census
   (fleet skill, wave-14 classes): the verification buckets
   (header-verified / filename-convention / shared-explained / suspect /
   unverifiable) with their current counts, and the standing honesty
   rules — posting a file is not CMS compliance; standard charges are not
   what a patient pays; federal facilities are excepted from the rule. A
   universal claim ("every file verified") over a catalog whose measured
   buckets say otherwise is a defect of the same class as a stale count:
   fix in this push, with wording taken from the measured buckets, never
   from memory.
8. **Post-deploy closure.** The gate is not discharged by the pre-deploy
   audit. After any deploy or data publish, run `npm run audit:copy:live`
   (`scripts/predeploy_audit.py --check-live`) and re-check the surfaces
   steps 5–7 swept against the live site; `audit:copy:live` must PASS
   before the push is declared done. A stale figure or false statement
   found live is a defect of THIS push: fix it in the same work item (a
   follow-up PR through the step-4 path, immediately), and do not report
   the push complete until the live copy verifies — "note it for the next
   pass" is not a disposition this gate recognises. Where a figure has to
   be hand-edited into static copy, treat the hand-edit itself as the
   defect signal: prefer the summary-driven dynamic rendering the data
   pages already use; where static text must carry a number, the number
   is regenerated at push time from the data of record, never carried
   forward from the previous pass.

### Phase 9 — Report
- exit code + log path; `generated_at`; `compliant X / Y = Z%`
- delta vs the pre-run snapshot: newly-live and newly-dead MRF counts
  (diff `public/data/hospitals.json` before/after on `has_live_mrf`)
- probe accounting: answered / skipped counts from the status file —
  skips are always reported, never folded into newly-dead
- on failure: last 20 log lines verbatim, classified by the runner's
  failure split — **transient classes (phase-0 transport, probe
  operational, publish, live-check lag) resume automatically until the
  run completes** (persistence doctrine, 2026-11-15: the refresh keeps
  running and trying to get completed; phases are idempotent and the
  probe resumes from its ledger, so a retry never redoes finished
  work); **data classes (env, enforcement, build, guard, assemble,
  validate) and the all-legs-dead incident stop the run** and engage
  the auto-tutor step above — reported with the shape, left for a
  human only when the tutor loop cannot classify or fix it
- log the outcome as an activity entry on the tracked item

## Failure semantics (match the old script's exit codes)

0 ok · 1 build/validate failed · 3 publish failed · 4 post-publish live check
failed. Report the code, never invent a success.

## When something breaks

The agent may patch THIS SKILL and the cron body (orchestration is
Muse-owned). It may not patch `scripts/*.py` to force a check through — a
`validate_site_data.py` FAIL is reported as FAIL. **Supersession
(2026-11-15, Barklee's self-completing-refresh directive):** a phase
script that is itself buggy is fixed in place via /code under the
auto-tutor step — tested (syntax + smoke) before the run resumes, with
the fix's sha recorded in this skill — instead of waiting for the next
bundle; the bundle must then fold the fix in (see the Phase 2 bundle
hazard). The no-force-a-check rule is unchanged.

## Lessons — 2026-10-13/14 publish-repair run (all live-verified)

- **Transport is bundle-owned; never hand-roll an alternative.** The VM
  egress proxy cuts large S3 transfers at random points (urllib GET of the
  1.39 MB index truncated 15/15 in early diagnosis). The operator's fix (bundle
  `4fe3aed1…`, watermark it in phase 0) makes `r2_put.py` GET **resume from
  the first missing byte** with a signed Range request pinned by If-Match
  to the first response's ETag, verifies single-part ETag == body MD5, and
  doesn't consume retry budget for progress-making attempts. Live proof on
  this VM: canonical index fetched in 7 requests (1 + 6 resumes) —
  1,386,703 B, sha256 d8f6d61d…, and `scripts/test_r2_put_get.py` is 10
  tests. If a future GET stalls, count the `body ended at N/M bytes,
  resuming` lines on stderr before concluding anything.
- **Verify the synced build base before building (structural, in
  `hl_wave.py`).** The live manifest records every artifact's size+sha256.
  Wave 35's S3 sync failed and the CDN fallback served the **stale
  site-bundled index** (Sept 27, 3,810 hospitals) as the build base; only
  the count gate saved the publish. `verify_synced_base()` now checks the
  synced `prices/index.json` against `/api/manifest`'s artifact record at
  sync time and parks (`base-verify-fail`, transport class) on any
  mismatch or unverifiable manifest. A stale base is impossible to build
  on, not merely caught downstream. Site routing facts behind it:
  `/data/prices/index.json` serves the site bundle (NOT the R2 object);
  `/data/prices/<ccn>.json` 404s; the live index is served at
  `/api/prices-index` (use it for live spot-checks).
- **Canonical-reference discipline.** Before diagnosing any "corrupt
  index", establish which copy is canonical from R2 itself (direct
  `--get-file` + the manifest record), never from the site bundle or a
  local file. Canonical at this run: 1,386,703 B / 3,823 hospitals /
  sha256 d8f6d61d7253685c….
- **Publish-lock semantics under a cutting proxy (hl_wave.py, VM-owned
  layer; regression-tested in `test_hl_wave_fixes.py`).** A cut response is
  ambiguous — the op may have landed. Therefore: lock RELEASE retries 3×
  (one cut DELETE left a zombie lock for the full 900 s TTL); lock ACQUIRE
  retries transport failures and may adopt a lock held by its OWN owner —
  parse the holder from `lock held by <holder>` and compare, because
  r2_put ownership errors name BOTH parties (`… not <requester>`) and a
  substring match false-adopts a foreign lock (happened live once);
  lock CONTENTION is never recorded as r2_put route-health failure (it
  earned a bogus 30 m cooldown that delayed a healthy retry by an hour);
  uploads run ONE KEY per `r2_put` invocation with per-key retries —
  the old single 12-key invocation lost all progress to one cut
  connection. PUTs are idempotent; order preserved, manifest LAST.
- **The std-gate streak is a manual-review gate, not a wall.** After
  `no_progress_streak >= 3` waves stop with exit 3. The sanctioned reset:
  diagnose + fix the root causes, verify the fixes, back up
  `~/workspace/tools/state/loops/hospital-ledger-wave.json`, zero the
  streak, and write the evidence into `resume_reason` (precedent
  2026-09-29 and 2026-10-13). Same pattern for a route-health cooldown
  earned by misclassified failures: back up `hl_r2_route_health.json`,
  reset, document why the failures were misclassified.
- **Flaky-proxy failure shape to expect mid-publish:** `RemoteDisconnected`
  in `http.client._read_status` on small ops too (lock acquire/release,
  upload status reads), in bursts of ~1–3 minutes. The correct response is
  the retry machinery above plus patience — never a transport rewrite and
  never a publish without byte-verify + live manifest read-back.
- Run evidence for this section: wave of 2026-10-14T00:14Z + two
  retry-publishes; final live state — manifest `generated_at`
  2026-10-14T00:56:57Z, producer `muse.ai nova (wave-loop)`; index
  1,389,589 B / sha256 007e52651400… / **3,831 hospitals** (canonical
  3,823 + the 8 staged reparses), verified identically via R2 direct
  fetch, `/api/manifest`, and `/api/prices-index`. `hl_wave.py` fix suite:
  `test_hl_wave_fixes.py`, 25 tests. Ops record:
  `hidden_files/publish-fix-run-2026-10-13.md` in the goal tree.

## Available connectors

Use `muse.connector_search` to find the current connector docs before following
recovered instructions.
