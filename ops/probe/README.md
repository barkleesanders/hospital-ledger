# Full-universe change detection (ops/probe)

One ranged GET (first 4 KiB) per unique MRF URL, fanned out through the
`hl-probe` Worker, with a direct-fetch rescue for what the Worker cannot read.
Measured 2026-12-26: 5,408 URLs in ~100 s. The wave's full-download probe did
50 URLs a day.

- `run.sh detect` (daily) writes `changed.json`, `stale.json`, `report.json`
  under `~/.local/state/hl-probe/`. It never publishes.
- `run.sh monitor` (hourly) is silent when healthy and sends one alert per new problem,
  prefixed `[Hospital Ledger]`, re-sent every 2 h until the feed shows it acked. An ack is not proof a person saw it.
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

1. State bundle (holds, identity gate, verdicts, header aliases, registry DB, tree scripts,
   `publish_mini.py`): pulled from the Mini when it answers and saved to R2; otherwise the R2 copy
   if at most 7 days old. Older or missing = nothing runs.
2. Fetch on Oracle (Daytona's network resets hospital hosts).
3. Native `hl-ingest` build: in a container on Oracle, or 8 Daytona sandboxes above 1.5 GB.
   The build id must equal the Mini's, else nothing runs (`build_ingest.sh` rebuilds).
4. Canonicals staged in R2 `_pipeline/staging/<run>/`.
5. `publish_stage.py` in a container runs `mini_consume.py` and `publish_mini.py` unmodified:
   the same validation, identity gate, dry run, diff against live, byte-verify and read-back.
6. After the live read-back: canonicals to R2 `_pipeline/store/<ccn>/<sha>.json.gz`, then ack.

R2 access is only through the `hl-publish` Worker (`publish_worker/`, bearer token
`~/.config/hl-cloud/token` = Worker secret `PUBLISH_TOKEN`). It has no delete route, requires the
publish lock for live keys and compare-and-swap for `prices/index.json` and `meta/manifest.json`.
Deploy: `wrangler deploy -c ops/probe/publish_worker/wrangler.jsonc`.

Setup on a new host: `build_ingest.sh`, the token file, `sudo` docker, `~/tools/daytona-lane`.

Fallback, by hand only: `run.sh consume-mini` (the Mini builds and publishes; `consume.py`).
The Mini publisher does not take the R2 lock, so do not run it while a cloud run is publishing.

Held or skipped CCNs go to `skips.json` with the reason and are retried after 7 days or
when the file's bytes change. Turn it off with `systemctl --user disable --now hl-consume.timer`.

An interrupted live run leaves `cloud_inflight.json` in the state dir and
`_pipeline/staging/<run>/pending.json` in R2. The next live run finishes it first.
