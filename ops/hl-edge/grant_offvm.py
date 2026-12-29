#!/usr/bin/env python3
"""Grant step for the off-VM discovery run.

A pending host is granted only when a mrf_seed URL is on that host. The granted
list is written as a new dated file holding the union with the previous one;
old files are never edited. Unbacked hosts stay pending.
"""
import datetime, glob, json, os, sqlite3, sys
from urllib.parse import urlparse

ROOT = os.environ["HL_ROOT"]


def main():
    hid = os.environ["HL_GOAL_HIDDEN"]
    pending_path = os.path.join(hid, "grant_requests_pending.json")
    if not os.path.exists(pending_path):
        print("committed: 0 (nothing pending)")
        return 0
    with open(pending_path) as f:
        pending = json.load(f)
    db = sqlite3.connect(os.path.join(ROOT, "db", "hospital_ledger.db"), timeout=30)
    seeded = {(urlparse(u).hostname or "").lower()
              for (u,) in db.execute("SELECT mrf_url FROM mrf_seed WHERE mrf_url != ''")}
    new = sorted(h for h, v in pending.items() if v.get("status") != "granted" and h in seeded)
    if not new:
        print(f"committed: 0 ({len(pending)} requests, none newly backed by a seeded URL)")
        return 0
    old = set()
    files = sorted(glob.glob(os.path.join(hid, "exact_hosts_granted_*.txt")))
    if files:
        with open(files[-1]) as f:
            old = {l.strip() for l in f if l.strip() and not l.startswith("#")}
    now = datetime.datetime.now(datetime.timezone.utc)
    path = os.path.join(hid, f"exact_hosts_granted_{now:%Y-%m-%dT%H%M%S}.txt")
    with open(path + ".tmp", "w") as f:
        f.write("".join(h + "\n" for h in sorted(old | set(new))))
    os.replace(path + ".tmp", path)
    for h in new:
        pending[h].update(status="granted", granted_at=now.isoformat(), granted_file=os.path.basename(path))
    with open(pending_path + ".tmp", "w") as f:
        json.dump(pending, f, indent=1)
    os.replace(pending_path + ".tmp", pending_path)
    with open(path) as f:
        back = {l.strip() for l in f}
    if not set(new) <= back:
        print("Error: granted file read-back is missing hosts", file=sys.stderr)
        return 1
    print(f"committed: {len(new)} hosts granted, {len(back)} in {os.path.basename(path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
