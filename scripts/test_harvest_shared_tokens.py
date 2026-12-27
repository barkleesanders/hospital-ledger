#!/usr/bin/env python3
"""Gate 5: a pointer token claimed by two facilities is never name-matched.

The gate lived only in the fleet copies; ported here so a pipeline rebuild
from the repo cannot drop it. Run by scripts/verify.sh.
"""
import pathlib, sys, unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from cms_hpt_harvester import shared_token_facilities  # noqa: E402

URL = "https://apim.services.craneware.com/api/public/82f7c2f5/charges"


def entry(name):
    return ("https://example.invalid", {"mrf-url": URL, "location-name": name})


class SharedTokens(unittest.TestCase):
    def test_two_facilities_on_one_token_are_shared(self):
        self.assertEqual(list(shared_token_facilities([entry("A"), entry("B")])),
                         [("craneware", "82f7c2f5")])

    def test_one_facility_is_not(self):
        self.assertEqual(shared_token_facilities([entry("A"), entry("a ")]), {})

    def test_two_storage_accounts_are_not_one_token(self):
        entries = [("d", {"location-name": n, "mrf-url":
                          f"https://{n}.blob.core.windows.net/prices/charges.csv"})
                   for n in ("a", "b")]
        self.assertEqual(shared_token_facilities(entries), {})


if __name__ == "__main__":
    unittest.main()
