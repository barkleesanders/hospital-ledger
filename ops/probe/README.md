# Full-universe change detection (ops/probe)

One ranged GET (first 4 KiB) per unique MRF URL, fanned out through the
`hl-probe` Worker, with a direct-fetch rescue for what the Worker cannot read.
Measured 2026-12-26: 5,408 URLs in ~100 s. The wave's full-download probe did
50 URLs a day.

- `run.sh detect` (daily) writes `changed.json`, `stale.json`, `report.json`
  under `~/.local/state/hl-probe/`. It never publishes.
- `run.sh monitor` (hourly) is silent when healthy and sends one alert per new problem.
- Fingerprint = total size + hash of the first 4 KiB. A change that keeps both
  is not seen; the file's own `last_updated_on` sits in those bytes.
- `changed.json` entries stay listed until `detect.py --ack FILE` (the
  entries that reparsed OK, copied from `changed.json`). Feed CCNs to the publisher; publishing stays serial and gated.
- Token: `~/.config/hl-probe/token` (mode 600) = Worker secret `PROBE_TOKEN`.
  Deploy: `wrangler deploy -c ops/probe/wrangler.jsonc`.

## Consumer: detector lists to the live site

`run.sh consume` (timer `hl-consume`, 05, 11, 17 and 23:00 PT) takes up to 40 flagged CCNs from
`changed.json` then `stale.json` and publishes what passes:

1. Mini fetch (3 methods), native `hl-ingest build` + `verify` into a staging run dir on Share.
2. Per file: priced rows, declared date newer than live, priced share not down over 20 points.
3. `publish_mini.py --dry-run` (holds + identity gate) from the staging store, then a diff
   against live: nothing outside the batch may change, `hospitals.json` must be identical,
   and no hospital may lose over 30% of its rows.
4. Publish, read back live, only then install into the canonical store and `detect.py --ack`.

`HL_KEEP_BASE_REGISTRY=1` keeps the live registry: the publish tree's ledger DB is older
than live, and rebuilding from it would roll hospitals.json back. The Mini tree's
`scripts/build_site_data.py` needs the same guard (keep it when the tree is resynced).

Held or skipped CCNs go to `skips.json` with the reason and are retried after 7 days or
when the file's bytes change. `unreadable.py` records never-read URLs as skips.
Turn it off with `systemctl --user disable --now hl-consume.timer`.

An interrupted live run leaves `pending.json` in its run dir (Mini) and `inflight.json` in
the state dir (Oracle). The next live run finishes it (`mini_consume.py RUN --resume`) before
taking new work, and takes none until it has.
