#!/usr/bin/env bash
# Hospital Ledger boot self-check (2026-12-15, bead home-128ef) -- auto-fix class 2.
#
# The 2026-12-15 18:20Z VM reboot wiped /etc/systemd/system/hl-pricing-wave.service
# (ephemeral /etc); it came back only because a human ran restore-pricing-wave.sh.
# This check verifies every pipeline unit is installed byte-identical to its
# durable copy and enabled (units with an [Install] section); a missing or drifted
# unit is reinstalled from the durable copy, daemon-reloaded, enabled, and
# re-verified. Every unit's outcome is logged with a UTC timestamp to the durable
# log. It is idempotent: run it at boot and on any schedule (the 15-min
# hospital-ledger-pricing-wave-restore job is the durable caller -- it survives
# reboots because it is not in /etc).
#
# Bounds: reinstall ONLY from $HL_UNIT_SRC_DIR (never synthesize a unit); one
# install attempt per unit per run; a unit whose durable copy is missing is
# reported FAIL and left alone (alert-only).
#
# Exit: 0 all units healthy (possibly after repair), 1 any unit unhealthy.
# Env (defaults are the VM paths; tests override all of them):
#   HL_UNIT_SRC_DIR  durable unit copies   HL_UNIT_DIR  install dir
#   HL_SELFCHECK_LOG durable log           HL_UNITS     space-separated unit list
#   HL_SYSTEMCTL     systemctl command     HL_SUDO      privilege prefix ("" = none)
set -u
GOAL=/home/hatch/workspace/goals/hospital-ledger-weekly-refresh-counts-tier/hidden_files
SRC=${HL_UNIT_SRC_DIR:-$GOAL/systemd}
DST=${HL_UNIT_DIR:-/etc/systemd/system}
LOG=${HL_SELFCHECK_LOG:-$GOAL/hl_boot_selfcheck.log}
UNITS=${HL_UNITS:-"hl-pricing-wave.service hl-counts-refresh.service hl-wave-watchdog.service hl-wave-watchdog.timer"}
read -r -a SYSTEMCTL <<<"${HL_SYSTEMCTL:-systemctl}"
read -r -a SUDO <<<"${HL_SUDO-sudo -n}"

boot=$(awk '/^btime/{print $2}' /proc/stat 2>/dev/null || echo unknown)
ts() { date -u +%Y-%m-%dT%H:%M:%SZ; }
say() { printf '%s boot=%s %s\n' "$(ts)" "$boot" "$*" | tee -a "$LOG"; }
if command -v sha256sum >/dev/null 2>&1; then sha() { sha256sum "$1" | cut -d' ' -f1; }
else sha() { shasum -a 256 "$1" | cut -d' ' -f1; }; fi
sc() { "${SUDO[@]}" "${SYSTEMCTL[@]}" "$@"; }

rc=0
reloaded=0
for u in $UNITS; do
  src="$SRC/$u"; dst="$DST/$u"
  if [ ! -f "$src" ]; then
    say "FAIL $u durable-copy-missing ($src) -- alert only, not synthesized"; rc=1; continue
  fi
  want=$(sha "$src")
  if [ ! -f "$dst" ] || [ "$(sha "$dst")" != "$want" ]; then
    why=$([ -f "$dst" ] && echo drifted || echo missing)
    if "${SUDO[@]}" install -m 0644 "$src" "$dst"; then
      say "AUTOFIX $u $why -> reinstalled from $src"
      if [ "$reloaded" = 0 ]; then sc daemon-reload && reloaded=1; fi
    else
      say "FAIL $u $why -> install failed"; rc=1; continue
    fi
  fi
  if [ "$(sha "$dst")" != "$want" ]; then say "FAIL $u sha mismatch after install"; rc=1; continue; fi
  if grep -q '^\[Install\]' "$dst"; then
    if [ "$(sc is-enabled "$u" 2>/dev/null)" != "enabled" ]; then
      if sc enable --now "$u" >/dev/null 2>&1; then say "AUTOFIX $u not-enabled -> enabled --now"
      else say "FAIL $u enable failed"; rc=1; continue; fi
    fi
    [ "$(sc is-enabled "$u" 2>/dev/null)" = "enabled" ] || { say "FAIL $u not enabled after repair"; rc=1; continue; }
    say "OK $u installed sha=${want:0:12} enabled"
  else
    say "OK $u installed sha=${want:0:12} (static: started by its caller)"
  fi
done
say "RESULT rc=$rc"
exit $rc
