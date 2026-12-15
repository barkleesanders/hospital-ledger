#!/usr/bin/env python3
"""Hospital Ledger wave stall watchdog: detect, auto-resume (bounded), alert.

2026-12-15 self-healing pass (bead home-128ef). Wave 94 died at ~11:32Z on
2026-12-15 during a VM egress flap and nothing noticed for ~7 hours, until the
2-day freshness watch fired. This watchdog runs every WATCHDOG_INTERVAL from
the pipeline's own systemd timer (hl-wave-watchdog.timer, reinstalled on boot
by hl_boot_selfcheck.sh) and reads the wave's own records only:

  hl_wave_status.json      heartbeat written by hl_wave.py (outcome, reason,
                           pid, started_at, heartbeat_at, routes, ...)
  hl_wave_status_wave.json wave-mode mirror of the same writes. Wave
                           incidents (died / hung / crashed / failed) are
                           detected from THIS file when it exists: the 20-min
                           --retry-pending job rewrites the shared file and
                           must not be able to hide a dead wave or close its
                           episode. Publish state (publish_stalled) is read
                           from the shared file, which the retry job owns.
  hl_waves.jsonl           per-wave records (duration_s since 2026-12-15)
  hl_r2_route_health.json  learned route health (via hl_wave_health)

AUTO-FIX TIER -- exactly these classes, each bounded; anything else is
ALERT-ONLY (never improvised):
  1. route-cooldown failover   hl_wave.py itself skips a route in learned
                               cooldown (route_usable) and tries the next leg;
                               the watchdog only REPORTS which routes are dead
                               and which remain healthy.
  2. systemd unit reinstall    hl_boot_selfcheck.sh (separate entry point).
  3. publish resume after a    owned by the existing hl-publish-retry job
     coverage-gate failure     (every 20 min, RETRY_MAX_DELAY_SECS=1200); the
                               watchdog alerts on publish_stalled only.
  4. egress-flap retry         a wave that DIED (pid gone / heartbeat stale /
                               outcome=crashed) is resumed by re-starting the
                               wave unit -- the wave is idempotent (watermark
                               advances only on completion; URL state is
                               transactional). Bounded: RESUME_MAX per rolling
                               24 h, backoff RESUME_BACKOFF_S (max 1200 s = 20
                               min), never while the unit is active.
  A wave that is ALIVE but over the duration bound (hung) is alert-only: a
  kill is not in the tier.

Every action is logged (what, why, outcome) to hl_watchdog.log and named in the
next alert. Alerts: one ALERT per incident episode, one RECOVERED when the
condition clears; both are appended to hl_watchdog_alerts.jsonl and delivered
by `relay`, which prints undelivered alerts verbatim for the same agent-relay
transport the freshness watch uses (script prints, agent relays verbatim).

STALL BOUNDS (stated with basis; printed by `bounds`):
  heartbeat stale   10 x HEARTBEAT_SECS (60 s) = 600 s. A live hl_wave.py
                    refreshes heartbeat_at every 60 s; 10 missed beats means
                    the process is gone (SIGKILL / reboot / reaping).
  run duration      3 x p95 of the last 30 recorded wave durations, clamped
                    to [1800 s, 10800 s]; DEFAULT 2700 s (45 min) until 5
                    durations exist. Basis for the default: hl_waves.jsonl
                    records 91-93 completed at 11:17:47Z / 11:12:46Z /
                    11:17:48Z after the ~11:11Z daily trigger (<= ~7 min), and
                    the longest legitimate wait inside a wave is one 30-min
                    route cooldown (ROUTE_COOLDOWN_SCHEDULE[3] = 1800 s);
                    45 min = that cooldown + 2 x the longest observed wave.
  Alert latency: a death is detectable 10 min after the last beat and the
  timer runs every 10 min, so ALERT is recorded <= 20 min after the death;
  the relay cadence (<= 10 min) bounds delivery at ~30 min.
"""
import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hl_wave_health as hh

GOAL = Path(os.environ.get(
    "HL_GOAL_DIR",
    str(Path.home() / "workspace/goals/hospital-ledger-weekly-refresh-counts-tier/hidden_files")))
WAVE_UNIT = os.environ.get("HL_WAVE_UNIT", "hl-pricing-wave.service")
SYSTEMCTL = os.environ.get("HL_SYSTEMCTL", "systemctl").split()
SUDO = os.environ.get("HL_SUDO", "sudo -n").split()

HEARTBEAT_SECS = 60
HEARTBEAT_STALE_S = 10 * HEARTBEAT_SECS
RUN_BOUND_DEFAULT_S = 2700
RUN_BOUND_MIN_S, RUN_BOUND_MAX_S = 1800, 10800
RUN_BOUND_MIN_SAMPLES = 5
RESUME_MAX = 3                       # per rolling 24 h
RESUME_BACKOFF_S = (300, 600, 1200)  # before resume #1, #2, #3; cap 20 min
WATCHDOG_INTERVAL_S = 600
RESUMABLE_MODES = ("wave",)          # chunk/retry-pending have their own drivers


def paths(goal=None):
    g = Path(goal or GOAL)
    return {"status": g / "hl_wave_status.json", "wave_status": g / "hl_wave_status_wave.json",
            "waves": g / "hl_waves.jsonl",
            "routes": g / "hl_r2_route_health.json",
            "state": g / "hl_watchdog_state.json", "log": g / "hl_watchdog.log",
            "alerts": g / "hl_watchdog_alerts.jsonl"}


def _read_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def _write_json(p, obj):
    p = Path(p)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, p)


def wlog(P, msg, now):
    line = f"{now.isoformat()} {msg}"
    with open(P["log"], "a") as fh:
        fh.write(line + "\n")
    return line


def run_bound(waves_path, n=30):
    """(bound_s, basis) from recorded wave durations."""
    durs = []
    try:
        for line in Path(waves_path).read_text().splitlines()[-500:]:
            try:
                d = json.loads(line).get("duration_s")
            except ValueError:
                continue
            if isinstance(d, (int, float)) and d > 0:
                durs.append(float(d))
    except OSError:
        pass
    durs = durs[-n:]
    if len(durs) < RUN_BOUND_MIN_SAMPLES:
        return RUN_BOUND_DEFAULT_S, (f"default {RUN_BOUND_DEFAULT_S}s: only {len(durs)} recorded "
                                     f"durations (<{RUN_BOUND_MIN_SAMPLES})")
    s = sorted(durs)
    p95 = s[min(len(s) - 1, round(0.95 * (len(s) - 1)))]
    b = int(min(RUN_BOUND_MAX_S, max(RUN_BOUND_MIN_S, 3 * p95)))
    return b, f"3 x p95 ({p95:.0f}s) of last {len(s)} wave durations, clamped [{RUN_BOUND_MIN_S},{RUN_BOUND_MAX_S}]"


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True


def unit_active(unit):
    try:
        r = subprocess.run(SYSTEMCTL + ["is-active", unit], capture_output=True, text=True,
                           timeout=30, check=False)
        return r.stdout.strip() in ("active", "activating", "reloading")
    except (OSError, subprocess.TimeoutExpired):
        return None  # unknown -> never resume blind


def detect(status, route_summary, bound_s, now, alive=pid_alive, publish_status=None):
    """Return {kind: {"cause": str, "resumable": bool}} for current incidents.

    `status` is the wave record (hl_wave_status_wave.json when present);
    `publish_status` is the shared hl_wave_status.json, which owns the
    publish backlog state. publish_status=None falls back to `status`."""
    found = {}
    outcome = status.get("outcome")
    mode = status.get("mode")
    if outcome == "running":
        hb = hh.parse_iso(status.get("heartbeat_at") or status.get("ts"))
        st = hh.parse_iso(status.get("started_at"))
        hb_age = (now - hb).total_seconds() if hb else None
        run_age = (now - st).total_seconds() if st else None
        pid = status.get("pid")
        if (hb_age is not None and hb_age > HEARTBEAT_STALE_S) or not alive(pid):
            found["wave-died"] = {
                "cause": (f"hl_wave pid {pid} (mode={mode}) gone or silent: last heartbeat "
                          f"{status.get('heartbeat_at')} ({int(hb_age or 0) // 60} min ago), "
                          f"started {status.get('started_at')}; previous outcome="
                          f"{status.get('previous_outcome')} reason={status.get('previous_reason')!r}"),
                "resumable": mode in RESUMABLE_MODES}
        elif run_age is not None and run_age > bound_s:
            found["wave-hung"] = {
                "cause": (f"hl_wave pid {pid} (mode={mode}) alive but running {int(run_age) // 60} min "
                          f"> bound {bound_s // 60} min (started {status.get('started_at')})"),
                "resumable": False}
    elif outcome == "crashed":
        found["wave-crashed"] = {
            "cause": (f"last wave outcome=crashed mode={mode} exit_code={status.get('exit_code')} "
                      f"reason={status.get('reason')!r} at {status.get('ts')}"),
            "resumable": mode in RESUMABLE_MODES}
    elif outcome == "failed":
        found["wave-failed"] = {
            "cause": f"last wave outcome=failed mode={mode} reason={status.get('reason')!r} at {status.get('ts')}",
            "resumable": False}
    pub = publish_status if publish_status is not None else status
    if pub.get("publish_stalled"):
        b = pub.get("publish_backlog") or {}
        found["publish-stalled"] = {
            "cause": (f"publish_stalled=true backlog {b.get('pending_ccns')} CCNs / "
                      f"{b.get('parked_hours')}h attempts={b.get('attempts')} "
                      f"last_reason={b.get('last_reason')!r}"),
            "resumable": False}
    healthy = sorted(k for k, v in (route_summary or {}).items() if v.get("state") in ("ok", "failing"))
    for name in hh.dead_routes(route_summary):
        r = route_summary[name]
        found[f"route-dead:{name}"] = {
            "cause": (f"route {name} dead: consec_fail={r.get('consec_fail')} last_ok={r.get('last_ok')} "
                      f"last_fail={r.get('last_fail')} last_error={r.get('last_error')!r}; "
                      f"failover (auto-fix class 1, in hl_wave): healthy routes now {healthy or 'NONE'}"),
            "resumable": False}
    return found


def _recent_resumes(state, now):
    cutoff = now - timedelta(hours=24)
    return [r for r in state.get("resumes", []) if (hh.parse_iso(r.get("at")) or now) > cutoff]


def maybe_resume(P, state, kind, now, dry_run=False, active=unit_active, runner=subprocess.run):
    """Auto-fix class 4. Returns a one-line action description (logged)."""
    recent = _recent_resumes(state, now)
    state["resumes"] = recent
    if len(recent) >= RESUME_MAX:
        return wlog(P, f"AUTOFIX skip resume ({kind}): {len(recent)} resumes in 24h >= cap {RESUME_MAX} -- escalate", now)
    wait = RESUME_BACKOFF_S[len(recent)]
    last = hh.parse_iso(recent[-1]["at"]) if recent else hh.parse_iso(state["episodes"][kind]["opened_at"])
    if last and (now - last).total_seconds() < wait:
        return wlog(P, f"AUTOFIX resume ({kind}) backing off: {int(wait - (now - last).total_seconds())}s "
                       f"left of {wait}s before attempt {len(recent) + 1}/{RESUME_MAX}", now)
    act = active(WAVE_UNIT)
    if act is None:
        return wlog(P, f"AUTOFIX skip resume ({kind}): cannot read {WAVE_UNIT} state -- alert only", now)
    if act:
        return wlog(P, f"AUTOFIX skip resume ({kind}): {WAVE_UNIT} already active", now)
    cmd = SUDO + SYSTEMCTL + ["start", "--no-block", WAVE_UNIT]
    if dry_run:
        rc, err = 0, "dry-run"
    else:
        try:
            r = runner(cmd, capture_output=True, text=True, timeout=60)
            rc, err = r.returncode, (r.stderr or "").strip()[:200]
        except (OSError, subprocess.TimeoutExpired) as exc:
            rc, err = -1, f"{type(exc).__name__}: {exc}"[:200]
    recent.append({"at": now.isoformat(), "kind": kind, "rc": rc})
    state["episodes"][kind].setdefault("actions", []).append(
        f"{now.isoformat()} resume {len(recent)}/{RESUME_MAX} rc={rc}")
    return wlog(P, f"AUTOFIX resume ({kind}) attempt {len(recent)}/{RESUME_MAX}: "
                   f"{' '.join(cmd)} -> rc={rc} {err}".rstrip(), now)


def check(goal=None, now=None, dry_run=False, active=unit_active, runner=subprocess.run, alive=pid_alive):
    now = now or datetime.now(hh.UTC)
    P = paths(goal)
    status = _read_json(P["status"], None)
    wave_status = _read_json(P["wave_status"], None)
    state = _read_json(P["state"], {}) or {}
    state.setdefault("episodes", {})
    state.setdefault("resumes", [])
    bound_s, basis = run_bound(P["waves"])
    summary = hh.route_summary(_read_json(P["routes"], {}), now=now)
    out = []
    if status is None and wave_status is None:
        found = {"status-missing": {"cause": f"{P['status']} missing or unreadable", "resumable": False}}
    else:
        # Wave incidents from the wave mirror when it exists; publish state
        # from the shared file (see module docstring).
        found = detect(wave_status if wave_status is not None else status,
                       summary, bound_s, now, alive=alive, publish_status=status)
    alerts = []
    for kind, info in found.items():
        ep = state["episodes"].get(kind)
        if ep is None:
            ep = {"id": f"{kind}@{now.strftime('%Y%m%dT%H%M%SZ')}", "opened_at": now.isoformat(),
                  "cause": info["cause"], "alerted": False, "actions": []}
            state["episodes"][kind] = ep
            out.append(wlog(P, f"EPISODE OPEN {ep['id']}: {info['cause']}", now))
        ep["last_seen"] = now.isoformat()
        if info["resumable"]:
            out.append(maybe_resume(P, state, kind, now, dry_run=dry_run, active=active, runner=runner))
        if not ep["alerted"]:
            ep["alerted"] = True
            alerts.append({"type": "ALERT", "episode": ep["id"], "kind": kind, "at": now.isoformat(),
                           "text": (f"HL-WATCHDOG ALERT {ep['id']}: {info['cause']}"
                                    + (f" | auto-fix: {'; '.join(ep['actions'])}" if ep["actions"]
                                       else (" | auto-fix: wave resume scheduled (bounded)" if info["resumable"]
                                             else " | auto-fix: none (alert-only class)"))),
                           "relayed": False})
    for kind in [k for k in state["episodes"] if k not in found]:
        ep = state["episodes"].pop(kind)
        mins = int((now - (hh.parse_iso(ep["opened_at"]) or now)).total_seconds() // 60)
        eff = wave_status if wave_status is not None else status
        cur = (f"now outcome={eff.get('outcome')} reason={eff.get('reason')!r}" if eff else "")
        out.append(wlog(P, f"EPISODE CLOSE {ep['id']} after {mins} min", now))
        if ep.get("alerted"):
            alerts.append({"type": "RECOVERED", "episode": ep["id"], "kind": kind, "at": now.isoformat(),
                           "text": (f"HL-WATCHDOG RECOVERED {ep['id']} after {mins} min; {cur}"
                                    + (f" | actions: {'; '.join(ep.get('actions', []))}" if ep.get("actions") else "")),
                           "relayed": False})
    if alerts:
        with open(P["alerts"], "a") as fh:
            fh.writelines(json.dumps(a) + "\n" for a in alerts)
    state["last_check"] = {"at": now.isoformat(), "bound_s": bound_s, "bound_basis": basis,
                           "open": sorted(state["episodes"]), "dead_routes": hh.dead_routes(summary)}
    _write_json(P["state"], state)
    out.append(wlog(P, f"CHECK ok open={sorted(state['episodes'])} bound={bound_s}s ({basis})", now))
    return {"alerts": alerts, "log": out, "state": state}


def relay(goal=None):
    """Print undelivered alerts verbatim (one per line) and mark them relayed."""
    P = paths(goal)
    try:
        lines = P["alerts"].read_text().splitlines()
    except OSError:
        return []
    recs, printed = [], []
    for line in lines:
        try:
            a = json.loads(line)
        except ValueError:
            continue
        if not a.get("relayed"):
            printed.append(a["text"])
            a["relayed"] = True
        recs.append(a)
    if printed:
        tmp = P["alerts"].with_suffix(".jsonl.tmp")
        tmp.write_text("".join(json.dumps(a) + "\n" for a in recs))
        os.replace(tmp, P["alerts"])
    return printed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", nargs="?", default="check", choices=("check", "relay", "bounds"))
    ap.add_argument("--goal", default=None)
    ap.add_argument("--dry-run", action="store_true", help="never run systemctl start")
    a = ap.parse_args(argv)
    if a.cmd == "relay":
        for t in relay(a.goal):
            print(t)
        return 0
    if a.cmd == "bounds":
        b, basis = run_bound(paths(a.goal)["waves"])
        print(f"heartbeat_stale_s={HEARTBEAT_STALE_S} run_bound_s={b} ({basis}) "
              f"resume_max_24h={RESUME_MAX} backoff_s={list(RESUME_BACKOFF_S)}")
        return 0
    res = check(a.goal, dry_run=a.dry_run)
    for line in res["log"]:
        print(line)
    for al in res["alerts"]:
        print(al["text"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - a watchdog crash must itself be loud
        print(f"HL-WATCHDOG ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
