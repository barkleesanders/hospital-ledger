# Full-universe change detection (ops/probe)

One ranged GET (first 4 KiB) per unique MRF URL, fanned out through the
`hl-probe` Worker, with a direct-fetch rescue for what the Worker cannot read.
Measured 2026-12-26: 5,408 URLs in ~100 s. The wave's full-download probe did
50 URLs a day.

- `run.sh detect` (daily) writes `changed.json`, `stale.json`, `report.json`
  under `~/.local/state/hl-probe/`. It never publishes.
- `run.sh monitor` (hourly) is silent when healthy and sends one alert per new problem,
  prefixed `[Hospital Ledger]`, posted to the
  cloud alert queue (route `hl`) by `~/tools/fleet-alert/fleet_alert.py`; the queue owns delivery and re-delivery.
- The monitor also alerts (`stale_aggregates`) when the procedure, payer, ranking or CPT-index
  copies are more than 7 days older than the last price publish. No publish rebuilds them; the
  alert clears after `build_aggregates.py` output is uploaded by hand through the gated path.
- Fingerprint = total size + hash of the first 4 KiB. A change that keeps both
  is not seen; the file's own `last_updated_on` sits in those bytes.
- Mini leg: URLs that the Worker and Oracle cannot read but the Mini can (`unreadable.json`
  `readable-from-mini`, then sticky `mini_leg` in `state.json`) are fetched from the Mini
  inside the same daily pass and fingerprinted the same way. `detect.py --dir S --mini-only`
  runs just that leg. A URL that newly becomes Mini-only is picked up after the next
  `unreadable.py` run (not on a timer).
- `changed.json` entries stay listed until `detect.py --ack FILE` (the
  entries that reparsed OK, copied from `changed.json`). Feed CCNs to the publisher; publishing stays serial and gated.
- Token: `~/.config/hl-probe/token` (mode 600) = Worker secret `PROBE_TOKEN`.
  Deploy: `wrangler deploy -c ops/probe/wrangler.jsonc`.

## Consumer: detector lists to the live site (off the Mini)

`run.sh consume` (timer `hl-consume`, 05, 11, 17 and 23:00 PT) runs `cloud_consume.py` on Oracle:

1. State bundle. Data (holds, verdicts, header aliases, registry DB) and `publish_mini.py` are packed from
   `~/.local/share/hl-state/` on Oracle, the source of record since 2026-12-29 (edit holds and verdicts
   there). Code (R2 guard, deny list, identity gate and policy, the publish-tree scripts) is this repo's
   main, from the deployed copy (`sync_state.CODE`): change it here, never under `hl-state`.
   A copy goes to R2; `sync_state.py --restore` rebuilds the folder from it. Anything missing = nothing runs.
2. Fetch on Oracle (Daytona's network resets hospital hosts).
3. Native `hl-ingest` build: in Daytona sandboxes, one per 250 MB of sources, 1 to 8 (2026-12-31).
   What has no result is tried once more in new sandboxes, then deferred; a batch with no result at all stops
   before staging. Oracle builds only when a person passes `--lane oracle`. Its containers get at most 1 CPU.
   `build_ingest.sh` builds it from Artifacts `hl-ingest` main: both processor types in one Daytona sandbox,
   installed only when both report the same build id. Nothing compiles on Oracle.
4. Canonicals staged in R2 `_pipeline/staging/<run>/`.
5. `publish_stage.py` in a container runs `mini_consume.py` and `publish_mini.py` unmodified:
   the same validation, identity gate, dry run, diff against live, byte-verify and read-back.
6. After the live read-back: canonicals to R2 `_pipeline/store/<ccn>/<sha>.json.gz`, then ack.

R2 access is only through the `hl-publish` Worker (`publish_worker/`, bearer token
`~/.config/hl-cloud/token` = Worker secret `PUBLISH_TOKEN`). It has no delete route, requires the
publish lock for live keys and for the totals (`aggregates/`, `indexes/cpt-index.json`), and compare-and-swap for `prices/index.json` and `meta/manifest.json`.
Workers Builds deploys it from main when `ops/probe/publish_worker/` changes. Outside the live keys, the totals and
`_pipeline/` it writes only what the submissions job returns (`submissions/<id>/`, never `raw/`).

Setup on a new host: `build_ingest.sh`, the token file, `sudo` docker, `~/tools/daytona-lane`.

The Mini build-and-publish fallback (`consume-mini`) was retired on 2026-12-29: that publisher did not
take the R2 lock. The Mini is used only to fetch files that refuse the Worker and Oracle (Mini leg above).

Held or skipped CCNs go to `skips.json` with the reason and are retried after 7 days or
when the file's bytes change. Turn it off with `systemctl --user disable --now hl-consume.timer`.

### Hospital submissions (`run.sh submissions`, 2026-12-30)

Timer `hl-submissions`, every 15 minutes: `scripts/process_submissions.py` claims files uploaded at `/submit`,
parses them with `hl-ingest` in a disposable container (while no consumer batch runs), and writes the report
and CMS-template file back through `hl-publish`. It never publishes: a submission that passes every listing
check is recorded `publish_deferred` and alerted for a person. Units: `systemd/hl-submissions*`.

- A fault of this host (docker, R2, memory) puts the file back; it is tried again after 6 hours, 4 runs in all.
- A file that cannot be parsed, or is over the limits (1 GiB, 200 MB parsed), ends as `process_failed` and is
  alerted once. `process_submissions.py --id <id>` runs such a file again.
- Uploads are untrusted. The parser and the CMS validator (`cms-validator/package-lock.json`) run in containers
  with a memory limit and without network or token.
- While a file is processed the job holds `consume.lock`, so an `hl-consume` tick can be skipped. Its jobs stay
  queued for the next one.

### Source size (2026-12-29)

There is no per-file source size cap. The fetch and the native parser stream: a 3,442,779,351-byte CSV (340084)
built at 16 MB parser RSS. What binds is checked where it binds, and a source that does not fit is **deferred**
whole (`DEFERRED <ccn>: ...`), never cut and never recorded as a skip:

| What | Bound | Where |
|---|---|---|
| Host disk | `hl_disk.py`, asked before every large write and during each download: all Hospital Ledger folders together hold 8 GiB at most, and 10 GiB stay free on the disk. What does not fit first clears sources of dead runs, then waits 10 minutes, then is put off to the next run. Being put off costs a page or an upload none of its tries, and `hl-monitor` reports pages that have waited for over 24 hours. Why these numbers: the head of that file. See: `python3 hl_disk.py status` | `hl_disk`, called by `mini_consume`, `fetch`, `daytona_reparse`, `daytona_publish`, `cloud_consume`, `reparse_all`, `r2_cloud`, `process_submissions` |
| Build work space (RAM-backed, 7 GiB) | 1.3 x source bytes + 1 GiB (measured peak 1.28 x) | `cloud_consume.fit_build` |
| Daytona sandbox | 5 GiB, or for a larger shard the larger of the build work space and 2 x source bytes, plus 1 GiB; Daytona allows 10 | `daytona_reparse.disk_gib` |
| Raw canonical | 1 GB, counted from the stream; over it = hold. `HL_MAX_RAW_CANONICAL` raises it (at most 4 GB) for a run that names one CCN | `mini_consume.validate` |

Above 500 MB raw a canonical is read item by item (`scripts/canonical_stream.py`): `mini_consume.canonical_stats`
does it itself, and `publish_mini.py` runs `scripts/slim_large.py` instead of `slim_parsed.py`. That wrapper runs
`slim_parsed.py` unchanged, because the `hl-slim` kernel refuses any other version of it.


`MAX_BATCH_BYTES` (3 GB) bounds a batch of several files. One larger file runs alone when the host can take it;
one the host cannot take is left out of selection, with a message, so it never blocks the others.
A transfer is cut when it stalls (under 10 kB/s for 300 s), not after a fixed total time.

### Putting an unpublished hospital back (`--restore`, 2026-12-28)

A CCN taken off the site (identity takedown) can never come back through the normal run: selection needs it
in the live index and its URL in the detector's universe, validation compares against a live record that now
answers 404, and the diff check holds anything "not in the live index". All three are right for a refresh
and wrong for a return.

`cloud_consume.py --restore SOURCED.json [--ccns A,B] [--live]` takes `{"ccns": {ccn: {"url": ...}}}`: URLs
whose own header was judged ACCEPT against the registry (the replacements lane writes this file). A CCN is
taken only if it is not in the live index, is in the registry, is not held or quarantined, and (CCN, URL) is
not a denied pair; the deny list is read with the guard's own loader, and a missing, invalid or empty list
takes nothing. At most 10 a run, inside the same batch byte bound as a normal run (each entry's `size`;
unknown counts as 1 GiB; see "Source size"). The jobs are marked
`why="restore"`; for those only, validation accepts a missing live record (and refuses one that exists) and
the diff check admits the new index row if it carries priced rows. Everything else runs as for any batch:
fetch, native build, validation, the publisher's identity gate, dry run, diff, lock, compare-and-swap, guard,
byte-verify, live read-back. Publish one CCN first and read it back by hand, then batches.

A takedown leaves the wrong hospital's price object at `prices/<ccn>.json` (R2 is never deleted), and the
guard compares the replacement with it: fewer rows or an older date refused the whole batch (22 CCNs on
2026-12-28). `restore_preflight.py` runs in the publish container, round the diff check, and asks the guard
about each restore CCN's price file before anything is uploaded. A CCN the guard would refuse is held with
the guard's words and dropped; the rest publish. The one exemption: when the stored object is a denied
(CCN, file) pair for that same CCN, the CCN is not listed with rows, the new file passed the gates and has
at least 500 rows, the run names exactly that CCN in `HL_R2_ALLOW_ROW_DROP` / `HL_R2_ALLOW_OLDER_SOURCE`.
A smaller file is held for a person. The values are computed on each pass and replace anything in the
environment; nobody types them. The guard and the deny list are unchanged and still judge the upload.

The publish container reads its variables (the Worker token among them) from a 0600 file passed as
`docker run --env-file`, removed once the container has started. Never `sudo --preserve-env=NAME`: sudo
logs the preserved values to the journal and `/var/log/auth.log` (found 2026-12-28; `test_cloud.py`).

An interrupted live run leaves `cloud_inflight.json` in the state dir and
`_pipeline/staging/<run>/pending.json` in R2. The next live run finishes it first.

## Discovery promotions (`discovery_bridge.py`, 2026-12-29)

The weekly discovery writes promotions into its own database. The daily `universe.py` pass reads it:
a CCN the universe lacks is added; a URL the universe already has is never replaced. A different URL,
or a CCN not on the site, whose own header the identity gate ACCEPTs is listed in `candidates.json`.
`run.sh consume` takes candidates after the detector's lists: a listed CCN as a normal refresh, an
unlisted one through the restore path (at most 10 a run). Unreadable discovery data, holds or deny
list keeps the previous universe and alerts (`discovery_bridge`). A candidate whose file is older
than the date the publisher's own URL declares is held, even when the live record states no date.

## Code on the host follows main (`follow_main.py`)

`run.sh detect|consume|identity` updates `~/tools/hl-probe`, and `offvm.sh` updates
`~/tools/hl-discovery/app` before a new run, from Artifacts `main` with the read-only
token in `~/.config/hl-artifacts/` (1 year; `hl-monitor` warns 30 days ahead). No clone stays. Artifacts away, a deny list that would lose a pair, a hand-edited file or a file that does not
parse: the last good copy runs and `FOLLOW-MAIN FAILED` is printed and alerted. State:
`~/.local/state/hl-follow/`.

## Identity of what is already live (2026-12-27, CCN 070028)

The publish gate judges the candidate about to be published. It never looked at a page that was
already live, so a page seeded before the gate existed kept another hospital's prices, and the gate's
refusal of a fresh copy of that same file was filed as a routine skip.

- `run.sh identity` (weekly timer `hl-identity`) runs `identity_sweep.py`: one ranged GET of each live
  page's own source file, the file's stated identity (`scripts/hl_source_identity.py`) judged by the one
  admission function (`scripts/hl_admission.py`). It writes `identity_sweep.json` and `identity_wrong.json`
  and never publishes. `wrong` = every address in the header is in another state, with no doubt attached;
  everything less certain is `suspect` and waits for a person. `hl-monitor` alerts on any `wrong` row and
  on a sweep that is missing or over 200 h old.
- A clean sweep is not a clean catalog. Rows with no readable header or an unreachable source are not
  judged; the sweep prints that count every run (measured 2026-12-28: 2,178 of 5,609).
- `scripts/hl_identity_denylist.json` lists (CCN, source file) pairs proven to be another hospital's.
  `scripts/hl_r2_guard.py` refuses any live write that would leave such a pair listed, with no opt-out
  variable; a missing or invalid list refuses every live write. The list travels beside the guard
  (the state bundle, the cloud container).
- `live_takedown.py plan|apply --dir WORK` unpublishes exactly the denied pairs that are live: index,
  summary, manifest, under the publish lock and compare-and-swap. No object is deleted and
  `meta/hospitals.json` is not touched, so compliance counts do not move.
- `run.sh denied-live` (timer `hl-denied-live`, every 10 minutes; units in `systemd/`) runs
  `denied_live_check.py`. The guard only protects a host that runs it; a publisher with an older tree
  (the Muse VM after a stale bundle re-extract, 2026-12-27) can list a removed CCN again. This check
  trusts no publisher: it reads the live index and, for each denied CCN the index lists, the
  `source_url` in the head of its live price file. A denied pair that is live is alerted through the
  `hl_health` relay and removed with `live_takedown.py plan` then `apply`; the plan must name exactly
  the CCNs the check saw. An unreadable index, a missing or invalid deny list, or an unreadable price
  head is an alert and exit 1, never a takedown. A failed takedown leaves `denied-live-takedown-failed`
  in the state dir, alerts, and is tried again every run. Passes with something to say are appended to
  `denied-live.jsonl`. Silent when nothing denied is live. The site caches for 300 s, so detection lags
  an upload by up to about 15 minutes. Install: copy the two units to `~/.config/systemd/user/`,
  `systemctl --user daemon-reload`, `systemctl --user enable --now hl-denied-live.timer`.

## Weekly counts and compliance refresh (`counts_refresh.py`, 2026-12-29)

Replaces the Muse VM job `hospital-ledger-counts-refresh`. `run.sh counts` (timer `hl-counts`, Sundays
08:00 PT) rebuilds `meta/hospitals.json`, `meta/summary.json` and `meta/manifest.json` from the live copy
plus one probe of every candidate MRF URL. It never writes `prices/`. A record changes only on evidence:
data served = live, 404/410 from two vantage points on every candidate = not live, anything else = unchanged.
Held (nothing uploaded, `hl-counts-alert` fires): compliant down more than 1% or up more than 5% of
required hospitals, under 85% of URLs answered or under 65% of live files readable, a summary this code
cannot reproduce, a held publish lock, a pending consumer publish, or a guard refusal. Probe answers are
checkpointed in `~/.local/state/hl-counts/runs/`; a run younger than 48 h resumes. The previous objects
are kept in the run's `before/`. By hand without publishing: `python3 counts_refresh.py`. A held change exits 3:
review `turned_dead` and `turned_live` in the run's `report.json`, then
`python3 counts_refresh.py --live --accept-compliant N` (same probe answers, publishes only if compliant >= N).

Install: copy `systemd/hl-counts*` to `~/.config/systemd/user/`, copy `counts_refresh.py` and
`scripts/validate_site_data.py` beside `run.sh`. Enable the timer only after the VM job is disabled and
its `hl-counts-refresh.service` is inactive: the VM publishes without the R2 lock.

## Re-running every live page (`reparse_all.py`, 2026-12-29)

After a parser change, unchanged source files are never picked up by the consumer. `reparse_all.py plan`
reads each live record's `source_url`; `reparse_all.py run` feeds batches to
`cloud_consume.py --reparse FILE --live` with a per-CCN checkpoint in `~/.local/state/hl-reparse/`.
For these jobs only, a file with the same date as the live page may publish (an older one is held), and
`reparse_gate.py` holds any page that would lose a service, a price or payer rates, skips pages that would
not change, and saves the old object to R2 `_pipeline/cloud/reparse/rollback/<run>/<ccn>.json` first.
A rate that left the top five is looked for in the whole build. `source_check.py` runs beside the parser and
compares the build with the hospital's file (field `source_check` in `reparse.jsonl`); only its ok lets the gate
put aside the setting labels and rate counts of an older build. Without it the page is held.
`reviewed_dates.json` holds dates a person read in files that state none the parser accepts, by the sha256 of the
file: `{"<sha256>": {"date": "YYYY-MM-DD", "ccns": [...], "url": "...", "evidence": "..."}}`. `reparse.py` names it to
the parser (`HPT_REVIEWED_DATES`). A date the file states goes before it, and another version of the file has another
sha256, so an entry never outlives its file. Add an entry only after reading the raw file.
Stop: `touch ~/.local/state/hl-reparse/STOP`. Counts: `reparse_all.py report`.

