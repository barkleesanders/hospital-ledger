#!/bin/bash
# run.sh detect|monitor|identity|denied-live|consume — Oracle user timers hl-detect, hl-monitor, hl-identity, hl-denied-live, hl-consume. consume-mini is the manual fallback.
set -u
cd "$(dirname "$0")" || exit 1
S="${HL_PROBE_STATE:-$HOME/.local/state/hl-probe}"; mkdir -p "$S"
export HL_SEED_DB="${HL_SEED_DB:-$S/hospital_ledger.db}"
# The deployed copy follows Artifacts main (follow_main.py): a failure says so and keeps the last good copy.
case "${1:-}" in
detect|consume|identity|counts)
  if [ -z "${HL_FOLLOWED:-}" ] && [ -f follow_main.py ]; then
    python3 follow_main.py probe || echo "FOLLOW-MAIN FAILED (probe): follow_main.py did not run -- running the last good copy" >&2
    HL_FOLLOWED=1 exec bash ./run.sh "$@"
  fi ;;
esac
case "${1:-}" in
detect)
  HL_PROBE_TOKEN="$(cat "$HOME/.config/hl-probe/token")" || exit 1; export HL_PROBE_TOKEN
  python3 universe.py "$S" || echo "universe refresh failed; probing the previous universe" >&2
  python3 detect.py --dir "$S"; rc=$?
  [ $rc -eq 0 ] || python3 monitor.py "$S"
  exit $rc ;;
monitor) exec python3 monitor.py "$S" ;;
counts)
  # Weekly (hl-counts.timer): probe every candidate MRF URL, rebuild compliance, publish meta/* only.
  exec python3 counts_refresh.py --live ;;
denied-live)
  # Every 10 minutes: is a denied (CCN, source file) pair live? Alert, then live_takedown.py plan/apply.
  # Silent and rc 0 when none is. One at a time: a takedown can outlast the timer period.
  exec flock -n "$S/denied-live.lock" python3 denied_live_check.py "$S" ;;
identity)
  # Weekly: read every live page's own source header and judge it (identity_sweep.py). Never publishes.
  # The live index and registry are read through the site, the same objects the publisher writes.
  for k in index:prices/index.json hospitals:hospitals.json; do
    curl -fsS -m 300 -o "$S/${k%%:*}.json.tmp" "https://hospitalledger.com/data/${k#*:}" && mv "$S/${k%%:*}.json.tmp" "$S/${k%%:*}.json" \
      || { echo "cannot read live ${k#*:}; identity sweep not run" >&2; exit 1; }
  done
  python3 identity_sweep.py sweep --dir "$S"; rc=$?
  python3 monitor.py "$S"
  exit $rc ;;
consume|consume-mini)
  # consume: fetch, build, validate and publish off the Mini (cloud_consume.py).
  # consume-mini: the named fallback that builds and publishes on the Mini (consume.py). Run it by hand only.
  script=cloud_consume.py; [ "$1" = consume ] || script=consume.py
  if [ "$1" = consume-mini ] && [ -e "$S/cloud_inflight.json" ]; then
    echo "an interrupted cloud publish is pending; finish it with run.sh consume first" >&2; exit 1
  fi
  python3 "$script" --limit "${HL_CONSUME_LIMIT:-40}" --live; rc=$?
  [ $rc -eq 0 ] || { echo "$rc $(date -u +%FT%TZ)" > "$S/consume-failed"; python3 monitor.py "$S"; exit $rc; }
  rm -f "$S/consume-failed" ;;
*) echo "usage: run.sh counts|detect|monitor|identity|denied-live|consume|consume-mini" >&2; exit 2 ;;
esac
