#!/usr/bin/env python3
"""Hospital Ledger auto-research wave loop (v2).

Bounded research waves that keep hospital pricing data current, in the style
of the genealogy autoresearch waves: bounded per-wave work, evidence logs,
watermark advance, quiet on no-change, alert only when broken.

Wave mechanics (token-efficient by design):
  1. Standard loop-stop gate (~/workspace/tools/state/loops/hospital-ledger-wave.json).
  2. Take the next WAVE_SIZE seed MRF URLs whose host is in the Sentinel
     granted set. Deferred (previously changed, not yet reparsed) items go first.
  3. Change-detect with ONE conditional GET per URL (ETag/Last-Modified;
     sha256 compare). 304 = no change, no body. On 200 the body is streamed,
     hashed incrementally, and discarded — never held in RAM — with a hard
     750MB cutoff enforced mid-stream. If the direct leg raises a transport
     error (never on HTTP error statuses), the identical conditional GET is
     retried once through the keyed CORS proxy and the result is tagged
     VIA-PROXY in the wave log; if the proxy leg also fails, the transport
     error is recorded with which leg(s) failed.
  4. First sighting of a URL: if its CCN is absent from prices/index.json,
     treat as changed (queue parse) — new hospitals must not wait for a change.
  5. Reparse changed MRFs (bounded by --max-reparse) with mrf_parse.py, then
     targeted slim (CCNS=..., SLIM_MERGE_INDEX=1) which writes
     public/data/prices/<ccn>.json and merges the index in place. Index
     completeness is verified after every slim run against a pre-wave snapshot;
     on regression the snapshot restores and the wave fails closed.
  6. Changed MRFs beyond the bound go to a durable deferred queue for the
     next wave — nothing is silently dropped.
  7. If any CCN updated: rebuild meta, assemble the contract tree
     (meta/*, prices/index.json, prices/<ccn>.json for updated CCNs),
     run counts-tier validation on meta/* PLUS pricing-tier validation on the
     new price files and the index (ALL must pass), publish to R2
     (prices/<ccn>.json + prices/index.json + meta/*, manifest LAST),
     byte-verify every uploaded key, then live-verify /api/manifest.
  8. Advance watermark, append evidence, reset failure streaks.

Safety (standing rules, updated 2026-09-23 per Barklee's end-to-end directive):
  - granted hosts only; no Sentinel policy/grant changes, ever
  - never publish unless ALL validation passes
  - R2 writes limited to meta/*, prices/index.json, and prices/<ccn>.json for
    updated CCNs; nothing is ever deleted from R2
  - every terminal failure routes through record_failure(); 3 consecutive
    failed waves -> standard loop-stop -> stop and alert
  - chunk mode (--chunk-ccns) is the one exception by design (2026-10-25,
    Barklee-directed): it never routes through record_failure/record_success,
    so a chunk run can neither burn nor reset no_progress_streak; every
    chunk failure parks through the deferred mechanics instead.

Usage:
  hl_wave.py [--wave-size 50] [--max-reparse 8] [--no-publish] [--dry-run]
             [--force-ccn CCN] [--chunk-ccns CCN[,CCN...]]
  --dry-run:    detect changes only, no parse/publish (proves mechanics)
  --no-publish: full pipeline incl. parse+validate, but no R2 upload
  --force-ccn:  force one granted-host CCN through the full reparse chain
                (exercises parse->slim->validate end to end on demand)
  --chunk-ccns: process a small explicit chunk (max 10 CCNs): force-reparse
                + publish just those CCNs (plus the standard unpublished /
                pending-manifest carry, exactly as a wave would adopt).
                Failure-isolated: a failed chunk parks only its own CCNs
                and the run still exits 0; see run_chunk().
"""
import argparse, hashlib, importlib.util, json, os, re, shutil, socket, sqlite3, subprocess, sys, threading, time
import urllib.parse, urllib.request
import tempfile
import httpx  # fail fast at import: before any state mutation in main()
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path.home() / "hospital-ledger"
GOAL = Path.home() / "workspace/goals/hospital-ledger-weekly-refresh-counts-tier/hidden_files"
VENV_PY = str(ROOT / ".venv/bin/python3")
WAVE_LOG = GOAL / "hl_waves.jsonl"
STATE_PATH = GOAL / "hl_wave_state.json"
QUEUE_PATH = GOAL / "hl_wave_queue.json"
STD_LOOP = Path.home() / "workspace/tools/state/loops/hospital-ledger-wave.json"
STOPCHECK = Path.home() / "workspace/tools/loop-stopcheck.sh"
# Self-recovering publish infrastructure (2026-10-01, Barklee directive: VM-first,
# Mini as little as possible, pricing updates must never be dropped).
PENDING_PATH = GOAL / "hl_pending_publish.json"          # publish backlog manifest
PUB_HASH_PATH = ROOT / "data" / "published_price_hashes.json"  # {ccn: sha256} at last publish
ROUTE_HEALTH_PATH = GOAL / "hl_r2_route_health.json"     # auto-learned R2 route health
REPARSE_PENDING_SENTINEL = "REPARSE-PENDING"              # forces re-detect next wave
# Retry policy for the pending-publish loop (own cron, every 20 min).
# 2026-10-23 (Barklee directive: "Don't do a six hour back off. Immediately
# always try to fix it."): the old 20min-doubling-to-6h schedule turned a
# one-key publish crash into a 5-day pricing stall. The retry cron ticks
# every 20 min, so the cap is one tick: a fixable failure is retried on the
# next tick, never parked for hours. Escalation at RETRY_MAX_ATTEMPTS is a
# human-attention signal only -- retries continue while the loop owns
# recovery.
RETRY_BASE_SECS = 300         # 5 min, doubled per attempt
RETRY_MAX_DELAY_SECS = 1200   # 20 min cap = one retry-cron tick
RETRY_MAX_ATTEMPTS = 20       # escalation threshold (signal, not a stop)
# Publish-stall heartbeat (2026-12-11, freshness-watch STALE incident: live
# generated_at stuck at 2026-12-09T11:19:24Z while every wave/retry run exited
# 0). A transport deferral and a no-change wave both exit 0 and leave no
# machine-readable trace, and the RETRY_MAX_ATTEMPTS escalation was a log line
# only. Every run now rewrites STATUS_PATH (one JSON object: outcome, reason,
# last verified publish, publish backlog age/attempts, publish_stalled) so the
# freshness watch and the 10-minute progress job can read WHY the data is old
# instead of only THAT it is old. A backlog parked longer than
# PUBLISH_STALL_HOURS, or past RETRY_MAX_ATTEMPTS, is publish_stalled=true and
# writes one PUBLISH-STALLED record to hl_waves.jsonl per stall episode.
STATUS_PATH = GOAL / "hl_wave_status.json"
# Wave-mode runs ALSO mirror every status write to this sibling file. The
# 20-min --retry-pending job rewrites STATUS_PATH (often with a benign
# nothing-pending outcome); if the watchdog read only the shared file, a
# retry overwrite after a daily wave died would hide the death or close its
# episode as RECOVERED without a restart. hl_wave_watchdog.py reads the
# wave mirror for wave incidents and the shared file for publish state.
WAVE_STATUS_PATH = GOAL / "hl_wave_status_wave.json"
PUBLISH_STALL_HOURS = 24
# Route-health cooldowns: after N consecutive R2 failures the route is assumed
# down and attempts fail fast (no burned timeouts) until the cooldown expires.
ROUTE_COOLDOWN_SCHEDULE = {3: 1800, 4: 3600}  # consec fails -> cooldown secs
ROUTE_COOLDOWN_CAP = 7200                     # 2 h max
# Chunk mode (2026-10-25): a chunk is deliberately small -- big enough to
# amortize the per-publish base sync/verify, small enough that one chunk's
# failure strands almost nothing. The marathon driver uses 5.
CHUNK_MAX = 10
INDEX_PATH = ROOT / "public/data/prices/index.json"
MAX_BYTES = 750 * 1024 * 1024
PRODUCER = "muse.ai nova (wave-loop)"
GOAL_SLUG = "hospital-ledger-weekly-refresh-counts-tier"
UA = {"User-Agent": "hospital-ledger-wave/2.0"}

# CORS-proxy egress fallback (v2, 2026-09-29). Direct leg raises a transport
# error -> retry the identical conditional GET once through the proxy.
PROXY_BASE = "https://hospital-ledger-cors-proxy.barkleesanders.workers.dev"
CORS_PROXY_KEY = None  # loaded once at startup; None => direct-only, never crashes


def load_cors_proxy_key():
    """Parse HL_CORS_PROXY_KEY from ~/hospital-ledger.env. Absent/unreadable:
    proxy leg stays disabled. The key value is never logged."""
    global CORS_PROXY_KEY
    try:
        for line in (Path.home() / "hospital-ledger.env").read_text().splitlines():
            if line.startswith("HL_CORS_PROXY_KEY="):
                v = line.split("=", 1)[1].strip()
                if v:
                    CORS_PROXY_KEY = v
                break
    except OSError:
        pass


def _scrub(msg):
    """Redact the proxy key from any message before it reaches a log."""
    if CORS_PROXY_KEY and CORS_PROXY_KEY in msg:
        return msg.replace(CORS_PROXY_KEY, "[redacted]")
    return msg


def log(*a):
    print(f"[wave {datetime.now(timezone.utc).strftime('%H:%M:%S')}]", *a, flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def strip_ipv6_no_proxy():
    # httpx 0.28.1 crashes on IPv6 literals in NO_PROXY (measured 2026-09-18)
    for k in ("NO_PROXY", "no_proxy"):
        v = os.environ.get(k)
        if v:
            os.environ[k] = ",".join(p for p in v.split(",") if ":" not in p)


def load_edge():
    """scripts/hl_edge.py: routes hospital fetches via hospitalledger.com/api/fetch.

    HL_FETCH_PROXY / HL_FETCH_TOKEN come from the environment or, failing that,
    ~/hospital-ledger.env; they are exported so mrf_parse.py subprocesses inherit
    them. Unset = direct fetch, unchanged behaviour.
    (Ported from bundle ops/wave/hl_wave.py, pipeline sha 25b775fa, 2026-10-13;
    VM local evolution in this file preserved.)
    """
    envf = ROOT / "hospital-ledger.env"
    if not envf.exists():
        envf = Path.home() / "hospital-ledger.env"
    if envf.exists():
        for line in envf.read_text().splitlines():
            k, _, v = line.strip().partition("=")
            if k.strip() in ("HL_FETCH_PROXY", "HL_FETCH_TOKEN") and v.strip():
                os.environ.setdefault(k.strip(), v.strip())
    for d in (ROOT / "scripts", Path(__file__).resolve().parents[2] / "scripts"):
        if (d / "hl_edge.py").exists():
            spec = importlib.util.spec_from_file_location("hl_edge", d / "hl_edge.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    if os.environ.get("HL_FETCH_PROXY"):
        raise SystemExit("HL_FETCH_PROXY is set but scripts/hl_edge.py was not found")
    return None


# ---------------------------------------------------------------- standard loop gate

def load_std_loop():
    default = {"status": "active", "goal": GOAL_SLUG, "max_iter": 2000, "iter": 0,
               "predicates": {"target_met": False, "no_progress_streak": 0}}
    if STD_LOOP.exists():
        try:
            s = json.loads(STD_LOOP.read_text())
            for k, v in default.items():
                s.setdefault(k, v)
            s.setdefault("predicates", {}).update(
                {k: v for k, v in default["predicates"].items()
                 if k not in s.get("predicates", {})})
            return s
        except (OSError, json.JSONDecodeError):
            pass
    STD_LOOP.parent.mkdir(parents=True, exist_ok=True)
    STD_LOOP.write_text(json.dumps(default, indent=1))
    return dict(default)


def save_std_loop(s):
    STD_LOOP.write_text(json.dumps(s, indent=1))


def check_std_gate(s):
    """Inline mirror of loop-stopcheck.sh predicates. Returns stop reason or None."""
    if s.get("status") != "active":
        return "not-active"
    p = s.get("predicates", {}) or {}
    if p.get("target_met"):
        return "target-met"
    mx = s.get("max_iter", 0) or 0
    if mx and int(s.get("iter", 0) or 0) >= int(mx):
        return "max-iter"
    if int(p.get("no_progress_streak", 0) or 0) >= 3:
        return "no-progress"
    return None


# ---------------------------------------------------------------- failure routing

def record_failure(reason, code, std, extra=None):
    """Single choke point for every terminal failure."""
    rec = {"ts": now_iso(), "wave": "terminal", "result": "FAILED",
           "reason": reason}
    if extra:
        rec.update(extra)
    with open(WAVE_LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
    p = std.setdefault("predicates", {})
    p["no_progress_streak"] = int(p.get("no_progress_streak", 0) or 0) + 1
    std["iter"] = int(std.get("iter", 0) or 0) + 1
    save_std_loop(std)
    log(f"FAILURE: {reason} (streak={p['no_progress_streak']}) -> exit {code}")
    note_run("failed", reason)
    return code


def record_success(std):
    p = std.setdefault("predicates", {})
    p["no_progress_streak"] = 0
    std["iter"] = int(std.get("iter", 0) or 0) + 1
    save_std_loop(std)


# ---------------------------------------------------------------- run-status heartbeat (2026-12-11)
# Outcome of THIS process, filled in by the code paths that decide it and
# written to STATUS_PATH by write_run_status() on every exit (incl. crashes).
_RUN = {"outcome": None, "reason": "", "published_generated_at": None}


def note_run(outcome, reason="", published_generated_at=None):
    """Record this run's outcome for the status heartbeat. Last writer wins,
    except a recorded failure is never downgraded by a later generic note."""
    if _RUN.get("outcome") == "failed" and outcome not in ("failed", "crashed"):
        return
    _RUN["outcome"] = outcome
    _RUN["reason"] = (reason or "")[:300]
    if published_generated_at:
        _RUN["published_generated_at"] = published_generated_at


def _parse_iso(s):
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def publish_backlog_info(pending=None, now=None):
    """Describe the pending-publish backlog. stalled=True when it has been
    parked >= PUBLISH_STALL_HOURS or retried >= RETRY_MAX_ATTEMPTS times.
    Age is measured from first_parked_at (kept across re-parks; older
    manifests fall back to ts, which re-parks overwrite -- a lower bound)."""
    pending = load_pending() if pending is None else pending
    if not pending or not pending.get("publish_ccns"):
        return {"pending_ccns": 0, "stalled": False}
    now = now or datetime.now(timezone.utc)
    since = pending.get("first_parked_at") or pending.get("ts")
    d = _parse_iso(since)
    hours = round((now - d).total_seconds() / 3600, 2) if d else None
    attempts = int(pending.get("attempts", 0) or 0)
    stalled = attempts >= RETRY_MAX_ATTEMPTS or (
        hours is not None and hours >= PUBLISH_STALL_HOURS)
    return {"pending_ccns": len(pending["publish_ccns"]),
            "publish_ccns": list(pending["publish_ccns"])[:50],
            "attempts": attempts, "first_parked_at": since,
            "parked_hours": hours, "last_reason": pending.get("reason"),
            "last_detail": (pending.get("detail") or "")[:300],
            "stalled": stalled}


def note_publish_stall(context):
    """If the backlog is stalled, log it loudly and append ONE PUBLISH-STALLED
    record to hl_waves.jsonl per stall episode (marked in the manifest).
    Never raises."""
    try:
        pending = load_pending()
        info = publish_backlog_info(pending)
        if not info.get("stalled"):
            return info
        log(f"PUBLISH STALLED ({context}): {info['pending_ccns']} CCNs parked "
            f"{info.get('parked_hours')}h, attempts={info['attempts']}, "
            f"last reason={info.get('last_reason')}")
        if pending is not None and not pending.get("stall_recorded_at"):
            rec = {"ts": now_iso(), "wave": "publish-stall",
                   "result": "PUBLISH-STALLED", "context": context,
                   **{k: v for k, v in info.items() if k != "stalled"}}
            with open(WAVE_LOG, "a") as fh:
                fh.write(json.dumps(rec) + "\n")
            pending["stall_recorded_at"] = rec["ts"]
            save_pending(pending)
        return info
    except Exception as exc:  # noqa: BLE001 - a status signal never kills a run
        log(f"note_publish_stall: {type(exc).__name__}: {exc}")
        return {"stalled": None}


def _routes_block(now):
    """Per-route health verdicts for the heartbeat (2026-12-15). Never raises."""
    try:
        _here = str(Path(__file__).resolve().parent)
        if _here not in sys.path:
            sys.path.insert(0, _here)
        import hl_wave_health as _hh
        summary = _hh.route_summary(load_route_health(), now=now)
        return {"routes": summary, "dead_routes": _hh.dead_routes(summary)}
    except Exception as exc:  # noqa: BLE001 - surfaced, not swallowed
        return {"routes": None, "routes_error": f"{type(exc).__name__}: {exc}"[:200]}


# Running heartbeat (2026-12-15, bead home-128ef): wave 94 died mid-run on
# 2026-12-15 11:32Z and left NO trace until the 2-day freshness watch. The
# process now writes outcome=running at start and refreshes heartbeat_at every
# HEARTBEAT_SECS from a daemon thread; the final write_run_status() replaces it.
# A SIGKILL / reboot therefore leaves outcome=running with a heartbeat that
# stops aging forward -- exactly what hl_wave_watchdog.py detects.
HEARTBEAT_SECS = 60
_STATUS_LOCK = threading.Lock()


def _mirror_wave_status(status_path, status):
    """Mirror a wave-mode status write next to the shared status file as
    hl_wave_status_wave.json (see WAVE_STATUS_PATH). Never raises."""
    try:
        wpath = Path(status_path).with_name(WAVE_STATUS_PATH.name)
        tmp = wpath.with_suffix(wpath.suffix + ".tmp")
        tmp.write_text(json.dumps(status, indent=1))
        os.replace(tmp, wpath)
    except Exception as exc:  # noqa: BLE001
        log(f"_mirror_wave_status: {type(exc).__name__}: {exc}")


def write_running_heartbeat(mode, path=None, now=None):
    """Write/refresh the outcome=running status for this process. Never raises."""
    path = Path(path or STATUS_PATH)
    try:
        now = now or datetime.now(timezone.utc)
        _RUN.setdefault("started_at", now.isoformat())
        try:
            prev = json.loads(path.read_text())
        except (OSError, ValueError):
            prev = {}
        status = {k: v for k, v in prev.items()
                  if k in ("last_published_generated_at", "last_published_at",
                           "publish_backlog", "publish_stalled")}
        status.update({"ts": now.isoformat(), "mode": mode, "exit_code": None,
                       "outcome": "running", "reason": "in progress",
                       "pid": os.getpid(), "started_at": _RUN["started_at"],
                       "heartbeat_at": now.isoformat(),
                       "heartbeat_secs": HEARTBEAT_SECS,
                       "previous_outcome": prev.get("outcome"),
                       "previous_reason": prev.get("reason")})
        status.update(_routes_block(now))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(status, indent=1))
        os.replace(tmp, path)
        if mode == "wave":
            _mirror_wave_status(path, status)
        return status
    except Exception as exc:  # noqa: BLE001
        log(f"write_running_heartbeat: {type(exc).__name__}: {exc}")
        return None


def start_heartbeat(mode, interval=HEARTBEAT_SECS):
    """Write the running heartbeat now and refresh it from a daemon thread
    until the process exits. Returns the stop Event."""
    stop = threading.Event()
    write_running_heartbeat(mode)

    def _beat():
        while not stop.wait(interval):
            with _STATUS_LOCK:
                if stop.is_set():  # final status already written; never clobber it
                    return
                write_running_heartbeat(mode)

    threading.Thread(target=_beat, name="hl-heartbeat", daemon=True).start()
    return stop


def write_run_status(mode, exit_code, path=None, now=None):
    """Atomically rewrite the run-status heartbeat. Never raises."""
    path = Path(path or STATUS_PATH)
    try:
        now = now or _parse_iso(now_iso())
        prev = {}
        try:
            prev = json.loads(path.read_text())
        except (OSError, ValueError):
            prev = {}
        last_gen = _RUN.get("published_generated_at") or prev.get(
            "last_published_generated_at")
        last_pub_at = (now.isoformat() if _RUN.get("published_generated_at")
                       else prev.get("last_published_at"))
        backlog = publish_backlog_info(now=now)
        gen = _parse_iso(last_gen)
        outcome = _RUN.get("outcome") or ("crashed" if exit_code else "unknown")
        status = {
            "ts": now.isoformat(), "mode": mode, "exit_code": exit_code,
            "outcome": outcome, "reason": _RUN.get("reason", ""),
            "last_published_generated_at": last_gen,
            "last_published_at": last_pub_at,
            "hours_since_publish": (round((now - gen).total_seconds() / 3600, 2)
                                    if gen else None),
            "publish_backlog": backlog,
            "publish_stalled": bool(backlog.get("stalled")),
            "stall_threshold_hours": PUBLISH_STALL_HOURS,
            "retry_escalation_attempts": RETRY_MAX_ATTEMPTS,
            "pid": os.getpid(),
            "started_at": _RUN.get("started_at"),
            "heartbeat_at": now.isoformat(),
        }
        st = _parse_iso(_RUN.get("started_at"))
        status["duration_s"] = round((now - st).total_seconds(), 1) if st else None
        status.update(_routes_block(now))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(status, indent=1))
        os.replace(tmp, path)
        if mode == "wave":
            _mirror_wave_status(path, status)
        return status
    except Exception as exc:  # noqa: BLE001
        log(f"write_run_status: {type(exc).__name__}: {exc}")
        return None


# ---------------------------------------------------------------- self-recovering publish infrastructure
# (2026-10-01) Three mechanisms, all VM-local:
#  1. route health: consecutive R2 failures earn a cooldown; attempts during
#     cooldown fail fast instead of burning timeouts. Success resets.
#  2. pending manifest: any R2-side failure (sync or publish) parks the CCN set
#     in hl_pending_publish.json with exponential backoff. record_deferred logs
#     the terminal record WITHOUT bumping no_progress_streak -- a transport
#     outage is not research failure, and the retry loop owns recovery.
#  3. drift detection: {ccn: sha256} of every published price file is recorded;
#     any local file that drifts from its published hash is re-queued. Combined
#     with transactional URL state (consumed vs seen sha256), no wave can lose
#     a price update again.

def _now_ts():
    return time.time()


def load_route_health():
    try:
        h = json.loads(ROUTE_HEALTH_PATH.read_text())
        if isinstance(h, dict):
            return h
    except (OSError, ValueError):
        pass
    return {}


def save_route_health(h):
    tmp = str(ROUTE_HEALTH_PATH) + ".tmp"
    Path(tmp).write_text(json.dumps(h, indent=1))
    os.replace(tmp, ROUTE_HEALTH_PATH)


def _route_rec(h, op):
    rec = h.get(op)
    if not isinstance(rec, dict):
        rec = {"consec_fail": 0, "cooldown_until": 0,
               "last_ok": None, "last_fail": None}
        h[op] = rec
    return rec


def route_usable(h, op):
    """True unless the route is in a learned cooldown. Never raises."""
    rec = _route_rec(h, op)
    until = rec.get("cooldown_until", 0) or 0
    if until and _now_ts() < until:
        return False
    return True


def route_cooldown_left(h, op):
    rec = _route_rec(h, op)
    return max(0.0, (rec.get("cooldown_until", 0) or 0) - _now_ts())


def note_route(h, op, ok, detail=""):
    """Record one R2 attempt outcome; manage cooldowns. Returns the record."""
    rec = _route_rec(h, op)
    if ok:
        rec["consec_fail"] = 0
        rec["cooldown_until"] = 0
        rec["last_ok"] = now_iso()
        rec.pop("first_fail_at", None)
    else:
        # 2026-12-15: keep the failure's cause and when the streak began, so a
        # dead route shows WHY and SINCE WHEN (mrf_mini sat dead a month with
        # neither recorded). hl_wave_health.route_summary() reads both.
        if not rec.get("consec_fail"):
            rec["first_fail_at"] = now_iso()
        rec["last_error"] = str(detail or "")[:200]
        rec["consec_fail"] = rec.get("consec_fail", 0) + 1
        rec["last_fail"] = now_iso()
        n = rec["consec_fail"]
        if n in ROUTE_COOLDOWN_SCHEDULE:
            secs = ROUTE_COOLDOWN_SCHEDULE[n]
        elif n > max(ROUTE_COOLDOWN_SCHEDULE):
            secs = ROUTE_COOLDOWN_CAP
        else:
            secs = 0
        if secs:
            rec["cooldown_until"] = _now_ts() + secs
            log(f"route {op}: {n} consecutive failures -> cooldown {secs // 60}m "
                f"({detail})")
    save_route_health(h)
    return rec


def load_pending():
    try:
        p = json.loads(PENDING_PATH.read_text())
        if isinstance(p, dict) and p.get("publish_ccns"):
            return p
    except (OSError, ValueError):
        pass
    return None


def save_pending(p):
    tmp = str(PENDING_PATH) + ".tmp"
    Path(tmp).write_text(json.dumps(p, indent=1))
    os.replace(tmp, PENDING_PATH)


def clear_pending():
    try:
        PENDING_PATH.unlink()
    except OSError:
        pass


def record_deferred(reason, std, detail="", extra=None):
    """Log a transport-deferred terminal record WITHOUT counting a strike.

    A deferred publish is owned by the retry loop, not a wave failure: the
    research made progress (or had nothing to do), and no_progress_streak is
    left untouched. Returns 0 so the scheduler stays quiet -- the retry job
    alerts only if the backlog outlives RETRY_MAX_ATTEMPTS."""
    p = std.get("predicates", {}) or {}
    streak = int(p.get("no_progress_streak", 0) or 0)
    rec = {"ts": now_iso(), "wave": f"deferred-{int(std.get('iter', 0) or 0) + 1}",
           "result": "DEFERRED", "reason": reason, "detail": detail,
           "no_progress_streak": streak}
    if extra:
        rec.update(extra)
    with open(WAVE_LOG, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
    log(f"DEFERRED: {reason} ({streak} streak unchanged) -> "
        f"pending manifest, retry owns recovery")
    note_run("deferred", reason)
    try:
        import hl_lessons_gate as _lg
        _lg.note_run(rec)
    except Exception:
        pass
    return 0


# Whitelisted park classes for chunk evidence records. Free-text error
# details (stderr tails, transport messages) stay in the run's stdout log;
# the durable wave-log record carries only these fixed class tokens, so
# the evidence trail never persists raw tool output.
_PARK_CLASSES = ("not-in-queue", "index-unreadable", "index snapshot failed",
                 "index-regression", "http", "transport", "dns", "parse", "slim",
                 "too_large", "parse-failed", "publish-deferred",
                 "publish-failed-parked", "built-not-published")


def _park_class(reason):
    """Map a free-text park reason to its whitelisted class token."""
    for tok in _PARK_CLASSES:
        if (reason or "").startswith(tok):
            return tok
    return "other"


def record_chunk(ccns, updated, published, parked, std, extra=None):
    """Append a CHUNK evidence record WITHOUT touching the loop state.

    Chunk mode's streak contract (2026-10-25): a chunk run is not a wave.
    It must be incapable of moving no_progress_streak in either direction,
    so this helper only READS the current streak (for the evidence line)
    and never calls save_std_loop / record_failure / record_success.
    `parked` entries ({"ccn":..., "reason":...}) are persisted as
    {"ccn":..., "class":...} with the class whitelisted via _park_class."""
    p = std.get("predicates", {}) or {}
    streak = int(p.get("no_progress_streak", 0) or 0)
    parked_clean = [{"ccn": pk.get("ccn"),
                     "class": _park_class(pk.get("reason", ""))}
                    for pk in parked]
    rec = {"ts": now_iso(), "wave": "chunk", "result": "CHUNK",
           "ccns": list(ccns), "updated_ccns": list(updated),
           "published_ccns": list(published), "parked": parked_clean,
           "no_progress_streak": streak}
    if extra:
        rec.update(extra)
    with open(WAVE_LOG, "a") as fh:
        # Reviewed false positive (CodeQL clear-text-storage): this record
        # holds only public CMS hospital identifiers (CCNs), counts, and
        # whitelisted park-class tokens -- the same fields wave records
        # already persist to this log. No credentials or private data ever
        # enter a wave-log record (R2 credentials live in env files).
        fh.write(json.dumps(rec) + "\n")  # codeql[py/clear-text-storage-sensitive-data]
    log(f"CHUNK: {len(ccns)} CCNs -> updated={list(updated)} "
        f"published={list(published)} parked={len(parked)} "
        f"(streak unchanged at {streak})")
    try:
        import hl_lessons_gate as _lg
        _lg.note_run(rec)
    except Exception:
        pass
    return rec


def load_published_hashes():
    try:
        d = json.loads(PUB_HASH_PATH.read_text())
        if isinstance(d, dict):
            return d
    except (OSError, ValueError):
        pass
    return {}


def save_published_hashes(d):
    PUB_HASH_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(PUB_HASH_PATH) + ".tmp"
    Path(tmp).write_text(json.dumps(d, indent=1, sort_keys=True))
    os.replace(tmp, PUB_HASH_PATH)


def find_drifted_ccns(published_hashes):
    """CCNs whose local price file differs from its last-published hash.

    Self-healing: any price update that reached local disk but never made it
    to R2 (crashed wave, killed publish, pre-baseline gap) is re-queued here.
    Files for CCNs with no baseline entry predate the scheme and are ignored.
    """
    drifted = []
    prices_dir = ROOT / "public/data/prices"
    if not prices_dir.is_dir():
        return drifted
    for path in prices_dir.glob("*.json"):
        ccn = path.stem
        base = published_hashes.get(ccn)
        if base is None or base == REPARSE_PENDING_SENTINEL:
            continue
        try:
            h = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        if h != base:
            drifted.append(ccn)
    return sorted(drifted)


def find_missing_ccns(published_hashes):
    """CCNs with a published-hash baseline entry but no local price file.

    A vanished file is not re-detectable by change detection (the bytes were
    already seen), so without this the price update would be silently lost.
    Callers should requeue these CCNs for reparse.
    """
    prices_dir = ROOT / "public/data/prices"
    missing = []
    for ccn, base in published_hashes.items():
        if base is None or base == REPARSE_PENDING_SENTINEL:
            continue
        if not (prices_dir / f"{ccn}.json").exists():
            missing.append(ccn)
    return sorted(missing)


# ---------------------------------------------------------------- queue / state

def load_granted(edge=None):
    """Hosts this VM may contact. None = every seed host (edge proxy on)."""
    files = sorted(GOAL.glob("exact_hosts_granted_*.txt"))
    if edge is not None and edge.enabled():
        # Hosts already approved on this VM may still be fetched directly when
        # the edge cannot reach them (bot shield, bad origin cert); no others.
        if files:
            os.environ.setdefault("HL_EDGE_DIRECT_HOSTS_FILE", str(files[-1]))
        log("granted set: all seed hosts (fetched via the edge proxy; the VM contacts only its domain)")
        return None
    if not files:
        raise SystemExit("no granted-host inventory found")
    granted = {l.strip() for l in files[-1].read_text().splitlines() if l.strip()}
    log(f"granted set: {files[-1].name} -> {len(granted)} hosts")
    return granted


def build_queue(granted):
    db = sqlite3.connect(str(ROOT / "db/hospital_ledger.db"))
    rows = db.execute(
        "SELECT ccn, entity_name_common, mrf_url FROM mrf_seed WHERE mrf_url != ''"
    ).fetchall()
    db.close()
    q = []
    for ccn, name, url in rows:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if granted is None or host in granted:
            q.append({"ccn": ccn, "name": name or ccn, "url": url, "host": host})
    q.sort(key=lambda r: (r["ccn"], r["url"]))
    mode = "all" if granted is None else "granted"
    QUEUE_PATH.write_text(json.dumps({"built_at": now_iso(), "n": len(q), "mode": mode, "queue": q}))
    log(f"queue built: {len(q)} {'seed' if granted is None else 'granted-host'} MRF URLs")
    return q


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"pos": 0, "waves_done": 0, "urls": {}, "deferred": []}


def save_state(s):
    STATE_PATH.write_text(json.dumps(s, indent=1))


def load_index_ccns():
    """Set of CCNs present in the live price index. Empty set on any read failure."""
    try:
        d = json.loads(INDEX_PATH.read_text())
        return {h.get("ccn") for h in d.get("hospitals", []) if h.get("ccn")}, len(d.get("hospitals", []))
    except (OSError, json.JSONDecodeError) as e:
        log(f"WARNING: could not read index ({e}); treating index as empty")
        return set(), 0


def load_index_map():
    """CCN -> priced item count (n) from the price index. {} on any read failure."""
    try:
        d = json.loads(INDEX_PATH.read_text())
        return {h.get("ccn"): h.get("n") for h in d.get("hospitals", []) if h.get("ccn")}
    except (OSError, json.JSONDecodeError) as e:
        log(f"WARNING: could not read index ({e}); treating index as empty")
        return {}


# ---------------------------------------------------------------- change detection

# DNS-failure classification (2026-11-01): a seed host that no longer
# resolves (decommissioned hosting -- an sg-host subdomain, a netdna-ssl
# CDN host) is source-rot, not a bot-wall. Before this, the direct leg's
# DNS ConnectError was silently discarded whenever a later leg rendered
# the failure as an HTTP status (the CORS proxy answers 403 for targets
# it cannot resolve), so waves 48/49 recorded a phantom "19xxxx 403
# cluster" for what were really NXDOMAIN seeds (AMG Specialty x3,
# 192010's duplicate row). _is_dns_error walks the exception chain for
# socket.gaierror, with resolver message markers as fallback (httpcore
# may flatten the chain into its own message).
_DNS_MSG_MARKERS = ("name or service not known",
                    "temporary failure in name resolution",
                    "no address associated with hostname",
                    "nodename nor servname",
                    "getaddrinfo failed",
                    "[errno -2]", "[errno -3]", "[errno -5]",
                    "[errno 8]", "[errno 11001]", "[errno 11004]")


def _is_dns_error(e):
    """True iff exception `e` (or anything in its cause/context chain) is
    a DNS resolution failure."""
    seen = set()
    cur = e
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        if any(m in str(cur).lower() for m in _DNS_MSG_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# DoH cross-check (2026-11-01): a local DNS failure is evidence about the
# LOCAL resolver/egress path, not proof the host is gone -- during the
# 2026-11-01 VM egress outage, local resolution and fetches failed for
# healthy hosts. Before detect finalizes any "dns" verdict, the hostname
# is cross-checked over DNS-over-HTTPS (plain HTTPS, independent of the
# local resolver):
#   alive     -- a provider answered NOERROR with an A/CNAME answer: the
#                name resolves publicly, so the local failure was a
#                resolver/egress artifact; the row must NOT be parked as
#                dns-dead.
#   nxdomain  -- a provider answered NXDOMAIN (Status 3) and none said
#                alive: the name is publicly gone; dns stands.
#   unverified-- providers unreachable / SERVFAIL / malformed: the local
#                verdict stands unchanged. A DoH outage never changes a
#                class by itself and never raises into detect.
# Providers are asked in order (Cloudflare, then Google); an "alive"
# answer ends the check (alive wins any disagreement -- a false "dead"
# is worse than a retry). Each lookup is bounded at _DOH_TIMEOUT seconds
# and the check runs ONLY on the dns-verdict path, so waves cannot stall
# on it and successful/HTTP-error fetches never pay for it.
_DOH_TIMEOUT = 5.0


def _doh_provider_result(provider, host):
    """One DoH lookup for `host`. Returns "alive" | "nxdomain" |
    "unverified". Never raises."""
    try:
        if provider == "cloudflare":
            url = ("https://cloudflare-dns.com/dns-query?name="
                   + urllib.parse.quote(host) + "&type=A")
            req = urllib.request.Request(
                url, headers={"Accept": "application/dns-json"})
        else:
            url = ("https://dns.google/resolve?name="
                   + urllib.parse.quote(host) + "&type=A")
            req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=_DOH_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return "unverified"
    if not isinstance(payload, dict):
        return "unverified"
    status = payload.get("Status")
    if status == 3:
        return "nxdomain"
    if status != 0:
        return "unverified"
    for answer in payload.get("Answer") or []:
        if isinstance(answer, dict) and answer.get("type") in (1, 5):
            return "alive"
    return "unverified"


def _doh_check(host):
    """Cross-check `host` via DoH. Returns "alive" | "nxdomain" |
    "unverified". Never raises."""
    if not host:
        return "unverified"
    results = []
    for provider in ("cloudflare", "google"):
        try:
            result = _doh_provider_result(provider, host)
        except Exception:
            result = "unverified"
        results.append(result)
        if result == "alive":
            break  # alive wins outright; skip the second provider
    if "alive" in results:
        return "alive"
    if "nxdomain" in results:
        return "nxdomain"
    return "unverified"


def detect_changes(client, wave, state, index_ccns, health=None):
    """Probe each URL in the wave (conditional GET); return (changed, errors,
    resolved, dead).

    `health` is the route-health dict (auto-learning, 2026-10-01): every
    fetch leg is gated by its learned cooldown and every attempt is recorded.
    """
    """One conditional GET per URL. Returns (changed, errors, resolved, dead).

    On a transport exception on the direct leg (never on HTTP error statuses),
    the identical conditional GET is retried once through the keyed CORS
    proxy. Proxy-served results are tagged VIA-PROXY in the wave log and
    counted; if the proxy leg also fails, the transport error names both legs.
    """
    changed, errors, dead = [], [], []
    resolved = 0
    proxy_fallbacks = 0
    state_lock = threading.Lock()  # protects state/changed/errors/dead/resolved/proxy_fallbacks
    health_lock = threading.Lock()  # protects route-health counters (2026-10-01)
# Parallel workers: I/O-bound fetches, 3 threads (pool set at the executor below)

    def proxy_url(u):
        return PROXY_BASE + "/?url=" + urllib.parse.quote(u, safe="")

    # Mini-via-SSH response adapter (2026-09-29): VM cannot reach the proxy
    # directly (Cloudflare 1010 IP block). The Mini fetches via the proxy
    # and returns the result over SSH multiplexing.
    class MiniResponse:
        def __init__(self, status, headers, body):
            self.status_code = status
            self.headers = headers
            self._body = body
        def iter_bytes(self, chunk_size=1 << 20):
            for i in range(0, len(self._body), chunk_size):
                yield self._body[i:i + chunk_size]

    def fetch_via_mini(url, via_proxy=True):
        """Fetch URL via Mini over SSH. Returns MiniResponse; raises
        RuntimeError carrying the real cause on any failure.

        2026-12-15 (bead home-128ef): this used to return a bare None on
        every failure -- a missing helper, an ssh refusal and a curl DNS
        error were indistinguishable, and the route sat dead from
        2026-11-16 with last_ok=null and no recorded cause. The helper is
        now the tracked ops/wave/mini_fetch.py and the cause reaches the
        route-health record (note_route last_error) via the caller.
        """
        import base64, json as js
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mini_fetch.py")
        if not os.path.exists(script):
            raise RuntimeError(f"mini_fetch.py missing beside hl_wave.py ({script})")
        cmd = [sys.executable, script, url, "--timeout", "300"]
        if via_proxy:
            cmd.append("--via-proxy")
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=420, text=True)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"mini_fetch timed out after {exc.timeout}s") from exc
        try:
            data = js.loads(result.stdout)
        except ValueError as exc:
            raise RuntimeError(f"mini_fetch rc={result.returncode} non-JSON: "
                               f"{(result.stderr or result.stdout)[:160]}") from exc
        if data.get("error") or not data.get("status"):
            raise RuntimeError(f"mini: {data.get('error') or 'no status'}")
        body = base64.b64decode(data["body_b64"]) if data.get("body_b64") else b""
        return MiniResponse(data["status"], data.get("headers") or {}, body)

    def process_one(r):
        nonlocal resolved, proxy_fallbacks
        url = r["url"]
        with state_lock:
            prev = state["urls"].get(url, {})
        if prev.get("dead"):
            with state_lock:
                resolved += 1
            return
        hdrs = dict(UA)
        if prev.get("etag"):
            hdrs["If-None-Match"] = prev["etag"]
        if prev.get("last_modified"):
            hdrs["If-Modified-Since"] = prev["last_modified"]

        def handle(resp, via):
            """Process one response exactly as before; returns True if resolved."""
            nonlocal resolved, proxy_fallbacks
            # The body is read before the lock is taken: a download inside it
            # ran the workers one at a time.
            body = hash_body(resp) if resp.status_code == 200 else None
            with state_lock:  # thread-safe state updates (2026-09-29)
                return _handle_locked(resp, via, body)

        def hash_body(resp):
            """Stream and hash a 200 body: (digest, bytes), digest None when
            the byte cap is passed mid-stream."""
            h = hashlib.sha256()
            nbytes = 0
            for chunk in resp.iter_bytes(chunk_size=1 << 20):
                nbytes += len(chunk)
                if nbytes > MAX_BYTES:
                    return None, nbytes
                h.update(chunk)
            return h.hexdigest(), nbytes

        def _handle_locked(resp, via, body):
            nonlocal resolved, proxy_fallbacks
            sc = resp.status_code
            pfx = "VIA-PROXY " if via == "proxy" else ""
            if via == "proxy":
                proxy_fallbacks += 1
            if sc == 304:
                state["urls"][url] = {**prev, "probed_at": now_iso()}
                resolved += 1
                if pfx:
                    log(f"VIA-PROXY 304 {r['ccn']}")
                return True
            if sc in (404, 410):
                state["urls"][url] = {**prev, "dead": True, "probed_at": now_iso()}
                dead.append(r["ccn"])
                resolved += 1
                if pfx:
                    log(f"VIA-PROXY dead {r['ccn']} status={sc}")
                return True
            if sc != 200:
                if dns_legs:
                    # An earlier leg proved the host does not resolve
                    # locally; this leg's HTTP status may be a proxy/edge
                    # rendering of that DNS failure (e.g. the CORS proxy's
                    # 403 for an unresolvable target), not the origin's
                    # answer. Defer the verdict: finalize_pending_dns runs
                    # the DoH cross-check outside the state lock before
                    # the class is finalized.
                    pending_dns.append({"ccn": r["ccn"], "status": sc,
                                        "via": via,
                                        "dns_legs": list(dns_legs)})
                else:
                    errors.append({"ccn": r["ccn"], "class": "http", "url": url,
                                   "detail": f"status={sc} via={via}"})
                return False
            # 200: already streamed and hashed outside the lock (hash_body).
            digest, nbytes = body
            if digest is None:
                errors.append({"ccn": r["ccn"], "class": "too_large",
                               "detail": f">{MAX_BYTES} bytes via={via}"})
                return False
            # Transactional URL state (2026-10-01): "sha256" is the CONSUMED
            # hash -- bytes of the last successfully reparsed MRF -- and it
            # advances ONLY in reparse_changed on parse success, never here.
            # "seen_sha256" records the latest observed bytes. A wave that
            # detects changes but dies before reparse/publish therefore
            # re-detects the same CCNs next wave instead of losing them
            # (wave-23 class: 11 CCNs were consumed-but-never-parsed).
            meta = {**prev,
                    "etag": resp.headers.get("etag"),
                    "last_modified": resp.headers.get("last-modified"),
                    "seen_sha256": digest, "bytes": nbytes,
                    "probed_at": now_iso()}
            if prev.get("sha256") and prev["sha256"] != digest:
                log(f"{pfx}CHANGED {r['ccn']} {url[:70]} ({prev.get('bytes', '?')} -> {nbytes} B)")
                changed.append({**r, "sha256": digest, "bytes": nbytes})
            elif not prev.get("sha256"):
                if r["ccn"] not in index_ccns:
                    # First sighting AND absent from the index: a new (or
                    # never-ingested) hospital — parse it now, don't wait.
                    log(f"{pfx}NEW-TO-INDEX {r['ccn']} {nbytes} B -> queue parse")
                    changed.append({**r, "sha256": digest, "bytes": nbytes})
                else:
                    log(f"{pfx}baseline {r['ccn']} {nbytes} B")
            state["urls"][url] = meta
            resolved += 1
            return True

        # Fetch legs, cheapest first, each gated by the auto-learned route
        # health (2026-10-01): a leg in a learned cooldown is skipped fast
        # instead of burning its full timeout on every URL. The Mini leg is a
        # genuine last resort -- bounded, read-only, never required.
        legs = [leg for leg in ("direct", "proxy", "mini")
                if health is None or route_usable(health, f"mrf_{leg}")]
        if "proxy" in legs and not CORS_PROXY_KEY:
            legs.remove("proxy")
        if not legs:
            with state_lock:
                errors.append({"ccn": r["ccn"], "class": "transport",
                               "detail": "all fetch legs in learned cooldown"})
            return

        detail_parts = []
        dns_legs = []  # legs that failed on DNS resolution (2026-11-01)
        pending_dns = []  # deferred dns verdict from handle() (2026-11-01)

        def finalize_pending_dns():
            """Finalize a deferred dns verdict with the DoH cross-check.

            Runs outside the state lock (network I/O). doh=alive
            reclassifies to "http": the name resolves publicly, so the
            HTTP status this leg returned is a genuine HTTP-layer answer
            and the local DNS failure was a resolver/egress artifact --
            the row must not be parked as dns-dead.
            """
            if not pending_dns:
                return
            p = pending_dns.pop()
            v = _doh_check(urllib.parse.urlparse(url).hostname)
            detail = (f"status={p['status']} via={p['via']} "
                      f"dns-fail={'+'.join(p['dns_legs'])} doh={v}")
            cls = "http" if v == "alive" else "dns"
            with state_lock:
                errors.append({"ccn": p["ccn"], "class": cls, "url": url,
                               "detail": detail})

        def handle2(resp, via):
            handle(resp, via)
            finalize_pending_dns()

        for leg in legs:
            try:
                if leg == "direct":
                    with client.stream("GET", url, headers=hdrs) as resp:
                        handle2(resp, "direct")
                elif leg == "proxy":
                    phdrs = dict(hdrs)
                    phdrs["x-cors-key"] = CORS_PROXY_KEY
                    log(f"VIA-PROXY retry {r['ccn']}")
                    with client.stream("GET", proxy_url(url), headers=phdrs) as resp:
                        handle2(resp, "proxy")
                else:
                    log(f"VIA-MINI retry {r['ccn']}")
                    mini_resp = fetch_via_mini(url, via_proxy=True)
                    if mini_resp is None:
                        raise RuntimeError("mini fetch returned None")
                    handle2(mini_resp, "mini-proxy")
                    with state_lock:
                        proxy_fallbacks += 1
                # A leg that produced ANY response (even an HTTP error status
                # recorded by handle()) is alive: HTTP errors never retry.
                if health is not None:
                    with health_lock:
                        note_route(health, f"mrf_{leg}", True)
                return
            except (httpx.TransportError, httpx.TimeoutException) as e:
                if _is_dns_error(e):
                    dns_legs.append(leg)
                    detail_parts.append(f"{leg}:dns:{type(e).__name__}")
                else:
                    detail_parts.append(f"{leg}:{type(e).__name__}")
                if health is not None:
                    with health_lock:
                        note_route(health, f"mrf_{leg}", False, type(e).__name__)
            except Exception as e:
                if _is_dns_error(e):
                    dns_legs.append(leg)
                    detail_parts.append(f"{leg}:dns:{type(e).__name__}")
                else:
                    detail_parts.append(f"{leg}:{type(e).__name__}")
                if health is not None:
                    with health_lock:
                        note_route(health, f"mrf_{leg}", False,
                                   _scrub(str(e))[:80])
        # DNS verdict (2026-11-01): if every httpx leg that failed did
        # so on name resolution, the row's class is dns, not transport.
        # The Mini leg's opaque failure (fetch returned None) carries
        # no resolution signal and cannot veto a DNS verdict.
        httpx_failed = [p.split(":", 1)[0] for p in detail_parts
                        if not p.startswith("mini:")]
        cls = "dns" if dns_legs and all(
            leg in dns_legs for leg in httpx_failed) else "transport"
        detail = " ".join(detail_parts)
        if cls == "dns":
            # DoH cross-check (2026-11-01): never finalize a host as
            # dns-dead on local resolver evidence alone. Public proof
            # the name resolves (doh=alive) demotes the row to transport
            # (retry class); a confirmed public NXDOMAIN keeps dns.
            v = _doh_check(urllib.parse.urlparse(url).hostname)
            detail = f"{detail} doh={v}"
            if v == "alive":
                cls = "transport"
        with state_lock:
            errors.append({"ccn": r["ccn"], "class": cls,
                           "detail": detail[:160]})

# PARALLEL EXECUTION: 3 workers for I/O-bound fetches (see executor below)
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(process_one, wave))
    # Downloads finish in any order; reparse takes the first --max-reparse, so
    # keep them in wave order.
    order = {r["ccn"]: i for i, r in enumerate(wave)}
    changed.sort(key=lambda c: order[c["ccn"]])

    if proxy_fallbacks:
        log(f"proxy fallbacks served: {proxy_fallbacks}")
    return changed, errors, resolved, dead

# ---------------------------------------------------------------- reparse + slim

def slim_preview(ccn, env):
    """Slim one row, restoring both outputs on failure without a RAM backup."""
    price_path = ROOT / "public/data/prices" / f"{ccn}.json"
    with tempfile.TemporaryDirectory(prefix="hl-slim-") as directory:
        backup = Path(directory)
        shutil.copyfile(INDEX_PATH, backup / "index.json")
        had_price = price_path.exists()
        if had_price:
            shutil.copyfile(price_path, backup / "price.json")
        accepted = False
        try:
            try:
                result = subprocess.run([VENV_PY, "scripts/slim_parsed.py"],
                                        cwd=str(ROOT), env=env,
                                        capture_output=True, text=True, timeout=1800)
            except subprocess.TimeoutExpired:
                return "slim timeout"
            if result.returncode != 0:
                return result.stderr.strip()[-120:]
            if not price_path.exists() or price_path.stat().st_size == 0:
                return f"{price_path.name} missing/empty after slim"
            try:
                items = json.loads(price_path.read_text()).get("items")
            except (OSError, ValueError, AttributeError):
                items = None
            accepted = isinstance(items, list) and bool(items)
            if not accepted:
                return "no priceable preview items after slim"
            return None
        finally:
            if not accepted:
                shutil.copyfile(backup / "index.json", INDEX_PATH)
                if had_price:
                    shutil.copyfile(backup / "price.json", price_path)
                else:
                    price_path.unlink(missing_ok=True)


def reparse_changed(changed, max_reparse, errors, state):
    """Parse + targeted-slim each changed MRF. Returns (updated_ccns, deferred).

    On a successful parse the URL's CONSUMED sha256 advances to the parsed
    bytes (transactional URL state, 2026-10-01). A failed parse leaves the
    consumed hash untouched, so the CCN is re-detected next wave."""
    updated, deferred = [], list(changed[max_reparse:])
    if deferred:
        log(f"{len(deferred)} changed MRFs deferred to next wave (bound={max_reparse})")
    for ch in changed[:max_reparse]:
        ccn, name, url = ch["ccn"], ch["name"], ch["url"]
        log(f"reparse {ccn} ...")
        try:
            p1 = subprocess.run([VENV_PY, "scripts/mrf_parse.py", "--ccn", ccn,
                                 "--name", name, "--url", url],
                                cwd=str(ROOT), capture_output=True, text=True, timeout=1800)
        except subprocess.TimeoutExpired:
            errors.append({"ccn": ccn, "class": "parse", "detail": "parse timeout"})
            continue
        if p1.returncode != 0:
            errors.append({"ccn": ccn, "class": "parse",
                           "detail": (p1.stderr or p1.stdout).strip()[-120:]})
            continue
        env2 = dict(os.environ)
        env2["CCNS"] = ccn
        env2["SLIM_MERGE_INDEX"] = "1"  # merge into existing index; never truncate
        # A rejected slim must not corrupt an already-pending preview. Keep
        # rollback bytes on disk and decoded items scoped to this one call.
        slim_error = slim_preview(ccn, env2)
        if slim_error is not None:
            errors.append({"ccn": ccn, "class": "slim", "detail": slim_error})
            log(f"reparse {ccn}: slim rejected; restored pre-slim outputs")
            continue
        updated.append(ccn)
        # Consume: these MRF bytes are now reflected in the local price file.
        url = ch.get("url")
        if url and isinstance(state.get("urls", {}).get(url), dict):
            state["urls"][url]["sha256"] = (
                ch.get("sha256") or state["urls"][url].get("seen_sha256"))
        log(f"reparse {ccn} OK")
    return updated, deferred


def verify_index_complete(pre_count, pre_ccns, updated_ccns, pre_map=None):
    """Concurrency-aware index verification (set membership, not raw counts).

    The pre-2026-10-28 guard demanded count == pre_count + new updates
    exactly. That false-failed wave 48 (2026-10-28): the wave's own update
    was correct, but a campaign publish landed mid-wave and grew the index
    4358 -> 4383, so the count compare read a healthy concurrent publish as
    a regression and the wave failed closed on nothing. Count equality is
    the wrong invariant when two publishers share one index.

    Rules instead (still fail closed on any REAL regression):
      a) every CCN this wave updated is present, priced (n > 0);
      b) no pre-wave CCN is lost: every pre-wave entry is still present,
         and every entry that was priced (n > 0) before the wave is still
         priced -- a disappearance or a priced->zero flip is a regression;
      c) extra CCNs beyond this wave's updates (concurrent campaign
         growth) are ACCEPTED and logged as a concurrency note.
    `pre_map` is the pre-wave CCN -> n map (load_index_map); when omitted,
    rule (b) degrades to membership-only. Returns (ok, count) as before.
    """
    ccns, count = load_index_ccns()
    post_map = load_index_map() if pre_map is not None else {}
    # (a) the wave's own updates must be in the index, priced
    missing_updated = [c for c in updated_ccns if c not in ccns]
    zeroed_updated = []
    if pre_map is not None:
        zeroed_updated = [c for c in updated_ccns
                          if c in ccns and not (post_map.get(c) or 0) > 0]
    # (b) nothing that was live before the wave may be lost or zeroed
    lost = sorted(pre_ccns - ccns)
    zeroed = []
    if pre_map is not None:
        zeroed = sorted(c for c in pre_ccns
                        if (pre_map.get(c) or 0) > 0 and c in ccns
                        and not (post_map.get(c) or 0) > 0)
    ok = not missing_updated and not zeroed_updated and not lost and not zeroed
    if not ok:
        log(f"INDEX REGRESSION: pre={pre_count} now={count} "
            f"missing_updated={missing_updated} "
            f"zeroed_updated={zeroed_updated} "
            f"lost={lost[:10]} zeroed={zeroed[:10]}")
        return False, count
    # (c) concurrent growth beyond this wave's updates is fine -- note it
    extra = sorted(ccns - pre_ccns - set(updated_ccns))
    if extra:
        log(f"CONCURRENCY NOTE: index grew by {len(extra)} CCN(s) beyond "
            f"this wave's updates (concurrent campaign publish): {extra[:10]}")
    return True, count


# ---------------------------------------------------------------- pricing-tier validation

def validate_pricing(out, updated_ccns, pre_count, pre_ccns):
    """Beyond the counts tier: every new price file + the index must be sound.

    Checks (all must pass):
      - out/prices/index.json parses, has >= pre_count hospitals (never fewer),
        and contains an entry for every updated CCN.
      - each out/prices/<ccn>.json parses, has items (non-empty list), every
        sampled item carries code+type, and its item count matches the index
        entry's n for that CCN.
    Returns (ok, message).
    """
    try:
        idx = json.loads((out / "prices/index.json").read_text())
        hospitals = idx.get("hospitals")
        if not isinstance(hospitals, list) or len(hospitals) < pre_count:
            return False, f"index hospitals={len(hospitals) if isinstance(hospitals, list) else '?'} < pre-wave {pre_count}"
        by_ccn = {h.get("ccn"): h for h in hospitals if h.get("ccn")}
        for ccn in updated_ccns:
            if ccn not in by_ccn:
                return False, f"index missing updated CCN {ccn}"
    except (OSError, json.JSONDecodeError) as e:
        return False, f"index unreadable: {e}"

    for ccn in updated_ccns:
        p = out / "prices" / f"{ccn}.json"
        try:
            data = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError) as e:
            return False, f"{ccn}.json unreadable: {e}"
        items = data.get("items")
        if not isinstance(items, list) or not items:
            return False, f"{ccn}.json has no items"
        for it in items[:50]:
            if not it.get("code") or not it.get("type"):
                return False, f"{ccn}.json item missing code/type"
        entry_n = (by_ccn[ccn] or {}).get("n")
        if entry_n is not None and entry_n != len(items):
            return False, (f"{ccn}: index n={entry_n} != price-file items={len(items)}")
    return True, f"pricing OK: {len(updated_ccns)} CCNs, index {len(hospitals)} hospitals"


# ---------------------------------------------------------------- publish

def load_r2_env():
    envf = {}
    for line in Path.home().joinpath("hospital-ledger.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, val = line.partition("=")
            envf[k.strip()] = val.strip()
    return envf


def r2_get_sha256(key, penv):
    # Caller timeout must EXCEED r2_put.py get_sha256's 600-second read
    # timeout: a shorter cap kills the callee mid-resume
    # on a stalled proxy (2026-10-23: a 2MB GET reached ~87% in 300s and
    # was SIGKILLed by the caller's own timeout, not by any network fault).
    try:
        p = subprocess.run([VENV_PY, "scripts/r2_put.py", "--get-sha256", key],
                           cwd=str(ROOT), env=penv, capture_output=True, text=True, timeout=660)
    except subprocess.TimeoutExpired as error:
        # A slow read is not a hash mismatch. Preserve the existing independent
        # CDN verification leg; its bytes still have to match the caller's hash.
        log(f"byte-verify {key}: S3 hash read timed out after {error.timeout}s; trying CDN")
        p = None
    if p is not None and p.returncode == 0 and p.stdout.strip():
        return p.stdout.strip()
    # S3 read path flapping (2026-10-01): verify against the CDN-served copy.
    # Fail-closed: a stale CDN copy yields a mismatch, never a false match.
    tmp = f"/tmp/hl-verify-{key.replace('/', '_')}"
    if _cdn_get(key, tmp):
        digest = hashlib.sha256(Path(tmp).read_bytes()).hexdigest()
        try:
            os.unlink(tmp)
        except OSError:
            pass
        log(f"byte-verify {key} via CDN fallback")
        return digest
    return None


def r2_get_file_fallback(key, dest, renv, health=None):
    """GET key -> dest. VM-ONLY (2026-10-01): r2_put.py now self-heals
    truncated VM-egress bodies via ranged requests, so the Mini leg that
    2026-09-29 added is gone. The route-health gate fails fast during a
    learned cooldown instead of burning 300s per key on a dead route.
    Returns (ok: bool, via: str)."""
    dest = str(dest)
    s3_note = ""
    if health is not None and not route_usable(health, "r2_get"):
        left = route_cooldown_left(health, "r2_get")
        s3_note = f"s3-cooldown-{left / 60:.0f}m"
    else:
        try:
            p = subprocess.run([VENV_PY, "scripts/r2_put.py", "--get-file", key, dest],
                               cwd=str(ROOT), env=renv, capture_output=True, text=True,
                               timeout=660)  # > r2_put get_file's internal 600s resume budget (2026-10-23)
        except subprocess.TimeoutExpired:
            if health is not None:
                note_route(health, "r2_get", False, "get-file timeout")
            s3_note = "s3-timeout"
        else:
            ok = p.returncode == 0
            if health is not None:
                note_route(health, "r2_get", ok,
                           p.stderr.strip()[-120:] if not ok else "")
            if ok:
                return True, "vm-direct"
            s3_note = f"s3-failed({p.stderr.strip()[-60:]})"
        log(f"R2 GET {key} via VM failed ({s3_note})")
    # CDN fallback carries its own health key: an S3 cooldown must not block it.
    if health is not None and not route_usable(health, "cdn_get"):
        left = route_cooldown_left(health, "cdn_get")
        return False, f"{s3_note};cdn-cooldown-{left / 60:.0f}m"
    if _cdn_get(key, dest):
        if health is not None:
            note_route(health, "cdn_get", True, "")
        log(f"R2 GET {key} via CDN fallback OK")
        return True, "cdn"
    if health is not None:
        note_route(health, "cdn_get", False, "cdn get failed")
    return False, f"{s3_note};cdn-failed"


CDN_BASE = "https://hospitalledger.com/data"  # R2 key k served at /data/k


def _cdn_get(key, dest):
    """Read-only fallback: fetch R2 `key` via the site's public CDN.

    2026-10-01: the runtime egress proxy flaps hard on
    *.r2.cloudflarestorage.com (large transfers stall even though small
    ones pass), while the same proxy pulls 1.5 MB from hospitalledger.com
    in ~4s. The CDN serves the exact R2 object bytes; a cache-buster query
    forces a fresh origin read. Never used for writes. A stale CDN copy
    can only cause a fail-closed mismatch downstream, never a false OK.
    Returns True on success."""
    url = f"{CDN_BASE}/{key}?cb={int(time.time())}"
    tmp = f"{dest}.cdnpart"
    try:
        # curl, not urllib: through this proxy curl completes multi-MB
        # transfers that stall under urllib (observed 2026-10-01).
        pr = subprocess.run(
            ["curl", "-sS", "-m", "300", "-o", tmp, "-w", "%{http_code}",
             "-A", "hl-wave/1.0", url],
            capture_output=True, text=True, timeout=320)
        code = pr.stdout.strip()[-3:]
        if pr.returncode == 0 and code == "200" and os.path.getsize(tmp) > 0:
            os.replace(tmp, dest)
            return True
        log(f"CDN GET {key} failed (curl rc={pr.returncode} http={code} "
            f"err={pr.stderr.strip()[-80:]})")
    except Exception as e:  # noqa: BLE001 - transport fallback, log and move on
        log(f"CDN GET {key} failed ({type(e).__name__})")
    try:
        os.unlink(tmp)
    except OSError:
        pass
    return False


def _s3_get_to(key, tmp, renv):
    """One-shot direct S3 GET of `key` to `tmp` (no fallback legs, no route-
    health bookkeeping -- a bounded diagnostic read). True on success."""
    try:
        p = subprocess.run([VENV_PY, "scripts/r2_put.py", "--get-file", key, str(tmp)],
                           cwd=str(ROOT), env=renv, capture_output=True, text=True,
                           timeout=660)  # > r2_put get_file's internal 600s resume budget (2026-10-23)
        return p.returncode == 0 and Path(tmp).exists() and Path(tmp).stat().st_size > 0
    except Exception:  # noqa: BLE001 - diagnostic leg, any failure = no confirm
        return False


def _base_sanity(key, dest):
    """Cheap structural sanity for a synced build base. Returns (ok, detail).

    For prices/index.json this is the same floor the wave's corrupt-base
    guard uses elsewhere: valid JSON with >= 3000 hospitals. It cannot prove
    freshness -- that is the dual-leg check's job -- it only proves the base
    is a structurally real index, not a placeholder or an error body."""
    try:
        data = Path(dest).read_bytes()
    except OSError as e:
        return False, f"base unreadable: {e}"
    if not data:
        return False, "base is empty"
    if key == "prices/index.json":
        try:
            idx = json.loads(data)
            n = len(idx.get("hospitals") or [])
        except ValueError:
            return False, "base index is not valid JSON"
        if n < 3000:
            return False, f"base index has only {n} hospitals (<3000 floor)"
        return True, f"{n} hospitals"
    return True, f"{len(data)}B"


def verify_synced_base(key, dest, via=None, renv=None):
    """Verify a just-synced build base against the live manifest's artifact
    record for `key` (size + sha256). Returns (ok, detail).

    2026-10-13 structural fix: wave 35's S3 sync failed, the CDN fallback
    served the STALE site-bundled index (3,810 hospitals, committed Sept 27)
    instead of the canonical R2 object (3,823), and only the downstream
    count gate kept the regressed build from publishing. A build base is
    now verified at sync time against /api/manifest's own artifact record
    -- the same record live-verify trusts after publish. Fail-closed: an
    unreachable manifest, a missing artifact record, or any size/sha
    mismatch is NOT ok, and the caller parks (transport class) instead of
    building on an unverified base.

    2026-10-23 manifest-stale auto-heal (Barklee: auto learn / auto fix,
    never a long backoff): a mismatch has TWO possible causes and the old
    code could not tell them apart, so it deadlocked for 5 days. (a) The
    synced base is stale/corrupt (wave 35) -- block. (b) The R2 object
    ADVANCED past the manifest: the 2026-10-18 weekly counts publish PUT a
    new 3,842-hospital index + hospitals.json, then the egress proxy killed
    the meta/summary.json PUT before the manifest (uploaded last) landed,
    leaving the Oct-15 manifest describing an index R2 no longer holds.
    Discriminator for (b): fetch the same key through the OTHER independent
    leg (S3 direct if the sync came via CDN, CDN if it came via S3). If
    both legs return byte-identical content AND the base passes structural
    sanity, the base IS the canonical R2 object and the manifest record is
    the stale artifact -- proceed; this run's publish regenerates the
    manifest LAST and restores R2 consistency, and the downstream counts +
    pricing validation and post-publish live-verify gates still apply in
    full. If the legs disagree or cannot both be read, fail closed exactly
    as before."""
    try:
        text, _via = _fetch_live_manifest_text(
            f"https://hospitalledger.com/api/manifest?cb={int(time.time())}")
    except Exception as e:  # noqa: BLE001 - fail closed on any fetch error
        return False, f"live manifest fetch raised {type(e).__name__}"
    if not text:
        return False, "live manifest unreachable on all fetch legs"
    try:
        man = json.loads(text)
    except ValueError:
        return False, "live manifest is not valid JSON"
    rec = (man.get("artifacts") or {}).get(key)
    if not rec or not rec.get("sha256"):
        return False, f"live manifest has no artifact record for {key}"
    try:
        data = Path(dest).read_bytes()
    except OSError as e:
        return False, f"synced base unreadable: {e}"
    sha = hashlib.sha256(data).hexdigest()
    if len(data) == rec.get("bytes") and sha == rec.get("sha256"):
        return True, (f"{key} base verified vs live manifest "
                      f"({len(data)}B, sha {sha[:12]}...)")
    mismatch = (f"{key} base mismatch: synced {len(data)}B "
                f"sha={sha[:12]}..., manifest records "
                f"{rec.get('bytes')}B sha={str(rec.get('sha256'))[:12]}...")
    # --- manifest-stale discriminator: is the synced base the canonical
    # R2 object, confirmed byte-identical through a second independent leg?
    sane, sane_detail = _base_sanity(key, dest)
    if not sane:
        return False, f"{mismatch}; base also fails sanity ({sane_detail})"
    if renv is None:
        return False, mismatch
    tmp = Path(f"{dest}.altleg")
    try:
        if via == "vm-direct":
            alt_ok, alt_leg = _cdn_get(key, str(tmp)), "cdn"
        else:
            alt_ok, alt_leg = _s3_get_to(key, tmp, renv), "vm-direct"
        if alt_ok:
            alt_sha = hashlib.sha256(tmp.read_bytes()).hexdigest()
            if alt_sha == sha:
                log(f"base verify: MANIFEST-STALE auto-heal for {key}: base "
                    f"confirmed byte-identical via {via} + {alt_leg} legs "
                    f"and sane ({sane_detail}); the live manifest's record "
                    f"is stale -- proceeding on the canonical R2 object; "
                    f"this publish regenerates the manifest last")
                return True, (f"{key} base accepted via manifest-stale "
                              f"auto-heal (dual-leg byte-identical, "
                              f"{sane_detail}); manifest record was "
                              f"{rec.get('bytes')}B sha={str(rec.get('sha256'))[:12]}...")
        return False, mismatch
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


LOCK_KEY = "_pipeline/publish.lock"
LOCK_TTL = 900               # lock document ttl, seconds
LOCK_HEARTBEAT = 300         # heartbeat refresh interval while publishing


class PublishLock:
    """Mutual exclusion for the live R2 keyspace around publish().

    Acquire = conditional PUT with If-None-Match: * (fails if a lock exists)
    containing {"owner","ts","ttl"}. A background heartbeat thread refreshes
    the lock every LOCK_HEARTBEAT seconds while publishing; release = DELETE
    on completion or failure (finally). A stale lock (ts+ttl in the past) may
    be broken by the acquirer with a logged warning (handled inside r2_put).

    No two publishers (daily wave, weekly refresh, rebuild waves) may hold
    the lock at once; a failed acquire fails the publish closed.
    """

    def __init__(self, penv, owner=None, ttl=LOCK_TTL,
                 heartbeat_interval=LOCK_HEARTBEAT, lock_key=LOCK_KEY):
        self.penv = penv
        self.owner = owner or f"hl_wave:{socket.gethostname()}:{os.getpid()}"
        self.ttl = ttl
        self.release_retry_delay = 5  # seconds between lock-release retries
        self.heartbeat_interval = heartbeat_interval
        self.lock_key = lock_key
        self.acquired = False
        self._stop = threading.Event()
        self._thread = None

    def _r2(self, *args):
        return subprocess.run(
            [VENV_PY, "scripts/r2_put.py", *args,
             "--ttl", str(self.ttl), "--lock-key", self.lock_key],
            cwd=str(ROOT), env=self.penv,
            capture_output=True, text=True, timeout=120)

    def acquire(self):
        # VM-ONLY (2026-10-01): no Mini fallback. A failed acquire is either a
        # live lock (another publisher) or dead R2 transport; the caller
        # retries with backoff and then parks the CCNs for the retry loop.
        # 2026-10-13: the egress proxy also cuts the small lock ops
        # (RemoteDisconnected while reading the response), and a cut
        # response is ambiguous -- the conditional PUT may have landed.
        # Retry transport-looking failures a few times, and if R2 reports
        # the lock held by THIS owner, an earlier attempt of ours landed
        # it: adopt the lock instead of failing as "held by another".
        delays = (5, 15)
        for attempt in range(3):
            r = self._r2("--lock-acquire", self.owner)
            if r.returncode == 0:
                self.acquired = True
                break
            out = (r.stdout + r.stderr).strip()
            # Parse the HOLDER: r2_put ownership errors name both parties
            # ("lock held by <holder>", "... not <requester>"), so a plain
            # substring check for our owner false-matches the requester
            # mention -- that false-adopted a foreign zombie lock live on
            # 2026-10-14T01:03Z. Only the holder capture counts.
            m = re.search(r"lock held by (\S+)", out)
            holder = m.group(1).rstrip(".,") if m else None
            if holder is not None and holder == self.owner:
                log(f"publish lock adopted (own earlier acquire landed): "
                    f"{self.lock_key} owner={self.owner}")
                self.acquired = True
                break
            if "lock held" in out:
                log(f"publish lock NOT acquired via VM: {out[-160:]}")
                return False
            log(f"publish lock acquire transport failure (attempt "
                f"{attempt + 1}/3): {out[-160:]}")
            if attempt < 2:
                time.sleep(delays[attempt])
        if not self.acquired:
            return False
        self._thread = threading.Thread(target=self._heartbeat, daemon=True,
                                        name="publish-lock-heartbeat")
        self._thread.start()
        log(f"publish lock acquired: {self.lock_key} owner={self.owner}")
        return True

    def _heartbeat(self):
        while not self._stop.wait(self.heartbeat_interval):
            r = self._r2("--lock-refresh", self.owner)
            if r.returncode != 0:
                log(f"WARNING: publish-lock heartbeat failed: "
                    f"{(r.stdout + r.stderr).strip()[-160:]}")

    def release(self):
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=30)
            self._thread = None
        if self.acquired:
            self.acquired = False
            # 2026-10-13: retry the release. One cut DELETE (RemoteDisconnected
            # through the egress proxy, wave of 2026-10-14T00:26Z) left a
            # zombie lock that stalled the publish for the full 900s TTL.
            # The release is owner-matched and idempotent inside r2_put,
            # so retrying is safe.
            for attempt in range(3):
                r = self._r2("--lock-release", self.owner)
                if r.returncode == 0:
                    log(f"publish lock released: {self.lock_key}")
                    return
                log(f"WARNING: publish-lock release failed (attempt "
                    f"{attempt + 1}/3): {(r.stdout + r.stderr).strip()[-160:]}")
                if attempt < 2:
                    time.sleep(self.release_retry_delay)

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("publish lock held by another publisher")
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# ---------------------------------------------------------------------------
# Adjudicated-holds gate (2026-11-15, wave-62 incident closure).
#
# Wave 62 (2026-11-12) published CCN 31001F -- a Gate-6 federal closure
# REJECTed in batch b82 and listed in the shared holds file -- because
# this lane never consulted the file. publish_mini enforces the same
# file at its Gate 1; the fleet skill's Gate 3 binds EVERY publishing
# lane. This is the mechanical half of that binding for the wave lane:
#
#   * The ONE source of truth is adjudicated_holds.txt (canonical VM
#     copy ~/workspace/hl-fleet/, byte-identical Mini copy ~/hl-fleet/).
#     No copy of the list lives in this file -- a copied list is a stale
#     list by construction.
#   * run_publish_phase drops held CCNs from the publish set and
#     reports them (they are also stripped from the pending manifest so
#     the retry loop does not re-offer them forever).
#   * publish() itself refuses, fail-closed, if a held CCN reaches it
#     by any other path, and refuses everything when the holds file is
#     unreadable -- an unreadable adjudication is a stop, not a pass.
# ---------------------------------------------------------------------------
def _holds_candidates():
    env = os.environ.get("HL_WAVE_HOLDS_FILE")
    cands = [env] if env else []
    home = Path.home()
    cands += [str(home / "workspace" / "hl-fleet" / "adjudicated_holds.txt"),
              str(home / "hl-fleet" / "adjudicated_holds.txt")]
    return cands


def load_adjudicated_holds(path=None):
    """The adjudicated hold set, or None when no holds file is readable.

    Format mirrors publish_mini.load_holds: one CCN per line, first
    token wins, '#' comments and blank lines ignored.
    """
    for cand in ([path] if path else _holds_candidates()):
        if not cand:
            continue
        try:
            holds = set()
            with open(cand) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        holds.add(line.split()[0])
            return holds
        except OSError:
            continue
    return None


def split_held(ccns, holds):
    """(kept, held) partition of `ccns` against the adjudicated set."""
    held = [c for c in ccns if c in holds]
    kept = [c for c in ccns if c not in holds]
    return kept, held


def publish(out, updated_ccns, penv, lock_owner=None, lock_ttl=LOCK_TTL,
            lock_heartbeat_interval=LOCK_HEARTBEAT, lock_key=LOCK_KEY):
    """Upload per-CCN price files + index + meta (manifest LAST). Byte-verify each.

    The whole upload runs under _pipeline/publish.lock: acquire (conditional
    PUT), heartbeat while publishing, release (DELETE) on completion/failure.
    Returns (ok, message); published_ccns semantics: on ok=True the CCNs are
    exactly those byte-verified in R2 — no more, no fewer.
    """
    # Adjudicated-holds backstop (2026-11-15): run_publish_phase filters
    # held CCNs before assembly; if one reaches publish() by any other
    # path, refuse the whole publish rather than upload it. Fail closed
    # on an unreadable holds file.
    _holds = load_adjudicated_holds()
    if _holds is None:
        return False, ("adjudicated holds file unreadable "
                       "(HL_WAVE_HOLDS_FILE / ~/workspace/hl-fleet / "
                       "~/hl-fleet) — failing closed, nothing published")
    _held = [c for c in updated_ccns if c in _holds]
    if _held:
        return False, (f"refusing to publish adjudicated holds: {_held} "
                       f"(adjudicated_holds.txt — wave-11d Gate 1 / fleet "
                       f"Gate 3)")
    lock = PublishLock(penv, owner=lock_owner, ttl=lock_ttl,
                       heartbeat_interval=lock_heartbeat_interval, lock_key=lock_key)
    try:
        if not lock.acquire():
            return False, "publish lock held by another publisher"
        return _publish_locked(out, updated_ccns, penv)
    finally:
        lock.release()


def _publish_locked(out, updated_ccns, penv):
    keys = [f"prices/{ccn}.json" for ccn in updated_ccns]
    # hl_r2_guard judges each PUT against live: hospitals must land before summary.
    keys += ["prices/index.json", "meta/hospitals.json", "meta/summary.json",
             "meta/manifest.json"]
    # 2026-10-13: upload ONE key per r2_put invocation, retrying each key.
    # The old single invocation uploaded all 12 keys in one process; the
    # egress proxy kept cutting a connection mid-run (RemoteDisconnected),
    # which discarded every key's progress and burned the wave's publish
    # attempts inside one flap window. PUTs are idempotent (same bytes),
    # so per-key retry is safe; order is preserved (manifest LAST).
    # hl_r2_guard batch check: judge the whole batch before the first PUT.
    batch = [x for k in keys for x in (str(out / k), k)]
    last_err = ""
    for attempt in range(3):
        try:
            r = subprocess.run([VENV_PY, "scripts/r2_put.py", "--guard-check", *batch],
                               cwd=str(ROOT), env=penv, capture_output=True,
                               text=True, timeout=1800)
        except subprocess.TimeoutExpired as e:
            last_err = f"guard check timed out after {e.timeout}s"
            continue
        if r.returncode == 0:
            break
        last_err = (r.stdout.strip() or r.stderr)[-600:]  # REFUSED lines are on stdout
        log(f"guard check failed (attempt {attempt + 1}/3): {last_err[-300:]}")
        if attempt < 2:
            time.sleep(20)
    else:
        return False, f"guard check refused the batch, nothing uploaded: {last_err}"
    for k in keys:
        local = out / k
        last_err = ""
        for attempt in range(3):
            try:
                r = subprocess.run([VENV_PY, "scripts/r2_put.py", str(local), k],
                                   cwd=str(ROOT), env=penv, capture_output=True,
                                   text=True, timeout=600)
            except subprocess.TimeoutExpired as e:
                # 2026-11-03 (wave-36 audit): a hung PUT is a transport
                # failure, not a crash. Before this catch, TimeoutExpired
                # escaped _publish_locked -- publish()'s finally released
                # the lock, but the exception then escaped run_publish_phase
                # entirely, so the bookkeeping never completed (pending not
                # re-parked, next_retry_at left stale). A timeout now counts
                # as a failed attempt, exactly like a nonzero exit, so the
                # caller parks through the normal path.
                r = None
                last_err = f"r2_put upload timed out after {e.timeout}s"
            if r is not None and r.returncode == 0:
                break
            if r is not None:
                last_err = (r.stdout + r.stderr)[-300:]
            log(f"publish upload {k} failed (attempt {attempt + 1}/3): "
                f"{last_err[-120:]}")
            if attempt < 2:
                time.sleep(20)
        else:
            # VM-ONLY (2026-10-01): no Mini fallback. The caller
            # (_publish_with_retry) retries with backoff; persistent failure
            # parks the CCNs in the pending manifest for the retry loop.
            return False, f"VM publish failed on {k}: {last_err}"
    for k in keys:
        want = hashlib.sha256((out / k).read_bytes()).hexdigest()
        got = r2_get_sha256(k, penv)
        if got != want:
            return False, f"byte-verify mismatch on {k}"
        log(f"verified {k}")
    return True, f"{len(keys)} keys uploaded + verified"


def _publish_with_retry(out, publish_ccns, penv, health, attempts=3):
    """Up to `attempts` VM publish runs with exponential backoff.

    The route-health gate fails fast during a learned cooldown instead of
    burning 30 minutes on a dead route. Returns (ok, msg)."""
    last = ""
    for i in range(attempts):
        if not route_usable(health, "r2_put"):
            left = route_cooldown_left(health, "r2_put")
            last = f"r2_put in learned cooldown ({left / 60:.0f}m left)"
            log(f"publish attempt {i + 1}: {last} -- parking for retry")
            break
        ok, msg = publish(out, publish_ccns, penv)
        # 2026-10-13: lock contention is not route health. A zombie lock
        # left by a cut release (or a live foreign publisher) says nothing
        # about the R2 data path; counting it as an r2_put failure earned
        # a bogus 30m cooldown that delayed a healthy retry by an hour.
        if not (not ok and msg.startswith("publish lock held")):
            note_route(health, "r2_put", ok, msg[-120:] if not ok else "")
        log(f"publish attempt {i + 1}/{attempts}: {msg}")
        if ok:
            return True, msg
        last = msg
        if i < attempts - 1:
            wait = 30 * (2 ** i)
            log(f"publish failed; retrying in {wait}s")
            time.sleep(wait)
    return False, last or "no publish attempt made"


def drop_held(ccns, context):
    """Partition out adjudicated holds, loudly. Returns the kept CCNs.

    2026-11-15 (wave-65 incident): the publish-phase holds filter drops
    held CCNs from the publish set, but exception paths parked the
    wave's UNFILTERED updated set into the pending manifest -- wave 65
    parked held federal closures 33016F/33019F after a lock-release
    timeout that followed a successful publish of the filtered set.
    Held CCNs must never enter the retry manifest at all: every park
    path funnels through here. When the holds file is unreadable the
    set passes through unchanged (parking is not publishing; the
    publish-side guards fail closed) with a loud warning.
    """
    holds = load_adjudicated_holds()
    if holds is None:
        log(f"WARNING: adjudicated holds file unreadable while parking "
            f"({context}) — set passes unfiltered; publish-side guards "
            f"still fail closed")
        return list(ccns)
    kept, held = split_held(list(ccns), holds)
    if held:
        log(f"ADJUDICATED HOLDS: dropping {len(held)} held CCN(s) at "
            f"park time ({context}): {held} "
            f"(adjudicated_holds.txt — never parked for publish retry)")
    return kept


def park_for_retry(publish_ccns, wave_no, reason, detail, attempts):
    """Park CCNs in the pending manifest with bounded backoff.

    `attempts` is the count of failed publish attempts so far; the next retry
    is due in min(RETRY_BASE_SECS * 2**attempts, RETRY_MAX_DELAY_SECS) --
    capped at one retry-cron tick (2026-10-23: no long backoffs; fix and
    retry immediately). Atomic write (tmp + replace)."""
    publish_ccns = drop_held(publish_ccns, f"park_for_retry:{reason}")
    if not publish_ccns:
        clear_pending()
        log(f"park_for_retry: nothing parkable after holds filter "
            f"({reason}); pending manifest cleared")
        return
    delay = min(RETRY_BASE_SECS * (2 ** max(0, attempts)), RETRY_MAX_DELAY_SECS)
    # 2026-12-11: keep the episode's first park time across re-parks (ts is
    # overwritten on every park, which hid how long a backlog had been stuck)
    # and carry the per-episode stall marker so PUBLISH-STALLED fires once.
    _prev = load_pending() or {}
    _first = _prev.get("first_parked_at") or _prev.get("ts") or now_iso()
    _extra = {k: _prev[k] for k in ("stall_recorded_at",) if k in _prev}
    save_pending({
        **_extra, "first_parked_at": _first,
        "ts": now_iso(), "wave": wave_no,
        "publish_ccns": list(dict.fromkeys(publish_ccns)),
        "attempts": attempts, "next_retry_at": _now_ts() + delay,
        "reason": reason, "detail": (detail or "")[:300],
    })
    log(f"parked {len(publish_ccns)} CCNs for retry "
        f"(attempts={attempts}, next in {delay // 60}m): {reason}")


def _fetch_live_manifest_text(url):
    """Fetch the live manifest through VM-direct, the CORS proxy, then Mini.

    Leg order is cheapest-first; the Mini is a genuine last resort (read-only,
    bounded, never required). Returns (text, via) or (None, None)."""
    # leg 1: VM direct egress
    try:
        r = subprocess.run(["curl", "-s", "-m", "25", url],
                           capture_output=True, text=True, timeout=40)
        if r.returncode == 0 and r.stdout.strip().startswith("{"):
            return r.stdout, "direct"
    except Exception:
        pass
    # leg 2: keyed CORS proxy (VM -> Worker -> origin)
    if CORS_PROXY_KEY:
        try:
            purl = PROXY_BASE + "/?url=" + urllib.parse.quote(url, safe="")
            r = subprocess.run(
                ["curl", "-s", "-m", "30", "-H", f"x-cors-key: {CORS_PROXY_KEY}", purl],
                capture_output=True, text=True, timeout=45)
            if r.returncode == 0 and r.stdout.strip().startswith("{"):
                return r.stdout, "proxy"
        except Exception:
            pass
    # leg 3: Mini over SSH (last resort; 2026-09-29 the VM egress got
    # Cloudflare 1010 on this host)
    try:
        import shlex
        r = subprocess.run(
            ["ssh", "-F", "/home/hatch/.ssh/mini_ssh_config",
             "-o", "ConnectTimeout=15", "mini",
             f"curl -s -m 20 {shlex.quote(url)}"],
            capture_output=True, timeout=60, text=True)
        if r.returncode == 0 and r.stdout.strip().startswith("{"):
            return r.stdout, "mini"
    except Exception:
        pass
    return None, None


def live_verify_manifest(want_generated_at, publish_ccns=None, out_dir=None):
    # 2026-09-29: /api/manifest is now deployed on the Worker (serves R2 meta/manifest.json).
    # Strong verification: generated_at must match AND artifact hashes must match
    # the locally generated files. CCN presence alone is NOT sufficient.
    # 2026-10-01: fetch legs are VM-direct -> CORS proxy -> Mini (last resort).
    import hashlib
    for i in range(30):
        try:
            url = f"https://hospitalledger.com/api/manifest?cb={int(time.time())}{i}"
            text, via = _fetch_live_manifest_text(url)
            if text is None:
                log(f"live-verify attempt {i+1}: all fetch legs failed")
                time.sleep(10)
                continue
            m = json.loads(text)
            if m.get("generated_at") != want_generated_at:
                log(f"live-verify attempt {i+1} (via {via}): got {m.get('generated_at')}, want {want_generated_at}")
                time.sleep(10)
                continue
            # generated_at matches — now verify artifact hashes if out_dir given
            if out_dir:
                artifacts = m.get("artifacts", {})
                for key, info in artifacts.items():
                    want_hash = info.get("sha256")
                    if not want_hash:
                        continue
                    local_path = out_dir / key
                    if not local_path.exists():
                        log(f"live-verify: local {key} missing, skipping hash check")
                        continue
                    got_hash = hashlib.sha256(local_path.read_bytes()).hexdigest()
                    if got_hash != want_hash:
                        log(f"live-verify: HASH MISMATCH on {key}: want {want_hash[:12]}... got {got_hash[:12]}...")
                        return False
                    log(f"live-verify: {key} hash matches")
            log(f"live-verify: manifest generated_at={want_generated_at} confirmed")
            return True
        except Exception as e:
            log(f"live-verify attempt {i+1}: {e}")
        time.sleep(10)
    return False

# ---------------------------------------------------------------- git provenance
# The publish manifest carries git_commit/git_repo so the site banner can link
# the data to the exact GitHub commit. After a verified R2 publish, the manifest
# + publish record are committed to the repo (allowlisted paths only, never -A)
# and pushed to main.

MINI_SSH = ["ssh", "-F", "/home/hatch/.ssh/mini_ssh_config",
            "-o", "ConnectTimeout=20", "mini"]
MINI_REPO = "/Users/barkleesanders/projects/hospital-ledger"
GIT_REPO_URL = "https://github.com/barkleesanders/hospital-ledger"
# Allowlisted repo paths the wave may commit. NEVER use `git add -A`.
GIT_ALLOWLIST = ["data/publish-state.json"]


def mini_git_head():
    """HEAD SHA of the Mini repo (main). None on any failure (non-fatal)."""
    try:
        r = subprocess.run(
            MINI_SSH + ["git", "-C", MINI_REPO, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=30)
        sha = r.stdout.strip()
        return sha if r.returncode == 0 and len(sha) == 40 else None
    except Exception as e:
        log(f"mini_git_head failed: {e}")
        return None


def git_provenance_commit(out_dir, wave_rec):
    """Commit the published manifest + wave record to the repo and push.

    Copies out/meta/manifest.json to the Mini repo's allowlisted
    data/publish-state.json (with the wave record attached), commits only the
    allowlisted paths, and pushes to main. Returns (ok, message); never raises.
    A failure here is a provenance-tracking gap, not a publish failure.
    """
    try:
        manifest = json.loads((out_dir / "meta/manifest.json").read_text())
        state_doc = {
            "manifest": manifest,
            "wave": wave_rec,
            "committed_at": datetime.now(timezone.utc).isoformat(),
        }
        local_tmp = Path("/tmp/hl_publish_state.json")
        local_tmp.write_text(json.dumps(state_doc, indent=2, sort_keys=True) + "\n")

        # 1. copy to Mini repo
        r = subprocess.run(
            ["scp", "-F", "/home/hatch/.ssh/mini_ssh_config",
             "-o", "ConnectTimeout=20", str(local_tmp),
             f"mini:{MINI_REPO}/data/publish-state.json"],
            capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            return False, f"scp failed: {r.stderr[-200:]}"

        # 2. commit allowlisted paths + push (single SSH invocation)
        cmd = (
            f"cd {MINI_REPO} && "
            f"git add {' '.join(GIT_ALLOWLIST)} && "
            f"git diff --cached --quiet || "
            f"git commit -m 'chore(data): wave publish {wave_rec.get('wave', '?')} "
            f"generated_at={manifest.get('generated_at', '?')}' && "
            f"git push origin main"
        )
        r = subprocess.run(MINI_SSH + [cmd],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            return False, f"commit/push failed: {(r.stdout + r.stderr)[-300:]}"
        return True, "provenance committed + pushed"
    except Exception as e:
        return False, f"exception: {e}"


# ---------------------------------------------------------------- publish phase (VM-only, self-recovering)

def retry_pending_publish(args, env, std):
    """--retry-pending entry point: drain the pending publish manifest.

    Exits 0 when nothing is due. A still-failing transport re-parks with
    escalated backoff (no strike -- the loop owns recovery). A
    logic/validation/credential failure records a strike so Barklee is
    alerted. Past RETRY_MAX_ATTEMPTS attempts an ESCALATION line is
    logged for the cron to surface.
    """
    pending = load_pending()
    if not pending or not pending.get("publish_ccns"):
        log("retry-pending: nothing pending")
        note_run("nothing-pending")
        return 0
    now = _now_ts()
    if pending.get("next_retry_at", 0) > now:
        wait = int(pending["next_retry_at"] - now)
        log(f"retry-pending: not due yet ({wait // 60}m left)")
        note_run("not-due", f"{wait // 60}m left")
        note_publish_stall("retry-pending not-due")
        return 0
    _vanished = [c for c in pending["publish_ccns"]
                 if not (ROOT / "public/data/prices" / f"{c}.json").exists()]
    if _vanished:
        # Not silent: a vanished file is re-detectable only via the drift
        # net's reparse requeue (change detection can't see it). Loud log so
        # the gap is visible until the drift net requeues it next wave.
        log(f"WARNING: {len(_vanished)} pending CCNs' price files vanished: {_vanished}")
    ccns = [c for c in pending["publish_ccns"]
            if (ROOT / "public/data/prices" / f"{c}.json").exists()]
    if not ccns:
        log("retry-pending: every pending CCN price file vanished; clearing manifest")
        clear_pending()
        note_run("nothing-pending", "pending price files vanished; manifest cleared")
        return 0
    attempts = int(pending.get("attempts", 0))
    if attempts >= RETRY_MAX_ATTEMPTS:
        log(f"ESCALATION: publish retry attempts={attempts} for {len(ccns)} CCNs "
            f"(parked since {pending.get('first_parked_at') or pending.get('ts')}); "
            f"transport still failing")
    log(f"retry-pending: attempt {attempts + 1} for {len(ccns)} CCNs")
    # Bump the attempt count BEFORE the run so a deferral re-parks with
    # escalated backoff (run_publish_phase carries the file's count).
    pending["attempts"] = attempts + 1
    save_pending(pending)
    state = load_state()
    index_ccns, pre_count = load_index_ccns()
    health = load_route_health()
    retry_args = argparse.Namespace(dry_run=False, no_publish=False)
    try:
        pub = run_publish_phase(retry_args, env, state, std, ccns, [],
                                index_ccns, pre_count, [], health,
                                state.get("waves_done", 0) + 1)
    except Exception as exc:
        # 2026-11-03 (wave-36 audit): an exception escaping the publish
        # phase used to crash this entry point AFTER the attempt count was
        # bumped above but WITHOUT advancing next_retry_at -- the pending
        # manifest stayed stale-due and the bookkeeping never ran. Convert
        # it to the same re-park a returned deferral gets (advanced
        # backoff, attempts preserved) and exit 0: transport owns
        # recovery, no strike. Mirrors the chunk-mode guard.
        detail = f"{type(exc).__name__}: {exc}"[:300]
        log(f"retry-pending: publish phase raised {detail} -- re-parking")
        park_for_retry(ccns, state.get("waves_done", 0) + 1,
                       "publish-exception", detail, attempts + 1)
        save_route_health(health)
        note_run("deferred", f"publish-exception: {detail}")
        note_publish_stall("retry-pending publish-exception")
        return 0
    save_route_health(health)
    status = pub.get("status")
    if status == "published":
        log(f"retry-pending: PUBLISHED {pub['publish_ccns']} "
            f"after {attempts + 1} attempt(s)")
        record_success(std)
        note_run("published", f"retry drained {len(pub['publish_ccns'])} CCNs",
                 pub.get("generated_at"))
        return 0
    if status == "deferred":
        p = load_pending() or {}
        delay = min(RETRY_BASE_SECS * (2 ** (attempts + 1)), RETRY_MAX_DELAY_SECS)
        log(f"retry-pending: still deferred ({pub.get('reason')}); "
            f"next attempt in ~{delay // 60}m")
        note_run("deferred", f"{pub.get('reason')}: {pub.get('detail', '')}")
        note_publish_stall("retry-pending deferred")
        return 0
    if status == "skipped":
        # Nothing publishable -- e.g. every pending CCN was an
        # adjudicated hold, dropped by the publish-phase holds filter
        # (which also stripped them from the manifest). Neither a
        # failure nor a deferral: the retry loop's work is done.
        log("retry-pending: nothing publishable (skipped); done")
        note_run("nothing-pending", "nothing publishable (holds)")
        return 0
    # "failed": logic/validation/credential problem -- needs a human.
    return record_failure(pub.get("reason", "retry-failed"), 2, std,
                          {"attempts": attempts + 1,
                           "extra": pub.get("extra")})


def finish_chunk_publish(state, published_ccns, wave_no):
    """Retire only this bounded publish; retain the rest of the retry backlog."""
    pending = load_pending() or {}
    completed = set(published_ccns)
    remaining = [c for c in dict.fromkeys(
        (state.get("unpublished") or []) + (pending.get("publish_ccns") or []))
        if c not in completed]
    state["unpublished"] = remaining
    if remaining:
        if pending:
            save_pending(dict(pending, publish_ccns=remaining))
        else:
            park_for_retry(remaining, wave_no, "chunk-backlog",
                           "unselected work retained for retry", 0)
    else:
        clear_pending()


def run_publish_phase(args, env, state, std, updated_ccns, unpublished,
                      index_ccns, pre_count, errors, health, wave_no):
    """Build, validate, publish, and live-verify one pricing update.

    VM-ONLY (2026-10-01): every R2 operation runs on the VM with adaptive
    retry; the Mac mini is in no R2 path. Returns a result dict:
      {"status": "published", "out": Path, "publish_ccns": [...]}
      {"status": "deferred", "reason":..., "detail":...}  -- R2 unreachable;
          CCNs are parked in state["unpublished"] + the pending manifest for
          the retry loop. NOT a wave failure (caller must not strike).
      {"status": "failed", "reason":..., "detail":...}    -- logic/validation/
          credential failure. Caller records a strike.
      {"status": "skipped"}  -- nothing to do (dry run or no CCNs).
    Safety invariants (unchanged): never publish a partial generation, never
    delete R2 objects, manifest uploaded last, byte-verify every object.
    """
    if not ((updated_ccns or unpublished) and not args.dry_run):
        return {"status": "skipped"}
    publish_ccns = list(dict.fromkeys(updated_ccns + unpublished))

    # Adjudicated-holds filter (2026-11-15, wave-62 closure): a held CCN
    # is never published, however clean its parse or header. Drop held
    # CCNs here -- before the index patch step, which patches exactly
    # publish_ccns into the index -- and report them loudly. Fail closed
    # when the holds file is unreadable.
    _holds = load_adjudicated_holds()
    if _holds is None:
        return {"status": "failed", "reason": "adjudicated-holds-unreadable",
                "detail": "adjudicated holds file unreadable "
                          "(HL_WAVE_HOLDS_FILE / ~/workspace/hl-fleet / "
                          "~/hl-fleet) — failing closed, nothing published",
                "publish_ccns": publish_ccns,
                "extra": {"updated_ccns": publish_ccns,
                          "detail": "holds file unreadable"}}
    publish_ccns, _held_dropped = split_held(publish_ccns, _holds)
    if _held_dropped:
        log(f"ADJUDICATED HOLDS: dropping {len(_held_dropped)} held CCN(s) "
            f"from the publish set: {_held_dropped} "
            f"(adjudicated_holds.txt — never published by this lane)")
        # Strip held CCNs from the pending manifest too, so the retry
        # loop does not re-offer them on every pass.
        _pend = load_pending()
        if _pend and _pend.get("publish_ccns"):
            _kept_pend = [c for c in _pend["publish_ccns"]
                          if c not in _holds]
            if len(_kept_pend) != len(_pend["publish_ccns"]):
                if _kept_pend:
                    _pend["publish_ccns"] = _kept_pend
                    save_pending(_pend)
                else:
                    clear_pending()
        if not publish_ccns:
            return {"status": "skipped", "publish_ccns": [],
                    "held_dropped": _held_dropped}

    def _park(reason, detail, attempts):
        state["unpublished"] = list(dict.fromkeys(
            (state.get("unpublished") or []) + publish_ccns))
        save_state(state)
        retry_ccns = publish_ccns
        if getattr(args, "preserve_unpublished", False):
            retry_ccns = list(dict.fromkeys(
                state["unpublished"] +
                ((load_pending() or {}).get("publish_ccns") or [])))
        park_for_retry(retry_ccns, wave_no, reason, detail, attempts)
        return {"status": "deferred", "reason": reason, "detail": detail,
                "publish_ccns": publish_ccns}

    def _fail(reason, detail, extra=None):
        rec = {"updated_ccns": publish_ccns, "detail": detail}
        if extra:
            rec.update(extra)
        return {"status": "failed", "reason": reason, "detail": detail,
                "publish_ccns": publish_ccns, "extra": rec}

    # 2026-09-27 fix: the local ~/hospital-ledger/ working copy is stale
    # pre-Tier-3 (26 hospitals). Sync the canonical Tier-3 index/summary
    # from R2 BEFORE build_site_data.py, or the wave would publish the
    # stale 26-hospital base and wipe 3,810 hospitals from the live site.
    # 2026-09-29 fix: this sync OVERWRITES public/data/prices/index.json,
    # so it MUST run before patch_index_from_prices.py. Patch publish_ccns
    # (not just updated_ccns): the sync also wipes merges carried over from
    # earlier no-publish waves, so the "already patched" skip is not valid.
    _renv = dict(env)
    _renv.update(load_r2_env())
    _renv["R2_BUCKET"] = "hl-mrf-parsed"
    # 2026-10-01: meta/summary.json dropped from this sync. build_site_data.py
    # REGENERATES public/data/summary.json from the index (never reads the
    # input), so syncing it was dead weight -- and its S3-only availability
    # (CDN 404s on meta/*) was single-handedly blocking every publish during
    # the egress outage. prices/index.json stays: the build reads it.
    for _key, _dest in [("prices/index.json", ROOT / "public/data/prices/index.json")]:
        _ok, _via = r2_get_file_fallback(_key, _dest, _renv, health)
        if not _ok:
            return _park("site-data-build-fail",
                         f"cannot sync {_key} from R2 (via={_via})",
                         (load_pending() or {}).get("attempts", 0))
        # 2026-10-13: a synced base is not trusted until it matches the
        # live manifest's artifact record for the key. The CDN fallback
        # can serve a stale site-bundled copy for this key; building on
        # it regresses the index. Mismatch -> park (transport class),
        # never build -- UNLESS verify_synced_base's 2026-10-23
        # manifest-stale discriminator proves the base is the canonical
        # R2 object (dual-leg byte-identical + sane) and the manifest is
        # the stale artifact, in which case the publish below heals R2
        # by regenerating the manifest last.
        _bok, _bdetail = verify_synced_base(_key, _dest, via=_via, renv=_renv)
        if not _bok:
            return _park("base-verify-fail", _bdetail,
                         (load_pending() or {}).get("attempts", 0))
        log(f"base verify: {_bdetail}")
        log(f"synced {_key} from R2 before build (via {_via})")
    if publish_ccns:
        env2 = dict(env)
        env2["CCNS"] = ",".join(publish_ccns)
        r1 = subprocess.run([VENV_PY, "scripts/patch_index_from_prices.py"],
                            cwd=str(ROOT), env=env2, capture_output=True, text=True, timeout=300)
        log(f"patch_index rc={r1.returncode}")
        if r1.returncode != 0:
            return _fail("site-data-build-fail", r1.stderr[-600:],
                         {"patch_rc": r1.returncode})
    r2 = subprocess.run([VENV_PY, "scripts/build_site_data.py"],
                        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=300)
    log(f"build_site_data rc={r2.returncode}")
    if r2.returncode != 0:
        return _fail("site-data-build-fail", r2.stderr[-600:],
                     {"build_rc": r2.returncode})

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")
    out = ROOT / "data" / f"wave-out-{ts}"
    (out / "meta").mkdir(parents=True)
    (out / "prices").mkdir(parents=True)
    for src, dst in [("public/data/summary.json", "meta/summary.json"),
                     ("public/data/hospitals.json", "meta/hospitals.json"),
                     ("public/data/prices/index.json", "prices/index.json")]:
        (out / dst).write_bytes((ROOT / src).read_bytes())
    for ccn in publish_ccns:
        (out / "prices" / f"{ccn}.json").write_bytes(
            (ROOT / "public/data/prices" / f"{ccn}.json").read_bytes())
    git_sha = mini_git_head()
    if git_sha:
        log(f"manifest git_commit={git_sha[:7]}")
    else:
        log("manifest git_commit unavailable (mini unreachable) -- continuing without")
    mk_args = [VENV_PY, "scripts/make_manifest.py", str(out),
               "--producer", PRODUCER, "--tier", "counts",
               "--note", f"wave {wave_no} pricing updated_ccns={','.join(publish_ccns)}"]
    if git_sha:
        mk_args += ["--git-commit", git_sha, "--git-repo", GIT_REPO_URL]
    subprocess.run(mk_args,
                   cwd=str(ROOT), check=True, capture_output=True, text=True, timeout=120)

    v = subprocess.run([VENV_PY, "scripts/validate_site_data.py", str(out),
                        "--tier", "counts", "--quiet"],
                       cwd=str(ROOT), capture_output=True, text=True, timeout=120)
    validation = "PASS" if v.returncode == 0 else "FAIL"
    log(f"counts-tier validation: {validation}")
    if v.returncode != 0:
        return _fail("counts-validation-fail", v.stderr[-500:])

    ok, msg = validate_pricing(out, publish_ccns, pre_count, index_ccns)
    pricing_validation = "PASS" if ok else "FAIL"
    log(f"pricing-tier validation: {pricing_validation} ({msg})")
    if not ok:
        return _fail("pricing-validation-fail", msg)

    if args.no_publish:
        log("--no-publish: assembled + validated, not uploaded")
        previous = (state.get("unpublished") or []) if getattr(
            args, "preserve_unpublished", False) else []
        state["unpublished"] = list(dict.fromkeys(previous + unpublished + updated_ccns))
        save_state(state)
        return {"status": "skipped", "publish_ccns": publish_ccns,
                "validation": validation,
                "pricing_validation": pricing_validation}

    penv = dict(env)
    penv.update(load_r2_env())
    penv["R2_BUCKET"] = "hl-mrf-parsed"
    # Pre-publish check: 403 = credential rejection (terminal, needs a human).
    # Any other check failure is treated as transport: the attempt loop below
    # (with backoff + health gate) makes the final call and defers on failure.
    try:
        chk = subprocess.run([VENV_PY, "scripts/r2_put.py", "--check"],
                             cwd=str(ROOT), env=penv,
                             capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        # 2026-11-03 (wave-36 audit): a hung pre-check is transport, not a
        # credential verdict -- a timeout produced no output at all, so no
        # 403 can hide in it. This exact TimeoutExpired escaped the publish
        # phase on 2026-10-25 and lost the in-memory park. Treat it like
        # any other non-403 check failure: the attempt loop below (with
        # backoff + health gate) makes the final call.
        chk = None
        log("R2 pre-check timed out (transport suspected); "
            "proceeding to publish attempts")
    if chk is not None:
        chk_out = (chk.stdout or "") + (chk.stderr or "")
        if chk.returncode != 0 and "403" in chk_out:
            return _fail("r2-credential-rejected", chk_out[-300:])
        if chk.returncode != 0:
            log("R2 pre-check failed (transport suspected); proceeding to publish attempts")
    ok, msg = _publish_with_retry(out, publish_ccns, penv, health)
    log(f"publish: {msg}")
    if not ok:
        # Preserve the work: the CCNs were reparsed and validated; a
        # transient publish failure must not lose them. Park for the retry
        # loop instead of failing the wave.
        return _park("publish-fail", msg,
                     (load_pending() or {}).get("attempts", 0))
    want = json.loads((out / "meta/summary.json").read_text())["generated_at"]
    live_ok = live_verify_manifest(want, publish_ccns, out)
    log(f"live verify: {'OK' if live_ok else 'FAILED'}")
    if not live_ok:
        # Bytes are on R2 (byte-verified); the site check failed. Park for
        # the retry loop, which re-verifies (re-publish is idempotent).
        return _park("live-verify-fail",
                     "published bytes verified in R2 but the live manifest check failed",
                     (load_pending() or {}).get("attempts", 0))
    prov_ok, prov_msg = git_provenance_commit(
        out, {"wave": wave_no, "generated_at": want,
              "published_ccns": publish_ccns})
    log(f"git provenance: {prov_msg}")
    # Publish fully verified: record per-CCN hashes so future drift between
    # local files and R2 is self-healing, then clear the backlog.
    baseline = load_published_hashes()
    for ccn in publish_ccns:
        try:
            baseline[ccn] = hashlib.sha256(
                (ROOT / "public/data/prices" / f"{ccn}.json").read_bytes()).hexdigest()
        except OSError:
            pass
    save_published_hashes(baseline)
    if getattr(args, "preserve_unpublished", False):
        finish_chunk_publish(state, publish_ccns, wave_no)
    else:
        state["unpublished"] = []
        clear_pending()
    save_state(state)
    return {"status": "published", "out": out, "publish_ccns": publish_ccns,
            "validation": validation, "pricing_validation": pricing_validation,
            "generated_at": want}


# ---------------------------------------------------------------- chunk mode

def verify_ccn_api(ccn):
    """Item count for one CCN from the live Worker API, or None.

    Reuses the manifest fetch legs (VM-direct -> CORS proxy -> Mini) so the
    check works in the same degraded windows the pipeline itself tolerates.
    The price file's "items" list is the count; anything unparsable -> None
    (a verify gap to report, never a chunk failure: the publish phase has
    already byte-verified the object in R2)."""
    text, _via = _fetch_live_manifest_text(
        f"https://hospitalledger.com/api/prices/{ccn}")
    if not text:
        return None
    try:
        d = json.loads(text)
        items = d.get("items") if isinstance(d, dict) else None
        return len(items) if isinstance(items, list) else None
    except ValueError:
        return None


def run_chunk(args, env, std):
    """--chunk-ccns entry point: process one small explicit CCN set
    end-to-end (force-reparse -> publish with bounded pending carry),
    with failure isolation per chunk (2026-10-25, Barklee-directed
    chunk mode: smaller sections, pushed per chunk, so one failure breaks
    one chunk instead of a huge run).

    Streak contract: this function NEVER calls record_failure or
    record_success and never writes the loop state file, so a chunk run
    cannot burn a strike in a sick window -- and cannot silently reset one
    either. Every failure mode parks through the existing deferred
    mechanics (state["deferred"] for unparsed CCNs; state["unpublished"]
    + the pending manifest for built-but-unpublished CCNs) and the run
    still exits 0. The pervasive-probe guard does not apply: there is no
    windowed detect here at all.

    Exit codes: 0 = chunk processed (landed and/or parked);
    3 = loop stopped by the standard gate (nothing touched);
    2 = usage error (empty/oversized CCN list; nothing touched)."""
    ccns = list(dict.fromkeys(
        c.strip() for c in (args.chunk_ccns or "").split(",") if c.strip()))
    if not ccns:
        log("--chunk-ccns: empty CCN list")
        return 2
    if len(ccns) > CHUNK_MAX:
        log(f"--chunk-ccns: {len(ccns)} CCNs exceeds CHUNK_MAX={CHUNK_MAX}")
        return 2
    reason = check_std_gate(std)
    if reason:
        print(f"LOOP STOPPED by standard gate ({reason}); chunk not run.",
              file=sys.stderr)
        return 3

    edge = load_edge()
    if edge is not None and edge.enabled():
        try:
            log(edge.preflight())
        except Exception as e:
            # Preflight is a token/route check, not fetch health (skill
            # lesson, 2026-10-25): log it and let the chunk's real fetches
            # speak. Never a terminal failure in chunk mode.
            log(f"edge preflight raised ({e}); continuing to real fetches")
    granted = load_granted(edge)
    # Fresh queue every chunk run: the cache can predate an intake
    # promotion, and a stale row would reparse yesterday's URL.
    queue = build_queue(granted)
    by_ccn = {}
    for r in queue:
        by_ccn.setdefault(r["ccn"], r)  # first row wins, as --force-ccn does

    state = load_state()
    health = load_route_health()
    index_ccns, pre_count = load_index_ccns()
    pre_map = load_index_map()
    wave_no = int(state.get("waves_done", 0) or 0) + 1
    parked = []

    def park_rows(rows, why):
        """Park queue rows into state["deferred"] (deduped by CCN)."""
        have = {d.get("ccn") for d in (state.get("deferred") or [])}
        for r in rows:
            if r["ccn"] not in have:
                state.setdefault("deferred", []).append(r)
                have.add(r["ccn"])
            parked.append({"ccn": r["ccn"], "reason": why})

    rows, missing = [], []
    for c in ccns:
        (rows.append(by_ccn[c]) if c in by_ccn else missing.append(c))
    for c in missing:
        parked.append({"ccn": c, "reason": "not-in-queue"})

    if pre_count < 3000:
        park_rows(rows, "index-unreadable")
        save_state(state)
        save_route_health(health)
        record_chunk(ccns, [], [], parked, std,
                     {"detail": f"local index has {pre_count} hospitals "
                                f"(<3000); refusing to build on it"})
        return 0

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snapshot = GOAL / f"index_snapshot_chunk_{ts}.json"
    try:
        shutil.copy2(INDEX_PATH, snapshot)
    except OSError as e:
        park_rows(rows, f"index snapshot failed: {e}")
        save_state(state)
        save_route_health(health)
        record_chunk(ccns, [], [], parked, std, {})
        return 0

    errors = []
    updated = []
    if rows and not args.dry_run:
        updated, _ = reparse_changed(rows, len(rows), errors, state)
    elif rows and args.dry_run:
        log(f"chunk dry run: {len(rows)} reparses skipped")

    if updated:
        ok, _count = verify_index_complete(pre_count, index_ccns, updated,
                                           pre_map=pre_map)
        if not ok:
            # Fail closed on the DATA, not the loop: restore the index,
            # park the whole chunk, publish nothing.
            try:
                shutil.copy2(snapshot, INDEX_PATH)
                log("index restored from pre-chunk snapshot")
            except OSError as e:
                log(f"snapshot restore FAILED: {e}")
            park_rows(rows, "index-regression")
            save_state(state)
            save_route_health(health)
            record_chunk(ccns, [], [], parked, std, {})
            return 0

    if not args.dry_run:
        err_reason = {e.get("ccn"): f"{e.get('class')}: {e.get('detail')}"
                      for e in errors}
        for r in rows:
            if r["ccn"] not in updated:
                park_rows([r], err_reason.get(r["ccn"], "parse-failed"))
        # Persist the parks NOW, before the publish phase: a publish-side
        # failure must never be able to take the parse parks down with it
        # (learned live 2026-10-25: an r2_put --check TimeoutExpired
        # escaped the publish phase and the in-memory park was lost).
        save_state(state)

    published_ccns, api_items, pub_reason = [], {}, None
    carry_published_count = 0
    if updated and not args.dry_run:
        # Fill only unused slots with previously built files. Adopting the
        # whole backlog here would turn the next five-CCN chunk back into
        # a marathon. The publish phase preserves all unselected work.
        carry = [c for c in (state.get("unpublished") or [])
                 if (ROOT / "public/data/prices" / f"{c}.json").exists()]
        _pending = load_pending()
        if _pending:
            carry += [c for c in (_pending.get("publish_ccns") or [])
                      if (ROOT / "public/data/prices" / f"{c}.json").exists()]
        carry = [c for c in dict.fromkeys(carry) if c not in ccns]
        carry = carry[:max(0, len(ccns) - len(updated))]
        pub_args = argparse.Namespace(dry_run=False,
                                      no_publish=bool(args.no_publish),
                                      preserve_unpublished=True)
        try:
            pub = run_publish_phase(pub_args, env, state, std, updated,
                                    carry, index_ccns, pre_count, errors,
                                    health, wave_no)
        except Exception as exc:
            # A chunk must never die mid-publish: an exception inside the
            # publish phase (e.g. an r2_put subprocess timeout on a sick
            # egress) converts to the same park a returned failure gets.
            # The phase uploads manifest-last and its check/validation
            # steps precede any upload, so parking the set is safe.
            log(f"chunk: publish phase raised {type(exc).__name__}: "
                f"{exc} -- parking the chunk set")
            pub = {"status": "failed", "reason": "publish-exception",
                   "detail": f"{type(exc).__name__}: {exc}"[:300],
                   "publish_ccns": list(updated) + list(carry)}
        save_route_health(health)
        status = pub.get("status")
        if status == "published":
            note_run("published", "chunk publish", pub.get("generated_at"))
            pub_list = pub.get("publish_ccns", [])
            for c in pub_list:
                api_items[c] = verify_ccn_api(c)
            # The evidence record lists this chunk's OWN published CCNs
            # re-derived from the request list; carry landings (earlier
            # chunks' work riding this publish) are counted, not listed --
            # their CCNs appear in the record of the chunk that built
            # them and in api_items above.
            published_ccns = [c for c in ccns if c in set(pub_list)]
            carry_published_count = len(
                [c for c in pub_list if c not in set(ccns)])
        elif status == "deferred":
            pub_reason = pub.get("reason")
            # _park already wrote state["unpublished"] + the pending
            # manifest for the whole publish set; the retry lane owns it.
            for c in pub.get("publish_ccns", []):
                parked.append({"ccn": c,
                               "reason": f"publish-deferred: {pub_reason}"})
        elif status == "failed":
            # A logic/validation/credential failure inside the publish
            # phase is terminal for a WAVE. For a chunk it parks instead:
            # every _fail site in run_publish_phase returns before any R2
            # upload, so parking the set loses nothing and the retry lane
            # owns recovery. Convert, never strike.
            pub_reason = pub.get("reason")
            pset = pub.get("publish_ccns", [])
            cur = load_pending() or {}
            merged = list(dict.fromkeys(
                (cur.get("publish_ccns") or []) + pset))
            state["unpublished"] = list(dict.fromkeys(
                (state.get("unpublished") or []) + merged))
            save_state(state)
            park_for_retry(merged, wave_no, f"chunk-{pub_reason}",
                           pub.get("detail", ""),
                           int(cur.get("attempts", 0) or 0))
            for c in pset:
                parked.append({"ccn": c,
                               "reason": f"publish-failed-parked: {pub_reason}"})
        else:  # "skipped" (--no-publish): phase parked the set as unpublished
            pub_reason = "no-publish"
            for c in list(updated) + carry:
                parked.append({"ccn": c,
                               "reason": "built-not-published (--no-publish)"})

    save_state(state)
    save_route_health(health)
    extra = {"api_items": api_items,
             "carry_published_count": carry_published_count}
    if pub_reason:
        extra["publish_reason"] = pub_reason
    if args.dry_run:
        extra["dry_run"] = True
    record_chunk(ccns, updated, published_ccns, parked, std, extra)
    try:
        snapshot.unlink()
    except OSError:
        pass
    return 0


# ---------------------------------------------------------------- main

def park_blocked_urls(blocked):
    """Append HTTP-answered probe failures to hl_blocked_urls.tsv -- the
    browser-verdict (fcdp) lane's worklist -- deduped by URL. These are URLs
    where a fetch leg DID receive an HTTP response (usually a bot-shield 403
    standing in for a stale/removed file; a real browser often sees the true
    404), so they are target-side facts, not transport failures. Never
    raises: parking must not fail a wave."""
    try:
        path = GOAL / "hl_blocked_urls.tsv"
        seen = set()
        new_file = True
        if path.exists() and path.stat().st_size > 0:
            new_file = False
            for line in path.read_text().splitlines()[1:]:
                parts = line.split("\t")
                if len(parts) >= 3:
                    seen.add(parts[2])
        rows = []
        for e in blocked:
            u = e.get("url") or ""
            if not u or u in seen:
                continue
            seen.add(u)
            rows.append("\t".join([now_iso(), e.get("ccn", ""), u,
                                   (e.get("detail") or "").replace("\t", " ")[:120]]))
        if rows:
            with path.open("a") as f:
                if new_file:
                    f.write("ts\tccn\turl\tdetail\n")
                f.write("\n".join(rows) + "\n")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wave-size", type=int, default=50)
    ap.add_argument("--max-reparse", type=int, default=8)
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-ccn", default=None,
                    help="force one granted-host CCN through the full reparse chain")
    ap.add_argument("--chunk-ccns", default=None,
                    help="process one small chunk of comma-separated CCNs "
                         "(max 10): force-reparse + publish just those, "
                         "failures park via the deferred mechanics and "
                         "never touch the loop streak; see run_chunk()")
    ap.add_argument("--retry-pending", action="store_true",
                    help="retry the pending publish manifest only (no wave); "
                         "exits 0 when nothing is due")
    args = ap.parse_args()

    strip_ipv6_no_proxy()
    std = load_std_loop()
    load_cors_proxy_key()  # proxy fallback armed iff HL_CORS_PROXY_KEY present
    if args.retry_pending:
        # The retry publisher is transport-only and drains an already-safe
        # backlog; it must keep running even when the research loop's
        # standard gate has stopped new waves.
        return retry_pending_publish(args, dict(os.environ), std)
    if args.chunk_ccns is not None:
        # Chunk mode does its own gate check inside run_chunk so that a
        # stopped loop exits 3 with no writes at all, and every other
        # outcome is streak-neutral by construction.
        return run_chunk(args, dict(os.environ), std)
    reason = check_std_gate(std)
    if reason:
        print(f"LOOP STOPPED by standard gate ({reason}). Manual review required.",
              file=sys.stderr)
        note_run("stopped", f"standard gate: {reason}")
        return 3

    edge = load_edge()
    if edge is not None and edge.enabled():
        try:
            log(edge.preflight())
        except Exception as e:
            return record_failure(f"edge-proxy-preflight: {e}", 2, std)
    granted = load_granted(edge)

    qdoc = json.loads(QUEUE_PATH.read_text()) if QUEUE_PATH.exists() else {}
    queue = qdoc.get("queue") or build_queue(granted)
    # Rebuild when the queue was built for the other mode (granted-only vs all hosts).
    want_mode = "all" if granted is None else "granted"
    if not queue or qdoc.get("mode", "granted") != want_mode or (granted is not None and not all(
            (urllib.parse.urlparse(r["url"]).hostname or "").lower() in granted
            for r in queue[:50])):
        queue = build_queue(granted)

    state = load_state()
    n = len(queue)
    pos = state["pos"] % n if n else 0
    # Auto-learned route health (2026-10-01): loaded once per wave, consulted
    # by every network leg (MRF fetch legs in detect_changes, R2 get/put in
    # the publish phase), saved after the publish phase.
    health = load_route_health()

    # Snapshot the index before any mutation (regression restore point).
    index_ccns, pre_count = load_index_ccns()
    pre_map = load_index_map()
    # 2026-09-29: fail fast on unreadable/corrupt index. Treating it as empty
    # silently mis-baselines change detection (every URL looks new) and risks
    # publishing from a bad base. The Tier-3 index carries ~3,810 hospitals;
    # anything under 3,000 is corrupt or stale and must not proceed.
    if pre_count < 3000:
        return record_failure("index-unreadable", 2, std,
                              {"detail": f"local index has {pre_count} hospitals (<3000); refusing to wave on a corrupt base"})
    snapshot = GOAL / f"index_snapshot_wave{state['waves_done'] + 1}.json"
    try:
        shutil.copy2(INDEX_PATH, snapshot)
    except OSError as e:
        return record_failure(f"index snapshot failed: {e}", 2, std)

    # Deferred (already-known-changed) items go first.
    deferred = state.get("deferred", []) or []
    wave_urls = [queue[(pos + i) % n] for i in range(min(args.wave_size, n))]
    log(f"wave {state['waves_done'] + 1}: {len(wave_urls)} URLs from pos {pos}/{n}, "
        f"{len(deferred)} deferred carried in")

    forced = None
    if args.force_ccn:
        hit = next((r for r in queue if r["ccn"] == args.force_ccn), None)
        if not hit:
            return record_failure(f"--force-ccn {args.force_ccn} not in granted queue", 2, std)
        forced = {**hit, "forced": True}
        log(f"forced reparse: {args.force_ccn}")

    changed, errors, resolved = [], [], 0
    dead = []
    with httpx.Client(timeout=150, follow_redirects=True, headers=UA,
                      **(edge.httpx_kwargs() if edge else {})) as c:
        changed, errors, resolved, dead = detect_changes(c, wave_urls, state, index_ccns, health)
    log(f"checked={len(wave_urls)} resolved={resolved} changed={len(changed)} "
        f"errors={len(errors)} dead={len(dead)}")

    # Pervasive probe failure: do not advance the watermark; fail the wave.
    # Taxonomy (2026-11-03, wave-51 debug): this guard exists to catch OUR
    # transport collapsing, not targets answering badly. An "http" or
    # "too_large" error means a leg DID receive an HTTP response -- the
    # fleet reached the internet and the origin (or its bot shield)
    # answered. Only transport/dns-class failures (no leg produced any
    # response) count toward pervasive. Wave 51 died at resolved=20/50
    # while answered was 50/50: the edge leg was flaky (502/EdgeBlocked),
    # the proxy leg answered 403 for a window rich in stale 2021-era URLs,
    # and a real-Chrome fetch proved the origin itself answers 404 for
    # those paths -- the files are gone; the transport was never down.
    # HTTP-answered failures are parked to hl_blocked_urls.tsv for the
    # browser-verdict (fcdp) lane instead of burning the stop streak.
    answered = resolved + sum(1 for e in errors
                              if e.get("class") in ("http", "too_large"))
    if wave_urls and answered / len(wave_urls) < 0.5:
        save_state(state)  # persist per-URL outcomes, but keep pos
        save_route_health(health)  # persist what the fetch legs just learned
        return record_failure("pervasive-probe-failure", 2, std,
                              {"checked": len(wave_urls), "resolved": resolved,
                               "answered": answered,
                               "errors": [e["detail"] for e in errors[:5]]})
    _blocked = [e for e in errors if e.get("class") == "http"]
    if _blocked:
        park_blocked_urls(_blocked)
        log(f"answered={answered}/{len(wave_urls)}; {len(_blocked)} "
            f"HTTP-answered failures parked to hl_blocked_urls.tsv "
            f"(browser-verdict lane)")

    # Reparse: deferred first, then newly changed, then forced (forced always runs).
    to_parse = list(deferred) + changed
    if forced and forced["ccn"] not in {d.get("ccn") for d in to_parse}:
        to_parse.append(forced)
    updated_ccns, still_deferred = [], []
    if to_parse and not args.dry_run:
        updated_ccns, still_deferred = reparse_changed(to_parse, args.max_reparse, errors, state)
        ok, count = verify_index_complete(pre_count, index_ccns, updated_ccns,
                                          pre_map=pre_map)
        if not ok:
            try:
                shutil.copy2(snapshot, INDEX_PATH)
                log("index restored from pre-wave snapshot")
            except OSError as e:
                log(f"snapshot restore FAILED: {e}")
            save_route_health(health)
            return record_failure("index-regression", 2, std,
                                  {"updated_ccns": updated_ccns, "pre_count": pre_count})
    elif to_parse and args.dry_run:
        still_deferred = to_parse  # dry run: nothing parsed, nothing consumed
        log(f"dry run: {len(to_parse)} would-be reparses skipped")

    published = False
    validation = "skipped"
    pricing_validation = "skipped"
    # CCNs parsed in an earlier no-publish run still need their price files
    # uploaded whenever we next publish; otherwise the published index would
    # reference files that never reached R2.
    unpublished = [c for c in state.get("unpublished", []) or []
                   if (ROOT / "public/data/prices" / f"{c}.json").exists()]
    # Self-healing drift net (2026-10-01): any local price file that differs
    # from its last-published hash rejoins the publish backlog, and any
    # baseline CCN whose file vanished is requeued for reparse (change
    # detection cannot re-discover it -- the bytes were already seen).
    _baseline = load_published_hashes()
    _drifted = [c for c in find_drifted_ccns(_baseline)
                if (ROOT / "public/data/prices" / f"{c}.json").exists()]
    if _drifted:
        log(f"drift net: {len(_drifted)} CCNs differ from last-published hash; re-queueing for publish")
    _missing = find_missing_ccns(_baseline)
    if _missing:
        _by_ccn = {r["ccn"]: r for r in queue}
        _requeue = [_by_ccn[c] for c in _missing if c in _by_ccn]
        _no_row = [c for c in _missing if c not in _by_ccn]
        if _requeue:
            state["deferred"] = _requeue + (state.get("deferred") or [])
            log(f"drift net: {len(_requeue)} CCNs with vanished price files requeued for reparse")
        if _no_row:
            log(f"WARNING: {len(_no_row)} vanished-file CCNs have no queue row and cannot be requeued: {_no_row}")
    unpublished = list(dict.fromkeys(unpublished + _drifted))
    # Persist the pruned carry list even when this wave publishes nothing:
    # a CCN whose price file vanished must not linger in state forever.
    if unpublished != (state.get("unpublished") or []):
        state["unpublished"] = unpublished
        save_state(state)
    publish_ccns = []
    # Adopt any pending publish manifest (2026-10-01): CCNs parked by an
    # earlier wave whose publish could not reach R2 ride along in this wave.
    # The manifest is cleared only inside run_publish_phase on verified
    # success; on deferral it is re-parked with attempts preserved.
    _pending = load_pending()
    if _pending:
        _add = [c for c in (_pending.get("publish_ccns") or [])
                if (ROOT / "public/data/prices" / f"{c}.json").exists()]
        if _add:
            log(f"adopting {len(_add)} CCNs from pending publish manifest")
            unpublished = list(dict.fromkeys(unpublished + _add))
    env = dict(os.environ)
    try:
        pub = run_publish_phase(args, env, state, std, updated_ccns, unpublished,
                                index_ccns, pre_count, errors, health,
                                state["waves_done"] + 1)
    except Exception as exc:
        # 2026-11-03 (wave-36 audit): never let a publish-phase exception
        # (e.g. a subprocess timeout on a sick egress) kill the wave
        # mid-bookkeeping. Park the whole publish set with an advanced
        # next_retry_at -- the same state the phase's own _park writes --
        # and report the wave as deferred so the retry loop owns recovery.
        detail = f"{type(exc).__name__}: {exc}"[:300]
        log(f"wave: publish phase raised {detail} -- parking the publish set")
        _set = drop_held(list(dict.fromkeys(updated_ccns + unpublished)),
                         "wave publish-exception handler")
        state["unpublished"] = list(dict.fromkeys(
            (state.get("unpublished") or []) + _set))
        save_state(state)
        park_for_retry(_set, state["waves_done"] + 1, "publish-exception",
                       detail, (load_pending() or {}).get("attempts", 0))
        pub = {"status": "deferred", "reason": "publish-exception",
               "detail": detail, "publish_ccns": _set}
    save_route_health(health)
    status = pub.get("status")
    if status == "failed":
        return record_failure(pub["reason"], 2, std, pub.get("extra"))
    # A deferred publish is transport-owned (the retry loop recovers it):
    # the wave still counts as run, but no_progress_streak is left untouched
    # -- neither a research success nor a research failure.
    deferred_wave = (status == "deferred")
    if deferred_wave:
        record_deferred(pub["reason"], std, pub.get("detail", ""))
        publish_ccns = pub.get("publish_ccns", [])
    else:
        publish_ccns = pub.get("publish_ccns", [])
        published = (status == "published")
        validation = pub.get("validation", validation)
        pricing_validation = pub.get("pricing_validation", pricing_validation)
        out = pub.get("out")

    # Watermark advance (only reached on non-terminal waves).
    state["pos"] = (pos + len(wave_urls)) % n
    state["waves_done"] += 1
    state["deferred"] = still_deferred
    save_state(state)
    if deferred_wave:
        std["iter"] = int(std.get("iter", 0) or 0) + 1
        save_std_loop(std)
    else:
        record_success(std)
    try:
        snapshot.unlink()
    except OSError:
        pass
    _st = _parse_iso(_RUN.get("started_at"))
    rec = {"ts": now_iso(), "wave": state["waves_done"],
           "started_at": _RUN.get("started_at"),
           "duration_s": (round((_parse_iso(now_iso()) - _st).total_seconds(), 1)
                          if _st else None),
           "checked": len(wave_urls), "resolved": resolved,
           "changed": len(changed), "dead": dead,
           "updated_ccns": updated_ccns,
           "published_ccns": publish_ccns if published else [],
           "deferred_pending": len(still_deferred),
           "errors": errors[:10],
           "validation": validation, "pricing_validation": pricing_validation,
           "published": published, "dry_run": args.dry_run,
           "no_publish": args.no_publish}
    with open(WAVE_LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
    try:
        import hl_lessons_gate as _lg
        _lg.note_run(rec)
    except Exception:
        pass
    log(f"wave {state['waves_done']} done: updated={updated_ccns} "
        f"published={published} errors={len(errors)} deferred={len(still_deferred)}")
    if published:
        note_run("published", f"wave {state['waves_done']}: {len(publish_ccns)} CCNs",
                 pub.get("generated_at"))
    elif deferred_wave:
        note_publish_stall(f"wave {state['waves_done']} deferred")
    else:
        # Healthy wave that had nothing to publish: live generated_at does
        # NOT advance, which a bare age check cannot tell from a dead loop.
        note_run("no-change", f"wave {state['waves_done']}: checked="
                 f"{len(wave_urls)} changed={len(changed)} updated=0")
    return 0


def _run_mode(argv):
    if "--retry-pending" in argv:
        return "retry-pending"
    if any(a == "--chunk-ccns" or a.startswith("--chunk-ccns=") for a in argv):
        return "chunk"
    return "wave"


if __name__ == "__main__":
    _rc = 1
    _hb_stop = start_heartbeat(_run_mode(sys.argv[1:]))
    try:
        _rc = main()
    except SystemExit as _e:
        _rc = _e.code if isinstance(_e.code, int) else 1
        raise
    except BaseException as _e:
        note_run("crashed", f"{type(_e).__name__}: {_e}")
        raise
    finally:
        with _STATUS_LOCK:
            _hb_stop.set()
            write_run_status(_run_mode(sys.argv[1:]), _rc)
    sys.exit(_rc)
