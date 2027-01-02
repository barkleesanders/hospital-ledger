#!/usr/bin/env python3
"""Static query-site counter for the CI60 database leg (adopted 2027-01-02).

Counts SQL execution sites per query file (endpoint = file path) and writes
ci60/query-counts.json. The gate compares it with
ci60/query-counts.baseline.json; an increase refuses until the baseline is
updated in a reviewed diff. Static sites, not runtime queries: this catches
query-surface growth in a change, it does not measure N+1 at runtime.
"""
import json, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUERY_RE = re.compile(
    r"(^|/)(queries|repositories|repository|dao|src|workers?|app|lib|server)/.*\.(ts|js|mjs|py)$"
    r"|(^|/)[^/]*queries[^/]*\.(ts|js|py|sql)$", re.I)
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|fixtures?|e2e)/|\.(test|spec)\.", re.I)
SITE_RE = re.compile(
    r"\.prepare\s*\(|\.exec\s*\(|\.execute\s*\(|\.query\s*\(|\.batch\s*\("
    r"|\bsql\s*`|cursor\.execute\s*\(|\.raw\s*\(")
SKIP = {"node_modules", ".git", ".wrangler", "dist", "__pycache__"}

counts = {}
for root, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d not in SKIP]
    for f in files:
        rel = os.path.relpath(os.path.join(root, f), ROOT).replace(os.sep, "/")
        if not QUERY_RE.search(rel) or TEST_RE.search(rel):
            continue
        try:
            text = open(os.path.join(root, f), encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        n = len(SITE_RE.findall(text))
        if n:
            counts[rel] = n
if not counts:
    counts = {"__no_query_files__": 0}
out = os.path.join(ROOT, "ci60", "query-counts.json")
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w", encoding="utf-8") as fh:
    json.dump({"counts": dict(sorted(counts.items())),
               "method": "static query sites per query file (ci60/count-queries.py)"},
              fh, indent=2)
    fh.write("\n")
print(f"query-counts: {len(counts)} endpoint(s), {sum(counts.values())} site(s) -> ci60/query-counts.json")
