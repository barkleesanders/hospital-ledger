#!/usr/bin/env python3
"""identity_sweep classes and live_takedown's plan, on planted fixtures (070028, 2026-12-27)."""
import hashlib, io, json, os, sys, unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import identity_sweep as S
import live_takedown as T

REG = {"name": "ST VINCENT'S MEDICAL CENTER", "city": "BRIDGEPORT", "state": "CT", "zip": "06606"}
ERIE = {"hospital_name": "SAINT VINCENT HEALTH CENTER", "location_name": "SAINT VINCENT HOSPITAL",
        "hospital_address": "232 WEST 25TH STREET, ERIE, PA 16544"}
OWN = {"hospital_name": "St. Vincent's Medical Center", "hospital_address": "2800 Main Street, Bridgeport, CT 06606"}
URL = "https://www.example-system.org/250965547_saint-vincent-health-center_standardcharges.csv"


def row(ident, reg=REG, url=URL, shared=1, final=None):
    return S.judge("070028", url, reg, ident, shared, final)


class Classes(unittest.TestCase):
    def test_planted_wrong_hospital_file_is_wrong(self):
        r = row(ERIE)
        self.assertEqual((r["class"], r["reason"], r["doubts"]), ("wrong", "name-mismatch-address-contradicts", []))

    def test_the_hospitals_own_file_is_ok(self):
        self.assertEqual(row(OWN)["class"], "ok")

    def test_same_name_in_another_state_is_wrong(self):
        r = row({"hospital_name": "St Vincents Medical Center", "hospital_address": "1 Shircliff Way, Jacksonville, FL 32204"})
        self.assertEqual((r["class"], r["reason"]), ("wrong", "state-contradiction"))

    def test_legal_name_on_the_registry_address_is_alias_not_wrong(self):
        r = row({"hospital_name": "Bridgeport Health Care Corporation", "hospital_address": "2800 Main St, Bridgeport, CT 06606"})
        self.assertEqual(r["class"], "alias")

    def test_same_state_contradiction_needs_a_person(self):
        r = row({"hospital_name": "Hartford Hospital", "hospital_address": "80 Seymour St, Hartford, CT 06102"})
        self.assertEqual((r["class"], r["doubts"]), ("suspect", ["same-state"]))

    def test_doubts_turn_wrong_into_suspect(self):
        self.assertEqual(row(dict(ERIE, hospital_address="PO Box 740, Erie, PA 16544"))["doubts"], ["po-box"])
        self.assertEqual(row(dict(ERIE, location_name="A|" * 100))["doubts"], ["truncated-header"])
        self.assertEqual(row(ERIE, final="https://other-host.example/kodiak.json")["doubts"], ["redirected"])
        self.assertEqual(row(ERIE, final="https://www.example-system.org/download?id=1")["doubts"], [])
        slug = "https://x.example/060646966_st-vincents-medical-center_standardcharges.csv"
        self.assertEqual(row(ERIE, url=slug)["doubts"], ["slug-names-registry"])
        for r in (row(dict(ERIE, hospital_address="PO Box 740, Erie, PA 16544")), row(ERIE, url=slug)):
            self.assertEqual(r["class"], "suspect")

    def test_shared_brand_and_blank_registry_state_are_doubts(self):
        reg = {"name": "ESSENTIA HEALTH", "city": "FARGO", "state": "ND", "zip": "58103"}
        flagship = {"hospital_name": "Essentia Health St Marys Medical Center", "hospital_address": "407 E 3rd St, Duluth, MN 55805"}
        self.assertEqual(row(flagship, reg=reg, shared=14)["doubts"], ["shared-brand"])
        self.assertEqual(row(flagship, reg=reg, shared=1)["class"], "wrong")
        self.assertEqual(row(ERIE, shared=6)["doubts"], ["shared-brand"])   # "Vincent" on both sides
        carlinville = {"hospital_name": "Carlinville Area Hospital Association", "hospital_address": "20733 N Broad St, Carlinville, IL 62626"}
        eureka = {"name": "EUREKA COMMUNITY HEALTH SERVICES", "city": "EUREKA", "state": "SD", "zip": "57437"}
        self.assertEqual(row(carlinville, reg=eureka, shared=6)["class"], "wrong")   # shared, nothing in common
        blank = row(ERIE, reg=dict(REG, state=""))
        self.assertEqual((blank["class"], blank["doubts"]), ("suspect", ["registry-state-blank"]))

    def test_nothing_readable_is_never_clean(self):
        self.assertEqual(row({})["class"], "no-header")
        self.assertEqual(row({"hospital_name": "St Vincents Medical Center"})["class"], "unproven")
        self.assertEqual(row(ERIE, reg=None)["class"], "unproven")

    def test_report_names_the_blind_spot(self):
        rows = [row(ERIE), row(OWN), row({}), {"class": "unreachable"}]
        out = io.StringIO()
        S.report({"at": "t", "live_priced": 9, "counts": S.counts(rows), "not_swept": 5}, out)
        self.assertIn("BLIND SPOT: 2 live CCNs were NOT judged", out.getvalue())
        self.assertIn("5 more have no source URL", out.getvalue())


class Takedown(unittest.TestCase):
    def setUp(self):
        self.hosp = [{"ccn": "070028", "required": True, "has_live_mrf": True}, {"ccn": "000001", "required": True, "has_live_mrf": True}]
        self.index = {"hospitals": [{"ccn": "070028", "n": 3, "cpt_indexed": 2}, {"ccn": "000001", "n": 5, "cpt_indexed": 1}]}
        self.summary = {"generated_at": "2026-12-01T00:00:00Z", "compliant": 2, "cms_required_total": 2, "compliance_pct": 100.0,
                        "total_facilities": 2, **T.price_index_metrics(self.hosp, self.index["hospitals"])}
        self.deny = {"070028": [{"ccn": "070028", "source_url": URL, "registry_name": "r", "file_name": "f", "file_address": "",
                                 "reason": "x", "decided": "d"}]}
        self.prices = {"070028": json.dumps({"source_url": URL, "items": [{}] * 3}).encode()}

    def build(self, summary=None, manifest_fix=None):
        b = [json.dumps(x).encode() for x in (self.index, summary or self.summary, self.hosp)]
        man = {"generated_at": "2026-12-01T00:00:00Z", "summary": {"standardized_price_hospitals": 2}, "artifacts": {
            k: {"bytes": len(v), "sha256": hashlib.sha256(v).hexdigest()} for k, v in zip((T.INDEX, T.SUMMARY, T.HOSP), b)}}
        if manifest_fix: manifest_fix(man)
        return T.build(b[0], b[1], b[2], json.dumps(man).encode(), self.deny, self.prices.get, "2026-12-28T00:00:00Z")

    def test_removes_only_the_denied_pair_and_keeps_compliance(self):
        out, rep = self.build()
        self.assertEqual(rep["remove"], ["070028"])
        self.assertEqual([h["ccn"] for h in json.loads(out[T.INDEX])["hospitals"]], ["000001"])
        s = json.loads(out[T.SUMMARY])
        self.assertEqual((s["standardized_price_hospitals"], s["compliant"], s["required_live_unindexed_hospitals"]), (1, 2, 1))
        m = json.loads(out[T.MANIFEST])
        self.assertEqual(m["artifacts"][T.INDEX]["sha256"], hashlib.sha256(out[T.INDEX]).hexdigest())
        self.assertEqual(m["summary"]["standardized_price_hospitals"], 1)

    def test_a_ccn_now_served_from_another_file_is_left_alone(self):
        self.prices["070028"] = json.dumps({"source_url": "https://own.example/f.csv", "items": [{}] * 3}).encode()
        out, rep = self.build()
        self.assertEqual((rep["remove"], rep["on_list_but_live_file_differs"]), ([], ["070028"]))

    def test_half_landed_takedown_is_repaired_not_refused(self):
        self.index["hospitals"] = [h for h in self.index["hospitals"] if h["ccn"] != "070028"]   # index landed
        b = [json.dumps(x).encode() for x in (self.index, self.summary, self.hosp)]               # summary is the old one
        man = {"generated_at": "2026-12-01T00:00:00Z", "artifacts": {T.INDEX: {"sha256": "0" * 64},
               T.SUMMARY: {"sha256": hashlib.sha256(b[1]).hexdigest()}, T.HOSP: {"sha256": hashlib.sha256(b[2]).hexdigest()}}}
        out, rep = T.build(b[0], b[1], b[2], json.dumps(man).encode(), self.deny, self.prices.get, "2026-12-28T00:00:00Z")
        self.assertTrue(rep["repair"])
        self.assertEqual(sorted(out), [T.MANIFEST, T.SUMMARY])
        self.assertEqual(json.loads(out[T.SUMMARY])["standardized_price_hospitals"], 1)
        self.assertEqual(json.loads(out[T.MANIFEST])["artifacts"][T.INDEX]["sha256"], hashlib.sha256(b[0]).hexdigest())

    def test_stops_when_live_summary_is_not_reproduced(self):
        with self.assertRaises(ValueError):
            self.build(summary=dict(self.summary, standardized_price_rows=999))

    def test_stops_when_manifest_does_not_describe_live(self):
        with self.assertRaises(ValueError):
            self.build(manifest_fix=lambda m: m["artifacts"][T.INDEX].update(sha256="0" * 64))


if __name__ == "__main__":
    unittest.main()
