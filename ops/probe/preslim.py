#!/usr/bin/env python3
"""preslim RUN SCRIPTS — build the site page of every canonical in RUN/out, two at a time, into RUN/pages.

Runs in a build sandbox, beside the parser, so pages are built in parallel across sandboxes. It runs the publisher's own
slim_parsed.py and writes the sidecar publish_mini.py looks for (the canonical's sha256): publish_mini.py uses a page whose
sidecar matches and builds any other itself. A page missing here therefore costs time, never correctness.
"""
import gzip, hashlib, json, os, shutil, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor

MAX_RAW = 300 * 10**6               # larger canonicals are left to the check sandbox: two of these fit its 4 GiB


def raw_size(path):
    n = 0
    with gzip.open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            n += len(b)
            if n > MAX_RAW: break
    return n


def one(ccn, run, scripts):
    src = os.path.join(run, "out", ccn + ".json.gz")
    if raw_size(src) > MAX_RAW: return None
    tree = tempfile.mkdtemp(prefix="slim-", dir=run)
    try:
        shutil.copytree(scripts, os.path.join(tree, "scripts")); os.makedirs(os.path.join(tree, "data", "parsed"))
        os.link(src, os.path.join(tree, "data", "parsed", ccn + ".json.gz"))
        subprocess.run([sys.executable, "scripts/slim_parsed.py"], cwd=tree, env=dict(os.environ, CCNS=ccn, SLIM_MERGE_INDEX="1"),
                       check=True, capture_output=True, timeout=1800)
        with open(os.path.join(tree, "public", "data", "prices", ccn + ".json"), "rb") as f: page = f.read()
        items = json.loads(page).get("items")
        with open(src, "rb") as f: digest = hashlib.sha256(f.read()).hexdigest()
        base = os.path.join(run, "pages", ccn)
        with gzip.open(base + ".json.gz", "wb", compresslevel=1) as f: f.write(page)
        with open(base + ".slimsrc.json", "w") as f:
            json.dump({"ccn": ccn, "canonical_sha256": digest, "items": len(items) if isinstance(items, list) else None, "via": "preslim"}, f)
        return ccn
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"preslim {ccn}: {type(e).__name__}: {e}"[:300], file=sys.stderr)
        return None
    finally:
        shutil.rmtree(tree, ignore_errors=True)


def main(run, scripts):
    os.makedirs(os.path.join(run, "pages"), exist_ok=True)
    ccns = sorted(n[:-8] for n in os.listdir(os.path.join(run, "out")) if n.endswith(".json.gz"))
    with ThreadPoolExecutor(2) as ex: done = [c for c in ex.map(lambda c: one(c, run, scripts), ccns) if c]
    print(f"preslim: {len(done)} of {len(ccns)} pages")


if __name__ == "__main__":
    main(*sys.argv[1:3])
