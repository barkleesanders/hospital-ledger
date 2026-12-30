import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'scripts'))
import batch_ingest as bi  # noqa: E402

RECORD = {'ccn': '010001', 'hospital_name': 'A "items":[ B', 'source_url': 'https://x.org/f.json',
          'format_detected': 'json', 'row_count': 2, 'items': [{'payer_rates': []}, {'d': 'x' * 200000}],
          'source_updated': '2026-01-01'}


class RecordHead(unittest.TestCase):
    def load(self, text):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            f.write(text)
        self.addCleanup(os.remove, f.name)
        return bi.load_record_head(f.name)

    def test_head_fields_match_the_whole_document(self):
        head = self.load(json.dumps(RECORD, separators=(',', ':')))
        self.assertEqual(head.pop('items'), [])
        for key, value in head.items():
            self.assertEqual(value, RECORD[key])
        self.assertEqual(head['row_count'], 2)

    def test_other_key_order_reads_the_whole_document(self):
        other = {'items': [1], 'hospital_name': 'n', 'source_url': 'u'}
        self.assertEqual(self.load(json.dumps(other, separators=(',', ':'))), other)

    def test_unreadable_is_none(self):
        self.assertIsNone(self.load('{"ccn":'))
        self.assertIsNone(bi.load_record_head('/nonexistent.json'))


if __name__ == '__main__':
    unittest.main()
