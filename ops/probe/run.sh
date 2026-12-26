#!/bin/bash
# run.sh detect|monitor|consume — Oracle user timers hl-detect, hl-monitor, hl-consume. consume-mini is the manual fallback.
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
*) echo "usage: run.sh detect|monitor|consume|consume-mini" >&2; exit 2 ;;
esac
