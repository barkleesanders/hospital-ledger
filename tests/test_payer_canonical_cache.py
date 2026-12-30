"""canonicalize is memoised: build_aggregates calls it once per rate cell."""
import importlib.util
from pathlib import Path
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("payer_canonical_cache", SCRIPTS / "payer_canonical.py")
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)


class Cache(unittest.TestCase):
    def test_repeat_is_cached_and_same_answer(self):
        for raw in ("AETNA PPO", "standard_charge|Aetna|HMO Plan", "Some Local Plan", "", None):
            self.assertEqual(pc.canonicalize(raw), pc.canonicalize.__wrapped__(raw))
            self.assertEqual(pc.canonicalize(raw), pc.canonicalize.__wrapped__(raw))
        self.assertGreaterEqual(pc.canonicalize.cache_info().hits, 5)


if __name__ == "__main__":
    unittest.main()
