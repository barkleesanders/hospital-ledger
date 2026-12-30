#!/usr/bin/env python3
"""sync_state — the publisher's inputs (holds, gate, verdicts, registry DB, tree scripts, publish_mini.py).

Source of record since 2026-12-29 (hl-mini-retire): this host, SOURCE (~/.local/share/hl-state), where
holds and verdicts are edited. Code comes from the deployed copy, which follows Artifacts main: the R2
guard and deny list, the identity gate and its policy, and the scripts publish_mini.py runs (CODE). Copies
of those under SOURCE are not read. Each sync packs them into one bundle and copies it to R2 (_pipeline/cloud/state.tar.gz), which is
the restore copy (`sync_state.py --restore`), never a silent fallback. Anything missing = fail closed.
Returns (local bundle path, source, this host's parser build id).
"""
import json, os, subprocess, sys, tarfile, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import r2_cloud

SOURCE = os.environ.get("HL_STATE_SOURCE") or os.path.expanduser("~/.local/share/hl-state")
INGEST = os.path.expanduser("~/.local/lib/hl-cloud/hl-ingest")
CACHE = os.path.expanduser("~/.local/share/hl-cloud/state.tar.gz")
KEY = "_pipeline/cloud/state.tar.gz"
ROOTS = ("hl-fleet/publish_mini.py", "hl-fleet/adjudicated_holds.txt", "hl-fleet/verdicts",
         "hl-publish-tree/db/hospital_ledger.db", "hl-fleet/data/header_aliases.json")
GUARD = ("hl_r2_guard.py", "hl_identity_denylist.json")
GATE_CODE = ("hl_publish_gate.py", "hl_admission.py", "hl_publish_gate_policy.json", "hl_publish_run.py")
TREE_CODE = ("slim_parsed.py", "slim_kernel.py", "slim_large.py", "canonical_stream.py", "patch_index_from_prices.py", "build_site_data.py", "make_manifest.py",
             "validate_site_data.py", "site_data_metrics.py")
CODE = {**{n: "tools/hl-r2/" for n in GUARD}, **{n: "hl-fleet/gate/" for n in GATE_CODE},
        **{n: "hl-publish-tree/scripts/" for n in TREE_CODE}}
NEEDED = {*(r for r in ROOTS if r != "hl-fleet/verdicts"), *(folder + n for n, folder in CODE.items())}


def check(path):
    with tarfile.open(path) as tf:
        missing = NEEDED - set(tf.getnames())
        if missing: raise RuntimeError(f"state bundle missing {sorted(missing)}")
        # the list beside a guard that does not read it enforces nothing (the two must land together)
        if b"load_denylist" not in tf.extractfile("tools/hl-r2/hl_r2_guard.py").read():
            raise RuntimeError("state bundle carries a guard that does not enforce the identity deny list")


def _keep(info):
    name = os.path.basename(info.name)
    return None if ".bak" in name or name == "__pycache__" or name.startswith("._") else info


def pack(out, source=None, code_dir=None):
    source = source or SOURCE
    # in the deployed copy the code sits beside this file; in a repo checkout it is in scripts/
    if code_dir is None:
        code_dir = HERE if os.path.exists(os.path.join(HERE, GUARD[0])) else os.path.join(HERE, "..", "..", "scripts")
    holds = os.path.join(source, "hl-fleet/adjudicated_holds.txt")
    if not os.path.isfile(holds) or not os.path.getsize(holds):
        raise SystemExit(f"no holds file under {source}; failing closed (restore: sync_state.py --restore)")
    with tarfile.open(out, "w:gz", dereference=True) as tf:
        for rel in ROOTS:
            tf.add(os.path.join(source, rel), arcname=rel, filter=_keep)
        for name, folder in CODE.items():
            tf.add(os.path.join(code_dir, name), arcname=folder + name)
    check(out)


def sync():
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    # one temp file per call: the consumer, the counts run and discovery can sync at the same moment
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(CACHE), suffix=".new")
    os.close(fd)
    pack(tmp)
    build = subprocess.run([INGEST, "--version"], check=True, capture_output=True, text=True, timeout=60).stdout.split()[-1]
    os.replace(tmp, CACHE)
    try:
        saved = r2_cloud.put(CACHE, KEY) and r2_cloud.put(_stamp(build), KEY + ".json")
    except OSError:
        saved = False
    if not saved: print("warning: could not save the state bundle to R2", file=sys.stderr)
    return CACHE, "oracle", build


def restore(source=None):
    """Rebuild SOURCE from the R2 copy. Refuses to write over an existing holds file."""
    source = source or SOURCE
    if os.path.exists(os.path.join(source, "hl-fleet/adjudicated_holds.txt")):
        raise SystemExit(f"{source} already has a holds file; move it aside first")
    os.makedirs(source, exist_ok=True)
    tmp = os.path.join(source, "restore.tar.gz")
    if not r2_cloud.get_file(KEY, tmp): raise SystemExit("cannot read the state bundle from R2")
    check(tmp)
    with tarfile.open(tmp) as tf:
        tf.extractall(source, members=[m for m in tf.getmembers() if not m.name.startswith("tools/")], filter="data")
    os.remove(tmp)


def _stamp(build):
    path = CACHE + ".json"
    with open(path, "w") as f: json.dump({"at": time.time(), "ingest_build": build}, f)
    return path


if __name__ == "__main__":
    restore() if "--restore" in sys.argv else print(*sync())
