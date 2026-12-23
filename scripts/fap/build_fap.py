#!/usr/bin/env python3
"""Build the financial-assistance (FAP) layer shards + bundled state-law table.

Inputs are offline research artifacts, never live fetches:
  --pilot      cleaned pilot CSV (one row per hospital; quarantined rows are
               withheld and never written to a shard)
  --state-law  hand-encoded state financial-assistance law table (JSON)
  --fairness   directory holding the shipped fairness shards + meta.json,
               used only to count badge-tier coverage against the same
               universe the hospital page renders from

Outputs:
  <out>/<ccn[:2]>.json   {ccn: {"pilot": {...}}} static assets
  <out>/meta.json        layers, sources/vintages, coverage vs universe
  --state-law-out        bundled JSON imported by src/lib/fap.ts

Badge tiers (locked 2026-12-23): the federal 501(r) badge renders only for a
corroborated nonprofit (owner-matched AND Medicare cost-report control type
"Nonprofit" AND an IRS Form 990 Schedule H EIN link). Corroborated
for-profit/government requires owner-matched, that control type, and NO
Schedule H link (a link against a for-profit/government control type is a
conflicting signal, not corroboration). Every other owner-matched hospital
is "uncorroborated"; hospitals with no owner layer (including universe
hospitals with no fairness record at all) are "unmatched". This script only
counts the tiers; src/lib/fap.ts applies the same rule at render time.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path

CCN_RE = re.compile(r"^[0-9A-Z]{6}$")
FREE_RANGE = (50, 600)
DISCOUNT_MAX = 1000

# Internal research flags must never reach the bundled table. Where the
# source text mixes a publishable rule with a verification flag, the clean
# publishable text is spelled out here; where a figure is only
# summary-sourced (Colorado payment caps), it is dropped, not quoted.
SCOPE_OVERRIDES = {
    "IL": (
        "All hospitals; hospitals that do not charge for services exempt under "
        "210 ILCS 89. Discount tiers split non-rural/non-Critical Access vs "
        "rural/Critical Access."
    ),
    "CO": (
        "Licensed general hospitals including for-profit hospitals, University "
        "of Colorado Hospital/Denver Health, freestanding emergency "
        "departments, and hospital outpatient departments."
    ),
    "MN": "Hospitals licensed under Minn. Stat. §§144.50-144.56.",
    "NV": (
        "30% discount: major hospitals. Indigent-care obligation: hospitals "
        "subject to NRS 439B.300-.340."
    ),
}
CAP_OVERRIDES = {
    "CO": None,
    "IL": (
        "Hospital shall not collect more than charges less the uninsured "
        "discount. Maximum collectible in a 12-month period is 20% of family "
        "income for an eligible patient, subject to continued eligibility "
        "(89/10(c)(1)). Asset-based exclusion from the cap permitted above "
        "600% FPL assets (metro) / 300% (Critical Access/non-metro), "
        "excluding primary residence, exempt personal property, and "
        "pension/retirement amounts."
    ),
    "ME": (
        "Payment-plan monthly cap 4% of monthly family income (non-exempt "
        "portion) for documented income at or below 400% FPL."
    ),
    "MN": (
        "§144.589: hospital must not charge a patient with annual household "
        "income under $125,000 for an uninsured service/treatment more than "
        "the lowest total amount the provider would be reimbursed from a "
        "private insurer, including cost-sharing in calculation."
    ),
    "NV": (
        "NRS 439B.260: major hospital shall reduce/discount total billed "
        "charge by at least 30% for an inpatient with no health "
        "insurance/other third-party coverage, not eligible for state/federal "
        "public assistance that would pay, who makes reasonable arrangements "
        "within 30 days after notice. No income test. NRS 439B.320: hospital "
        "shall provide without charge each fiscal year indigent inpatient "
        "care representing 0.6% of prior fiscal year net revenue."
    ),
}
# Future duties and program conditions are labelled, never presented as
# current state law.
FUTURE_NOTES = {
    "CA": (
        "Future duty, not current law: mandatory presumptive screening "
        "begins July 1, 2027 (Cal. Health & Safety Code §127406). Until "
        "then the duty above is identify-and-notify."
    ),
}
PROGRAM_NOTES = {
    "NC": (
        "The 200%/300% floor above is a condition of the state HASP "
        "Medicaid program in participating hospitals' Medical Debt "
        "Mitigation Policies — it is not a North Carolina statute. Cite "
        "the hospital's policy, not state law."
    ),
}
INTERNAL_MARKERS = (
    "not encoded",
    "not re-verified",
    "Flagged",
    "do not publish",
    "pending subsection",
    "secondary sources conflicted",
    "verify rule text",
    "not directly opened",
    "PARTIAL VERIFICATION",
)


def normalize_site(raw: str) -> str | None:
    """Hospital FAP site as listed in the filing; None when unusable."""
    s = (raw or "").strip()
    if not s or s.upper() == "NULL" or " " in s or "." not in s:
        return None
    if not re.match(r"^https?://", s, re.IGNORECASE):
        s = "https://" + s
    return s


def parse_pilot(path: Path) -> tuple[dict[str, dict], Counter]:
    """Clean pilot rows only. Quarantined rows are counted, never shipped."""
    records: dict[str, dict] = {}
    counts: Counter = Counter()
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            counts["rows"] += 1
            if row["provenance"] == "quarantined":
                counts["withheld"] += 1
                continue
            ccn = row["ccn"].strip().upper()
            if not CCN_RE.match(ccn):
                raise ValueError(f"bad CCN {ccn!r}")
            if ccn in records:
                raise ValueError(f"duplicate pilot CCN {ccn}")
            free = int(row["fpg_free_pct"])
            if not FREE_RANGE[0] <= free <= FREE_RANGE[1]:
                raise ValueError(f"{ccn}: free-care threshold {free} out of range")
            raw_discount = row["fpg_discount_pct"].strip()
            if raw_discount == "none":
                discount: int | None = None
                counts["none_tier"] += 1
            else:
                discount = int(raw_discount)
                if not free <= discount <= DISCOUNT_MAX:
                    raise ValueError(f"{ccn}: discount ceiling {discount} out of range")
            verified = row["provenance"].startswith("fap_policy_verified")
            counts["verified_overrides" if verified else "schedule_h"] += 1
            records[ccn] = {
                "pilot": {
                    "free_fpg_pct": free,
                    "discount_fpg_pct": discount,
                    "tax_year": int(row["tax_year"]),
                    "ein": row["ein"].strip(),
                    "facility": row["facility"].strip() or None,
                    "state": row["state"].strip() or None,
                    "provenance": "policy_verified" if verified else "schedule_h",
                    "fap_site": normalize_site(row["hospital_fap_site"]),
                    "propublica": row["propublica"].strip() or None,
                }
            }
    counts["shipped"] = len(records)
    return records, counts


def badge_tier(record: dict | None) -> str:
    """Same rule as src/lib/fap.ts badgeTier(); keep the two in sync."""
    if not record or not record.get("owner"):
        return "unmatched"
    control = ((record.get("finance") or {}).get("control") or "").strip()
    charity = bool(record.get("charity"))
    if control == "Nonprofit" and charity:
        return "corroborated_nonprofit"
    if control == "For-profit" and not charity:
        return "corroborated_for_profit"
    if control == "Government" and not charity:
        return "corroborated_government"
    return "uncorroborated"


def fairness_coverage(fairness_dir: Path, state_codes: set[str]) -> dict:
    meta = json.loads((fairness_dir / "meta.json").read_text())
    universe = int(meta["universe"]["hospitals"])
    tiers: Counter = Counter()
    state_hospitals: Counter = Counter()
    records = 0
    for shard in sorted(fairness_dir.glob("*.json")):
        if shard.name == "meta.json":
            continue
        for record in json.loads(shard.read_text()).values():
            records += 1
            tiers[badge_tier(record)] += 1
            if record.get("state") in state_codes:
                state_hospitals[record["state"]] += 1
    # Universe hospitals with no fairness record have no owner layer.
    tiers["unmatched"] += universe - records
    if sum(tiers.values()) != universe:
        raise ValueError(f"badge tiers {dict(tiers)} do not sum to universe {universe}")
    return {
        "universe": universe,
        "fairness_generated_at": meta["generated_at"],
        "tiers": dict(sorted(tiers.items())),
        "state_hospitals": dict(sorted(state_hospitals.items())),
    }


def clean_state_law(raw: dict) -> list[dict]:
    states = []
    for s in raw["states"]:
        code = s["state"]
        entry = {
            "state": code,
            "badge_copy": s["badge_copy"],
            "discount_ladder": s["discount_ladder"],
            "charge_cap": CAP_OVERRIDES.get(code, s["charge_cap"]),
            "scope_note": SCOPE_OVERRIDES.get(code, s["scope_note"]),
            "cite": s["cite"],
            "source_url": s["source_url"],
            "verified_date": s["verified_date"],
            "free_line_fpg_pct": s["free_line_fpg_pct"],
            "discount_ceiling_fpg_pct": s["discount_ceiling_fpg_pct"],
            "screening_duty": s["screening_duty"],
            "complaint_route": s["complaint_route"],
            "future_note": FUTURE_NOTES.get(code),
            "program_note": PROGRAM_NOTES.get(code),
        }
        blob = json.dumps(entry)
        for marker in INTERNAL_MARKERS:
            if marker in blob:
                raise ValueError(f"{code}: internal marker {marker!r} would ship")
        states.append(entry)
    return states


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pilot", required=True, type=Path)
    ap.add_argument("--state-law", required=True, type=Path)
    ap.add_argument("--fairness", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--state-law-out", required=True, type=Path)
    ap.add_argument("--generated-at", required=True, help="ISO timestamp, e.g. 2026-12-23T00:00:00Z")
    args = ap.parse_args(argv)

    records, pilot_counts = parse_pilot(args.pilot)
    states = clean_state_law(json.loads(args.state_law.read_text()))
    coverage = fairness_coverage(args.fairness, {s["state"] for s in states})
    universe = coverage["universe"]

    args.out.mkdir(parents=True, exist_ok=True)
    shards: dict[str, dict] = {}
    for ccn, record in sorted(records.items()):
        shards.setdefault(ccn[:2], {})[ccn] = record
    for prefix, shard in sorted(shards.items()):
        (args.out / f"{prefix}.json").write_text(
            json.dumps(shard, indent=1, sort_keys=True) + "\n"
        )

    def cov(n: int) -> dict:
        return {"hospitals": n, "match_rate_vs_universe": round(n / universe, 4)}

    meta = {
        "generated_at": args.generated_at,
        "universe": {"hospitals": universe, "source": "live /data/prices/index.json"},
        "layers": {
            "pilot": {
                "sources": [
                    {
                        "name": "IRS Form 990 Schedule H, Part V facility financial assistance thresholds (as reported by the filer)",
                        "vintage": "tax years as shown per hospital; pilot cleaned and sample-verified 2026-12-23",
                        "url": "https://www.irs.gov",
                    }
                ]
            },
            "badge": {
                "sources": [
                    {
                        "name": "IRC §501(r) and Reg. §1.501(r)-1 to -6 (federal financial-assistance duties of 501(c)(3) hospital organizations)",
                        "vintage": "researched 2026-12-23",
                        "url": "https://www.irs.gov",
                    },
                    {
                        "name": "Ownership, cost-report control type and Schedule H EIN link from the fairness layer",
                        "vintage": f"fairness build {coverage['fairness_generated_at'][:10]}",
                        "url": "https://hospitalledger.com/fairness-methodology",
                    },
                ]
            },
            "state_law": {
                "sources": [
                    {
                        "name": "State hospital financial-assistance statutes and agency guidance, hand-encoded per state with citation on each badge",
                        "vintage": "verified 2026-12-23",
                        "url": "https://hospitalledger.com/fairness-methodology",
                    }
                ]
            },
        },
        "coverage": {
            "pilot": cov(pilot_counts["shipped"]),
            "badge": cov(universe - coverage["tiers"]["unmatched"]),
            "state_law": cov(sum(coverage["state_hospitals"].values())),
        },
        "pilot_detail": {
            "rows_reviewed": pilot_counts["rows"],
            "shipped": pilot_counts["shipped"],
            "withheld": pilot_counts["withheld"],
            "none_tier": pilot_counts["none_tier"],
            "schedule_h": pilot_counts["schedule_h"],
            "policy_verified": pilot_counts["verified_overrides"],
        },
        "badge_tiers": coverage["tiers"],
        "state_law_detail": {
            "states": [s["state"] for s in states],
            "hospitals_by_state": coverage["state_hospitals"],
        },
        "shards": sorted(shards),
    }
    (args.out / "meta.json").write_text(json.dumps(meta, indent=1, sort_keys=True) + "\n")
    args.state_law_out.parent.mkdir(parents=True, exist_ok=True)
    args.state_law_out.write_text(
        json.dumps({"states": states}, indent=1, sort_keys=True) + "\n"
    )
    print(
        f"fap: pilot {pilot_counts['shipped']} shipped / {pilot_counts['withheld']} withheld; "
        f"badge tiers {coverage['tiers']} of {universe}; "
        f"state law {len(states)} states, {sum(coverage['state_hospitals'].values())} hospitals"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
