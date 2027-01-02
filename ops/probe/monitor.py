#!/usr/bin/env python3
"""Deterministic HL health check: silent when healthy, one alert per new problem.

Replaces "wake an agent every 10 minutes to look". Checks the live publish
receipt and the last detection pass. An agent is woken only by the alert.
A queued alert is not a delivered one: until the reader acks it, it is sent again
every RESEND_H hours. An ack shows the item was consumed, not that it was read.
"""
import datetime, email.utils, json, os, subprocess, sys, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hl_disk

SITE = "https://hospitalledger.com"
MANIFEST = SITE + "/api/manifest"
# Copies of hospital prices and grades that a publish does not rebuild (one object per family).
AGGREGATES = ("/api/procedure/70551", "/api/payer/bcbs", "/api/compliance-ranking", "/api/cpt-index")
MAX_AGGREGATE_LAG_D = 7
MAX_PUBLISH_AGE_H = 192     # quiet days publish nothing; the weekly harvest is the floor
MAX_DETECT_AGE_H = 30       # detection runs daily
MAX_IDENTITY_AGE_H = 200    # the identity sweep runs weekly
MIN_IDENTITY_JUDGED = 0.4   # measured 2026-12-28: 3,407 of 5,609 judged (0.61); under this the sweep saw too little
MAX_DISK_WAIT_H = 24         # the consumer runs four times a day
RESEND_H = 2
ALERT_CMD = os.environ.get("HL_ALERT_CMD") or os.path.expanduser("~/tools/fleet-alert/fleet_alert.py")

def age_h(iso, now):
    return (now - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds() / 3600

def problems(manifest, report, now, aggregates=None):
    out = {}
    if manifest is None:
        out["manifest"] = "live manifest unreadable"
    elif age_h(manifest["generated_at"], now) > MAX_PUBLISH_AGE_H:
        out["stale_publish"] = f"last publish {manifest['generated_at']} is over {MAX_PUBLISH_AGE_H}h old"
    if manifest is not None and aggregates:
        published = datetime.datetime.fromisoformat(manifest["generated_at"].replace("Z", "+00:00"))
        limit = datetime.timedelta(days=MAX_AGGREGATE_LAG_D)
        built = {p: email.utils.parsedate_to_datetime(v) for p, v in aggregates.items() if v}
        old = [f"{p} ({t:%Y-%m-%d})" for p, t in built.items() if published - t > limit]
        if old:
            out["stale_aggregates"] = (f"aggregate copies are over {MAX_AGGREGATE_LAG_D} days older than the "
                                       f"{published:%Y-%m-%d} price publish, rebuild needed: " + ", ".join(old))
        unknown = [p for p, v in aggregates.items() if not v]
        if unknown:
            out["aggregates_age_unknown"] = "no upload date from " + ", ".join(unknown)
    if report is None or age_h(report["at"], now) > MAX_DETECT_AGE_H:
        out["detect_dead"] = f"no detection pass in {MAX_DETECT_AGE_H}h"
    elif report.get("exception"):
        out["detect_exception"] = report["exception"]
    return out

def identity_problems(sweep, now):
    """The weekly identity sweep (identity_sweep.py): a live page serving another hospital's file is
    an alert, and so is a sweep that has stopped running. No sweep on record is not a clean one."""
    if sweep is None:
        return {"identity_sweep_missing": "no identity sweep on record: live pages are not being checked "
                                          "against their own files' headers"}
    out = {}
    if age_h(sweep["at"], now) > MAX_IDENTITY_AGE_H:
        out["identity_sweep_stale"] = f"last identity sweep {sweep['at']} is over {MAX_IDENTITY_AGE_H}h old"
    rows = sweep.get("rows", [])
    judged = sum(r.get("class") in ("ok", "alias", "wrong", "suspect", "unproven") for r in rows)
    live = sweep.get("live_priced") or 0
    if not live or judged < MIN_IDENTITY_JUDGED * live:
        out["identity_sweep_thin"] = (f"identity sweep {sweep['at']} judged only {judged} of {live} live pages "
                                      "(sources unreachable from this host?): it is not evidence of a clean catalog")
    wrong = sorted(r["ccn"] for r in rows if r.get("class") == "wrong")
    if wrong:
        out["identity_wrong"] = (f"{len(wrong)} live hospital page(s) serve a file whose own header is in another "
                                 f"state (another hospital's prices), e.g. {', '.join(wrong[:5])}: add them to "
                                 "scripts/hl_identity_denylist.json and run live_takedown.py")
    return out

def upload_date(path):
    """The stored object's upload time as the site reports it, or None."""
    req = urllib.request.Request(SITE + path, method="HEAD", headers={"User-Agent": "hl-monitor/1"})
    for _ in range(2):
        try:
            with urllib.request.urlopen(req, timeout=60) as r: return r.headers.get("Last-Modified")
        except Exception:
            pass
    return None

def relay(text):
    """Queue on the cloud relay (route hl); the event id, or None if it did not queue."""
    env = dict(os.environ, FLEET_ALERT_SSH="false")   # no Mini fallback: a failed post is retried next tick
    try:
        r = subprocess.run([sys.executable, ALERT_CMD, "--source", "hl-detect", "--kind", "hl_health", "--detail", text],
                           capture_output=True, text=True, timeout=90, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (r.stdout.strip() or None) if r.returncode == 0 else None

def acked(eid):
    """The queue owns delivery: it re-hands an item until the consumer acks it after read-back, and its
    own Worker cron emails the owner on a stall. So a queued alert needs no re-send from here."""
    return True

def token_problems(now, folder=os.path.expanduser("~/.config/hl-artifacts")):
    """The host's read-only Artifacts tokens expire (1 year at most); say so 30 days ahead."""
    out = {}
    for name in ("hospital-ledger", "hl-ingest"):
        try:
            with open(os.path.join(folder, name + ".token")) as f:
                expires = int(f.read().split("expires=")[1].split()[0])
        except (OSError, IndexError, ValueError):
            out["token_" + name] = f"the {name} read token on Oracle is missing or unreadable"
            continue
        days = (expires - now.timestamp()) / 86400
        if days < 30:
            out["token_" + name] = f"the {name} read token on Oracle expires in {max(days, 0):.0f} days"
    return out

def step(found, state_path, send=relay, is_acked=acked, now=None):
    """'healthy' | 'sent' | 'resent' | 'unacked' | 'acked' | 'send-failed'."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        with open(state_path) as f: st = json.load(f)
    except (FileNotFoundError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}             # old format: a list of keys that were queued, never confirmed
    keys = set(st.get("keys", [])) & set(found)
    new = set(found) - keys
    if not found:
        st, result = {}, "healthy"
    else:
        st["keys"] = sorted(keys)
        if not new and (st.get("acked") or is_acked(st["id"]) is True):
            st["acked"], result = True, "acked"
        elif not new and age_h(st["sent_at"], now) < RESEND_H:
            result = "unacked"
        else:
            tries = 1 if new else st["tries"] + 1
            text = "[Hospital Ledger] " + "; ".join(found[k] for k in sorted(found))
            if tries > 1:   # the feed folds identical unacked text into the old item
                text += f" (re-send {tries - 1}: not acknowledged)"
            eid = send(text)
            if eid:
                st = {"keys": sorted(found), "id": eid, "sent_at": now.isoformat(), "tries": tries, "acked": False}
                result = "sent" if tries == 1 else "resent"
            else:
                result = "send-failed"
    with open(state_path, "w") as f: json.dump(st, f)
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
    aggregates = {p: upload_date(p) for p in AGGREGATES}
    found = problems(manifest, report, datetime.datetime.now(datetime.timezone.utc), aggregates)
    try:
        with open(os.path.join(state_dir, "identity_sweep.json")) as f: sweep = json.load(f)
    except (FileNotFoundError, ValueError):
        sweep = None
    found.update(identity_problems(sweep, datetime.datetime.now(datetime.timezone.utc)))
    try:
        with open(os.path.join(state_dir, "consume-failed")) as f:
            found["consume_failed"] = "last consumer run failed (rc, time): " + f.read().strip()
    except FileNotFoundError:
        pass
    since = min(hl_disk.waits(state_dir).values(), default=None)
    if since and age_h(since, datetime.datetime.now(datetime.timezone.utc)) > MAX_DISK_WAIT_H:
        found["disk_wait"] = f"hospital pages have waited for room on the Oracle disk since {since}: run `hl_disk.py status` in ~/tools/hl-probe"
    for key, name in (("discovery_bridge", "discovery-failed"), ("follow_probe", "follow-failed-probe"),
                      ("follow_app", "follow-failed-app")):
        try:
            with open(os.path.join(state_dir, name)) as f: found[key] = f.read().strip()[:300]
        except FileNotFoundError:
            pass
    found.update(token_problems(datetime.datetime.now(datetime.timezone.utc)))
    result = step(found, os.path.join(state_dir, "alert-state.json"))
    print(json.dumps({"result": result, "problems": found}))
    return 1 if result == "send-failed" else 0

if __name__ == "__main__":
    sys.exit(main())
