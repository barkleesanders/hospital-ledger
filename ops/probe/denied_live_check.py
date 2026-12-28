#!/usr/bin/env python3
"""denied_live_check — is a denied (CCN, source file) pair live right now? If so, alert and take it down.

WHY THIS EXISTS (2026-12-28)
----------------------------
scripts/hl_r2_guard.py refuses any write that would leave a pair from hl_identity_denylist.json
live, but only on a host that runs that guard. A publisher with an older guard, or none (the Muse
VM tree after an October bundle re-extract), can put a removed CCN back. This check does not trust
any publisher: it reads what the site serves.

  denied_live_check.py STATE_DIR

Each run, read-only:
  1. the live prices/index.json (through the site, the object the publisher writes);
  2. for every CCN on the deny list that the index lists, the head of its live price file
     (/api/prices/<ccn>) and the `source_url` stamped there, compared with the guard's own
     rule (hl_r2_guard._denied). The same CCN serving some other file is not a hit; it is logged.
A hit is alerted through the hl_health relay (monitor.relay) and then removed with the existing
live_takedown.py plan/apply route (publish lock, compare-and-swap, guard, byte-verify, no delete).
Nothing else here writes to live.

FAIL LOUD. An unreadable index, a missing or invalid deny list, or a listed denied CCN whose
price head cannot be read is an alert and a non-zero exit, and never a takedown. A takedown
that fails is alerted, leaves STATE/denied-live-takedown-failed, and is tried again every run
until it succeeds (live_takedown plans a REPAIR when an apply landed the index only).
Silent and exit 0 when nothing denied is live.

The site answers from a cache for up to 300 s, so a re-listing is seen within about 5 minutes
of the upload plus the timer period.
"""
import datetime, json, os, subprocess, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "scripts"))
sys.path.insert(0, HERE)
import hl_r2_guard as G  # noqa: E402
import monitor  # noqa: E402

SITE = "https://hospitalledger.com"
HEAD_BYTES = 65536          # hl_r2_guard.head_field reads the header fields from the first 64 KiB
UA = {"User-Agent": "hl-denied-live/1"}
ALERT_STATE = "denied-live-alert-state.json"
FAILED = "denied-live-takedown-failed"
LOG = "denied-live.jsonl"


def site_index():
    """The live index document. Raises on anything but a readable one."""
    with urllib.request.urlopen(urllib.request.Request(SITE + "/data/prices/index.json", headers=UA), timeout=120) as r:
        return json.load(r)


def site_price_head(ccn):
    """The first bytes of the live price file for `ccn`. Raises when it cannot be read."""
    with urllib.request.urlopen(urllib.request.Request(f"{SITE}/api/prices/{ccn}", headers=UA), timeout=120) as r:
        return r.read(HEAD_BYTES)


def find(deny, read_index=site_index, read_head=site_price_head):
    """-> (hits, other_file, problems).
    hits        [{ccn, n, live_source_url, deny}]  a denied pair is live
    other_file  [{ccn, live_source_url}]           a denied CCN is live with a file that is not the denied one
    problems    {key: text}                        what could not be checked (never a reason to take down)"""
    hits, other, problems = [], [], {}
    try:
        rows = read_index()["hospitals"]
        live = {r["ccn"]: r for r in rows}
        if not live:
            raise ValueError("the index lists no hospitals")
    except Exception as exc:
        return [], [], {"denied_check_index": "denied-pair check could not read the live price index "
                                              f"({type(exc).__name__}: {exc}); nothing was checked"}
    for ccn in sorted(set(deny) & set(live)):
        try:
            head = read_head(ccn)
            url = G.head_field(head, "source_url")
            if not isinstance(url, str) or not url.strip():
                raise ValueError("no source_url in the price file head")
        except Exception as exc:
            problems[f"denied_check_source:{ccn}"] = (f"{ccn} is on the identity deny list and is listed live, but its "
                                                      f"live source file could not be read ({type(exc).__name__}: {exc})")
            continue
        hit = G._denied(deny, ccn, head)
        if hit:
            hits.append({"ccn": ccn, "n": live[ccn].get("n"), "live_source_url": url, "deny": hit})
        else:
            other.append({"ccn": ccn, "live_source_url": url})
    return hits, other, problems


def run_takedown(hits, work):
    """plan then apply with ops/probe/live_takedown.py. -> (ok, detail). `hits` may be empty when
    an earlier takedown failed part-way; then only a REPAIR plan is applied."""
    env = dict(os.environ)
    env.setdefault("HL_PUBLISH_URL", "https://hl-publish.barkleesanders.workers.dev")
    if not env.get("HL_PUBLISH_TOKEN"):
        try:
            with open(os.path.expanduser("~/.config/hl-cloud/token")) as f:
                env["HL_PUBLISH_TOKEN"] = f.read().strip()
        except OSError as exc:
            return False, f"no publish token ({exc})"
    os.makedirs(work, exist_ok=True)
    tool = os.path.join(HERE, "live_takedown.py")

    def call(verb):
        try:
            r = subprocess.run([sys.executable, tool, verb, "--dir", work], env=env, capture_output=True, text=True, timeout=1500)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return 1, f"{type(exc).__name__}: {exc}"
        with open(os.path.join(work, verb + ".log"), "w") as f:
            f.write(r.stdout + "\n--- stderr\n" + r.stderr)
        return r.returncode, (r.stderr or r.stdout).strip()[-300:]

    rc, tail = call("plan")
    if rc:
        return False, f"plan stopped (rc {rc}): {tail}"
    try:
        with open(os.path.join(work, "plan.json")) as f:
            plan = json.load(f)
    except (OSError, ValueError) as exc:
        return False, f"plan left no readable plan.json ({exc})"
    want = sorted(h["ccn"] for h in hits)
    if not plan["remove"] and not plan.get("repair"):
        return True, "R2 holds no denied pair (the site copy was up to 5 minutes old); nothing uploaded"
    if plan["remove"] != want and not (plan.get("repair") and not plan["remove"]):
        return False, f"plan would remove {plan['remove']} but this check saw {want}; nothing uploaded"
    rc, tail = call("apply")
    if rc:
        return False, f"apply failed (rc {rc}): {tail}"
    return True, ("repair applied: summary and manifest rebuilt" if plan.get("repair")
                  else f"removed {','.join(plan['remove'])}, byte-verified")


def check(state_dir, deny_path=None, read_index=site_index, read_head=site_price_head, takedown=run_takedown,
          send=monitor.relay, is_acked=monitor.acked, now=None):
    """One pass. -> (rc, report). Everything that touches the network or live is injectable."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    os.makedirs(state_dir, exist_ok=True)
    alert_state, failed = os.path.join(state_dir, ALERT_STATE), os.path.join(state_dir, FAILED)
    report = {"at": now.isoformat(), "hits": [], "other_file": [], "problems": {}, "takedown": None}
    found = {}
    try:
        deny = G.load_denylist(deny_path)   # the list beside the guard unless a test passes one; no env redirect
    except G.DenylistError as exc:
        deny = None
        found["denied_check_denylist"] = f"denied-pair check has no usable deny list ({exc}); nothing was checked"
    if deny is not None:
        hits, report["other_file"], problems = find(deny, read_index, read_head)
        found.update(problems)
        report["hits"] = [{k: h[k] for k in ("ccn", "n", "live_source_url")} for h in hits]
        for h in hits:
            found[f"denied_live:{h['ccn']}"] = (f"DENIED PAIR LIVE: {h['ccn']} ({h['deny']['registry_name']}) is listed again with "
                                                f"{h['deny']['file_name']}'s file; automatic takedown running")
    else:
        hits = []
    pending = os.path.exists(failed)
    results = []
    if found:                       # the alert goes out before anything is changed
        results.append(monitor.step(found, alert_state, send, is_acked, now))
    index_ok = deny is not None and "denied_check_index" not in found
    if hits or (pending and index_ok):
        work = os.path.join(state_dir, "denied-live-takedown", now.strftime("%Y%m%dT%H%M%SZ"))
        try:
            ok, detail = takedown(hits, work)
        except Exception as exc:    # a takedown that blew up is a failed one
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        report["takedown"] = {"ok": ok, "detail": detail, "work": work}
        if ok:
            if pending:
                os.remove(failed)
            pending = False
        else:
            with open(failed, "w") as f:
                f.write(f"{now.isoformat()} {detail}\n")
            pending = True
            found["denied_takedown_failed"] = (f"automatic identity takedown FAILED ({detail}); run ops/probe/live_takedown.py "
                                               "plan then apply by hand")
    elif pending:
        found["denied_takedown_failed"] = "an identity takedown failed earlier and live could not be re-checked this run"
    if "denied_takedown_failed" in found or not found:
        results.append(monitor.step(found, alert_state, send, is_acked, now))
    report["problems"], report["alert"] = found, results
    if found or report["other_file"] != _last_other(state_dir):
        with open(os.path.join(state_dir, LOG), "a") as f:
            f.write(json.dumps(report) + "\n")
    unresolved = [k for k in found if not k.startswith("denied_live:")]
    rc = 1 if unresolved or pending or "send-failed" in results else 0
    return rc, report


def _last_other(state_dir):
    """`other_file` of the last logged pass, so an unchanged 'same CCN, other file' note is logged once."""
    try:
        with open(os.path.join(state_dir, LOG)) as f:
            return json.loads(f.readlines()[-1])["other_file"]
    except (OSError, ValueError, IndexError, KeyError):
        return []


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: denied_live_check.py STATE_DIR", file=sys.stderr)
        return 2
    t = time.time()
    rc, report = check(argv[0])
    report["seconds"] = round(time.time() - t, 1)
    print(json.dumps(report))
    return rc


if __name__ == "__main__":
    sys.exit(main())
