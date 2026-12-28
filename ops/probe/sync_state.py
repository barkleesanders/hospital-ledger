#!/usr/bin/env python3
"""sync_state — the publisher's inputs (holds, gate, verdicts, registry DB, tree scripts, publish_mini.py).

The Mini is still where the holds and verdicts are edited. When it answers, pull them and save
the bundle to R2 (_pipeline/cloud/state.tar.gz); when it does not, use the R2 copy if it is at
most MAX_AGE_DAYS old. Older or missing = fail closed. Returns (local bundle path, source, the Mini parser's build id).
"""
import json, os, subprocess, sys, tarfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import r2_cloud

MINI = os.environ.get("HL_MINI_SSH", "barkleesanders@100.93.165.20")
CACHE = os.path.expanduser("~/.local/share/hl-cloud/state.tar.gz")
KEY = "_pipeline/cloud/state.tar.gz"
MAX_AGE_DAYS = 7
REMOTE = ("cd \"$HOME\" && test -s hl-fleet/adjudicated_holds.txt && COPYFILE_DISABLE=1 tar czhf - --exclude '*.bak*' --exclude __pycache__ "
          "hl-fleet/publish_mini.py hl-fleet/adjudicated_holds.txt hl-fleet/gate hl-fleet/verdicts "
          "hl-publish-tree/scripts hl-publish-tree/db/hospital_ledger.db hl-fleet/data/header_aliases.json "
          "tools/hl-r2/hl_r2_guard.py tools/hl-r2/hl_identity_denylist.json")
NEEDED = {"hl-fleet/publish_mini.py", "hl-fleet/data/header_aliases.json", "hl-fleet/adjudicated_holds.txt", "hl-fleet/gate/hl_publish_gate.py",
          "hl-publish-tree/db/hospital_ledger.db", "hl-publish-tree/scripts/build_site_data.py",
          "tools/hl-r2/hl_r2_guard.py", "tools/hl-r2/hl_identity_denylist.json"}


def check(path):
    with tarfile.open(path) as tf:
        missing = NEEDED - set(tf.getnames())
        if missing: raise RuntimeError(f"state bundle missing {sorted(missing)}")
        # the list beside a guard that does not read it enforces nothing (the two must land together)
        if b"load_denylist" not in tf.extractfile("tools/hl-r2/hl_r2_guard.py").read():
            raise RuntimeError("state bundle carries a guard that does not enforce the identity deny list")


def _ssh(remote, **kw):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", MINI, remote], check=True, **kw)


def sync():
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    tmp = CACHE + ".new"
    try:
        with open(tmp, "wb") as f: _ssh(REMOTE, stdout=f, timeout=600)
        build = _ssh("$HOME/.local/bin/hl-ingest --version", capture_output=True, text=True, timeout=60).stdout.split()[-1]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        # only "cannot reach the Mini" may use the R2 copy; a Mini that answers but lacks a holds file stops the run
        if isinstance(e, subprocess.CalledProcessError) and e.returncode != 255:
            raise SystemExit(f"the Mini answered but its publisher state is unreadable (rc={e.returncode}); failing closed")
        print(f"Mini unreachable ({type(e).__name__}); using the R2 copy", file=sys.stderr)
    else:
        check(tmp); os.replace(tmp, CACHE)
        try:
            saved = r2_cloud.put(CACHE, KEY) and r2_cloud.put(_stamp(build), KEY + ".json")
        except OSError:
            saved = False
        if not saved: print("warning: could not save the state bundle to R2", file=sys.stderr)
        return CACHE, "mini", build
    if not r2_cloud.get_file(KEY + ".json", tmp): raise SystemExit("no state bundle in R2; failing closed")
    with open(tmp) as f: stamp = json.load(f)
    at, build = stamp["at"], stamp["ingest_build"]
    if time.time() - at > MAX_AGE_DAYS * 86400: raise SystemExit("R2 state bundle is too old; failing closed")
    if not r2_cloud.get_file(KEY, CACHE): raise SystemExit("cannot read the state bundle; failing closed")
    check(CACHE)
    return CACHE, "r2", build


def _stamp(build):
    path = CACHE + ".json"
    with open(path, "w") as f: json.dump({"at": time.time(), "ingest_build": build}, f)
    return path


if __name__ == "__main__":
    print(*sync())
