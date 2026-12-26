#!/usr/bin/env python3
"""Deterministic HL health check: silent when healthy, one alert per new problem.

Replaces "wake an agent every 10 minutes to look". Checks the live publish
receipt and the last detection pass. An agent is woken only by the alert.
"""
import datetime, json, os, shlex, subprocess, sys, urllib.request

MANIFEST = "https://hospitalledger.com/api/manifest"
MAX_PUBLISH_AGE_H = 192     # quiet days publish nothing; the weekly harvest is the floor
MAX_DETECT_AGE_H = 30       # detection runs daily
ALERT_HOST = os.environ.get("HL_ALERT_HOST", "barkleesanders@100.93.165.20")

def age_h(iso, now):
    return (now - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600

def problems(manifest, report, now):
    out = {}
    if manifest is None:
        out["manifest"] = "live manifest unreadable"
    elif age_h(manifest["generated_at"], now) > MAX_PUBLISH_AGE_H:
        out["stale_publish"] = f"last publish {manifest['generated_at']} is over {MAX_PUBLISH_AGE_H}h old"
    if report is None or age_h(report["at"], now) > MAX_DETECT_AGE_H:
        out["detect_dead"] = f"no detection pass in {MAX_DETECT_AGE_H}h"
    elif report.get("exception"):
        out["detect_exception"] = report["exception"]
    return out

def relay(text):
    cmd = ("/usr/local/bin/python3 -I ~/tools/lane-death-watch/fleet_alert.py "
           f"--source hl-detect --kind hl_health --detail {shlex.quote(text)}")
    try:
        return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", ALERT_HOST, cmd],
                              capture_output=True, timeout=90).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False

def step(found, state_path, send=relay):
    """'healthy' | 'duplicate' | 'sent' | 'send-failed'. Delivered keys are not re-sent."""
    try:
        with open(state_path) as f: seen = set(json.load(f))
    except (FileNotFoundError, ValueError):
        seen = set()
    keep, result = seen & set(found), "duplicate" if found else "healthy"
    if set(found) - seen:
        if send("Hospital Ledger: " + "; ".join(found[k] for k in sorted(found))):
            keep, result = set(found), "sent"
        else:
            result = "send-failed"
    with open(state_path, "w") as f: json.dump(sorted(keep), f)
    return result

def main():
    state_dir = sys.argv[1]
    try:
        req = urllib.request.Request(MANIFEST, headers={"User-Agent": "hl-monitor/1"})
        with urllib.request.urlopen(req, timeout=60) as r: manifest = json.load(r)
    except Exception:
        manifest = None
    try:
        with open(os.path.join(state_dir, "report.json")) as f: report = json.load(f)
    except (FileNotFoundError, ValueError):
        report = None
    found = problems(manifest, report, datetime.datetime.now(datetime.timezone.utc))
    try:
        with open(os.path.join(state_dir, "consume-failed")) as f:
            found["consume_failed"] = "last consumer run failed (rc, time): " + f.read().strip()
    except FileNotFoundError:
        pass
    result = step(found, os.path.join(state_dir, "alert-state.json"))
    print(json.dumps({"result": result, "problems": found}))
    return 1 if result == "send-failed" else 0

if __name__ == "__main__":
    sys.exit(main())
