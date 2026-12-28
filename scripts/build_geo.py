#!/usr/bin/env python3
"""Add CCNs that have live prices but no geography to public/data/hospital-geo.json.

Geography comes only from CMS Provider Data files (CCN, City/Town, State). Existing
entries are never changed, and a CCN that no file lists is left out: the directory
then takes its state from the CCN prefix (src/lib/ccn-state.ts).

Usage: build_geo.py <live-prices-index.json> <cms-general-info.csv>...
"""
import csv
import json
import sys
from pathlib import Path

GEO = Path(__file__).resolve().parents[1] / "public" / "data" / "hospital-geo.json"


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    cms = {}
    for path in argv[1:]:
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
            for row in csv.DictReader(f):
                ccn = row.get("Facility ID") or row.get("CMS Certification Number (CCN)")
                city, state = (row.get("City/Town") or "").strip(), (row.get("State") or "").strip()
                if ccn and city and state:
                    cms.setdefault(ccn, [city, state])
    with open(argv[0], encoding="utf-8") as f:
        indexed = [str(h["ccn"]) for h in json.load(f)["hospitals"]]
    geo = json.loads(GEO.read_text(encoding="utf-8"))
    added = {c: cms[c] for c in indexed if c not in geo and c in cms}
    geo.update(added)
    GEO.write_text(json.dumps(geo, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    left = sum(c not in geo for c in indexed)
    print(f"indexed={len(indexed)} added={len(added)} without_geo_entry={left}")


if __name__ == "__main__":
    main(sys.argv[1:])
