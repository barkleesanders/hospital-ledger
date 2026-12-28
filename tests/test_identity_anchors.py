"""Evidence paths added for the hospitals the live sweep could not judge (2026-12-28, lane unjudged).

* RegisteredAnchor   - a header that names the registry hospital and gives no usable address is
                       admitted when the file's OWN NPI is registered (NPPES practice location) at
                       the registry address. Sabotage: an anchor never rescues a wrong name, never
                       overrides an address the file states, and an anchor elsewhere never refuses.
* QuotedAddress      - a header value that kept its CSV quotes or carries an undecodable byte where
                       a space belongs is the same address (12 live headers, 2026-12-28).
* SweepWiring        - the sweep reads a zipped source by ranges, falls back to the supplementary
                       registry only for a CCN with no row, and asks for anchors only when unproven.
"""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))
sys.path.insert(0, os.path.join(REPO, "ops", "probe"))

import hl_admission as ha  # noqa: E402
import hl_publish_gate as pg  # noqa: E402
import identity_sweep as S  # noqa: E402

REG = {"name": "OROVILLE HOSPITAL", "city": "OROVILLE", "state": "CA", "zip": "95966"}
HERE = [{"kind": "NPI", "id": "1234567893", "city": "Oroville", "state": "CA", "zip": "95966"}]
ELSEWHERE = [{"kind": "NPI", "id": "1234567893", "city": "Erie", "state": "PA", "zip": "16544"}]


class RegisteredAnchor(unittest.TestCase):
    def test_name_only_header_is_unproven_without_an_anchor(self):
        v = ha.admit("050030", REG, {"hospital_name": "Oroville Hospital"})
        self.assertEqual((v.outcome, v.reason), (ha.UNPROVEN, ha.R_NO_ADDRESS))

    def test_the_files_own_npi_registered_at_the_registry_address_admits(self):
        v = ha.admit("050030", REG, {"hospital_name": "Oroville Hospital"}, anchors=HERE)
        self.assertEqual((v.outcome, v.reason), (ha.ACCEPT, ha.R_NPI_ANCHORED))
        self.assertIn("1234567893", v.evidence[1])

    def test_an_anchor_never_rescues_a_name_that_does_not_match(self):
        v = ha.admit("050030", REG, {"hospital_name": "Saint Vincent Health Center"}, anchors=HERE)
        self.assertEqual((v.outcome, v.reason), (ha.REFUSE, ha.R_NAME_MISMATCH))

    def test_an_anchor_never_overrides_an_address_the_file_states(self):
        src = {"hospital_name": "Oroville Hospital", "addresses": [{"city": "Erie", "state": "PA", "zip": "16544"}]}
        v = ha.admit("050030", REG, src, anchors=HERE)
        self.assertEqual((v.outcome, v.reason), (ha.REFUSE, ha.R_STATE_CONTRADICTION))

    def test_an_anchor_somewhere_else_is_not_a_contradiction(self):
        v = ha.admit("050030", REG, {"hospital_name": "Oroville Hospital"}, anchors=ELSEWHERE)
        self.assertEqual((v.outcome, v.reason), (ha.UNPROVEN, ha.R_NO_ADDRESS))

    def test_a_state_and_zip_that_prove_nothing_can_be_anchored(self):
        src = {"hospital_name": "Oroville Hospital", "addresses": [{"city": "", "state": "CA", "zip": "95965"}]}
        self.assertEqual(ha.admit("050030", REG, src).outcome, ha.UNPROVEN)
        self.assertEqual(ha.admit("050030", REG, src, anchors=HERE).reason, ha.R_NPI_ANCHORED)

    def test_malformed_anchors_are_ignored(self):
        v = ha.admit("050030", REG, {"hospital_name": "Oroville Hospital"}, anchors=[None, "x", {}, {"state": "CA"}])
        self.assertEqual(v.outcome, ha.UNPROVEN)


class QuotedAddress(unittest.TestCase):
    def test_wrapping_quotes_and_an_undecodable_space(self):
        want = [{"city": "WALNUT CREEK", "state": "CA", "zip": "94596"}]
        self.assertEqual(pg.parse_addresses('"1425 SOUTH MAIN STREET, WALNUT CREEK, CA 94596"'), want)
        self.assertEqual(pg.parse_addresses("709 Breedlove Dr, Monroe, GA\ufffd 30655"),
                         [{"city": "Monroe", "state": "GA", "zip": "30655"}])
        self.assertEqual(pg.parse_addresses("94220 4th Street, Gold Beach, OR 97444\\"),
                         [{"city": "Gold Beach", "state": "OR", "zip": "97444"}])

    def test_what_did_not_parse_still_does_not(self):
        self.assertEqual(pg.parse_addresses('"3865 Jackson Street"'), [])
        self.assertEqual(pg.parse_addresses("809 University Boulevard East"), [])


class SweepWiring(unittest.TestCase):
    CSV = ("hospital_name,last_updated_on,version,hospital_location,hospital_address\n"
           '"Oroville Hospital",2026-01-01,2.0.0,"Oroville Hospital","2767 Olive Hwy, Oroville, CA 95966"\n')

    def setUp(self):
        import random
        r = random.Random(3)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("charges.csv", self.CSV + "".join(f"{r.random()},{r.random()}\n" for _ in range(40000)))
        self.blob = buf.getvalue()
        self.asked = []
        self._rr, self._na = S.read_range, S.nppes_anchors

        def fake(url, start, end, timeout=25):
            self.asked.append((start, end))
            return (self.blob[start:] if start < 0 else self.blob[start:end + 1]), url, True, len(self.blob)
        S.read_range = fake

    def tearDown(self):
        S.read_range, S.nppes_anchors = self._rr, self._na

    def test_a_zipped_source_is_judged_from_ranges(self):
        self.assertGreater(len(self.blob), S.HEAD_BYTES)
        row = S.sweep_one("050030", "https://x.example/f.zip", REG)
        self.assertEqual((row["class"], row["identity_path"]), ("ok", "zip-member"))
        self.assertLess(sum((-s if s < 0 else e - s + 1) for s, e in self.asked), len(self.blob))

    def test_a_suffix_range_is_asked_as_an_absolute_one_when_the_size_is_known(self):
        S.sweep_one("050030", "https://x.example/f.zip", REG)
        self.assertTrue(all(s >= 0 for s, _ in self.asked), self.asked)

    def test_a_server_that_ignores_ranges_is_named_and_never_downloaded(self):
        asked = []

        def ignoring(url, start, end, timeout=25):
            asked.append((start, end))
            return self.blob[:(-start if start < 0 else end - start + 1)], url, False, None
        S.read_range = ignoring
        row = S.sweep_one("050030", "https://x.example/f.zip", REG)
        self.assertEqual((row["class"], row["identity_path"]), ("no-header", "none:range-not-honoured"))
        self.assertTrue(all(s is not None and (-s if s < 0 else e - s + 1) <= S.HEAD_BYTES + 2048 for s, e in asked), asked)

    def test_a_failed_range_read_is_no_header_not_a_guess(self):
        def failing(url, start, end, timeout=25):
            if start == 0:
                return self.blob[:S.HEAD_BYTES], url, True, None
            raise OSError("reset")
        S.read_range = failing
        row = S.sweep_one("050030", "https://x.example/f.zip", REG)
        self.assertEqual((row["class"], row["identity_path"]), ("no-header", "none:zip-directory-unreadable"))

    def test_anchors_are_asked_for_only_when_unproven_and_can_admit(self):
        calls = []
        S.nppes_anchors = lambda npi, timeout=20: calls.append(npi) or HERE
        S.sweep_one("050030", "https://x.example/f.zip", REG)
        self.assertEqual(calls, [])                      # already anchored by its own address
        name_only = ("hospital_name,last_updated_on,version,type_2_npi\n" '"Oroville Hospital",2026-01-01,3.0.0,1234567893\n').encode()
        S.read_range = lambda url, start, end, timeout=25: (name_only, url, True, len(name_only))
        row = S.sweep_one("050030", "https://x.example/f.csv", REG)
        self.assertEqual((calls, row["class"], row["reason"]), (["1234567893"], "ok", ha.R_NPI_ANCHORED))

    def test_supplementary_registry_fills_only_a_missing_row(self):
        with tempfile.TemporaryDirectory() as d:
            main, extra = os.path.join(d, "hospitals.json"), os.path.join(d, "registry_pos.json")
            with open(main, "w") as f:
                json.dump([dict(REG, ccn="050030")], f)
            with open(extra, "w") as f:
                json.dump({"050030": {"name": "SOMEONE ELSE", "city": "X", "state": "TX", "zip": "1"},
                           "053031": {"name": "EXAMPLE REHABILITATION HOSPITAL", "city": "CHICO", "state": "CA",
                                      "zip": "95926", "source": "CMS POS"}, "059999": {"name": " "}}, f)
            rows = S.registry_rows(main, extra)
            self.assertEqual(rows["050030"]["name"], "OROVILLE HOSPITAL")
            self.assertEqual((rows["053031"]["city"], rows["053031"]["registry_source"]), ("CHICO", "CMS POS"))
            self.assertNotIn("059999", rows)
            self.assertEqual(S.registry_rows(main, os.path.join(d, "absent.json")).keys(), {"050030"})


if __name__ == "__main__":
    unittest.main()
