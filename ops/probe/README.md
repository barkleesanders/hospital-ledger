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
