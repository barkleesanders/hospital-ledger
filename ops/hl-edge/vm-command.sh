#!/usr/bin/env bash
# Muse VM, one command. Fetch the packet once into persistent disk, start the
# resumable run in its own session, and follow it. Safe to run again at any
# time: it follows a run already in progress, or resumes a stopped one.
# A dropped terminal or a killed tool call does not stop the run.
set -uo pipefail
MINI="${HL_MINI_SSH:-$HOME/tools/muse-connectivity/muse-mini-ssh}"
STATE="${HL_STATE_DIR:-$HOME/hl-edge-state}"
SRCDIR="${HL_MINI_DEST:-~/tools/muse-connectivity/hl-edge-20261229}"
SUMS="${HL_PKG_SUMS:-@SUMS@}"
mkdir -p "$STATE" && cd "$STATE" || exit 1

verified() { echo "$SUMS  $1/SHA256SUMS" | sha256sum -c --quiet >/dev/null 2>&1 && (cd "$1" && sha256sum -c --quiet SHA256SUMS >/dev/null 2>&1); }
# The run holds $STATE/lock while it lives. A live run keeps its packet.
busy=0
flock -n lock true || busy=1
if [ "$busy" = 0 ] && ! verified pkg; then
  rm -rf fetch && mkdir fetch || exit 1
  "$MINI" "tar -C $SRCDIR -cf - pkg" | tar xf - -C fetch || { echo "REFUSED: could not fetch the packet from the Mini; nothing changed"; exit 1; }
  verified fetch/pkg || { echo "REFUSED: packet checksum mismatch; nothing changed"; exit 3; }
  rm -rf pkg && mv fetch/pkg pkg || exit 1
fi

if [ "$busy" = 0 ]; then
  setsid nohup bash pkg/ops/hl-edge/vm-run.sh >>run.log 2>&1 </dev/null &
  sleep 2
else
  echo "a run is already in progress; following it"
fi
tail -n 40 -f run.log &
T=$!
flock lock true
sleep 1
kill "$T" 2>/dev/null
echo "receipt: $STATE/run/weekly-receipt.txt (copy on the Mini under $SRCDIR/)"
grep -q '^RESULT: COMPLETE' run/weekly-receipt.txt
