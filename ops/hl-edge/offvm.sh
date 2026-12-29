#!/usr/bin/env bash
# The weekly discovery run, off the Muse VM (Oracle user timer hl-discovery).
# Same resumable runner as the VM packet: a kill or reboot continues from the
# last finished step. State is on this host's disk and copied to R2.
#   offvm.sh           start, or resume an unfinished run
#   offvm.sh --resume  resume only (used at boot)
set -uo pipefail
APP="$(cd "$(dirname "$0")/../.." && pwd)"
STATE="${HL_OFFVM_STATE:-$HOME/.local/state/hl-discovery}"
ENVF="${HL_OFFVM_ENV:-$HOME/.config/hl-discovery/env}"
BUNDLE="${HL_STATE_BUNDLE:-$HOME/.local/share/hl-cloud/state.tar.gz}"
R2="${HL_R2_CLOUD:-$HOME/tools/hl-probe/r2_cloud.py}"
run="$STATE/runs/run"
if [ "${1:-}" = --resume ] && { [ ! -d "$run" ] || [ -f "$run/complete" ]; }; then exit 0; fi

set -a
. "$ENVF" || exit 1
set +a
export HL_PUBLISH_URL="${HL_PUBLISH_URL:-https://hl-publish.barkleesanders.workers.dev}"
HL_PUBLISH_TOKEN="${HL_PUBLISH_TOKEN:-$(cat "$HOME/.config/hl-cloud/token")}" || exit 1
export HL_PUBLISH_TOKEN HL_R2_CLOUD="$R2"
export HL_ROOT="$APP" HL_STATE_DIR="$STATE/runs" HL_GOAL_HIDDEN="$STATE/goal"
export HL_GRANT_SCRIPT=ops/hl-edge/grant_offvm.py
export HL_MINI_SSH="$APP/ops/hl-edge/offvm-sink.sh" HL_MINI_DEST="$STATE/out"
mkdir -p "$STATE/goal" "$STATE/out" "$STATE/db" || exit 1
# The database follows the state, not the code checkout.
[ -L "$APP/db" ] || { [ ! -e "$APP/db" ] && ln -s "$STATE/db" "$APP/db"; } || exit 1
# Not while a run holds the lock, and not between the two halves of a resume.
if [ ! -d "$run" ] || [ -f "$run/complete" ]; then
  # A new run starts on main; one run stays on one version. A failure keeps the last good copy.
  follow="${HL_FOLLOW:-$HOME/tools/hl-probe/follow_main.py}"
  if [ -z "${HL_FOLLOWED:-}" ] && [ -f "$follow" ]; then
    python3 "$follow" app || echo "FOLLOW-MAIN FAILED (app): the updater did not run -- running the last good copy" >&2
    HL_FOLLOWED=1 exec bash "$0" "$@"
  fi
  # A lost database comes back from the R2 copy, not from the bare registry.
  if [ ! -e "$STATE/db/hospital_ledger.db" ] && python3 "$R2" --get-file _pipeline/cloud/discovery/hospital_ledger.db.gz "$STATE/db/restore.gz" >/dev/null 2>&1; then
    gunzip -c "$STATE/db/restore.gz" >"$STATE/db/restore" && mv "$STATE/db/restore" "$STATE/db/hospital_ledger.db" || exit 1
    echo "discovery database restored from R2"
  fi
  python3 "$APP/ops/hl-edge/offvm_db.py" "$STATE/db/hospital_ledger.db" "$BUNDLE" || exit 1
fi

rc=0
bash "$APP/ops/hl-edge/vm-run.sh" || rc=$?

# Another run holds the lock: its files are not ours to copy.
[ "$rc" = 75 ] && exit "$rc"

# End state: the receipt, the grant files and a consistent copy of the database
# as it is now, also kept under today's date so a bad week can be undone.
cp "$STATE"/goal/* "$STATE/out/" 2>/dev/null
if ! python3 "$APP/ops/hl-edge/offvm_db.py" --backup "$STATE/db/hospital_ledger.db" "$STATE/out/hospital_ledger.db.gz"; then
  echo "database backup failed"; rm -f "$STATE/out/hospital_ledger.db.gz"; [ "$rc" = 0 ] && rc=6
fi
for f in "$STATE"/out/*; do
  python3 "$R2" "$f" "_pipeline/cloud/discovery/$(basename "$f")" >/dev/null || { echo "R2 copy failed: $f"; [ "$rc" = 0 ] && rc=6; }
done
db="$STATE/out/hospital_ledger.db.gz"
[ ! -f "$db" ] || python3 "$R2" "$db" "_pipeline/cloud/discovery/hospital_ledger-$(date -u +%F).db.gz" >/dev/null || { echo "R2 dated copy failed"; [ "$rc" = 0 ] && rc=6; }
exit "$rc"
