#!/usr/bin/env python3
"""daytona_reparse RUN_DIR [--sandboxes N] — Daytona fan-out of reparse.py (x86_64 native parser).

Shards RUN_DIR/jobs.json by declared size, one sandbox per shard, pulls canonicals,
receipts and reparse lines back into RUN_DIR. Sandboxes are always deleted. Exit 1 when any shard failed;
what the other shards built is kept (cloud_consume.build_on_daytona retries the rest once).
"""
import argparse, json, math, os, shutil, subprocess, sys, tarfile, time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hl_disk
DT = os.path.expanduser("~/tools/daytona-lane/dt")
LIB = os.path.expanduser("~/.local/lib/hl-cloud")
GIB = 1024**3
# measured 2026-12-29, parser c2ac70dd9fe338fb: 4,405,297,152 bytes of work disk at the peak for a 3,442,779,351-byte
# CSV (1.28 x). The parser stops a build when its work disk has under 1 GiB free.
WORK_FACTOR, WORK_FLOOR = 1.3, GIB
SLIM = ("slim_parsed.py", "slim_kernel.py", "canonical_stream.py", "site_data_metrics.py")    # what preslim.py runs
LARGE = 8 * 10**6                 # bytes; see split()
DISK, MEM = 5, 4                  # dt's default sandbox (GiB); the image and tools take under 1 GiB of the disk
MAX_DISK = 10                     # Daytona refuses more for one sandbox ("maximum allowed per sandbox", 2026-12-31)
BUILD_S = 4500                    # one hung file ends at the parser's own 3600 s limit, before this
QUOTA_WAIT = 600                  # seconds to queue when the Daytona quota is full
SETUP = ("apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends curl ca-certificates procps >/dev/null && "
         "mkdir -p /app /data/run /dev/shm/vol && tar xzf /tmp/app.tgz -C /app && "
         "ln -s /data /dev/shm/vol/Share && ln -s /dev/shm/vol /Volumes")
# the parser's 8 GiB internal floor is a Mac SSD rule; a 5 GiB sandbox sets it through the parser's own `run` command
WRAP = ('#!/bin/sh\n[ "$1" = build ] || exec /app/hl-ingest.x86_64 "$@"\nshift\n'
        'exec /app/hl-ingest.x86_64 run --min-free-gib 1 -- /app/hl-ingest.x86_64 build-worker "$@"\n')


def script(name):
    """A gate or publisher script: beside this file in the deployed copy, in scripts/ in a checkout."""
    here = os.path.join(HERE, name)
    return here if os.path.exists(here) else os.path.join(HERE, "..", "..", "scripts", name)


def build_need(size):
    """Work-disk bytes a build of `size` source bytes needs."""
    return int(size * WORK_FACTOR) + WORK_FLOOR


def disk_gib(size):
    """Sandbox disk for a shard of `size` source bytes: the build, or the shipped tar beside the unpacked
    sources (a ZIP source does not shrink), plus 1 GiB for the image and tools. The largest source
    cloud_consume.fit_build() lets through (4.6 GiB) fits MAX_DISK."""
    return min(MAX_DISK, max(DISK, 1 + math.ceil(max(build_need(size), 2 * size) / GIB)))


def shape(size, mem=MEM):
    """`dt create` arguments. dt wants a true reason for anything over its default."""
    disk, why = disk_gib(size), []
    if mem > MEM:
        disk = min(MAX_DISK, disk + DISK)
        why.append("oom-retry: hl-ingest ran out of memory or disk in the first sandbox")
    elif disk > DISK: why.append(f"disk: {size} source bytes need {disk} GiB to unpack and build")
    return ["--disk", str(disk), "--mem", str(mem), *(["--reason", why[0]] if why else [])]


def shard(jobs, n):
    bins = [[0, []] for _ in range(n)]
    for j in sorted(jobs, key=lambda j: -(j.get("total") or 0)):
        b = min(bins, key=lambda b: (b[0], len(b[1])))
        b[0] += j.get("total") or 0; b[1].append(j)
    return [b[1] for b in bins if b[1]]


def split(jobs, srcdir):
    """(large, small) fetched sources. A large one is sent as it is: gzip of 1 GB held this two-core host for six
    minutes, the network moves it in under one. Small ones share one archive, as every transfer costs about a second."""
    sizes = {j["ccn"]: os.path.getsize(p) for j in jobs for p in [os.path.join(srcdir, j["ccn"])] if os.path.exists(p)}
    return [c for c, n in sizes.items() if n >= LARGE], [c for c, n in sizes.items() if n < LARGE]


def one(i, jobs, run, app, validate, srcdir, mem=MEM):
    d = os.path.join(run, f"sb{i}"); os.makedirs(d, exist_ok=True)
    env = dict(os.environ, DT_STATE_DIR=os.path.join(d, "dt"))
    log = open(os.path.join(d, "dt.log"), "w")

    def dt(*a):
        r = subprocess.run([DT, *a], env=env, capture_output=True, text=True, timeout=BUILD_S + 100)
        log.write(f"$ {a[:2]}\n{r.stdout[-20000:]}{r.stderr[-4000:]}\n"); log.flush()
        if r.returncode: raise RuntimeError(f"dt {a[0]} rc={r.returncode}: {(r.stderr or r.stdout)[-300:]}")
        return r.stdout

    size = sum(j.get("total") or 0 for j in jobs)
    t = {"sandbox": i, "jobs": len(jobs), "bytes": size, "shape": shape(size, mem)[:4]}
    tar = os.path.join(d, "src.tar.gz")
    try:
        t0 = time.time()
        dt("create", "--lane", f"hl-reparse-{i}", "--image", "python:3.12-slim-bookworm",
           "--wait", str(QUOTA_WAIT), *shape(size, mem))
        dt("put", app, "/tmp/app.tgz"); dt("exec", SETUP)
        with open(os.path.join(d, "jobs.json"), "w") as f: json.dump(jobs, f)
        dt("put", os.path.join(d, "jobs.json"), "/data/run/jobs.json")
        if srcdir:                                       # sources fetched by this host
            large, small = split(jobs, srcdir)
            hl_disk.claim(d, sum(os.path.getsize(os.path.join(srcdir, c)) for c in small), "the packed small sources")
            with tarfile.open(tar, "w:gz", compresslevel=1) as tf:
                for c in small: tf.add(os.path.join(srcdir, c), "src/" + c)
            dt("put", tar, "/tmp/src.tar.gz"); dt("exec", "mkdir -p /data/run/src && tar xzf /tmp/src.tar.gz -C /data/run && rm /tmp/src.tar.gz")
            os.remove(tar); hl_disk.release(d)
            for c in large: dt("put", os.path.join(srcdir, c), "/data/run/src/" + c)
        t["setup_s"] = round(time.time() - t0, 1); t1 = time.time()
        try:
            dt("exec", "cd /app && HL_INGEST=/app/wrap.sh python3 reparse.py /Volumes/Share/run --jobs 2"
               + ("" if validate else " --no-validate"), "--timeout", str(BUILD_S))
        except Exception as e:                           # reparse.jsonl names each finished file: keep those
            t["error"] = str(e)[:300]
            dt("exec", "pkill -9 -f 'reparse[.]py'; pkill -9 hl-ingest; sleep 1; test -s /data/run/reparse.jsonl")
        t["run_s"] = round(time.time() - t1, 1); t1 = time.time()
        if "error" not in t:                             # optional: the check sandbox builds any page missing here
            try: dt("exec", "cd /app && python3 preslim.py /data/run /app/scripts", "--timeout", "1800")
            except Exception as e: t["pages_error"] = str(e)[:200]
            t["pages_s"] = round(time.time() - t1, 1)
        said = dt("exec", "cd /data/run && mkdir -p pages && tar cf /tmp/out.tar reparse.jsonl out pages && echo out-bytes=$(stat -c %s /tmp/out.tar)")
        hl_disk.claim(d, 2 * hl_disk.told(said, "out-bytes"), "the built pages and their archive")
        dt("get", "/tmp/out.tar", os.path.join(d, "out.tar"))
        with tarfile.open(os.path.join(d, "out.tar")) as tf: tf.extractall(d, filter="data")
        os.remove(os.path.join(d, "out.tar"))
    except Exception as e:
        t.setdefault("error", str(e)[:300])
        if isinstance(e, hl_disk.NoRoom):                # cloud_consume passes this on: the pages lose no try
            with open(os.path.join(d, "no-room"), "w") as f: f.write(str(e))
        if os.path.exists(os.path.join(d, "reparse.jsonl")): os.remove(os.path.join(d, "reparse.jsonl"))    # half unpacked: no result
        for n in ("out", "pages"): shutil.rmtree(os.path.join(d, n), ignore_errors=True)
    finally:
        for n in ("src.tar.gz", "out.tar"):
            if os.path.exists(os.path.join(d, n)): os.remove(os.path.join(d, n))
        hl_disk.release(d)
        try: dt("delete")
        except Exception as e: t["delete_error"] = str(e)[:200]
    return t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run"); ap.add_argument("--sandboxes", type=int, default=4)
    ap.add_argument("--no-validate", action="store_true")
    ap.add_argument("--aliases", required=True, help="header_aliases.json from the publisher state bundle")
    ap.add_argument("--src-dir", help="directory of already fetched sources named by CCN")
    ap.add_argument("--mem", type=int, default=MEM, help="sandbox memory in GiB; over the default only to retry a build that ran out")
    a = ap.parse_args()
    run = os.path.abspath(a.run)
    with open(os.path.join(run, "jobs.json")) as f: jobs = json.load(f)
    for j in jobs:                                       # the declared size is a guess; the fetched file is not
        p = os.path.join(a.src_dir or "", j["ccn"])
        if a.src_dir and os.path.exists(p): j["total"] = os.path.getsize(p)
    app = os.path.join(run, "app.tgz")
    wrap = os.path.join(run, "wrap.sh")
    with open(wrap, "w") as f: f.write(WRAP)
    os.chmod(wrap, 0o755)
    with tarfile.open(app, "w:gz") as tf:
        for n in ("reparse.py", "mini_consume.py", "normhash.py", "preslim.py", "source_check.py", "reviewed_dates.json"):
            tf.add(os.path.join(HERE, n), n)
        for n in SLIM: tf.add(script(n), "scripts/" + n)
        tf.add(a.aliases, "header_aliases.json")
        tf.add(os.path.join(LIB, "hl-ingest.x86_64"), "hl-ingest.x86_64")
        tf.add(wrap, "wrap.sh")
    t0 = time.time()
    shards = shard(jobs, a.sandboxes)
    with ThreadPoolExecutor(len(shards)) as ex:
        ts = list(ex.map(lambda x: one(x[0], x[1], run, app, not a.no_validate, a.src_dir, a.mem), enumerate(shards)))
    os.remove(app)
    out = {"wall_s": round(time.time() - t0, 1), "sandboxes": ts}
    with open(os.path.join(run, "daytona.json"), "w") as f: json.dump(out, f, indent=1)
    print(json.dumps(out))
    if any("error" in t for t in ts): sys.exit(1)        # the caller retries what has no result


if __name__ == "__main__":
    main()
