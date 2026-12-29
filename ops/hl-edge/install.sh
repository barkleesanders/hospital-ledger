#!/usr/bin/env bash
# Install the fail-closed edge fix into the harvest tree on the Muse VM.
# Sources are this checkout's scripts/ (run it from a commit pinned by the caller).
# Backs up, copies, proves refusal + preflight, rolls back on any failure.
# Touches only the files named below under scripts/. No DB, env or R2 write.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$HERE/../../scripts" && pwd)"
ROOT="${HL_ROOT:-$HOME/hospital-ledger}"
ENVF="${HL_ENV:-$HOME/hospital-ledger.env}"
PY="$ROOT/.venv/bin/python3"
[ -x "$PY" ] || PY=python3
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BK="$ROOT/backups/edge-install-$STAMP"
RECEIPT="$HERE/receipt.txt"
ENTRY="cms_hpt_harvester.py cms_hpt_expand.py cms_hpt_email_expand.py promote_discoveries.py rediscover_mrf_urls.py"
FILES="$ENTRY hl_edge_guard.py hl_edge.py"
ADDED=""
DONE=0

say() { printf '%s\n' "$*" | tee -a "$RECEIPT"; }
rollback() {
  rc=$?
  [ "$DONE" = 1 ] && return 0
  [ -d "$BK" ] || { say "RESULT: FAILED rc=$rc before any change"; return 0; }
  for f in $ADDED; do rm -f "$ROOT/scripts/$f"; done
  for f in "$BK"/*.py; do [ -e "$f" ] && cp -p "$f" "$ROOT/scripts/"; done
  say "RESULT: FAILED rc=$rc, previous files restored from $BK"
}
trap rollback EXIT

: > "$RECEIPT"
say "host=$(uname -n) at=$STAMP root=$ROOT"
say "source commit $(git -C "$HERE" rev-parse HEAD 2>/dev/null || echo unknown)"
[ -d "$ROOT/scripts" ] || { say "no $ROOT/scripts"; exit 1; }
[ -f "$ENVF" ] || { say "no $ENVF"; exit 1; }
env_before="$(sha256sum "$ENVF" | cut -d' ' -f1)"

mkdir -p "$BK"
for f in $FILES; do
  if [ -f "$ROOT/scripts/$f" ]; then
    cp -p "$ROOT/scripts/$f" "$BK/$f"
    say "before $(sha256sum "$ROOT/scripts/$f" | cut -c1-64) $f"
  else
    ADDED="$ADDED $f"
    say "before absent $f"
  fi
done
for f in $FILES; do
  cp "$SRC/$f" "$ROOT/scripts/$f"
  cmp "$SRC/$f" "$ROOT/scripts/$f"
  say "installed $(sha256sum "$ROOT/scripts/$f" | cut -c1-64) $f"
done

# Proof 1: with the edge env unset every entry point exits 4 before any connection.
EMPTY="$(mktemp -d)"
for f in $ENTRY; do
  rc=0
  out="$(env -u HL_FETCH_PROXY -u HL_FETCH_TOKEN HOME="$EMPTY" "$PY" -B "$HERE/probe.py" "$ROOT/scripts/$f" 2>&1)" || rc=$?
  if [ "$rc" != 4 ] || grep -q CONNECTION-ATTEMPTED <<<"$out"; then
    say "refusal proof FAILED $f rc=$rc $(tail -3 <<<"$out")"; exit 1
  fi
  say "refusal ok rc=4 no-connection $f"
done
rmdir "$EMPTY" 2>/dev/null || true

# Proof 2: the preflight line with the real env file.
line="$(cd "$ROOT/scripts" && "$PY" -B -c 'import sys; sys.path.insert(0, "."); import hl_edge_guard; hl_edge_guard.require(sys.argv[1])' "$ENVF" 2>&1)" \
  || { say "preflight FAILED: $line"; exit 1; }
say "preflight: $line"
[ "$(sha256sum "$ENVF" | cut -d' ' -f1)" = "$env_before" ] || { say "env file changed"; exit 1; }

DONE=1
say "RESULT: INSTALLED (backup $BK)"

# Inventory: any other copy the weekly job might run instead. Information only:
# it runs after the install is final, and a bounded scan (2026-12-28: an
# unbounded one died on the VM and rolled a good install back).
say "copies of the harvest scripts under HOME:"
census="$(mktemp)"
rc=0
timeout -k 5 "${HL_CENSUS_TIMEOUT_S:-60}" find "$HOME" -maxdepth 8 \
  \( -name node_modules -o -name backups -o -name .git -o -name .cache -o -name .venv \) -prune -o -type f \
  \( -name cms_hpt_expand.py -o -name cms_hpt_harvester.py -o -name promote_discoveries.py -o -name grant_verified_hosts.py \) -print \
  >"$census" 2>/dev/null || rc=$?
while read -r p; do say "  $(sha256sum "$p" 2>/dev/null | cut -c1-12) $p"; done < <(head -n 100 "$census")
[ "$rc" = 124 ] || [ "$rc" = 137 ] && say "  census stopped at its time limit; list is partial"
rm -f "$census"
exit 0
