"""Every distinct price row is published; the CPT index gets one row per hospital, code and setting."""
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


def slim(items, **head):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / 'scripts').mkdir()
        for name in ('slim_parsed.py', 'slim_kernel.py', 'site_data_metrics.py'):
            shutil.copy2(REPO / 'scripts' / name, root / 'scripts' / name)
        (root / 'data/parsed').mkdir(parents=True)
        (root / 'data/parsed/000001.json').write_text(json.dumps({'hospital_name': 'Fixture', **head, 'items': items}))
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
                         [('87798', 'PX-1', 1), ('87798', 'PX-2', 1), ('87798', 'PX-2', 3)])
        # one CPT-index entry per hospital, the one with the most payers
        self.assertEqual([(e['ccn'], e['pc']) for e in index['87798']], [('000001', 3)])

    def test_services_sharing_a_code_all_keep_their_prices(self):
        # 291308 published 117 rows of 9,273: one per code, whatever the service or price
        prices, index = slim([row('C1713', gross=100, payers=1, description='Screw 3 mm'),
                              row('C1713', gross=900, payers=2, description='Plate 12 hole'),
                              row('C1713', gross=950, payers=2, description='Plate 12 hole'),
                              row('C1713', gross=950, payers=2, description='Plate 12 hole', code_type='CDM'),
                              row('C1713', gross=130, setting='inpatient')])
        self.assertEqual(sorted(i['gross'] for i in prices['items']), [100, 130, 900, 950, 950])
        # the code's cross-hospital list still gets one row per setting: most payers, first in the file
        self.assertEqual(sorted(e['gross'] for e in index['C1713']), [130, 900])

    def test_only_a_row_repeated_whole_is_dropped_and_every_row_is_counted(self):
        twice = row('99213', gross=100, payers=7)
        prices, _ = slim([twice, dict(twice), {**twice, 'cash_discount': 60}, {**twice, 'max_negotiated': 9},
                          {**twice, 'payer_rates': twice['payer_rates'][:6]}, row('', gross=None, description='')])
        self.assertEqual(len(prices['items']), 4)
        counts = prices['counts']
        self.assertEqual(counts['skipped']['repeated_row'], 1)
        self.assertEqual(counts['raw'], counts['display'] + sum(counts['skipped'].values()))

    def test_local_code_row_adds_no_second_index_entry_beside_a_native_one(self):
        prices, index = slim([row('99213', gross=100), row('99213', 'PX-9', 300, 4)])
        self.assertEqual(len(prices['items']), 2)
        self.assertEqual(len(index['99213']), 1)


class OnlyMinimumOrMaximum(unittest.TestCase):
    """230195: a payer row that states a percentage has its own minimum and maximum and no dollar price."""
    BARE = {'gross_charge': None, 'payer_rates': []}

    def shown(self, items, **head):
        prices, index = slim(items, **{'one_row_per_payer': True, **head})
        counts = prices['counts']
        self.assertEqual(counts['raw'], counts['display'] + sum(counts['skipped'].values()))
        return sorted(((i['desc'], i['gross'], i['min'], i['max'], i['pc']) for i in prices['items']), key=str), counts['skipped'], index

    def test_shown_beside_a_priced_row_of_the_same_service_in_any_order(self):
        rows = [row('10035', description='Biopsy', gross=None, payers=2, min_negotiated=126, max_negotiated=253),
                row('10035', description='Biopsy', **self.BARE, min_negotiated=252.82, max_negotiated=252.82)]
        for items in (rows, rows[::-1]):
            got, skipped, index = self.shown(items)
            self.assertEqual(got, [('Biopsy', None, 126, 253, 2), ('Biopsy', None, 252.82, 252.82, 0)])
            self.assertEqual(skipped['unpriced'], 0)
            self.assertEqual([(e['pc'], e['max']) for e in index['10035']], [(2, 253)])
            # 180016, code 0018U: a file with one row per service, where 50.0 is a percentage
            got, skipped, _ = self.shown(items, one_row_per_payer=None)
            self.assertEqual((len(got), skipped['unpriced']), (1, 1))

    def test_never_stands_for_its_code_before_a_priced_row(self):
        _, _, index = self.shown([row('10035', description='Biopsy', **self.BARE, max_negotiated=9),
                                  row('10035', description='Biopsy', gross=None, cash_discount=40)])
        self.assertEqual([e.get('cash') for e in index['10035']], [40])

    def test_a_hospitals_own_code_type_is_no_obstacle(self):
        got, _, _ = self.shown([row('A1', description='Kit', code_type='LOCAL'),
                                row('A1', description='Kit', code_type='LOCAL', **self.BARE, max_negotiated=9)])
        self.assertEqual(len(got), 2)

    def test_not_shown_and_counted_without_a_priced_row_of_that_service(self):
        # 180016 writes percentages in these fields, in rows of their own: 85.0 must not become $85
        bare = {**self.BARE, 'min_negotiated': 85.0, 'max_negotiated': 85.0}
        got, skipped, _ = self.shown([
            row('99213', description='Visit'), row('99214', description='Visit', **bare),
            row('99213', description='Other', **bare), row('99213', description='Visit', **{**bare, 'setting': 'inpatient'}),
            row('99213', 'PX-1', description='Visit', **bare), row('', description='Unknown', **bare),
            row('99213', description='Visit', gross=None)])
        self.assertEqual([g[0] for g in got], ['Visit'])
        self.assertEqual((skipped['unpriced'], skipped['missing_code']), (5, 1))

    def test_a_row_without_a_list_price_does_not_hide_a_dated_one(self):
        dated = {'header': 'STD CHARGE 01/01/26', 'effective_date': '2026-01-01', 'column_1based': 4}
        got, skipped, _ = self.shown([row('A1', description='Kit', gross=100, gross_charge_source=dated),
                                      row('A1', description='Kit', gross=None, payers=1),
                                      row('A1', description='Kit', **self.BARE, min_negotiated=5)])
        self.assertEqual(len(got), 3)
        self.assertEqual(skipped['conflicting_historical_gross'], 0)


if __name__ == '__main__':
    unittest.main()
