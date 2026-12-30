"""Unit tests for scripts/process_submissions.py — the fleet processor
for hospital-submitted MRFs.

These cover the parts that must never regress silently: the identity
gate's VERIFIED / MISMATCH / UNVERIFIABLE trichotomy (the mis-seed
defense), the validation findings for a deliberately broken file, the
normalized CMS-template builder (data out == data in, nothing
invented), and one submission end to end with a fake store: the report,
a file put back for later, a failed parse, and a listing left to a person.
"""
import contextlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "scripts"))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ps = load("process_submissions", os.path.join(REPO, "scripts", "process_submissions.py"))
mp = load("mrf_parse_repo", os.path.join(REPO, "scripts", "mrf_parse.py"))


class FakePublishHelpers:
    """publish_mini._name_consistent, copied faithfully — INCLUDING its
    lowercase-only candidate tokenization: candidates must be
    pre-lowercased by the caller (publish_mini's own callers pass
    _identity_candidates output, which is lowered). A double that
    lowercased for the caller hid exactly the bug the live E2E caught
    (uppercase registry names never matching)."""

    @staticmethod
    def _name_consistent(header, candidates):
        ht = set(re.findall(r"[a-z0-9]+", (header or "").lower()))
        if len(ht) < 2:
            return False
        for cand in candidates:
            ct = set(re.findall(r"[a-z0-9]+", cand or ""))
            if len(ct) >= 2 and (ct <= ht or ht <= ct):
                return True
        return False


def registry_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE hospitals(ccn TEXT PRIMARY KEY, name TEXT, address TEXT,"
        " city TEXT, state TEXT, zip TEXT)")
    db.execute(
        "CREATE TABLE mrf_seed(ccn TEXT, entity_name_legal TEXT,"
        " entity_name_common TEXT, mrf_url TEXT, mrf_page TEXT, state TEXT)")
    db.execute("INSERT INTO hospitals VALUES ('050075', 'EXAMPLE GENERAL HOSPITAL',"
               " '1 Main St', 'Springfield', 'CA', '90210')")
    db.execute("INSERT INTO hospitals VALUES ('100287', 'GOOD SAMARITAN MEDICAL CENTER',"
               " '1309 N Flagler Dr', 'West Palm Beach', 'FL', '33401')")
    db.execute("INSERT INTO mrf_seed VALUES ('050075', 'EXAMPLE GENERAL HOSPITAL INC',"
               " 'Example General', 'https://example.org/charges.json',"
               " 'https://example.org/pricing', 'CA')")
    return db


class IdentityGateTests(unittest.TestCase):
    def setUp(self):
        self.db = registry_db()

    def tearDown(self):
        self.db.close()

    def gate(self, extracted, ccn="050075"):
        return ps.identity_gate(extracted, "claimed", self.db, ccn,
                                FakePublishHelpers)

    def test_verified_name_and_state(self):
        verdict, detail = self.gate({
            "hospital_name": "EXAMPLE GENERAL HOSPITAL",
            "state": "CA", "city": "Springfield", "license": "70000048"})
        self.assertEqual(verdict, "VERIFIED", detail)

    def test_extract_tenet_shaped_header_verifies(self):
        doc = {
            "hospital_name": "GOOD SAMARITAN MEDICAL CENTER, INC.",
            "hospital_address": ["1309 N Flagler Dr, West Palm Beach, FL 33401"],
            "license_information": {"license_number": "4070", "state": "FL"},
            "version": "3.0.0",
        }
        extracted = ps.extract_identity_json(doc)
        self.assertEqual(extracted.get("state"), "FL")
        self.assertEqual(extracted.get("city"), "West Palm Beach")
        self.assertEqual(extracted.get("license"), "4070")
        verdict, detail = self.gate(extracted, ccn="100287")
        self.assertEqual(verdict, "VERIFIED", detail)

    def test_mismatch_file_names_another_hospital(self):
        verdict, detail = self.gate({
            "hospital_name": "GOOD SAMARITAN MEDICAL CENTER",
            "state": "FL", "city": "West Palm Beach"})
        self.assertEqual(verdict, "MISMATCH", detail)
        self.assertIn("100287", detail)

    def test_mismatch_state_contradiction(self):
        verdict, _ = self.gate({
            "hospital_name": "EXAMPLE GENERAL HOSPITAL", "state": "TX"})
        self.assertEqual(verdict, "MISMATCH")

    def test_unverifiable_no_identity_in_file(self):
        verdict, _ = self.gate({})
        self.assertEqual(verdict, "UNVERIFIABLE")

    def test_unverifiable_name_without_corroboration(self):
        verdict, _ = self.gate({"hospital_name": "EXAMPLE GENERAL HOSPITAL"})
        self.assertEqual(verdict, "UNVERIFIABLE")

    def test_unverifiable_unknown_ccn(self):
        verdict, _ = self.gate(
            {"hospital_name": "EXAMPLE GENERAL HOSPITAL", "state": "CA"},
            ccn="999999")
        self.assertEqual(verdict, "UNVERIFIABLE")


class FindingsTests(unittest.TestCase):
    def test_broken_file_yields_specific_findings(self):
        header = {"version": "2.0.0", "hospital_name": "",
                  "last_updated_on": "2999-01-01"}
        items = [
            {"description": "XRAY", "code": "71045", "code_type": "CPT"},
            {"description": "LAB", "code": "80053", "code_type": "CPT",
             "gross_charge": 100.0, "cash_discount": 80.0,
             "payer_rates": [{"payer": "ACME", "plan": "PPO",
                              "rate_dollar": 90.0, "methodology": ""}]},
        ]
        rules = {f["rule"] for f in ps.fleet_findings(header, items, "json", False)}
        for expected in ("version-not-current", "hospital-name-missing",
                         "hospital-address-missing", "license-missing",
                         "last-updated-future", "items-without-prices",
                         "completeness-mismatch", "methodology-missing"):
            self.assertIn(expected, rules)
        findings = ps.fleet_findings(header, items, "json", False)
        mismatch = next(f for f in findings if f["rule"] == "completeness-mismatch")
        self.assertIn("did not confirm", mismatch["message"])

    def test_clean_file_has_no_errors(self):
        header = {"version": "3.0.0", "hospital_name": "EXAMPLE GENERAL HOSPITAL",
                  "address": {"city": "Springfield", "state": "CA"},
                  "license": "70000048", "last_updated_on": "2026-09-01"}
        items = [{"description": "XRAY", "code": "71045", "code_type": "CPT",
                  "gross_charge": 100.0, "cash_discount": 80.0,
                  "min_negotiated": 70.0, "max_negotiated": 95.0,
                  "payer_rates": [{"payer": "ACME", "plan": "PPO",
                                   "rate_dollar": 90.0,
                                   "methodology": "fee schedule"}]}]
        findings = ps.fleet_findings(header, items, "json", True)
        self.assertEqual([f for f in findings if f["severity"] == "error"], [])


class NormalizedTests(unittest.TestCase):
    def test_payer_rows_conserved_across_methodologies(self):
        header = {"hospital_name": "EXAMPLE GENERAL HOSPITAL",
                  "last_updated_on": "2026-09-01"}
        base = {"description": "XRAY", "code": "71045", "code_type": "CPT",
                "setting": "outpatient", "gross_charge": 100.0,
                "cash_discount": 80.0}
        items = [
            dict(base, payer_rates=[
                {"payer": "ACME", "plan": "PPO", "rate_dollar": 90.0,
                 "methodology": "fee schedule"},
                {"payer": "ACME", "plan": "PPO", "rate_dollar": None,
                 "methodology": "percentage of charges"},
            ]),
            dict(base, payer_rates=[
                # exact duplicate of the first row -> deduped
                {"payer": "ACME", "plan": "PPO", "rate_dollar": 90.0,
                 "methodology": "fee schedule"},
                # same payer+plan, different rate -> kept
                {"payer": "ACME", "plan": "PPO", "rate_dollar": 70.0,
                 "methodology": "fee schedule"},
            ]),
        ]
        doc = ps.build_normalized(header, items, "REGISTRY NAME", "2026-11-10")
        sci = doc["standard_charge_information"]
        self.assertEqual(len(sci), 1)
        payers = sci[0]["standard_charges"][0]["payers_information"]
        self.assertEqual(len(payers), 3, payers)

    def test_grouping_and_no_invention(self):
        header = {"hospital_name": "EXAMPLE GENERAL HOSPITAL",
                  "reporting_entity_name": "EXAMPLE GENERAL HOSPITAL INC",
                  "address": {"street_address": "1 Main St",
                              "city": "Springfield", "state": "CA",
                              "zip_code": "90210"},
                  "license": "70000048", "license_state": "CA",
                  "last_updated_on": "2026-09-01"}
        items = [
            {"description": "XRAY", "code": "71045", "code_type": "CPT",
             "setting": "outpatient", "gross_charge": 100.0,
             "cash_discount": 80.0,
             "payer_rates": [{"payer": "ACME", "plan": "PPO",
                              "rate_dollar": 90.0, "methodology": "fee schedule"}]},
            {"description": "XRAY", "code": "71045", "code_type": "CPT",
             "setting": "outpatient", "gross_charge": 100.0,
             "cash_discount": 80.0,
             "payer_rates": [{"payer": "BETA", "plan": "HMO",
                              "rate_dollar": 85.0, "methodology": "case rate"}]},
        ]
        doc = ps.build_normalized(header, items, "REGISTRY NAME", "2026-11-10")
        self.assertEqual(doc["version"], "3.0.0")
        self.assertEqual(doc["last_updated_on"], "2026-09-01")
        self.assertEqual(doc["license_number"]["license_number"], "70000048")
        self.assertEqual(len(doc["standard_charge_information"]), 1)
        charge = doc["standard_charge_information"][0]["standard_charges"][0]
        self.assertEqual(charge["gross_charge"], 100.0)
        self.assertEqual(len(charge["payers_information"]), 2)

    def test_missing_header_fields_are_omitted_not_invented(self):
        doc = ps.build_normalized({}, [], "REGISTRY NAME", "2026-11-10")
        self.assertNotIn("hospital_address", doc)
        self.assertNotIn("license_number", doc)
        self.assertEqual(doc["hospital_name"], "REGISTRY NAME")
        self.assertEqual(doc["last_updated_on"], "2026-11-10")


class ListingGateTests(unittest.TestCase):
    """The listing path must refuse, with a reason, at every gate short
    of a full pass — and must never touch the store on a refusal."""

    def setUp(self):
        self.db = registry_db()

    def tearDown(self):
        self.db.close()

    def base_rec(self, **kw):
        rec = {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
               "ccn_claimed": "050075", "opt_in_listing": True,
               "hospital_name_claimed": "EXAMPLE GENERAL HOSPITAL",
               "verify": {"status": "verified", "domain": "example.org"},
               "_identity_verdict": "VERIFIED", "_identity_detail": "ok",
               "_format_detected": "json"}
        rec.update(kw)
        return rec

    def listing(self, rec, priced=1, complete=True, listed=(), held=frozenset({"999998"})):
        return ps.attempt_listing(rec, priced, complete, self.db, set(listed).__contains__, held)

    def test_full_pass_waits_for_a_person(self):
        out = self.listing(self.base_rec())
        self.assertEqual((out["status"], out["published_n"], out["verdict_batch"]), ("publish_deferred", None, ""))

    def test_refused_when_unverified(self):
        rec = self.base_rec(verify={"status": "pending", "domain": ""})
        out = self.listing(rec)
        self.assertEqual(out["status"], "awaiting_verification")

    def test_refused_on_identity_mismatch(self):
        rec = self.base_rec(_identity_verdict="MISMATCH",
                            _identity_detail="names another hospital")
        out = self.listing(rec)
        self.assertEqual(out["status"], "refused")
        self.assertIn("MISMATCH", out["reason"])

    def test_refused_on_completeness_mismatch(self):
        out = self.listing(self.base_rec(), complete=False)
        self.assertEqual(out["status"], "refused")
        self.assertIn("completeness", out["reason"])

    def test_refused_when_domain_not_on_file(self):
        rec = self.base_rec(verify={"status": "verified",
                                    "domain": "evil.example.net"})
        out = self.listing(rec)
        self.assertEqual(out["status"], "refused")
        self.assertIn("not the domain on file", out["reason"])

    def test_refused_when_already_listed(self):
        out = self.listing(self.base_rec(), listed=["050075"])
        self.assertEqual(out["status"], "refused")
        self.assertIn("already listed", out["reason"])

    def test_held_ccns_are_refused_and_an_unreadable_hold_list_refuses_all(self):
        for ccn, held in (("150042", set()), ("050616", set()), ("050075", {"050075"}), ("050075", None)):
            out = self.listing(self.base_rec(ccn_claimed=ccn), held=held)
            self.assertEqual(out["status"], "refused", ccn)
            self.assertIn("held by Hospital Ledger", out["reason"])

    def test_the_hold_file_unreadable_or_empty_is_none(self):
        saved = ps.HOLDS_FILE
        try:
            with tempfile.TemporaryDirectory() as d:
                ps.HOLDS_FILE = os.path.join(d, "holds.txt")
                self.assertIsNone(ps.held_ccns())
                open(ps.HOLDS_FILE, "w").close()
                self.assertIsNone(ps.held_ccns())
                with open(ps.HOLDS_FILE, "w") as f:
                    f.write("# why\n050616 wrong hospital\n")
                self.assertEqual(ps.held_ccns(), {"050616"})
        finally:
            ps.HOLDS_FILE = saved


class FakeStore:
    def __init__(self, raw):
        self.raw, self.objs, self.fresh = raw, {}, None

    def download(self, key, path):
        with open(path, "wb") as f:
            f.write(self.raw)
        import hashlib
        return {"size": len(self.raw), "sha256": hashlib.sha256(self.raw).hexdigest()}

    def put_json(self, key, obj):
        self.objs[key] = json.loads(json.dumps(obj))

    def put_file(self, key, path):
        with open(path, "rb") as f:
            self.objs[key] = f.read()

    def put_record(self, rec):
        ps.merge_verify(rec, self.fresh or {})
        self.put_json(ps.record_key(rec["id"]), rec)

    def get_json(self, key):
        return self.fresh or self.objs.get(key)


class RecordWriteTests(unittest.TestCase):
    """Store.put_record against a fake hl-publish: compare-and-swap, with the site's verification kept."""

    def write(self, answers, live):
        import r2_cloud
        puts, answers = [], list(answers)
        saved = r2_cloud.guard_fetch, r2_cloud.call
        def call(method, path, body, headers):
            puts.append((json.loads(body), headers["x-if-match"]))
            return answers.pop(0), {}, b""
        r2_cloud.guard_fetch, r2_cloud.call = (lambda key: (json.dumps(live).encode(), f"e{len(puts)}")), call
        rec = {"id": "x", "status": "processed", "verify": {"status": "pending"}, "listing": {"status": "awaiting_verification"}}
        try:
            ps.Store.put_record(object.__new__(ps.Store), rec)
        finally:
            r2_cloud.guard_fetch, r2_cloud.call = saved
        return puts

    def test_retries_on_a_lost_race_with_the_new_version(self):
        puts = self.write([412, 200], {"verify": {"status": "verified"}})
        self.assertEqual([m for _, m in puts], ["e0", "e1"])
        self.assertEqual(puts[-1][0]["listing"]["status"], "awaiting_processing")

    def test_any_other_answer_raises(self):
        with self.assertRaises(RuntimeError):
            self.write([500], {"verify": {}})


class ValidatorTests(unittest.TestCase):
    def test_runs_pinned_without_network_or_token(self):
        with tempfile.TemporaryDirectory() as home:
            saved, os.environ["HOME"] = os.environ.get("HOME"), home
            js = os.path.join(home, ".local/share/hl-cloud", "cms-validator-" + ps.VALIDATOR_VERSION,
                              "node_modules", ps.VALIDATOR, "dist")
            os.makedirs(js)
            open(os.path.join(js, "index.js"), "w").close()
            try:
                cmd = ps.validator_command("/w/raw.csv", "csv")
            finally:
                os.environ["HOME"] = saved
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        self.assertIn("--memory", cmd)
        self.assertIn("@sha256:", ps.VALIDATOR_IMAGE)
        self.assertNotIn("-e", cmd)
        self.assertNotIn("--env-file", cmd)


class ProcessTests(unittest.TestCase):
    SID = "3e73ae11-ce86-4bd1-8539-f799d0d8ec7e"
    DOC = json.dumps({"hospital_name": "Example General Hospital", "version": "3.0.0", "last_updated_on": "2026-11-01",
                      "hospital_address": ["1 Main St, Springfield, CA 90210"],
                      "standard_charge_information": [{"description": "X"}]}).encode()

    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.home.name, ".local/share/hl-cloud"))
        db = os.path.join(self.home.name, "r.db")
        src, out = registry_db(), sqlite3.connect(db)
        src.commit()                    # a backup waits for ever on an open transaction
        src.backup(out)
        src.close(), out.close()
        self.saved = (ps.REGISTRY_DB, ps.official_validator, os.environ.get("HOME"), ps.held_ccns)
        ps.held_ccns = lambda: {"999998"}
        ps.REGISTRY_DB, ps.official_validator = db, lambda path, fmt: ("skipped: test", [])
        os.environ["HOME"] = self.home.name
        self.told = []

    def tearDown(self):
        ps.REGISTRY_DB, ps.official_validator, os.environ["HOME"], ps.held_ccns = self.saved
        self.home.cleanup()

    def run_one(self, parse=None, store=None, tell=None, **kw):
        import hashlib
        rec = {"id": self.SID, "ccn_claimed": "050075", "hospital_name_claimed": "Example General Hospital",
               "filename": "charges.json", "raw_key": f"submissions/{self.SID}/raw/charges.json", "status": "uploaded",
               "size_bytes_declared": len(self.DOC), "opt_in_listing": True, "processing": None,
               "verify": {"status": "verified", "domain": "example.org"}, **kw}
        items = [{"description": "X", "code": "1", "code_type": "CPT", "gross_charge": 5.0}]
        good = lambda path, rec, work: ("json", items, "2026-11-01", {}, {
            "complete": True, "input_sha256": hashlib.sha256(self.DOC).hexdigest(), "source_rows": 1, "build_id": "b"})
        store = store or FakeStore(self.DOC)
        def told(text, kind="failed"):
            self.told.append((kind, text))
            return True
        self.ok = ps.process_one(store, rec, mp, set().__contains__, parse or good, tell or told,
                                 lambda wait: contextlib.nullcontext())
        self.assertEqual(os.listdir(os.path.join(self.home.name, ".local/share/hl-cloud")), [], "the work folder is removed")
        return store, store.objs[ps.record_key(self.SID)]

    def test_report_normalized_file_and_a_listing_left_to_a_person(self):
        store, rec = self.run_one()
        self.assertEqual((rec["status"], rec["listing"]["status"]), ("processed", "publish_deferred"))
        self.assertEqual(rec["processing"]["identity_verdict"], "VERIFIED", rec["processing"]["identity_detail"])
        self.assertIn("Listing: publish_deferred", store.objs[f"submissions/{self.SID}/report.md"].decode())
        self.assertIn(rec["processing"]["normalized_key"], store.objs)
        self.assertFalse([k for k in store.objs if not k.startswith(f"submissions/{self.SID}/")])
        self.assertFalse([k for k in rec if k.startswith("_")])
        self.assertEqual([k for k, _ in self.told], ["needs_person"])

    def test_a_parse_of_other_bytes_is_not_complete(self):
        parse = lambda *a: ("json", [{"gross_charge": 1.0}], None, {}, {"complete": True, "input_sha256": "other"})
        _, rec = self.run_one(parse)
        self.assertEqual(rec["listing"]["status"], "refused")
        self.assertIn("completeness", rec["listing"]["reason"])

    def test_a_file_this_host_cannot_take_goes_back(self):
        for err in (ps.NotNow("too big"), TimeoutError("busy")):
            def parse(*a, err=err): raise err
            _, rec = self.run_one(parse)
            self.assertEqual(rec["status"], "uploaded")
            self.assertFalse(ps.claimable(rec), "not again on the next tick")
            later = ps.dt.datetime.now(ps.dt.timezone.utc) + ps.dt.timedelta(hours=7)
            self.assertTrue(ps.claimable(rec, later))
        self.assertEqual(len(self.told), 2)

    def test_a_failed_parse_is_told_without_internals(self):
        def parse(*a): raise ps.BadFile("/home/secret/path rc=1")
        _, rec = self.run_one(parse)
        self.assertEqual(rec["status"], "process_failed")
        self.assertNotIn("secret", json.dumps(rec))
        self.assertIn("secret", self.told[0][1])

    def test_a_host_fault_is_retried_and_ends_after_the_cap(self):
        def parse(*a): raise subprocess.CalledProcessError(125, ["docker"])
        processing = None
        for n in range(1, ps.MAX_ATTEMPTS + 1):
            _, rec = self.run_one(parse, processing=processing)
            processing = rec["processing"]
            self.assertEqual((rec["status"], processing["attempts"]), ("uploaded", n))
        _, rec = self.run_one(parse, processing=processing)
        self.assertEqual(rec["status"], "process_failed")

    def test_waiting_for_the_host_is_not_an_attempt(self):
        def parse(*a): raise TimeoutError("busy")
        _, rec = self.run_one(parse, processing={"attempts": 1})
        self.assertEqual(rec["processing"]["attempts"], 1)

    def test_a_truncated_download_is_a_host_fault(self):
        store = FakeStore(self.DOC)
        def cut(key, path): raise RuntimeError("truncated")
        store.download = cut
        _, rec = self.run_one(store=store)
        self.assertEqual(rec["status"], "uploaded")

    def test_an_alert_that_cannot_be_sent_never_undoes_the_record(self):
        def tell(*a): raise subprocess.TimeoutExpired("alert", 90)
        _, rec = self.run_one(tell=tell)
        self.assertEqual(rec["status"], "processed")
        self.assertFalse(self.ok, "the unit must exit non-zero")

    def test_a_verification_that_lands_late_is_kept_and_rearms_the_listing(self):
        class Late(FakeStore):
            def put_record(self, rec):      # the submitter verifies just before the last write
                if rec["status"] == "processed":
                    self.fresh = {"verify": {"status": "verified", "domain": "example.org"}}
                super().put_record(rec)
        _, rec = self.run_one(store=Late(self.DOC), verify={"status": "pending"})
        self.assertEqual((rec["verify"]["status"], rec["listing"]["status"]), ("verified", "awaiting_processing"))
        self.assertTrue(ps.claimable(rec))

    def test_wrong_size_stops_before_the_parser(self):
        def parse(*a): raise AssertionError("parsed")
        _, rec = self.run_one(parse, size_bytes_declared=7)
        self.assertEqual(rec["status"], "size_mismatch")

    def test_claimable(self):
        self.assertTrue(ps.claimable({"status": "uploaded", "processing": None}))
        self.assertFalse(ps.claimable({"status": "uploading"}))
        self.assertFalse(ps.claimable({"status": "processing", "processing": {"claimed_at": ps.utcnow()}}))
        self.assertTrue(ps.claimable({"status": "processed", "listing": {"status": "awaiting_processing"},
                                      "verify": {"status": "verified"}}))

    def test_nothing_here_can_reach_the_mini(self):
        with open(ps.__file__) as f:
            text = f.read()
        for word in ("hl-fleet/results", "publish_mini.py", "/Volumes/Share/hl-fleet", "hospital-ledger.env", "AWS_"):
            self.assertNotIn(word, text)


if __name__ == "__main__":
    unittest.main()
