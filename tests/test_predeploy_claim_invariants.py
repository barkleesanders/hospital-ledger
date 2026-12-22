"""Every entry in predeploy_audit.CLAIMS must honour the documented Claim contract.

The Claim docstring promises: `pattern` is a regex with ONE capture group,
`truth` is a callable returning the expected display string, and `label`
names the claim in the report. audit_source() reads m.group(1), so a pattern
with zero or two groups silently compares the wrong text; duplicate labels
make the report and the label lookups in test_predeploy_claims.py ambiguous.
"""
import importlib.util
import re
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    'predeploy_audit', Path(__file__).resolve().parents[1] / 'scripts/predeploy_audit.py')
audit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = audit
spec.loader.exec_module(audit)


def pattern_problem(pattern):
    """Return why `pattern` breaks the one-capture-group contract, or None if it holds."""
    try:
        compiled = re.compile(pattern)
    except re.error as e:
        return f'does not compile: {e}'
    if compiled.groups != 1:
        return f'has {compiled.groups} capture groups, expected exactly 1'
    return None


class ClaimContract(unittest.TestCase):
    def test_claims_table_is_not_empty(self):
        self.assertGreater(len(audit.CLAIMS), 0)

    def test_every_pattern_compiles_with_exactly_one_capture_group(self):
        for claim in audit.CLAIMS:
            with self.subTest(label=claim.label):
                self.assertIsNone(pattern_problem(claim.pattern))

    def test_every_label_is_unique(self):
        seen = set()
        duplicates = []
        for claim in audit.CLAIMS:
            if claim.label in seen:
                duplicates.append(claim.label)
            seen.add(claim.label)
        self.assertEqual(duplicates, [], f'duplicate Claim labels: {duplicates}')

    def test_every_truth_is_callable(self):
        for claim in audit.CLAIMS:
            with self.subTest(label=claim.label):
                self.assertTrue(callable(claim.truth))


class ClaimContractNegativeControl(unittest.TestCase):
    """The helper must actually reject a broken pattern, or the checks above prove nothing."""

    def test_two_capture_groups_are_rejected(self):
        problem = pattern_problem(r'\| (Rows) \| \*\*([\d,]+)\*\*')
        self.assertIsNotNone(problem)
        self.assertIn('2 capture groups', problem)

    def test_zero_capture_groups_are_rejected(self):
        self.assertIsNotNone(pattern_problem(r'\| Rows \| \*\*[\d,]+\*\*'))

    def test_invalid_regex_is_rejected(self):
        self.assertIsNotNone(pattern_problem(r'([\d,]+'))

    def test_non_capturing_group_does_not_count(self):
        self.assertIsNone(pattern_problem(r'(?:live|stale) \(([\d,]+)\)'))


if __name__ == '__main__':
    unittest.main()
