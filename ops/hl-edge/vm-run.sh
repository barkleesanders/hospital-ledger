#!/usr/bin/env bash
# Muse VM: install the edge fix, then run the weekly discovery job and report.
# Order: install.sh, cms_hpt_harvester.py, cms_hpt_expand.py,
# promote_discoveries.py --limit 300, grant_verified_hosts.py.
#
# Resumable. Each finished step leaves a marker under $HL_STATE_DIR, which is on
# the VM's persistent disk. After a reboot, a kill or a failed step, run the
# same command again: finished steps are skipped and the run continues. Only one
# run holds the lock at a time. A run that completed, or is older than
# HL_STATE_MAX_AGE_H, is archived and the next invocation starts a new one.
# The receipt and step logs are sent to the Mini after every step.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="$(cd "$HERE/../../scripts" && pwd)"
ROOT="${HL_ROOT:-$HOME/hospital-ledger}"
HID="${HL_GOAL_HIDDEN:-/home/hatch/workspace/goals/hospital-ledger-weekly-refresh-counts-tier/hidden_files}"
MINI="${HL_MINI_SSH:-$HOME/tools/muse-connectivity/muse-mini-ssh}"
DEST="${HL_MINI_DEST:-~/tools/muse-connectivity/hl-edge-20261229}"
STATE="${HL_STATE_DIR:-$HOME/hl-edge-state}"
RUN="$STATE/run"
R="$RUN/weekly-receipt.txt"
LIMIT=300
TRIES="${HL_STEP_TRIES:-3}"
RETRY_WAIT="${HL_STEP_RETRY_WAIT_S:-120}"
export no_proxy=localhost,127.0.0.1 NO_PROXY=localhost,127.0.0.1
PY="$ROOT/.venv/bin/python3"
[ -x "$PY" ] || PY=python3
STEP=start
SENT=0

mkdir -p "$STATE" || exit 1
exec 9>"$STATE/lock"
flock -n 9 || { echo "another run holds $STATE/lock; nothing changed"; exit 75; }

# A run is resumed only while it is incomplete and recent. A run that completed
# recently is reported again, not repeated: each new run may promote another
# $LIMIT. HL_NEW_RUN=1 starts one anyway.
if [ -d "$RUN" ]; then
  # A completed run ages from completion, an unfinished one from its start.
  if [ -f "$RUN/complete" ]; then
    since="$(stat -c %Y "$RUN/complete")"
  else
    since="$(cat "$RUN/started" 2>/dev/null)"
  fi
  [[ "$since" =~ ^[0-9]+$ ]] || since=0
  age_h=$((($(date +%s) - since) / 3600))
  recent=0
  [ "$age_h" -lt "${HL_STATE_MAX_AGE_H:-48}" ] && recent=1
  if [ -f "$RUN/complete" ] && [ "$recent" = 1 ] && [ "${HL_NEW_RUN:-0}" != 1 ]; then
    grep -q '^RESULT: COMPLETE' "$R" || echo "RESULT: COMPLETE" >>"$R"
    cat "$R"
    echo "this run already completed; nothing repeated (HL_NEW_RUN=1 starts a new one)"
    timeout -k 5 300 "$MINI" "mkdir -p $DEST && cat > $DEST/weekly-receipt.txt" <"$R" 9>&- || true
    exit 0
  fi
  if [ -f "$RUN/complete" ] || [ "$recent" = 0 ]; then
    mv "$RUN" "$STATE/run-$(date -u +%Y%m%dT%H%M%SZ)-$$"
  fi
fi
if [ ! -d "$RUN" ]; then mkdir -p "$RUN" || exit 1; fi
[ -s "$RUN/started" ] || { date +%s >"$RUN/started.tmp" && mv "$RUN/started.tmp" "$RUN/started"; } || exit 1

say() { printf '%s\n' "$*" | tee -a "$R"; }
send() { timeout -k 5 "${HL_SEND_TIMEOUT_S:-300}" "$MINI" "mkdir -p $DEST && cat > $DEST/$2" <"$1" 9>&- || say "could not send $2 to the Mini; it is at $1"; }
report() {
  local f
  [ -f "$HERE/receipt.txt" ] && send "$HERE/receipt.txt" receipt.txt
  # Step logs too: a count of zero cannot be diagnosed from the receipt alone.
  for f in "$RUN"/*.log "$RUN"/*.log.err; do
    [ -f "$f" ] || continue
    tail -n 400 "$f" >"$f.tail"
    send "$f.tail" "$(basename "$f")"
  done
  send "$R" weekly-receipt.txt
}
finish() {
  rc=$?
  [ "$SENT" = 1 ] && return
  SENT=1
  if [ "$rc" = 0 ]; then say "RESULT: COMPLETE"; else say "RESULT: STOPPED at $STEP rc=$rc (later steps not run; run the same command again to resume)"; fi
  report
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

mark() { date -u +%FT%TZ >"$RUN/done.$1.tmp" && mv "$RUN/done.$1.tmp" "$RUN/done.$1"; }
done_already() { [ -f "$RUN/done.$1" ] && say "skip $1 (finished $(cat "$RUN/done.$1"))"; }

# Which proxy this attempt inherited, without its credentials: two attempts that
# differ here were given different credentials.
proxy_note() {
  local p="${HTTPS_PROXY:-${https_proxy:-}}"
  if [ -z "$p" ]; then echo "proxy: none in environment"; return; fi
  echo "proxy: ${p##*@} credential-fingerprint=$(printf %s "$p" | sha256sum | cut -c1-8)"
}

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
          open(out + ".tmp", "w"))
os.replace(out + ".tmp", out)
PY
}

# Hospitals with a seeded URL: what a promotion adds. Read only.
seeded() {
  "$PY" -I - "$ROOT/db/hospital_ledger.db" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
print(db.execute("SELECT COUNT(DISTINCT ccn) FROM mrf_seed WHERE mrf_url != ''").fetchone()[0])
PY
}

# Copy of the discovery database on the Mini, so it is not only on this VM.
# Not part of the run's verdict.
snapshot() {
  local out="$RUN/hospital_ledger.db.gz"
  if timeout -k 5 600 "$PY" -I - "$ROOT/db/hospital_ledger.db" "$out" 9>&- <<'PY'
import gzip, os, shutil, sqlite3, sys
src, out = sys.argv[1:3]
tmp = out + ".raw"
a = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
b = sqlite3.connect(tmp)
a.backup(b)
b.close()
with open(tmp, "rb") as f, gzip.open(out, "wb", 1) as g:
    shutil.copyfileobj(f, g)
os.remove(tmp)
PY
  then
    say "database snapshot $(stat -c %s "$out") bytes sha256=$(sha256sum "$out" | cut -c1-16)"
    send "$out" hospital_ledger.db.gz
  else
    say "database snapshot failed (run continues)"
  fi
  rm -f "$out" "$out.raw"
}

# One promotion attempt for what is left of this run's limit.
promote_once() {
  local now left
  now="$(seeded)" || return 1
  left=$((LIMIT - (now - $(cat "$RUN/seeded-before"))))
  [ "$left" -gt 0 ] || return 0
  local rc=0
  "$PY" -u -B scripts/promote_discoveries.py --limit "$left" || rc=$?
  # 3: too many candidates gave no answer. Those that did answer are promoted and
  # stay ranked behind the silent ones, so stopping here would stop every resume.
  if [ "$rc" = 3 ] && [ "$(seeded)" -gt "$(cat "$RUN/seeded-before")" ]; then
    echo "TRANSPORT: some candidates got no answer; keeping what was promoted" >&2
    return 0
  fi
  return "$rc"
}

step() {  # step <name> <command...>: runs it, retrying transport refusals
  STEP="$1"; shift
  local log="$RUN/$STEP.log" rc=0 try=1
  while :; do
    say "start $STEP try $try $(date -u +%FT%TZ)"
    rc=0
    (cd "$ROOT" && "$@") >"$log" 2>"$log.err" 9>&- || rc=$?
    say "end $STEP rc=$rc $(date -u +%FT%TZ)"
    grep -hE 'edge proxy ok|edge preflight|edge leg|ignoring unparsable|REFUSED|TRANSPORT|committed:|alive:|distinct|Traceback|Error' "$log" "$log.err" | tail -8 | sed 's/^/    /' | tee -a "$R"
    # 2 and 3: the transport was dead. 4: the preflight was refused.
    case "$rc" in 2|3|4) [ "$try" -lt "$TRIES" ] || break ;; *) break ;; esac
    try=$((try + 1))
    sleep "$RETRY_WAIT" 9>&-
  done
  if [ "$rc" != 0 ]; then tail -5 "$log.err" | sed 's/^/    /' | tee -a "$R"; exit "$rc"; fi
}

say "host=$(uname -n) at=$(date -u +%FT%TZ) root=$ROOT pid=$$ boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null | cut -c1-8)"
say "$(proxy_note)"
STEP=checks
[ -f "$ROOT/scripts/grant_verified_hosts.py" ] || { say "missing $ROOT/scripts/grant_verified_hosts.py; nothing changed"; exit 1; }
[ -d "$HID" ] || { say "missing $HID; nothing changed"; exit 1; }
if pgrep -f '(cms_hpt_[a-z_]*|promote_discoveries|grant_verified_hosts)\.py' >/dev/null; then
  say "a harvest, promotion or grant process is already running; nothing changed"; exit 1
fi
ensure="$HOME/workspace/tools/resilient-egress/ensure-proxy.sh"
[ -f "$ensure" ] && { timeout -k 5 60 bash "$ensure" >/dev/null 2>&1 9>&- || say "resilient egress proxy did not start"; }

STEP=install
installed=1
for f in cms_hpt_harvester.py cms_hpt_expand.py cms_hpt_email_expand.py promote_discoveries.py rediscover_mrf_urls.py hl_edge_guard.py hl_edge.py; do
  cmp -s "$SRC/$f" "$ROOT/scripts/$f" || installed=0
done
if [ "$installed" = 1 ]; then
  say "skip install (installed files already match this packet)"
else
  bash "$HERE/install.sh" 9>&- || exit $?
  say "install ok"
fi

done_already snapshot || { snapshot; mark snapshot; }
done_already harvest || { step harvest "$PY" -u -B scripts/cms_hpt_harvester.py; mark harvest; report; }
done_already harvest-expand || { step harvest-expand "$PY" -u -B scripts/cms_hpt_expand.py; mark harvest-expand; report; }

if ! done_already promote; then
  STEP=promote
  # The seeded count from before the first attempt survives a kill, so a resume
  # promotes only what is left of the limit.
  if [ ! -s "$RUN/seeded-before" ]; then
    seeded >"$RUN/seeded-before.tmp" && mv "$RUN/seeded-before.tmp" "$RUN/seeded-before" || exit 1
  fi
  step promote promote_once
  now="$(seeded)" || exit 1
  echo $((now - $(cat "$RUN/seeded-before"))) >"$RUN/promoted"
  mark promote
  report
fi
say "promoted: $(cat "$RUN/promoted") (hospitals newly seeded this run, limit $LIMIT)"

if ! done_already grant; then
  STEP=grant-before
  [ -s "$RUN/grant-before.json" ] || grant_state "$RUN/grant-before.json" || exit 1
  step grant "$PY" -u -B scripts/grant_verified_hosts.py
  STEP=grant-count
  grant_state "$RUN/grant-after.json" || exit 1
  mark grant
fi
STEP=grant-count
"$PY" -I - "$RUN/grant-before.json" "$RUN/grant-after.json" <<'PY' | tee -a "$R" || exit 1
import json, sys
a, b = (json.load(open(p)) for p in sys.argv[1:3])
print(f"granted (hosts newly marked granted this run): {len(set(b['granted']) - set(a['granted']))}")
print(f"held (hosts still pending): {len(b['held'])}")
print(f"granted-hosts file: {a['file']} {a['union']} hosts -> {b['file']} {b['union']} hosts")
if b["held"]:
    print("held hosts: " + " ".join(b["held"]))
PY
date -u +%FT%TZ >"$RUN/complete"
