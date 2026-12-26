#!/usr/bin/env python3
"""normhash PATH... — sha256 of each canonical's decompressed bytes with only the build clock (fetched_at) masked."""
import gzip, hashlib, json, re, sys


def normhash(path):
    h, first, size = hashlib.sha256(), True, 0
    with gzip.open(path, "rb") as f:
        while True:
            b = f.read(1 << 22)
            if not b: break
            if first:
                b, n = re.subn(rb'"fetched_at":"[^"]*"', b'"fetched_at":"X"', b, count=1)
                if n != 1: raise ValueError("no fetched_at in " + path)
                first = False
            h.update(b); size += len(b)
    return h.hexdigest(), size


if __name__ == "__main__":
    for p in sys.argv[1:]:
        sha, size = normhash(p)
        print(json.dumps({"path": p, "sha": sha, "bytes": size}), flush=True)
