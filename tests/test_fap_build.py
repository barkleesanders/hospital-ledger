"""FAP layer: pilot quarantine, Schedule H merge, badge tiers, state-law
hygiene, shard contract."""
import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "build_fap", REPO / "scripts/fap/build_fap.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

SHARDS = REPO / "public/data/fap"
STATE_LAW = REPO / "src/lib/fap-state-law.json"

HEADER = ["ccn", "hospital", "state", "beds", "ein", "tax_year", "facility",
          "fpg_free_pct", "fpg_discount_pct", "propublica", "hospital_fap_site",
          "provenance", "withheld_reason"]


def pilot_csv(rows):
    fh = tempfile.NamedTemporaryFile("w", newline="", suffix=".csv", delete=False)
    writer = csv.DictWriter(fh, fieldnames=HEADER)
    writer.writeheader()
    for row in rows:
        base = {k: "" for k in HEADER}
        base.update({"state": "OR", "ein": "123456789", "tax_year": "2024",
                     "facility": "Example", "propublica": "https://example.org/990",
                     "hospital_fap_site": "www.example.org/fap",
                     "provenance": "schedule_h"})
        base.update(row)
        writer.writerow(base)
    fh.close()
    return Path(fh.name)


class PilotParsingTest(unittest.TestCase):
    def test_quarantined_rows_are_withheld_never_shipped(self):
        path = pilot_csv([
            {"ccn": "380051", "fpg_free_pct": "200", "fpg_discount_pct": "400"},
            {"ccn": "380007", "fpg_free_pct": "", "fpg_discount_pct": "",
             "provenance": "quarantined", "withheld_reason": "missing_extraction"},
        ])
        records, counts = bf.parse_pilot(path)
        self.assertEqual(list(records), ["380051"])
        self.assertEqual(counts["withheld"], 1)

    def test_none_sentinel_is_not_zero(self):
        path = pilot_csv([
            {"ccn": "380051", "fpg_free_pct": "300", "fpg_discount_pct": "none"},
        ])
        records, counts = bf.parse_pilot(path)
        self.assertIsNone(records["380051"]["discount_fpg_pct"])
        self.assertEqual(records["380051"]["discount_tier"], "none")
        self.assertEqual(counts["none_tier"], 1)

    def test_implausible_thresholds_fail_closed(self):
        for free, discount in [("0", "0"), ("30", "30"), ("550", "450"),
                               ("200", "2000")]:
            path = pilot_csv([{"ccn": "380051", "fpg_free_pct": free,
                               "fpg_discount_pct": discount}])
            with self.assertRaises(ValueError, msg=f"{free}/{discount}"):
                bf.parse_pilot(path)

    def test_site_normalization(self):
        self.assertIsNone(bf.normalize_site("NULL"))
        self.assertIsNone(bf.normalize_site("SEE STATEMENT"))
        self.assertEqual(bf.normalize_site("WWW.EXAMPLE.ORG"),
                         "https://WWW.EXAMPLE.ORG")

    def test_url_normalization_never_links_prose(self):
        # "See Part V" prose in a URL field is never rendered as a link.
        for raw in ("See Part V, Section C", "SEE PART VI", "See Form 990",
                    "javascript:alert(1)", "ftp://example.org/fap",
                    "https://nodot/fap", "", None):
            self.assertIsNone(bf.normalize_url(raw), raw)
        self.assertEqual(bf.normalize_url("www.example.org/fap"),
                         "https://www.example.org/fap")
        self.assertEqual(bf.normalize_url("HTTPS://EXAMPLE.ORG/FAP"),
                         "HTTPS://EXAMPLE.ORG/FAP")


def schedule_h_json(rows):
    fh = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
    json.dump({"by_ccn": rows}, fh)
    fh.close()
    return Path(fh.name)


def sh_row(**over):
    row = {
        "ein": "987654321", "facility": "Example Filing", "state": "OR",
        "free_fpg_pct": 200.0, "discount_fpg_pct": 400.0,
        "criteria": {"FPGFamilyIncmLmtFreeDscntInd": True,
                     "AssetLevelCriteriaInd": True,
                     "ResidencyCriteriaInd": None},
        "fap_url": "www.example.org/fap", "application_url": None,
        "summary_url": "See Part V, Section C",
        "agb_method": "other_or_unstated",
        "agb_raw": {"LookBackMedicaidMedcrPrvtInd": True},
        "tax_year_end": "2025-06-30",
        "source": {"object_id": "202600000000000001"},
    }
    row.update(over)
    return row


class ScheduleHMergeTest(unittest.TestCase):
    def test_pilot_wins_and_schedule_h_fills_the_rest(self):
        pilot, _ = bf.parse_pilot(pilot_csv([
            {"ccn": "380051", "fpg_free_pct": "250", "fpg_discount_pct": "none",
             "tax_year": "2024"},
        ]))
        filing, _ = bf.parse_schedule_h(schedule_h_json({"380051": sh_row()}))
        merged, counts = bf.merge_terms(pilot, filing)
        terms = merged["380051"]
        # Pilot thresholds / none-tier / tax year win over the filing.
        self.assertEqual(terms["free_fpg_pct"], 250)
        self.assertIsNone(terms["discount_fpg_pct"])
        self.assertEqual(terms["discount_tier"], "none")
        self.assertEqual(terms["tax_year"], 2024)
        self.assertEqual(terms["provenance"], "pilot_schedule_h")
        # Schedule H fills criteria, links, AGB and filing provenance.
        self.assertEqual(terms["criteria"], ["family_income", "asset_level"])
        self.assertEqual(terms["fap_url"], "https://www.example.org/fap")
        self.assertIsNone(terms["summary_url"])  # prose, never a link
        self.assertEqual(terms["agb_method"],
                         "look_back_medicaid_medicare_private")
        self.assertEqual(terms["tax_year_end"], "2025-06-30")
        self.assertEqual(counts["pilot_enriched"], 1)
        self.assertEqual(counts["schedule_h_only"], 0)

    def test_schedule_h_only_record_and_null_discount_is_not_none(self):
        filing, counts = bf.parse_schedule_h(schedule_h_json({
            "380007": sh_row(discount_fpg_pct=None),
        }))
        merged, _ = bf.merge_terms({}, filing)
        terms = merged["380007"]
        self.assertEqual(terms["free_fpg_pct"], 200)
        self.assertIsNone(terms["discount_fpg_pct"])
        # Missing ceiling is "not_reported", distinct from pilot "none".
        self.assertEqual(terms["discount_tier"], "not_reported")
        self.assertEqual(terms["provenance"], "schedule_h")
        self.assertEqual(counts["displayable"], 1)

    def test_quarantined_terms_are_omitted_not_fabricated(self):
        filing, counts = bf.parse_schedule_h(schedule_h_json({
            # discount below free: omit discount, keep free
            "380007": sh_row(free_fpg_pct=350.0, discount_fpg_pct=200.0),
            # out-of-range free: omit free, keep discount
            "380008": sh_row(free_fpg_pct=2000.0, discount_fpg_pct=400.0),
            # nothing displayable: record dropped entirely
            "380009": sh_row(free_fpg_pct=None, discount_fpg_pct=None,
                             criteria=None, fap_url=None, agb_raw={},
                             agb_method=None),
            # non-routable CCN (not a 6-char hospital page id): dropped
            "380010A": sh_row(),
        }))
        self.assertIsNone(filing["380007"]["discount_fpg_pct"])
        self.assertEqual(filing["380007"]["discount_tier"], "not_reported")
        self.assertIsNone(filing["380008"]["free_fpg_pct"])
        self.assertEqual(filing["380008"]["discount_fpg_pct"], 400)
        self.assertNotIn("380009", filing)
        self.assertNotIn("380010A", filing)
        self.assertEqual(counts["discount_below_free_omitted"], 1)
        self.assertEqual(counts["free_quarantined_omitted"], 1)
        self.assertEqual(counts["nothing_displayable_dropped"], 1)
        self.assertEqual(counts["bad_ccn_dropped"], 1)


class BadgeTierTest(unittest.TestCase):
    def rec(self, control=None, charity=False, owner=True):
        r = {}
        if owner:
            r["owner"] = {"owners_listed": 1}
        if control:
            r["finance"] = {"control": control}
        if charity:
            r["charity"] = {"ein": "123456789"}
        return r

    def test_corroborated_nonprofit_needs_all_three_signals(self):
        self.assertEqual(bf.badge_tier(self.rec("Nonprofit", True)),
                         "corroborated_nonprofit")
        self.assertEqual(bf.badge_tier(self.rec("Nonprofit", False)),
                         "uncorroborated")

    def test_conflicting_charity_link_is_not_corroboration(self):
        self.assertEqual(bf.badge_tier(self.rec("For-profit", True)),
                         "uncorroborated")
        self.assertEqual(bf.badge_tier(self.rec("Government", True)),
                         "uncorroborated")
        self.assertEqual(bf.badge_tier(self.rec("For-profit", False)),
                         "corroborated_for_profit")
        self.assertEqual(bf.badge_tier(self.rec("Government", False)),
                         "corroborated_government")

    def test_unmatched_has_no_federal_claim(self):
        self.assertEqual(bf.badge_tier(None), "unmatched")
        self.assertEqual(bf.badge_tier(self.rec("Nonprofit", True, owner=False)),
                         "unmatched")


@unittest.skipUnless((SHARDS / "meta.json").exists(), "no FAP build in public/data")
class ShippedShardContractTest(unittest.TestCase):
    def setUp(self):
        self.meta = json.loads((SHARDS / "meta.json").read_text())

    def test_every_layer_has_source_and_vintage(self):
        self.assertTrue(self.meta["layers"])
        for name, layer in self.meta["layers"].items():
            self.assertTrue(layer.get("sources"), name)
            for s in layer["sources"]:
                self.assertTrue(s.get("name") and s.get("vintage"), (name, s))

    def test_shards_keyed_by_ccn_and_terms_sane(self):
        n = 0
        with_thresholds = 0
        for shard in SHARDS.glob("*.json"):
            if shard.name == "meta.json":
                continue
            for ccn, rec in json.loads(shard.read_text()).items():
                self.assertRegex(ccn, bf.CCN_RE)
                self.assertEqual(shard.stem, ccn[:2])
                self.assertEqual(set(rec), {"terms"}, ccn)
                terms = rec["terms"]
                self.assertIn(terms["provenance"],
                              ("policy_verified", "pilot_schedule_h",
                               "schedule_h"), ccn)
                free = terms["free_fpg_pct"]
                discount = terms["discount_fpg_pct"]
                if free is not None:
                    self.assertTrue(41 <= free <= 600, ccn)
                if discount is not None:
                    self.assertEqual(terms["discount_tier"], "reported", ccn)
                    self.assertTrue(discount <= 1000, ccn)
                    if free is not None:
                        self.assertTrue(free <= discount, ccn)
                else:
                    # null discount is none-tier or not-reported, never zero
                    self.assertIn(terms["discount_tier"],
                                  ("none", "not_reported"), ccn)
                for field in ("fap_url", "application_url", "summary_url",
                              "fap_site", "propublica"):
                    url = terms[field]
                    if url is not None:
                        self.assertEqual(bf.normalize_url(url), url, (ccn, field))
                        self.assertNotIn(" ", url, (ccn, field))
                if free is not None or discount is not None:
                    with_thresholds += 1
                n += 1
        self.assertEqual(n, self.meta["terms_detail"]["records"])
        self.assertEqual(with_thresholds,
                         self.meta["coverage"]["terms"]["hospitals"])
        self.assertEqual(with_thresholds,
                         self.meta["terms_detail"]["with_thresholds"])
        self.assertEqual(
            self.meta["terms_detail"]["pilot_records"]
            + self.meta["terms_detail"]["schedule_h_only_records"], n)

    def test_badge_tiers_sum_to_universe(self):
        self.assertEqual(sum(self.meta["badge_tiers"].values()),
                         self.meta["universe"]["hospitals"])


@unittest.skipUnless(STATE_LAW.exists(), "no bundled state-law table")
class StateLawContractTest(unittest.TestCase):
    def setUp(self):
        self.states = {s["state"]: s
                       for s in json.loads(STATE_LAW.read_text())["states"]}

    def test_no_internal_verification_flags_ship(self):
        blob = STATE_LAW.read_text()
        for marker in bf.INTERNAL_MARKERS:
            self.assertNotIn(marker, blob)

    def test_null_fields_stay_null(self):
        # No statewide FPG line found must render as nothing, never zero.
        self.assertIsNone(self.states["CA"]["free_line_fpg_pct"])
        self.assertIsNone(self.states["MN"]["discount_ladder"])
        self.assertIsNone(self.states["CO"]["charge_cap"])

    def test_nc_hasp_is_program_not_statute_and_ca_future_dated(self):
        self.assertIn("not a North Carolina statute",
                      self.states["NC"]["program_note"])
        self.assertIn("July 1, 2027", self.states["CA"]["future_note"])
        self.assertIn("not current law", self.states["CA"]["future_note"])

    def test_complaint_route_null_url_is_name_only(self):
        self.assertIsNone(self.states["OR"]["complaint_route"]["url"])
        self.assertTrue(self.states["OR"]["complaint_route"]["name"])


if __name__ == "__main__":
    unittest.main()
