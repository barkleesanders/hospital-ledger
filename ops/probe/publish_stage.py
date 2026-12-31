#!/usr/bin/env python3
"""publish_stage RUN [--live | --resume] — inside the cloud container: the Mini consumer, unmodified, fed prebuilt canonicals.

mini_consume.main() does the validate, publisher dry run, diff check, publish and live
read-back exactly as on the Mini (it runs publish_mini.py from $HOME/hl-fleet, whose R2
tool is r2_cloud.py). This wrapper adds the R2 publish lock and the manifest etag for
compare-and-swap, and the restore preflight (restore_preflight.py). RUN holds jobs.json, reparse.jsonl and prebuilt/.
"""
import json, os, shutil, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mini_consume as mc
import r2_cloud
import reparse_gate
import restore_preflight

run = os.path.abspath(sys.argv[1])
with open(os.path.join(run, "reparse.jsonl")) as f:
    built = {r["ccn"]: r for r in map(json.loads, f)}


def fetch(job, run):
    r = built.get(job["ccn"], {"defer": "no reparse result"})
    if "skip" in r: return {"skip": r["skip"]}
    open(os.path.join(run, "src", job["ccn"]), "w").close()      # main() removes it after "build"
    return {"bytes": r.get("bytes", 0), "fetch_s": r.get("fetch_s")}


def build(job, run):
    ccn = job["ccn"]; r = built.get(ccn, {})
    for k in ("skip", "defer"):
        if k in r: return {k: r[k]}
    if "norm_sha" not in r: return {"defer": "no reparse result"}
    for name in (ccn + ".json.gz", ccn + ".rust-receipt.json"):
        shutil.copy2(os.path.join(run, "prebuilt", name), os.path.join(run, "out", name))
    return {"build_s": r.get("build_s")}


upload = mc.upload


def upload_recorded(run, *args):
    # the container is disposable: an interrupted publish is resumed from this copy
    if not r2_cloud.put(os.path.join(run, "pending.json"), f"_pipeline/staging/{os.environ['HL_RUN_ID']}/pending.json"):
        raise SystemExit("cannot record the pending publish; nothing uploaded")
    if not r2_cloud.lock("acquire", owner, 7200):      # the dry runs may have outlived the first lease
        raise SystemExit("lost the publish lock; nothing uploaded")
    return upload(run, *args)


mc.fetch, mc.build, mc.upload = fetch, build, upload_recorded
if os.environ.get("HL_SITE_URL"):                        # daytona_publish.py: a snapshot of the live files, on this machine only
    if not os.environ["HL_SITE_URL"].startswith("http://127.0.0.1:"): sys.exit("HL_SITE_URL is only for the local snapshot")
    mc.SITE = os.environ["HL_SITE_URL"]
    mc.os.path.ismount = lambda p: os.path.isdir(p)      # the sandbox's /Volumes/Share is its own disk
# Restores only: the guard is asked per CCN before the upload. A CCN it would refuse is held and dropped
# (one refusal no longer fails the batch); a stored denied pair is exempted by name (restore_preflight.py).
mc.diff_check = restore_preflight.wrap(mc.diff_check, os.path.join(os.path.expanduser("~"), "tools", "hl-r2"), r2_cloud.guard_fetch, os.environ, mc.log)
# Re-runs of live pages: hold anything lost or unchanged, keep a rollback copy. Not on a resume: part of
# the batch may already be uploaded, and its rollback copy must not be replaced by the new page.
if "--resume" not in sys.argv:
    mc.diff_check = reparse_gate.wrap(mc.diff_check, run, os.environ["HL_RUN_ID"], r2_cloud.guard_fetch, r2_cloud.put,
                                    restore_preflight.load_guard(os.path.join(os.path.expanduser("~"), "tools", "hl-r2")), mc.log)
owner = "hl-cloud-" + os.environ["HL_RUN_ID"]           # stable, so a resume re-takes its own lock
if not r2_cloud.lock("acquire", owner, 7200):
    sys.exit("publish lock held elsewhere; nothing done")
try:
    os.environ["HL_LOCK_OWNER"] = owner
    os.environ["HL_CAS_FILE"] = cas = os.path.join(run, "cas.json")
    with open(cas, "w") as f: json.dump({"meta/manifest.json": r2_cloud.etag("meta/manifest.json")}, f)
    sys.argv = ["mini_consume.py", run] + [a for a in sys.argv[2:] if a in ("--live", "--resume")]
    rc = mc.main()
finally:
    r2_cloud.lock("release", owner)
sys.exit(rc)
