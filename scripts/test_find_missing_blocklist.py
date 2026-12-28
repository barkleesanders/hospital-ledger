"""Document-host copies are never a hospital's own price file (CCN 650001 was registered to a yumpu search page)."""
import sys
import types
import unittest

sys.modules.setdefault("httpx", types.ModuleType("httpx"))  # not needed for the blocklist

from find_missing_mrfs import is_blocklisted


class Blocklist(unittest.TestCase):
    def test_document_hosts_are_skipped(self):
        for url in ("https://www.yumpu.com/en/standard-charges", "https://scribd.com/doc/1"):
            self.assertTrue(is_blocklisted(url), url)

    def test_hospital_file_is_kept(self):
        self.assertFalse(is_blocklisted("https://www.gmha.org/wp-content/uploads/a.csv"))


if __name__ == "__main__":
    unittest.main()
