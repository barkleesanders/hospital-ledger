#!/usr/bin/env python3
"""A procedure's hospital count is a count of hospitals, not of price rows (live 70551 said 2,651 for rows, 2027-01-01)."""
import json, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_aggregates as b


class ProcedureCount(unittest.TestCase):
    def test_two_rows_of_one_hospital_count_once(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for name in ("PAYER_RAW", "COMPLIANCE_PER_HOSP", "CPT_DETAIL_RAW", "PRICES_INDEX", "HOSPITALS_JSON",
                         "OUT_COMPLIANCE", "OUT_PAYERS_INDEX", "OUT_PAYER_DIR", "OUT_CPT_DETAIL_DIR"):
                old = getattr(b, name)
                setattr(b, name, d / old.name)
                self.addCleanup(setattr, b, name, old)
            b.PRICES_INDEX.write_text('{"hospitals": []}')
            b.HOSPITALS_JSON.write_text("[]")
            rows = [{"ccn": "010001", "cash": 900}, {"ccn": "010001", "cash": 1100}, {"ccn": "010005", "cash": 1000}]
            b.CPT_DETAIL_RAW.write_text(json.dumps({"code": "70551", "entries": rows}) + "\n")
            plans = [{"ccn": "010001", "raw_payer": f"Aetna {n}", "n_items": 1, "median": m} for n, m in (("PPO", 100), ("HMO", 900), ("POS", 10))]
            b.PAYER_RAW.write_text("".join(json.dumps(p) + "\n" for p in plans))
            b.main()
            out = json.loads((b.OUT_CPT_DETAIL_DIR / "70551.json").read_text())
            payer = json.loads((b.OUT_PAYER_DIR / "aetna.json").read_text())
        self.assertEqual(out["stats"]["hospital_count"], 2)
        self.assertEqual(len(out["hospitals"]), 3)
        self.assertEqual(payer["hospitals"][0]["median_rate"], 100, "the middle of the plans' rates, whatever their order")


if __name__ == "__main__":
    unittest.main()
