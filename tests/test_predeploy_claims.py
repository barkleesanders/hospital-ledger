"""Publish-volatile README figures must be live links, never hardcoded numbers."""
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'predeploy_audit', ROOT / 'scripts/predeploy_audit.py')
audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = audit
spec.loader.exec_module(audit)

# The hardcoded forms the README carried until 2026-12-26, one per LIVE_ONLY entry.
OLD_FORMS = {
    'price-preview hospitals': '| Hospitals with a standardized on-site price preview | **5,609** (5,567 index entries, including 3 zero-row entries) |',
    'standardized price rows': '| Standardized price rows across those hospitals | **89,810,584** |',
    'CPT/HCPCS-coded rows': '| CPT- / HCPCS-coded rows (patient-comparable) | **20.1 M** |',
    'CMS-required hospitals with a live MRF': '| CMS-required hospitals with a verified live MRF | **3,985 (86.2%)** |',
    'Stage 4 coverage line': 'live (5,609 nonempty on-site price previews; R2 summary checked 2026-11-06)',
    'closing-paragraph parsed count': "Stage 4 is live, and 5,612 hospitals' MRFs have been",
}


class LiveOnlyFigures(unittest.TestCase):
    def test_every_entry_has_an_old_form_and_flags_it(self):
        self.assertEqual({e[0] for e in audit.LIVE_ONLY}, set(OLD_FORMS))
        for label, _where, pattern, _field in audit.LIVE_ONLY:
            with self.subTest(label=label):
                self.assertIsNotNone(re.search(pattern, OLD_FORMS[label]))

    def test_qualified_and_unbolded_numbers_are_flagged_too(self):
        variants = {
            'price-preview hospitals': '| Hospitals with a standardized on-site price preview | about 5,609 | x |',
            'standardized price rows': '| Standardized price rows across those hospitals | **~90,121,823** | x |',
            'CPT/HCPCS-coded rows': '| CPT- / HCPCS-coded rows (patient-comparable) | 20.2 M | x |',
            'CMS-required hospitals with a live MRF': '| CMS-required hospitals with a verified live MRF | **live** (4,090) | x |',
            'Stage 4 coverage line': 'live (nonempty on-site price previews: 5,609)',
            'closing-paragraph parsed count': "Stage 4 is live, and about 5,612 hospitals' MRFs have been",
        }
        for label, _where, pattern, _field in audit.LIVE_ONLY:
            with self.subTest(label=label):
                self.assertIsNotNone(re.search(pattern, variants[label]))

    def test_readme_carries_no_hardcoded_live_figure(self):
        for label, where, pattern, _field in audit.LIVE_ONLY:
            with self.subTest(label=label):
                self.assertIsNone(re.search(pattern, (ROOT / where).read_text()))

    def test_fields_exist_in_the_summary_contract(self):
        # Offline fallback copy; the field names are the publish contract.
        summary = json.loads((ROOT / 'public/data/summary.json').read_text())
        for label, _where, _pattern, field in audit.LIVE_ONLY:
            with self.subTest(label=label):
                self.assertIn(field, summary)

    def test_audit_source_fails_on_a_hardcoded_figure(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'README.md').write_text('\n'.join(OLD_FORMS.values()) + '\n')
            with patch.object(audit, 'ROOT', Path(tmp)), \
                    patch.object(audit, 'CLAIMS', []), patch.object(audit, 'FORBIDDEN', []):
                stale = audit.audit_source()
        self.assertEqual(len(stale), len(audit.LIVE_ONLY))
        self.assertTrue(all(c.label.startswith('LIVE-ONLY figure hardcoded') for c, *_ in stale))

    def test_audit_source_passes_a_live_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'README.md').write_text(
                '| Standardized price rows across those hospitals | **live** | x |\n'
                'Snapshot of the 2026-12-26 generation: 90,121,823 standardized rows.\n')
            with patch.object(audit, 'ROOT', Path(tmp)), \
                    patch.object(audit, 'CLAIMS', []), patch.object(audit, 'FORBIDDEN', []):
                self.assertEqual(audit.audit_source(), [])


if __name__ == '__main__':
    unittest.main()
