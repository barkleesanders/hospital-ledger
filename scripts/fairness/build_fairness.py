#!/usr/bin/env python3
"""Build the Hospital Ledger fairness dataset from federal primary sources.

Output: public/data/fairness/<p>.json shards ({ccn: record}, p = first two
characters of the CCN, i.e. the CMS state code) plus public/data/fairness/meta.json
(sources, vintages, coverage against the live price index, state medians).

The dataset is a static Worker asset. It never touches R2, the price pipeline,
or any frozen script. A hospital with no fairness record renders exactly as before.

Layers (see ops/fairness-layers.md):
  quality  L2  CMS Care Compare Hospital General Information + FY HAC Reduction Program
  cmp      L3  CMS Hospital Price Transparency enforcement actions (CMP notices)
  finance  L1  CMS Hospital Provider Cost Report (HCRIS 2552-10), cross-checked to raw HCRIS
  drg      L4  Medicare Inpatient Hospitals by Provider and Service
  owner    L5  Medicare FFS Hospital All Owners (PECOS) + HCRIS S-2 home office
  nearby   L7  HRSA Health Center Service Delivery and Look-Alike Sites
  charity  L6a IRS Form 990 Schedule H (via Openpipe Health's extraction, sample-verified)

Usage:
  python3 scripts/fairness/build_fairness.py --raw <dir> --layers quality,cmp [--out public/data/fairness]
Requires: python3 (stdlib) and the duckdb CLI for parquet inputs.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html as htmlmod
import json
import math
import os
import re
import statistics
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
CCN_RE = re.compile(r"^[0-9A-Z]{6}$")
ALL_LAYERS = ["quality", "cmp", "finance", "drg", "owner", "nearby", "charity"]

csv.field_size_limit(10_000_000)


def sha256(path: Path) -> str:
	h = hashlib.sha256()
	with open(path, "rb") as f:
		for chunk in iter(lambda: f.read(1 << 20), b""):
			h.update(chunk)
	return h.hexdigest()


def num(v: str | None) -> float | None:
	if v is None:
		return None
	v = str(v).strip().replace(",", "")
	if v == "" or v.upper() in ("NA", "N/A", "NOT AVAILABLE", "NULL"):
		return None
	try:
		return float(v)
	except ValueError:
		return None


def rows(path: Path):
	with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
		yield from csv.DictReader(f)


def duck_rows(sql: str):
	"""Run a duckdb query and yield dict rows (CSV transport, all text)."""
	out = subprocess.run(
		["duckdb", "-csv", "-c", sql], check=True, capture_output=True, text=True
	).stdout
	yield from csv.DictReader(out.splitlines())


def r0(x: float | None, nd: int = 0):
	if x is None:
		return None
	return round(x, nd) if nd else int(round(x))


def median(vals):
	vals = [v for v in vals if v is not None]
	return statistics.median(vals) if vals else None


# --------------------------------------------------------------------------- L2


def build_quality(raw: Path, U: set[str]):
	hgi = {r["Facility ID"]: r for r in rows(raw / "hgi.csv")}
	hac = {r["Facility ID"]: r for r in rows(raw / "hac_fy2026.csv")}
	out = {}
	for ccn in U:
		h = hgi.get(ccn)
		a = hac.get(ccn)
		if not h and not a:
			continue
		rec = {}
		if h:
			rating = h.get("Hospital overall rating", "").strip()
			rec["star"] = int(rating) if rating.isdigit() else None
			rec["type"] = h.get("Hospital Type") or None
		if a:
			pr = (a.get("Payment Reduction") or "").strip()
			rec["hac_fy"] = int(a.get("Fiscal Year") or 2026)
			rec["hac_penalty"] = True if pr == "Yes" else False if pr == "No" else None
		out[ccn] = rec
	return out


# --------------------------------------------------------------------------- L3

CMP_AMOUNT_RE = re.compile(r"(?:total|subsequent)\s+CMP of\s+\$([\d,]+(?:\.\d\d)?)", re.I)


def build_cmp(raw: Path, U: set[str]):
	"""CMS HPT enforcement table + notice PDFs. CCN map is curated with evidence."""
	cmap = json.loads((HERE / "cmp_ccn_map.json").read_text())
	html = (raw / "cmp_page.html").read_text(errors="ignore")
	table = re.findall(r"<table.*?</table>", html, flags=re.S)[0]
	entries = []
	for tr in re.findall(r"<tr.*?</tr>", table, flags=re.S)[1:]:
		cells = [
			re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
			for c in re.findall(r"<t[hd].*?</t[hd]>", tr, flags=re.S)
		]
		links = ["https://www.cms.gov" + l for l in re.findall(r'href="([^"]+)"', tr)]
		dates = re.findall(r"\d{4}-\d{2}-\d{2}", cells[0])
		name = htmlmod.unescape(cells[1]).replace("\xa0", " ").replace("Under Review *", "")
		name = re.sub(r"\s+", " ", name.replace("\u2019", "'")).strip()
		for i, link in enumerate(links):
			pdf = raw / "cmp" / f"{len(entries) + 1:02d}_{link.rsplit('/', 1)[1]}"
			txt = subprocess.run(
				["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True
			).stdout
			m = CMP_AMOUNT_RE.search(txt)
			resolved = "NOTICE OF RESOLUTION" in txt
			entries.append(
				{
					"hospital": name,
					"date": dates[i] if i < len(dates) else dates[0],
					"effective": cells[2],
					"amount": num(m.group(1)) if m else None,
					"status": "resolved" if resolved else "imposed",
					"under_review": "Under Review" in cells[1],
					"notice": link,
				}
			)
	out = defaultdict(list)
	unmapped = []
	for e in entries:
		key = f"{e['hospital']}|{e['notice']}"
		m = cmap.get(e["hospital"])
		ccn = m.get("ccn") if m else None
		if not ccn:
			unmapped.append({**e, "reason": (m or {}).get("note", "no curated CCN")})
			continue
		e2 = {k: v for k, v in e.items() if k != "hospital"}
		if ccn in U:
			out[ccn].append(e2)
		else:
			unmapped.append({**e, "reason": f"CCN {ccn} not in live price index"})
		del key
	return dict(out), entries, unmapped


# --------------------------------------------------------------------------- L1

CONTROL = {
	"1": ("Nonprofit", "Voluntary nonprofit, church"),
	"2": ("Nonprofit", "Voluntary nonprofit, other"),
	"3": ("For-profit", "Proprietary, individual"),
	"4": ("For-profit", "Proprietary, corporation"),
	"5": ("For-profit", "Proprietary, partnership"),
	"6": ("For-profit", "Proprietary, other"),
	"7": ("Government", "Government, federal"),
	"8": ("Government", "Government, city-county"),
	"9": ("Government", "Government, county"),
	"10": ("Government", "Government, state"),
	"11": ("Government", "Government, hospital district"),
	"12": ("Government", "Government, city"),
	"13": ("Government", "Government, other"),
}


def parse_date(s: str):
	try:
		return dt.datetime.strptime(s.strip(), "%m/%d/%Y").date()
	except (ValueError, AttributeError):
		return None


def select_reports(raw: Path):
	"""Pick one report per CCN: latest full-year (>=350 days); else latest stub, flagged."""
	by = defaultdict(list)
	for r in rows(raw / "cms_costreport_2024.csv"):
		ccn = r["Provider CCN"].strip()
		b, e = parse_date(r["Fiscal Year Begin Date"]), parse_date(r["Fiscal Year End Date"])
		if not (ccn and b and e):
			continue
		r["_days"] = (e - b).days + 1
		r["_end"] = e
		by[ccn].append(r)
	chosen = {}
	for ccn, rs in by.items():
		full = [r for r in rs if r["_days"] >= 350]
		pick = max(full or rs, key=lambda r: (r["_end"], r["_days"]))
		chosen[ccn] = (pick, len(rs))
	return chosen


def build_finance(raw: Path, U: set[str], verified_fields: set[str]):
	chosen = select_reports(raw)
	out = {}
	for ccn in U:
		if ccn not in chosen:
			continue
		r, nreports = chosen[ccn]
		npr = num(r["Net Patient Revenue"])
		op_inc = num(r["Net Income from Service to Patients"])
		net_inc = num(r["Net Income"])
		costs = num(r["Total Costs"])
		ccr = num(r["Cost To Charge Ratio"])
		charity = num(r["Cost of Charity Care"])
		bad_debt = num(r["Total Bad Debt Expense"])
		uncomp = num(r["Cost of Uncompensated Care"])
		ctrl = CONTROL.get(r["Type of Control"].strip())
		rec = {
			"rpt": r["rpt_rec_num"],
			"fy_end": r["_end"].isoformat(),
			"days": r["_days"],
			"partial": r["_days"] < 350,
			"reports_in_year": nreports,
			"beds": r0(num(r["Number of Beds"])),
			"control": ctrl[0] if ctrl else None,
			"control_detail": ctrl[1] if ctrl else None,
		}
		if "npr" in verified_fields:
			rec["npr"] = r0(npr)
		if "op_income" in verified_fields and npr and npr > 0 and op_inc is not None:
			rec["op_margin"] = round(op_inc / npr, 4)
		if "net_income" in verified_fields:
			rec["net_income"] = r0(net_inc)
		if "total_costs" in verified_fields:
			rec["total_costs"] = r0(costs)
		if "ccr" in verified_fields and ccr and 0 < ccr <= 1.5:
			rec["ccr"] = round(ccr, 4)
			rec["markup"] = round(1 / ccr, 2)
		if "charity" in verified_fields and charity is not None:
			rec["charity_cost"] = r0(charity)
			if costs and costs > 0:
				rec["charity_pct"] = round(charity / costs, 4)
		if "bad_debt" in verified_fields and bad_debt is not None:
			rec["bad_debt"] = r0(bad_debt)
		if "uncomp" in verified_fields and uncomp is not None:
			rec["uncomp_cost"] = r0(uncomp)
		# Outlier quarantine: still shown on the hospital's own page, excluded from medians.
		q = []
		if rec["partial"]:
			q.append("partial-year report")
		if npr is None or npr < 1_000_000:
			q.append("net patient revenue under $1M")
		if rec.get("op_margin") is not None and abs(rec["op_margin"]) > 1:
			q.append("operating margin beyond ±100%")
		if ccr is not None and not (0 < ccr <= 1.5):
			q.append("cost-to-charge ratio out of range")
		if q:
			rec["quarantine"] = q
		out[ccn] = rec
	return out


def hcris_crosscheck(raw: Path, sample: list[str], chosen) -> dict:
	"""Compare the CMS cost-report CSV to raw HCRIS worksheet cells for a sample.

	Cells (2552-10): S-10 l1 c1 = CCR; S-10 l23 c3 = cost of charity care;
	S-10 l26 c1 = total bad debt; S-10 l30 c1 = cost of uncompensated care;
	G-3 l3 c1 = net patient revenue; G-3 l29 c1 = net income;
	G-3 l5 c1 = net income from service to patients (l3 - l4).
	"""
	nmrcs = sorted(raw.glob("hcris*/*_nmrc.csv"))
	recs = {chosen[c][0]["rpt_rec_num"]: c for c in sample if c in chosen}
	cells = {
		("S100001", "00100", "00100"): "ccr",
		("S100001", "02300", "00300"): "charity",
		("S100001", "02600", "00100"): "bad_debt",
		("S100001", "03000", "00100"): "uncomp",
		("G300000", "00300", "00100"): "npr",
		("G300000", "02900", "00100"): "net_income",
		("G300000", "00500", "00100"): "op_income",
	}
	got = defaultdict(dict)
	present = set()
	for nmrc in nmrcs:
		with open(nmrc, newline="") as f:
			for row in csv.reader(f):
				if row[0] in recs:
					present.add(row[0])
					k = (row[1], row[2], row[3])
					if k in cells:
						got[row[0]][cells[k]] = float(row[4])
	colmap = {
		"ccr": "Cost To Charge Ratio",
		"charity": "Cost of Charity Care",
		"bad_debt": "Total Bad Debt Expense",
		"uncomp": "Cost of Uncompensated Care",
		"npr": "Net Patient Revenue",
		"net_income": "Net Income",
		"op_income": "Net Income from Service to Patients",
		"total_costs": "Total Costs",
	}
	res = {}
	for field, col in colmap.items():
		n = agree = both_missing = 0
		mism = []
		for rpt, ccn in recs.items():
			if rpt not in present:
				continue
			cms = num(chosen[ccn][0][col])
			hc = got[rpt].get(field)
			if field == "total_costs":
				continue
			n += 1
			if cms is None and hc is None:
				both_missing += 1
				agree += 1
			elif cms is not None and hc is not None and abs(cms - hc) <= max(1.0, abs(hc) * 0.005):
				agree += 1
			else:
				mism.append({"ccn": ccn, "cms_csv": cms, "hcris": hc})
		if n:
			res[field] = {
				"reports_in_sample": len(recs),
				"reports_found_in_raw_hcris": len(present),
				"raw_files": [p.name for p in nmrcs],
				"n": n,
				"agree": agree,
				"both_missing": both_missing,
				"rate": round(agree / n, 4),
				"mismatches": mism[:10],
			}
	return res


def openpipe_crosscheck(raw: Path, U: set[str], chosen) -> dict:
	"""Openpipe hospitals.parquet vs CMS cost report CSV (same CCN)."""
	op = {
		r["ccn"]: r
		for r in duck_rows(
			f"select ccn, net_patient_revenue, total_costs, net_income, beds from "
			f"'{raw.parent.parent / 'inputs' / 'hospitals.parquet'}'"
		)
	}
	res = {}
	for f_op, col in [
		("net_patient_revenue", "Net Patient Revenue"),
		("total_costs", "Total Costs"),
		("net_income", "Net Income"),
		("beds", "Number of Beds"),
	]:
		n = agree = 0
		for ccn in U:
			if ccn in op and ccn in chosen:
				a, b = num(op[ccn][f_op]), num(chosen[ccn][0][col])
				if a is None or b is None:
					continue
				n += 1
				if abs(a - b) <= max(1.0, abs(b) * 0.005):
					agree += 1
		res[f_op] = {"n": n, "agree": agree, "rate": round(agree / n, 4) if n else None}
	return res


# --------------------------------------------------------------------------- L4


def build_drg(raw: Path, U: set[str]):
	agg = defaultdict(lambda: {"dis": 0, "chg": 0.0, "pay": 0.0, "mdcr": 0.0, "drgs": []})
	for r in rows(raw / "cms_mup_inp_dy24.csv"):
		ccn = r["Rndrng_Prvdr_CCN"].strip().zfill(6)
		if ccn not in U:
			continue
		d = num(r["Tot_Dschrgs"]) or 0
		c, p, m = num(r["Avg_Submtd_Cvrd_Chrg"]), num(r["Avg_Tot_Pymt_Amt"]), num(r["Avg_Mdcr_Pymt_Amt"])
		if not d or c is None or p is None:
			continue
		a = agg[ccn]
		a["dis"] += d
		a["chg"] += d * c
		a["pay"] += d * p
		a["mdcr"] += d * (m or 0)
		a["drgs"].append((d, r["DRG_Cd"], r["DRG_Desc"].strip(), c, p))
	out = {}
	for ccn, a in agg.items():
		if a["pay"] <= 0:
			continue
		top = sorted(a["drgs"], key=lambda x: (-x[0], x[1]))[:3]
		out[ccn] = {
			"year": 2024,
			"discharges": int(a["dis"]),
			"drg_count": len(a["drgs"]),
			"charge_to_payment": round(a["chg"] / a["pay"], 2),
			"top": [
				{"drg": t[1], "desc": t[2].title(), "n": int(t[0]), "charge": r0(t[3]), "paid": r0(t[4])}
				for t in top
			],
		}
	return out


# --------------------------------------------------------------------------- L5


def build_owner(raw: Path, U: set[str]):
	enr2ccn = {}
	for r in rows(raw / "cms_hospital_enrollments.csv"):
		if r["CCN"]:
			enr2ccn[r["ENROLLMENT ID"]] = r["CCN"].strip()
	per = defaultdict(list)
	for r in rows(raw / "cms_hospital_owners.csv"):
		ccn = enr2ccn.get(r["ENROLLMENT ID"])
		if ccn in U:
			per[ccn].append(r)
	systems = {}
	alpha = next((raw / "hcris24").glob("*_alpha.csv"), None)
	if alpha:
		# HCRIS S-2 Part I line 140 col 1 = home office (chain) name. rpt -> ccn via RPT file.
		rpt = next((raw / "hcris24").glob("*_rpt.csv"))
		rpt2ccn = {}
		with open(rpt, newline="") as f:
			for row in csv.reader(f):
				rpt2ccn[row[0]] = (row[2].strip(), row[11] if len(row) > 11 else "")
		with open(alpha, newline="", errors="replace") as f:
			for row in csv.reader(f):
				if row[1] == "S200001" and row[2] == "14000" and row[3] == "00100":
					c = rpt2ccn.get(row[0], ("", ""))[0]
					if c in U and row[4].strip():
						systems[c] = row[4].strip()
	out = {}
	for ccn in U:
		os_ = per.get(ccn, [])
		if not os_ and ccn not in systems:
			continue
		orgs = {}
		pe = reit = False
		for r in os_:
			if r.get("PRIVATE EQUITY COMPANY - OWNER") == "Y":
				pe = True
			if r.get("REIT - OWNER") == "Y":
				reit = True
			if r.get("TYPE - OWNER") == "O":
				nm = (r.get("ORGANIZATION NAME - OWNER") or "").strip()
				pct = num(r.get("PERCENTAGE OWNERSHIP"))
				role = (r.get("ROLE TEXT - OWNER") or "").upper()
				if nm and "OWNERSHIP" in role:
					cur = orgs.get(nm)
					if cur is None or (pct or 0) > (cur or 0):
						orgs[nm] = pct
		top = sorted(orgs.items(), key=lambda kv: -(kv[1] or 0))[:3]
		rec = {
			"owners_listed": len({(r.get("ASSOCIATE ID - OWNER"), r.get("ROLE CODE - OWNER")) for r in os_}),
			"private_equity": pe,
			"reit": reit,
			"top_orgs": [{"name": n.title(), "pct": p} for n, p in top],
		}
		if ccn in systems:
			rec["system"] = systems[ccn].title()
		out[ccn] = rec
	return out


# --------------------------------------------------------------------------- L7


def haversine_mi(a, b):
	la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
	h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
	return 3958.8 * 2 * math.asin(math.sqrt(h))


def hospital_coords(raw: Path, U: set[str]):
	coords = {}
	for p in sorted((raw / "geo").glob("out_batch_*.csv")):
		for row in csv.reader(open(p, newline="")):
			if len(row) >= 6 and row[2] == "Match" and row[5]:
				lon, lat = map(float, row[5].split(","))
				coords[row[0]] = (lat, lon, "address")
	zcta = {}
	gz = next((raw / "geo").glob("*Gaz_zcta*.txt"))
	with open(gz) as f:
		next(f)
		for line in f:
			p = line.rstrip("\n").split("|")
			zcta[p[0]] = (float(p[6]), float(p[7].strip()))
	addr = json.load(open(raw / "geo" / "addr.json"))
	for ccn, a in addr.items():
		if ccn not in coords and a[3] in zcta:
			coords[ccn] = (*zcta[a[3]], "zip")
	return {c: v for c, v in coords.items() if c in U}


def build_nearby(raw: Path, inputs: Path, U: set[str], radius_mi=10.0, k=5):
	coords = hospital_coords(raw, U)
	sites = []
	for r in rows(inputs / "hrsa_sites.csv"):
		if r["Site Status Description"] != "Active" or r["Health Center Location Type Description"] != "Permanent":
			continue
		x, y = num(r["Geocoding Artifact Address Primary X Coordinate"]), num(r["Geocoding Artifact Address Primary Y Coordinate"])
		if x is None or y is None:
			continue
		sites.append(
			{
				"lat": y,
				"lon": x,
				"name": r["Site Name"].strip(),
				"org": r["Health Center Name"].strip().title(),
				"addr": f"{r['Site Address'].strip()}, {r['Site City'].strip()}, {r['Site State Abbreviation']}",
				"phone": r["Site Telephone Number"].strip() or None,
				"web": r["Site Web Address"].strip() or None,
				"lal": "Look-Alike" in r["Health Center Type"],
			}
		)
	grid = defaultdict(list)
	for s in sites:
		grid[(int(math.floor(s["lat"] * 5)), int(math.floor(s["lon"] * 5)))].append(s)
	out = {}
	for ccn, (lat, lon, prec) in coords.items():
		gy, gx = int(math.floor(lat * 5)), int(math.floor(lon * 5))
		cands = []
		for dy in (-1, 0, 1):
			for dx in (-2, -1, 0, 1, 2):
				for s in grid.get((gy + dy, gx + dx), []):
					d = haversine_mi((lat, lon), (s["lat"], s["lon"]))
					if d <= radius_mi:
						cands.append((d, s))
		cands.sort(key=lambda t: (t[0], t[1]["name"]))
		seen = set()
		picked = []
		for d, s in cands:
			key = (s["name"], s["addr"])
			if key in seen:
				continue
			seen.add(key)
			w = s["web"]
			if w and not w.lower().startswith("http"):
				w = "https://" + w
			picked.append(
				{
					"name": s["name"],
					"org": s["org"],
					"addr": s["addr"],
					"phone": s["phone"],
					"web": w,
					"mi": round(d, 1),
					"lookalike": s["lal"],
				}
			)
			if len(picked) >= k:
				break
		out[ccn] = {"precision": prec, "radius_mi": radius_mi, "count_in_radius": len({(s['name'], s['addr']) for _, s in cands}), "sites": picked}
	return out, coords, len(sites)


# --------------------------------------------------------------------------- L6a


def charity_join_ok(f: dict, cms: list | None) -> bool:
	"""Independent re-check of the 990-facility -> CCN join against the CMS address:
	same state AND (same ZIP5 OR same leading street number)."""
	if not cms:
		return False
	street, _city, state, zip5 = cms[0], cms[1], cms[2], cms[3]
	if (f.get("state") or "").strip().upper() != (state or "").strip().upper():
		return False
	if (f.get("zip5") or "").strip()[:5] and (f.get("zip5") or "").strip()[:5] == (zip5 or "")[:5]:
		return True
	n1 = re.match(r"\s*(\d+)", f.get("address") or "")
	n2 = re.match(r"\s*(\d+)", street or "")
	return bool(n1 and n2 and n1.group(1) == n2.group(1))


def build_charity(raw: Path, U: set[str], verified_eins: set[str] | None):
	"""Layer 6a: nonprofit filer + IRS filing link-out. Only joins that (a) Openpipe matched,
	(b) re-verify against the CMS address, and (c) are unambiguous in the latest tax year ship."""
	fac = list(
		duck_rows(
			f"select ein, tax_year, ccn, ccn_match, facility_name, address, state, zip5 "
			f"from '{raw / 'op' / 'hospital_990_facilities.parquet'}' where ccn is not null"
		)
	)
	org = {}
	for r in duck_rows(
		f"select ein, tax_year, name from '{raw / 'op' / 'hospital_990.parquet'}' order by ein, tax_year"
	):
		org[r["ein"]] = r  # last = latest tax year
	addr = json.load(open(raw / "geo" / "addr.json"))
	by_ccn: dict[str, list[dict]] = {}
	for f in fac:
		ccn = (f["ccn"] or "").strip()
		if ccn in U and f["ein"]:
			by_ccn.setdefault(ccn, []).append(f)
	out, stats = {}, {"candidates": len(by_ccn), "address_mismatch": 0, "ambiguous_ein": 0, "not_in_verified_list": 0}
	for ccn, fs in by_ccn.items():
		latest = max(int(f["tax_year"] or 0) for f in fs)
		cur = [f for f in fs if int(f["tax_year"] or 0) == latest]
		eins = {f["ein"] for f in cur}
		if len(eins) != 1:
			stats["ambiguous_ein"] += 1
			continue
		f = cur[0]
		if not any(charity_join_ok(x, addr.get(ccn)) for x in cur):
			stats["address_mismatch"] += 1
			continue
		if verified_eins is not None and f["ein"] not in verified_eins:
			stats["not_in_verified_list"] += 1
			continue
		o = org.get(f["ein"], {})
		out[ccn] = {
			"ein": f["ein"],
			"filer": (o.get("name") or "").title() or None,
			"tax_year": latest,
			"facility": (f.get("facility_name") or "").strip() or None,
			"propublica": f"https://projects.propublica.org/nonprofits/organizations/{f['ein'].replace('-', '')}",
		}
	stats["published"] = len(out)
	build_charity.stats = stats
	return out


# --------------------------------------------------------------------------- main


def main():
	ap = argparse.ArgumentParser()
	ap.add_argument("--raw", required=True, type=Path)
	ap.add_argument("--inputs", type=Path)
	ap.add_argument("--layers", default="quality,cmp")
	ap.add_argument("--out", type=Path, default=REPO / "public" / "data" / "fairness")
	ap.add_argument("--report", type=Path, help="write the coverage/cross-check report JSON here")
	ap.add_argument("--finance-fields", default="")
	ap.add_argument("--charity-eins", type=Path, help="JSON list of sample-verified EINs (else all)")
	a = ap.parse_args()
	raw = a.raw.resolve()
	inputs = (a.inputs or raw.parent.parent / "inputs").resolve()
	layers = [l for l in a.layers.split(",") if l]
	bad = [l for l in layers if l not in ALL_LAYERS]
	if bad:
		sys.exit(f"unknown layers {bad}")

	index = json.load(open(raw / "live_prices_index.json"))
	U = {h["ccn"] for h in index["hospitals"]}
	if len(U) < 5000:
		sys.exit(f"universe too small ({len(U)}): refusing to build")

	data: dict[str, dict] = defaultdict(dict)
	report: dict = {"universe": len(U), "layers": {}}
	meta_layers = {}

	def cover(name, d, fields):
		n = len(d)
		comp = {}
		for f in fields:
			comp[f] = round(sum(1 for v in d.values() if v.get(f) not in (None, [], {})) / n, 4) if n else 0
		report["layers"][name] = {
			"hospitals": n,
			"match_rate_vs_universe": round(n / len(U), 4),
			"field_completeness": comp,
		}

	if "quality" in layers:
		q = build_quality(raw, U)
		for c, v in q.items():
			data[c]["quality"] = v
		cover("quality", q, ["star", "hac_penalty"])
		meta_layers["quality"] = {
			"sources": [
				{"name": "CMS Care Compare — Hospital General Information (overall star rating)", "vintage": "file modified 2026-10-26", "url": "https://data.cms.gov/provider-data/dataset/xubh-q36u"},
				{"name": "CMS Hospital-Acquired Condition Reduction Program, FY 2026", "vintage": "file modified 2026-01-26", "url": "https://data.cms.gov/provider-data/dataset/yq43-i98g"},
			]
		}

	if "cmp" in layers:
		cm, entries, unmapped = build_cmp(raw, U)
		for c, v in cm.items():
			data[c]["cmp"] = v
		report["layers"]["cmp"] = {
			"notices_on_cms_page": len(entries),
			"hospitals_mapped_in_universe": len(cm),
			"notices_mapped": sum(len(v) for v in cm.values()),
			"unmapped": unmapped,
			"with_amount": sum(1 for v in cm.values() for e in v if e["amount"] is not None),
		}
		meta_layers["cmp"] = {
			"sources": [
				{"name": "CMS Hospital Price Transparency — enforcement actions (civil monetary penalty notices)", "vintage": "page retrieved 2026-12-21", "url": "https://www.cms.gov/hospital-price-transparency/enforcement-actions"}
			],
			"totals": {"notices": len(entries), "mapped": sum(len(v) for v in cm.values())},
		}

	if "finance" in layers:
		chosen = select_reports(raw)
		inU = sorted(c for c in U if c in chosen)
		sample = inU  # every selected report is checked against raw HCRIS cells when present
		xc = hcris_crosscheck(raw, sample, chosen)
		opx = openpipe_crosscheck(raw, U, chosen)
		report["finance_crosscheck_hcris"] = xc
		report["finance_crosscheck_openpipe"] = opx
		# A field publishes only when >=98% of the raw-HCRIS sample agrees.
		verified = {f for f, v in xc.items() if v["rate"] >= 0.98}
		if a.finance_fields:
			verified &= set(a.finance_fields.split(","))
		if opx.get("total_costs", {}).get("rate", 0) >= 0.95:
			verified.add("total_costs")
		report["finance_verified_fields"] = sorted(verified)
		fi = build_finance(raw, U, verified)
		for c, v in fi.items():
			data[c]["finance"] = v
		cover("finance", fi, ["npr", "op_margin", "markup", "charity_cost", "bad_debt", "uncomp_cost", "control"])
		meta_layers["finance"] = {
			"sources": [
				{"name": "CMS Hospital Provider Cost Report (Form 2552-10 / HCRIS), FY 2024 final file", "vintage": "data.cms.gov file of 2026-10 (CostReport_2024_Final.csv)", "url": "https://data.cms.gov/provider-compliance/cost-report/hospital-provider-cost-report"},
				{"name": "CMS HCRIS raw 2552-10 data files, HOSP10FY2023–FY2025 (cross-check)", "vintage": "downloaded 2026-12-21", "url": "https://www.cms.gov/data-research/statistics-trends-and-reports/cost-reports/cost-reports-fiscal-year"},
				{"name": "Openpipe Health hospitals table (cross-check)", "vintage": "release f0a0ecc0 (2026-12-21)", "url": "https://openpipe.health/docs/data/bulk-downloads/"},
			],
			"verified_fields": sorted(verified),
		}

	if "drg" in layers:
		dg = build_drg(raw, U)
		for c, v in dg.items():
			data[c]["drg"] = v
		cover("drg", dg, ["charge_to_payment", "top"])
		meta_layers["drg"] = {
			"sources": [
				{"name": "CMS Medicare Inpatient Hospitals — by Provider and Service, data year 2024", "vintage": "RY26 P03 V10 (released 2026-04)", "url": "https://data.cms.gov/provider-summary-by-type-of-service/medicare-inpatient-hospitals/medicare-inpatient-hospitals-by-provider-and-service"}
			]
		}

	if "owner" in layers:
		ow = build_owner(raw, U)
		for c, v in ow.items():
			data[c]["owner"] = v
		cover("owner", ow, ["top_orgs", "system", "private_equity"])
		meta_layers["owner"] = {
			"sources": [
				{"name": "CMS Medicare FFS Public Provider Enrollment — Hospital All Owners", "vintage": "2026-11-12", "url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-all-owners"},
				{"name": "CMS Medicare FFS Public Provider Enrollment — Hospital Enrollments", "vintage": "2026-11-12", "url": "https://data.cms.gov/provider-characteristics/hospitals-and-other-facilities/hospital-enrollments"},
				{"name": "CMS HCRIS 2552-10 Worksheet S-2 home office (chain) name, HOSP10FY2024", "vintage": "downloaded 2026-12-21", "url": "https://www.cms.gov/data-research/statistics-trends-and-reports/cost-reports/cost-reports-fiscal-year"},
			]
		}

	if "nearby" in layers:
		nb, coords, nsites = build_nearby(raw, inputs, U)
		for c, v in nb.items():
			data[c]["nearby"] = v
		cover("nearby", nb, ["sites"])
		report["layers"]["nearby"]["hrsa_permanent_sites"] = nsites
		report["layers"]["nearby"]["coord_precision"] = {
			"address": sum(1 for v in coords.values() if v[2] == "address"),
			"zip": sum(1 for v in coords.values() if v[2] == "zip"),
		}
		meta_layers["nearby"] = {
			"sources": [
				{"name": "HRSA Health Center Service Delivery and Look-Alike Sites", "vintage": "pulled 2026-12-21", "url": "https://data.hrsa.gov/data/download"},
				{"name": "U.S. Census Bureau Geocoder (hospital addresses) + 2026 ZCTA Gazetteer (ZIP fallback)", "vintage": "2026-12-21", "url": "https://geocoding.geo.census.gov/geocoder/"},
			]
		}

	if "charity" in layers:
		ve = set(json.load(open(a.charity_eins))) if a.charity_eins else None
		ch = build_charity(raw, U, ve)
		for c, v in ch.items():
			data[c]["charity"] = v
		cover("charity", ch, ["ein", "propublica"])
		report["layers"]["charity"]["join_check"] = getattr(build_charity, "stats", {})
		meta_layers["charity"] = {
			"sources": [
				{"name": "IRS Form 990 Schedule H facility list (EIN ↔ hospital), via Openpipe Health's extraction of IRS e-file", "vintage": "TEOS batches through 2026_TEOS_XML_10A", "url": "https://www.irs.gov/charities-non-profits/form-990-series-downloads"},
				{"name": "CMS Care Compare hospital address (independent re-check of every EIN ↔ CCN join: same state and same ZIP or street number)", "vintage": "file modified 2026-10-26", "url": "https://data.cms.gov/provider-data/dataset/xubh-q36u"},
				{"name": "ProPublica Nonprofit Explorer (filing link-out)", "vintage": "live", "url": "https://projects.propublica.org/nonprofits/"},
			]
		}

	# State medians (finance, drg) — quarantined records excluded.
	medians = {}
	geo = defaultdict(list)
	for h in index["hospitals"]:
		geo[h["ccn"][:2]].append(h["ccn"])
	if "finance" in layers or "drg" in layers:
		st_of = {}
		for r in rows(raw / "cms_costreport_2024.csv"):
			st_of[r["Provider CCN"].strip()] = r["State Code"].strip()
		by_state = defaultdict(lambda: defaultdict(list))
		for c, rec in data.items():
			st = st_of.get(c)
			if not st:
				continue
			f = rec.get("finance")
			if f and not f.get("quarantine"):
				by_state[st]["op_margin"].append(f.get("op_margin"))
				by_state[st]["markup"].append(f.get("markup"))
				by_state[st]["charity_pct"].append(f.get("charity_pct"))
			d = rec.get("drg")
			if d:
				by_state[st]["charge_to_payment"].append(d["charge_to_payment"])
		for st, m in by_state.items():
			medians[st] = {k: (round(median(v), 4) if median(v) is not None else None) for k, v in m.items()}
			medians[st]["n"] = {k: len([x for x in v if x is not None]) for k, v in m.items()}
		for c, rec in data.items():
			st = st_of.get(c)
			if st and st in medians:
				rec["state"] = st

	# Write shards atomically into a fresh dir, then swap.
	out = a.out
	tmp = out.with_name(out.name + ".tmp")
	if tmp.exists():
		for p in tmp.iterdir():
			p.unlink()
	tmp.mkdir(parents=True, exist_ok=True)
	shards = defaultdict(dict)
	for c in sorted(data):
		if CCN_RE.match(c):
			shards[c[:2]][c] = data[c]
	for p, recs in shards.items():
		(tmp / f"{p}.json").write_text(json.dumps(recs, separators=(",", ":"), ensure_ascii=False))
	meta = {
		"generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
		"universe": {"hospitals": len(U), "source": "live /data/prices/index.json"},
		"layers": meta_layers,
		"coverage": {k: {kk: vv for kk, vv in v.items() if kk in ("hospitals", "match_rate_vs_universe", "field_completeness", "notices_on_cms_page", "notices_mapped", "hospitals_mapped_in_universe")} for k, v in report["layers"].items()},
		"state_medians": medians,
		"shards": sorted(shards),
	}
	(tmp / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
	if out.exists():
		for p in out.iterdir():
			p.unlink()
		out.rmdir()
	tmp.rename(out)
	report["records"] = len(data)
	report["shards"] = len(shards)
	report["bytes"] = sum(p.stat().st_size for p in out.iterdir())
	if a.report:
		a.report.write_text(json.dumps(report, indent=1, default=str))
	print(json.dumps({k: v for k, v in report.items() if k not in ("finance_crosscheck_hcris",)}, indent=1, default=str)[:6000])


if __name__ == "__main__":
	main()
