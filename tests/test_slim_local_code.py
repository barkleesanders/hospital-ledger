"""One price row per service when the parser promotes a CPT/HCPCS code over a charge-master code."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def row(code, local=None, gross=10, payers=0, **extra):
    item = {'code': code, 'code_type': 'CPT', 'description': f'{local} {gross}', 'gross_charge': gross,
            'setting': 'both', 'payer_rates': [{'payer': f'P{n}', 'rate_dollar': 5} for n in range(payers)]}
    if local:
        item['local_code'] = local
    item.update(extra)
    return item


def slim(items):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'scripts').mkdir()
        for name in ('slim_parsed.py', 'slim_kernel.py', 'site_data_metrics.py'):
            shutil.copy2(REPO / 'scripts' / name, root / 'scripts' / name)
        (root / 'data/parsed').mkdir(parents=True)
        (root / 'data/parsed/000001.json').write_text(json.dumps({'hospital_name': 'Fixture', 'items': items}))
        env = {k: v for k, v in os.environ.items() if k not in {'CCNS', 'CCNS_FILE'} and not k.startswith('SLIM_')}
        run = subprocess.run([sys.executable, str(root / 'scripts/slim_parsed.py')], cwd=root, capture_output=True,
                             text=True, timeout=60, env={**env, 'SLIM_NO_GZIP': '1', 'HL_SLIM_KERNEL': '0'})
        if run.returncode:
            raise AssertionError(run.stderr)
        prices = json.loads((root / 'public/data/prices/000001.json').read_text())
        index = json.loads((root / 'public/data/cpt-index.json').read_text())
        return prices, index


class LocalCodeRows(unittest.TestCase):
    def test_services_sharing_a_cpt_keep_their_own_rows(self):
        prices, index = slim([row('87798', 'PX-1', 100, 1), row('87798', 'PX-2', 200, 3),
                              row('87798', 'PX-2', 200, 1)])
        self.assertEqual(sorted((i['code'], i['lc'], i['pc']) for i in prices['items']),
                         [('87798', 'PX-1', 1), ('87798', 'PX-2', 3)])
        # one CPT-index entry per hospital, the one with the most payers
        self.assertEqual([(e['ccn'], e['pc']) for e in index['87798']], [('000001', 3)])

    def test_rows_without_a_local_code_group_as_before(self):
        prices, index = slim([row('99213', gross=100, payers=1), row('99213', gross=120, payers=2),
                              row('99213', gross=130, setting='inpatient')])
        self.assertEqual(sorted(i['gross'] for i in prices['items']), [120, 130])
        self.assertFalse(any('lc' in i for i in prices['items']))
        self.assertEqual(len(index['99213']), 2)

    def test_local_code_row_adds_no_second_index_entry_beside_a_native_one(self):
        prices, index = slim([row('99213', gross=100), row('99213', 'PX-9', 300, 4)])
        self.assertEqual(len(prices['items']), 2)
        self.assertEqual(len(index['99213']), 1)


if __name__ == '__main__':
    unittest.main()
