"""Fairness-layer build: parsing rules, field gating, and the shipped shard contract."""
import importlib.util
import json
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
	"build_fairness", REPO / "scripts/fairness/build_fairness.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

SHARDS = REPO / "public/data/fairness"


def report(**over):
	r = {
		"rpt_rec_num": "1", "_end": date(2024, 12, 31), "_days": 365,
		"Net Patient Revenue": "100000000", "Net Income from Service to Patients": "5000000",
		"Net Income": "6000000", "Total Costs": "90000000", "Cost To Charge Ratio": "0.25",
		"Cost of Charity Care": "900000", "Total Bad Debt Expense": "100", "Cost of Uncompensated Care": "200",
		"Number of Beds": "120", "Type of Control": "2",
	}
	r.update(over)
	return r


class CmpAmountTest(unittest.TestCase):
	def test_total_and_subsequent_amounts(self):
		m = bf.CMP_AMOUNT_RE.search("imposing a total CMP of $883,180.00 on the hospital")
		self.assertEqual(m.group(1), "883,180.00")
		m = bf.CMP_AMOUNT_RE.search("a subsequent  CMP of $102,000 for continued noncompliance")
		self.assertEqual(m.group(1), "102,000")

	def test_no_amount_in_resolution_text(self):
		self.assertIsNone(bf.CMP_AMOUNT_RE.search("NOTICE OF RESOLUTION: the hospital is now compliant"))


class FinanceGatingTest(unittest.TestCase):
	def build(self, rep, verified):
		with mock.patch.object(bf, "select_reports", return_value={"050001": (rep, 1)}):
			return bf.build_finance(Path("."), {"050001"}, verified)["050001"]

	def test_unverified_fields_are_never_written(self):
		rec = self.build(report(), set())
		for k in ("npr", "op_margin", "net_income", "total_costs", "ccr", "markup", "charity_cost"):
			self.assertNotIn(k, rec)

	def test_verified_fields_derive(self):
		rec = self.build(report(), {"npr", "op_income", "ccr", "charity", "total_costs"})
		self.assertEqual(rec["op_margin"], 0.05)
		self.assertEqual(rec["markup"], 4.0)
		self.assertEqual(rec["charity_pct"], 0.01)
		self.assertNotIn("quarantine", rec)

	def test_outliers_quarantined_not_dropped(self):
		rec = self.build(report(_days=180, **{"Cost To Charge Ratio": "3.2"}), {"npr", "ccr"})
		self.assertIn("partial-year report", rec["quarantine"])
		self.assertIn("cost-to-charge ratio out of range", rec["quarantine"])
		self.assertNotIn("markup", rec)


@unittest.skipUnless((SHARDS / "meta.json").exists(), "no fairness build in public/data")
class ShippedShardContractTest(unittest.TestCase):
	"""Every shipped figure names a federal source + vintage; records are keyed by CCN."""

	def setUp(self):
		self.meta = json.loads((SHARDS / "meta.json").read_text())

	def test_every_layer_has_source_and_vintage(self):
		self.assertTrue(self.meta["layers"])
		for name, layer in self.meta["layers"].items():
			self.assertTrue(layer.get("sources"), name)
			for s in layer["sources"]:
				self.assertTrue(s.get("name") and s.get("vintage"), (name, s))

	def test_shards_keyed_by_ccn_and_layers_declared(self):
		declared = set(self.meta["layers"])
		n = 0
		for shard in SHARDS.glob("*.json"):
			if shard.name == "meta.json":
				continue
			for ccn, rec in json.loads(shard.read_text()).items():
				self.assertRegex(ccn, bf.CCN_RE)
				self.assertEqual(shard.stem, ccn[:2])
				self.assertLessEqual(set(rec) - {"ccn", "state"}, declared, ccn)
				n += 1
		self.assertGreater(n, 1000)

	def test_no_third_party_label_names(self):
		for shard in SHARDS.glob("*.json"):
			self.assertNotIn("faircare", shard.read_text().lower())


if __name__ == "__main__":
	unittest.main()
