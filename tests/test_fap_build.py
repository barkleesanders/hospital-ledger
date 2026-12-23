"""FAP layer: pilot quarantine, badge tiers, state-law hygiene, shard contract."""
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
        self.assertIsNone(records["380051"]["pilot"]["discount_fpg_pct"])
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

    def test_shards_keyed_by_ccn_and_pilot_sane(self):
        n = 0
        for shard in SHARDS.glob("*.json"):
            if shard.name == "meta.json":
                continue
            for ccn, rec in json.loads(shard.read_text()).items():
                self.assertRegex(ccn, bf.CCN_RE)
                self.assertEqual(shard.stem, ccn[:2])
                self.assertEqual(set(rec), {"pilot"}, ccn)
                pilot = rec["pilot"]
                self.assertTrue(50 <= pilot["free_fpg_pct"] <= 600, ccn)
                discount = pilot["discount_fpg_pct"]
                self.assertTrue(
                    discount is None or pilot["free_fpg_pct"] <= discount <= 1000,
                    ccn)
                n += 1
        self.assertEqual(n, self.meta["coverage"]["pilot"]["hospitals"])
        self.assertEqual(n, self.meta["pilot_detail"]["shipped"])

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
