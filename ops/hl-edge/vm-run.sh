#!/usr/bin/env bash
# Muse VM: install the edge fix, then run the weekly discovery job and report.
# Order: install.sh, cms_hpt_harvester.py, cms_hpt_expand.py,
# promote_discoveries.py --limit 300, grant_verified_hosts.py.
# Stops at the first failure. Writes weekly-receipt.txt and sends it to the Mini.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="${HL_ROOT:-$HOME/hospital-ledger}"
HID="${HL_GOAL_HIDDEN:-/home/hatch/workspace/goals/hospital-ledger-weekly-refresh-counts-tier/hidden_files}"
MINI="${HL_MINI_SSH:-$HOME/tools/muse-connectivity/muse-mini-ssh}"
DEST='~/tools/muse-connectivity/hl-edge-20261228'
R="$HERE/weekly-receipt.txt"
export no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1
PY="$ROOT/.venv/bin/python3"
[ -x "$PY" ] || PY=python3
STEP=start
SENT=0

say() { printf '%s\n' "$*" | tee -a "$R"; }
send() { "$MINI" "mkdir -p $DEST && cat > $DEST/$2" < "$1" || say "could not send $2 to the Mini; it is at $1"; }
finish() {
  rc=$?
  [ "$SENT" = 1 ] && return
  SENT=1
  if [ "$rc" = 0 ]; then say "RESULT: COMPLETE"; else say "RESULT: STOPPED at $STEP rc=$rc (later steps not run)"; fi
  [ -f "$HERE/receipt.txt" ] && send "$HERE/receipt.txt" receipt.txt
  # Step logs too: a count of zero cannot be diagnosed from the receipt alone.
  for f in "$HERE"/*.log "$HERE"/*.log.err; do
    [ -f "$f" ] || continue
    tail -n 400 "$f" > "$f.tail"
    send "$f.tail" "$(basename "$f")"
  done
  send "$R" weekly-receipt.txt
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# Grant state: hosts marked granted / not granted, and lines in the newest grant file.
grant_state() {
  "$PY" -I - "$HID" "$1" <<'PY'
import glob, json, os, sys
hid, out = sys.argv[1:3]
p = os.path.join(hid, "grant_requests_pending.json")
d = json.load(open(p)) if os.path.exists(p) else {}
files = sorted(glob.glob(os.path.join(hid, "exact_hosts_granted_*.txt")))
union = sum(1 for l in open(files[-1]) if l.strip() and not l.startswith("#")) if files else 0
json.dump({"granted": sorted(h for h, v in d.items() if v.get("status") == "granted"),
           "held": sorted(h for h, v in d.items() if v.get("status") != "granted"),
           "file": os.path.basename(files[-1]) if files else None, "union": union},
          open(out, "w"))
PY
}

step() {  # step <name> <command...>
  STEP="$1"; shift
  local log="$HERE/$STEP.log" rc=0
  say "start $STEP $(date -u +%FT%TZ)"
  (cd "$ROOT" && "$@") >"$log" 2>"$log.err" || rc=$?
  say "end $STEP rc=$rc $(date -u +%FT%TZ)"
  grep -hE 'edge proxy ok|edge preflight|edge leg|ignoring unparsable|REFUSED|TRANSPORT|committed:|alive:|distinct|Traceback|Error' "$log" "$log.err" | tail -8 | sed 's/^/    /' | tee -a "$R"
  if [ "$rc" != 0 ]; then tail -5 "$log.err" | sed 's/^/    /' | tee -a "$R"; exit "$rc"; fi
}

COUNTED=0
count_promoted() {  # counts from the JSON summary promote_discoveries.py prints
  local rc=$?
  if [ "$COUNTED" = 0 ] && [ -f "$HERE/promote.log" ]; then
    COUNTED=1
    "$PY" -I - "$HERE/promote.log" <<'PY' | tee -a "$R"
import json, sys
t = open(sys.argv[1]).read()
try:
    d = json.loads(t[t.index("{"):t.rindex("}") + 1])
    print(f"promoted: {d['promoted']}  skipped: {d['skipped']}  new hosts staged: {len(d['new_hosts_staged'])}")
except (ValueError, KeyError):
    print("promoted: unknown (no summary printed)")
PY
  fi
  return $rc
}

: > "$R"
say "host=$(uname -n) at=$(date -u +%FT%TZ) root=$ROOT"
STEP=checks
[ -f "$ROOT/scripts/grant_verified_hosts.py" ] || { say "missing $ROOT/scripts/grant_verified_hosts.py; nothing changed"; exit 1; }
[ -d "$HID" ] || { say "missing $HID; nothing changed"; exit 1; }
if pgrep -f '(cms_hpt_[a-z_]*|promote_discoveries|grant_verified_hosts)\.py' >/dev/null; then
  say "a harvest, promotion or grant process is already running; nothing changed"; exit 1
fi

STEP=install
bash "$HERE/install.sh" || exit $?
say "install ok"

step harvest "$PY" -u -B scripts/cms_hpt_harvester.py
step harvest-expand "$PY" -u -B scripts/cms_hpt_expand.py
trap 'count_promoted; finish' EXIT
step promote "$PY" -u -B scripts/promote_discoveries.py --limit 300
count_promoted
STEP=grant-before
grant_state "$HERE/grant-before.json" || exit 1
step grant "$PY" -u -B scripts/grant_verified_hosts.py
STEP=grant-count
grant_state "$HERE/grant-after.json" || exit 1
"$PY" -I - "$HERE/grant-before.json" "$HERE/grant-after.json" <<'PY' | tee -a "$R"
import json, sys
a, b = (json.load(open(p)) for p in sys.argv[1:3])
print(f"granted (hosts newly marked granted this run): {len(set(b['granted']) - set(a['granted']))}")
print(f"held (hosts still pending): {len(b['held'])}")
print(f"granted-hosts file: {a['file']} {a['union']} hosts -> {b['file']} {b['union']} hosts")
if b["held"]:
    print("held hosts: " + " ".join(b["held"]))
PY
