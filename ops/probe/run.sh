#!/bin/bash
# run.sh detect|monitor — Oracle user timers hl-detect (daily) and hl-monitor (hourly).
set -u
cd "$(dirname "$0")" || exit 1
S="${HL_PROBE_STATE:-$HOME/.local/state/hl-probe}"; mkdir -p "$S"
export HL_SEED_DB="${HL_SEED_DB:-$S/hospital_ledger.db}"
case "${1:-}" in
detect)
  HL_PROBE_TOKEN="$(cat "$HOME/.config/hl-probe/token")" || exit 1; export HL_PROBE_TOKEN
  python3 universe.py "$S" || echo "universe refresh failed; probing the previous universe" >&2
  python3 detect.py --dir "$S"; rc=$?
  [ $rc -eq 0 ] || python3 monitor.py "$S"
  exit $rc ;;
monitor) exec python3 monitor.py "$S" ;;
*) echo "usage: run.sh detect|monitor" >&2; exit 2 ;;
esac
