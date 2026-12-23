#!/usr/bin/env python3
"""Build the financial-assistance (FAP) layer shards + bundled state-law table.

Inputs are offline research artifacts, never live fetches:
  --pilot       cleaned pilot CSV (one row per hospital; quarantined rows are
                withheld and never written to a shard)
  --schedule-h  Schedule H bulk-ingest JSON ({by_ccn: {...}} from IRS TEOS
                Form 990 Schedule H Part V, facility-matched to CCNs).
                Optional: without it the build is pilot-only.
  --state-law   hand-encoded state financial-assistance law table (JSON)
  --fairness    directory holding the shipped fairness shards + meta.json,
                used only to count badge-tier coverage against the same
                universe the hospital page renders from

Merge rule (locked 2026-12-23): pilot values win on conflict — the pilot
rows are human-verified — and Schedule H fills the rest. For a pilot
hospital that also matched Schedule H, the pilot thresholds, tax year and
provenance ship, enriched with the filing's criteria flags, FAP /
application / summary links and AGB method. A quarantined pilot row ships
nothing of its own; a Schedule H match for that CCN may still ship.

Null handling: a missing/quarantined threshold is omitted (null), never
fabricated and never zero. discount_tier keeps the three states distinct:
"reported" (numeric ceiling), "none" (pilot-verified: no separate
discounted tier above free care), "not_reported" (filing gave no usable
discounted-care ceiling). Raw "See Part V..." strings in URL fields are
never rendered as links; only parseable URLs ship.

Outputs:
  <out>/<ccn[:2]>.json   {ccn: {"terms": {...}}} static assets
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
from urllib.parse import urlparse

CCN_RE = re.compile(r"^[0-9A-Z]{6}$")
FREE_RANGE = (50, 600)
# Schedule H ingest gates free care at 41-600% FPG; values outside the
# gated range are quarantined upstream and omitted here, never coerced.
SCHEDULE_H_FREE_RANGE = (41, 600)
DISCOUNT_MAX = 1000

# Schedule H Part V Section B eligibility-criteria indicators, in display
# order. Only a true indicator ships as a flag; false/absent renders
# nothing (the filing did not report that criterion).
CRITERIA_FIELDS = (
    ("FPGFamilyIncmLmtFreeDscntInd", "family_income"),
    ("AssetLevelCriteriaInd", "asset_level"),
    ("MedicalIndigencyCriteriaInd", "medical_indigency"),
    ("InsuranceStatusCriteriaInd", "insurance_status"),
    ("UnderinsuranceStatCriteriaInd", "underinsurance_status"),
    ("ResidencyCriteriaInd", "residency"),
)

# Amounts-generally-billed method from the filing's raw indicators. The
# ingest's coarse agb_method folds the look-back variants into
# "other_or_unstated"; the raw indicators distinguish them, so they win.
AGB_RAW_FIELDS = (
    ("LookBackMedicarePrivateInd", "look_back_medicare_private"),
    ("LookBackMedicaidMedcrPrvtInd", "look_back_medicaid_medicare_private"),
    ("LookBackMedicareInd", "look_back_medicare"),
    ("ProspectiveMedicareMedicaidInd", "prospective_medicare_medicaid"),
    ("ProspectiveMedicareInd", "prospective_medicare"),
)
AGB_METHOD_FALLBACK = {
    "look_back_medicare_private": "look_back_medicare_private",
    "prospective_medicare": "prospective_medicare_medicaid",
}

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


def normalize_url(raw: str | None) -> str | None:
    """A filing-listed URL, or None when it is not a parseable link.

    Filings routinely put "See Part V, Section C" or similar prose in URL
    fields; anything with whitespace, no dotted host, or a non-http(s)
    scheme is dropped, never rendered as a link. A bare host/path gets an
    https scheme; the path is preserved as filed.
    """
    s = (raw or "").strip()
    if not s or s.upper() == "NULL" or any(ch.isspace() for ch in s):
        return None
    if not re.match(r"^https?://", s, re.IGNORECASE):
        if "://" in s:
            return None
        s = "https://" + s
    parsed = urlparse(s)
    host = parsed.hostname or ""
    if parsed.scheme.lower() not in ("http", "https") or "." not in host:
        return None
    return s


def normalize_site(raw: str) -> str | None:
    """Hospital FAP site as listed in the filing; None when unusable."""
    return normalize_url(raw)


def empty_terms() -> dict:
    return {
        "free_fpg_pct": None,
        "discount_fpg_pct": None,
        "discount_tier": "not_reported",
        "tax_year": None,
        "tax_year_end": None,
        "ein": None,
        "facility": None,
        "state": None,
        "provenance": None,
        "criteria": [],
        "agb_method": None,
        "fap_url": None,
        "application_url": None,
        "summary_url": None,
        "fap_site": None,
        "propublica": None,
        "schedule_h_object_id": None,
    }


def displayable(terms: dict) -> bool:
    """A record ships only if it carries something honest to render."""
    return any(
        [
            terms["free_fpg_pct"] is not None,
            terms["discount_fpg_pct"] is not None,
            terms["criteria"],
            terms["agb_method"],
            terms["fap_url"],
            terms["application_url"],
            terms["summary_url"],
            terms["fap_site"],
        ]
    )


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
            terms = empty_terms()
            terms.update(
                {
                    "free_fpg_pct": free,
                    "discount_fpg_pct": discount,
                    "discount_tier": "none" if discount is None else "reported",
                    "tax_year": int(row["tax_year"]),
                    "ein": row["ein"].strip() or None,
                    "facility": row["facility"].strip() or None,
                    "state": row["state"].strip() or None,
                    "provenance": (
                        "policy_verified" if verified else "pilot_schedule_h"
                    ),
                    "fap_site": normalize_site(row["hospital_fap_site"]),
                    "propublica": normalize_url(row["propublica"]),
                }
            )
            records[ccn] = terms
    counts["shipped"] = len(records)
    return records, counts


def _pct(value, lo: int, hi: int) -> int | float | None:
    """A gated %FPG value, or None when missing/quarantined/out of range."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not lo <= number <= hi:
        return None
    return int(number) if number.is_integer() else number


def parse_schedule_h(path: Path) -> tuple[dict[str, dict], Counter]:
    """Schedule H bulk-ingest records keyed by CCN, gated per term.

    A quarantined or missing threshold omits that term only; the rest of
    the filing (criteria, links, AGB method) still ships. Records with
    nothing displayable are counted and dropped.
    """
    payload = json.loads(path.read_text())
    by_ccn = payload["by_ccn"] if isinstance(payload, dict) else {}
    records: dict[str, dict] = {}
    counts: Counter = Counter()
    for ccn_raw, row in by_ccn.items():
        counts["matched"] += 1
        ccn = str(ccn_raw).strip().upper()
        if not CCN_RE.match(ccn):
            counts["bad_ccn_dropped"] += 1
            continue
        free = _pct(row.get("free_fpg_pct"), *SCHEDULE_H_FREE_RANGE)
        discount = _pct(row.get("discount_fpg_pct"), SCHEDULE_H_FREE_RANGE[0], DISCOUNT_MAX)
        if row.get("free_fpg_pct") is not None and free is None:
            counts["free_quarantined_omitted"] += 1
        if row.get("discount_fpg_pct") is not None and discount is None:
            counts["discount_quarantined_omitted"] += 1
        if free is not None and discount is not None and discount < free:
            # A discounted ceiling below the free threshold cannot be
            # rendered as filed; omit the discount term, keep free care.
            discount = None
            counts["discount_below_free_omitted"] += 1
        criteria_raw = row.get("criteria") or {}
        criteria = [
            label
            for field, label in CRITERIA_FIELDS
            if criteria_raw.get(field) is True
        ]
        agb_raw = row.get("agb_raw") or {}
        agb_method = next(
            (label for field, label in AGB_RAW_FIELDS if agb_raw.get(field) is True),
            AGB_METHOD_FALLBACK.get(row.get("agb_method") or ""),
        )
        tax_year_end = (row.get("tax_year_end") or "").strip() or None
        terms = empty_terms()
        terms.update(
            {
                "free_fpg_pct": free,
                "discount_fpg_pct": discount,
                "discount_tier": "reported" if discount is not None else "not_reported",
                "tax_year": int(tax_year_end[:4]) if tax_year_end else None,
                "tax_year_end": tax_year_end,
                "ein": (row.get("ein") or "").strip() or None,
                "facility": (row.get("facility") or "").strip() or None,
                "state": (row.get("state") or "").strip() or None,
                "provenance": "schedule_h",
                "criteria": criteria,
                "agb_method": agb_method,
                "fap_url": normalize_url(row.get("fap_url")),
                "application_url": normalize_url(row.get("application_url")),
                "summary_url": normalize_url(row.get("summary_url")),
                "schedule_h_object_id": (row.get("source") or {}).get("object_id"),
            }
        )
        if not displayable(terms):
            counts["nothing_displayable_dropped"] += 1
            continue
        records[ccn] = terms
    counts["displayable"] = len(records)
    return records, counts


def merge_terms(
    pilot: dict[str, dict], schedule_h: dict[str, dict]
) -> tuple[dict[str, dict], Counter]:
    """Pilot wins on conflict; Schedule H fills the rest (see module doc)."""
    merged: dict[str, dict] = {}
    counts: Counter = Counter()
    for ccn, terms in pilot.items():
        record = dict(terms)
        filing = schedule_h.get(ccn)
        if filing:
            counts["pilot_enriched"] += 1
            for field in (
                "criteria",
                "agb_method",
                "fap_url",
                "application_url",
                "summary_url",
                "tax_year_end",
                "schedule_h_object_id",
            ):
                if not record.get(field) and filing.get(field):
                    record[field] = filing[field]
            if not record.get("ein"):
                record["ein"] = filing.get("ein")
        merged[ccn] = record
    for ccn, terms in schedule_h.items():
        if ccn not in merged:
            merged[ccn] = dict(terms)
            counts["schedule_h_only"] += 1
    counts["records"] = len(merged)
    counts["with_thresholds"] = sum(
        1
        for t in merged.values()
        if t["free_fpg_pct"] is not None or t["discount_fpg_pct"] is not None
    )
    counts["free_reported"] = sum(
        1 for t in merged.values() if t["free_fpg_pct"] is not None
    )
    counts["discount_reported"] = sum(
        1 for t in merged.values() if t["discount_tier"] == "reported"
    )
    counts["none_tier"] = sum(
        1 for t in merged.values() if t["discount_tier"] == "none"
    )
    counts["discount_not_reported"] = sum(
        1 for t in merged.values() if t["discount_tier"] == "not_reported"
    )
    counts["criteria"] = sum(1 for t in merged.values() if t["criteria"])
    counts["agb_method"] = sum(1 for t in merged.values() if t["agb_method"])
    for field in ("fap_url", "application_url", "summary_url"):
        counts[field] = sum(1 for t in merged.values() if t[field])
    return merged, counts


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
    ap.add_argument("--schedule-h", type=Path, default=None)
    ap.add_argument("--state-law", required=True, type=Path)
    ap.add_argument("--fairness", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--state-law-out", required=True, type=Path)
    ap.add_argument("--generated-at", required=True, help="ISO timestamp, e.g. 2026-12-23T00:00:00Z")
    args = ap.parse_args(argv)

    pilot_records, pilot_counts = parse_pilot(args.pilot)
    if args.schedule_h:
        schedule_h_records, schedule_h_counts = parse_schedule_h(args.schedule_h)
    else:
        schedule_h_records, schedule_h_counts = {}, Counter()
    records, terms_counts = merge_terms(pilot_records, schedule_h_records)
    states = clean_state_law(json.loads(args.state_law.read_text()))
    coverage = fairness_coverage(args.fairness, {s["state"] for s in states})
    universe = coverage["universe"]

    args.out.mkdir(parents=True, exist_ok=True)
    # Clear stale shards so a prefix that empties out cannot keep serving
    # the previous build's records.
    for stale in args.out.glob("*.json"):
        stale.unlink()
    shards: dict[str, dict] = {}
    for ccn, terms in sorted(records.items()):
        shards.setdefault(ccn[:2], {})[ccn] = {"terms": terms}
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
            "terms": {
                "sources": [
                    {
                        "name": "IRS Form 990 Schedule H, Part V facility financial assistance terms (as reported by the filer): thresholds, eligibility criteria, policy/application/summary links, amounts-generally-billed method",
                        "vintage": "tax years as shown per hospital; Schedule H bulk ingest built 2026-12-23 from IRS TEOS filings matched to CMS Certification Numbers",
                        "url": "https://www.irs.gov/charities-non-profits/form-990-series-downloads",
                    },
                    {
                        "name": "Cleaned pilot thresholds (human-verified sample; pilot values win where both sources cover a hospital)",
                        "vintage": "tax years as shown per hospital; pilot cleaned and sample-verified 2026-12-23",
                        "url": "https://www.irs.gov",
                    },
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
            "terms": cov(terms_counts["with_thresholds"]),
            "pilot": cov(pilot_counts["shipped"]),
            "badge": cov(universe - coverage["tiers"]["unmatched"]),
            "state_law": cov(sum(coverage["state_hospitals"].values())),
        },
        "terms_detail": {
            "records": terms_counts["records"],
            "with_thresholds": terms_counts["with_thresholds"],
            "free_reported": terms_counts["free_reported"],
            "discount_reported": terms_counts["discount_reported"],
            "none_tier": terms_counts["none_tier"],
            "discount_not_reported": terms_counts["discount_not_reported"],
            "criteria": terms_counts["criteria"],
            "agb_method": terms_counts["agb_method"],
            "fap_links": terms_counts["fap_url"],
            "application_links": terms_counts["application_url"],
            "summary_links": terms_counts["summary_url"],
            "pilot_records": pilot_counts["shipped"],
            "pilot_enriched_with_schedule_h": terms_counts["pilot_enriched"],
            "schedule_h_only_records": terms_counts["schedule_h_only"],
        },
        "schedule_h_detail": {
            "matched_ccns": schedule_h_counts["matched"],
            "displayable_records": schedule_h_counts["displayable"],
            "nothing_displayable_dropped": schedule_h_counts[
                "nothing_displayable_dropped"
            ],
            "non_routable_ccn_dropped": schedule_h_counts["bad_ccn_dropped"],
            "free_quarantined_omitted": schedule_h_counts[
                "free_quarantined_omitted"
            ],
            "discount_quarantined_omitted": schedule_h_counts[
                "discount_quarantined_omitted"
            ],
            "discount_below_free_omitted": schedule_h_counts[
                "discount_below_free_omitted"
            ],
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
        f"fap: terms {terms_counts['with_thresholds']} with thresholds / "
        f"{terms_counts['records']} records (pilot {pilot_counts['shipped']} shipped / "
        f"{pilot_counts['withheld']} withheld, schedule_h_only "
        f"{terms_counts['schedule_h_only']}); "
        f"badge tiers {coverage['tiers']} of {universe}; "
        f"state law {len(states)} states, {sum(coverage['state_hospitals'].values())} hospitals"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
