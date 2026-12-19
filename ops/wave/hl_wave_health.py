"""Per-route health summary for the wave heartbeat and the stall watchdog.

2026-12-15 self-healing pass (bead home-128ef). The Mini fetch route
(`mrf_mini`) sat dead from 2026-11-16 to 2026-12-15 (consec_fail=10,
last_ok=null) and nothing surfaced it: hl_r2_route_health.json held the
evidence, but no heartbeat or alert ever read it. This module turns the raw
route-health records into one verdict per route so hl_wave_status.json shows
a dead route within one wave cycle and the watchdog can alert on it.

Pure functions, stdlib only: imported by hl_wave.py (heartbeat) and
hl_wave_watchdog.py (alerting) without pulling in httpx.

Route states:
  ok        last attempt succeeded (consec_fail == 0)
  failing   1..DEAD_MIN_FAILS-1 consecutive failures, not in cooldown
  cooldown  in a learned cooldown (hl_wave skips it -- route-cooldown failover)
  dead      >= DEAD_MIN_FAILS consecutive failures AND no success within
            DEAD_AFTER_HOURS (or never succeeded). A dead route raises a
            watchdog alert.
"""
from datetime import datetime, timezone

# datetime.UTC / fromisoformat('Z') need Python 3.11; the VM interpreter is unverified from here.
UTC = timezone.utc  # noqa: UP017

# A route is dead when it has failed at least this many times in a row...
DEAD_MIN_FAILS = 3  # = the first cooldown step in hl_wave ROUTE_COOLDOWN_SCHEDULE
# ...and has not succeeded for this long (brief item 1: dead > 24h alerts).
DEAD_AFTER_HOURS = 24


def parse_iso(value):
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))  # noqa: FURB162
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


def route_state(rec, now=None, now_ts=None):
    """Return (state, detail_dict) for one route-health record."""
    now = now or datetime.now(UTC)
    now_ts = now.timestamp() if now_ts is None else now_ts
    consec = int(rec.get("consec_fail", 0) or 0)
    until = float(rec.get("cooldown_until", 0) or 0)
    last_ok = parse_iso(rec.get("last_ok"))
    ok_age_h = round((now - last_ok).total_seconds() / 3600, 2) if last_ok else None
    first_fail = parse_iso(rec.get("first_fail_at"))
    failing_h = (round((now - first_fail).total_seconds() / 3600, 2)
                 if first_fail and consec else None)
    if consec == 0:
        state = "ok"
    elif consec >= DEAD_MIN_FAILS and (last_ok is None or ok_age_h >= DEAD_AFTER_HOURS):
        state = "dead"
    elif until > now_ts:
        state = "cooldown"
    else:
        state = "failing"
    return state, {
        "state": state,
        "consec_fail": consec,
        "last_ok": rec.get("last_ok"),
        "last_fail": rec.get("last_fail"),
        "first_fail_at": rec.get("first_fail_at"),
        "hours_since_ok": ok_age_h,
        "hours_failing": failing_h,
        "cooldown_left_s": max(0, int(until - now_ts)) if until else 0,
        "last_error": (rec.get("last_error") or "")[:200],
    }


def route_summary(health, now=None):
    """{route: detail} for every route in the route-health dict. Never raises
    on malformed records (they are reported as state=unknown)."""
    out = {}
    for name, rec in sorted((health or {}).items()):
        if not isinstance(rec, dict):
            out[name] = {"state": "unknown", "detail": "malformed record"}
            continue
        try:
            out[name] = route_state(rec, now=now)[1]
        except Exception as exc:  # noqa: BLE001 - a summary must not kill a run
            out[name] = {"state": "unknown", "detail": f"{type(exc).__name__}: {exc}"[:200]}
    return out


def dead_routes(summary):
    return sorted(k for k, v in (summary or {}).items() if v.get("state") == "dead")
