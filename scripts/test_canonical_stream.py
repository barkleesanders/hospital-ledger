"""Large canonicals are read item by item: same bytes out as slim_parsed.py and json.load, bounded memory."""
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
for part in ('scripts', 'ops/probe'):
    sys.path.insert(0, str(REPO / part))
import mini_consume
from canonical_stream import stream_items

# Peak RSS of the child, in KiB on Linux and bytes on macOS.
PEAK = '''import os, subprocess, sys
p = subprocess.Popen([sys.executable, *sys.argv[1:]], stdout=subprocess.DEVNULL)
_, status, usage = os.wait4(p.pid, 0)
print(os.waitstatus_to_exitcode(status), usage.ru_maxrss * (1 if sys.platform == 'darwin' else 1024))
'''
STATS = ('import sys; sys.path.insert(0, sys.argv[1]); import mini_consume; '
         'mini_consume.STREAM_ABOVE = 0; mini_consume.canonical_stats(sys.argv[2])')
SCRIPTS = ('slim_parsed.py', 'slim_kernel.py', 'slim_large.py', 'canonical_stream.py', 'site_data_metrics.py')


def peak(*args, **kwargs):
    out = subprocess.run([sys.executable, '-c', PEAK, *args], capture_output=True, text=True, check=True, **kwargs)
    code, rss = out.stdout.split()
    if code != '0':
        raise AssertionError(f'child exit {code}: {out.stderr}')
    return int(rss)


def big_canonical(path, items):
    """`items` rows over 50 codes, 400 payers each: raw size grows, distinct rows do not."""
    rates = json.dumps([{'payer': f'Payer number {n}', 'plan': 'Commercial', 'rate_dollar': n + 1.5} for n in range(400)])
    with gzip.open(path, 'wt', compresslevel=1) as handle:
        handle.write('{"hospital_name":"Fixture","source_updated":"2026-01-01","items":[')
        for n in range(items):
            handle.write((',' if n else '') + '{"code":"%d","code_type":"CPT","description":"x","gross_charge":10,'
                         '"payer_rates":%s}' % (99000 + n % 50, rates))
        handle.write(f'],"row_count":{items}}}')


def tree(root):
    (root / 'scripts').mkdir(parents=True)
    for name in SCRIPTS:
        shutil.copy2(REPO / 'scripts' / name, root / 'scripts' / name)
    (root / 'data/parsed').mkdir(parents=True)
    (root / 'public/data/prices').mkdir(parents=True)


def slim_env(ccns):
    env = {k: v for k, v in os.environ.items() if not k.startswith(('SLIM_', 'HL_SLIM'))}
    return {**env, 'CCNS': ccns, 'HL_SLIM_KERNEL': '0'}


def tricky_items():
    """Every field slim_parsed.py reads, ties and gaps in the rates, duplicates that replace each other."""
    items = []
    for n in range(400):
        rates = [{'payer': f'P{(n * 7 + k) % 13} ' + 'x' * 50, 'plan': 'A', 'rate_dollar': [None, 0, 5, 5, 9.25, k][k % 6]}
                 for k in range(n % 17)]
        item = {'code': f'{99000 + n % 90}', 'code_type': ['CPT', 'HCPCS', '', 'LOCAL', None][n % 5],
                'description': f'Service {n} \u2028 "q"' + 'd' * (n % 120), 'gross_charge': [None, 10, 10.5, 0][n % 4],
                'cash_discount': [None, 3][n % 2], 'min_negotiated': [None, 1.5][n % 2], 'max_negotiated': 99,
                'payer_rates': [rates, None, []][0 if n % 11 else n % 3], 'billing_class': ['', 'facility'][n % 2],
                'setting': ['', 'inpatient', 'outpatient'][n % 3]}
        if n % 9 == 0:
            item['local_code'] = f'L{n % 4}'
        if n % 31 == 0:
            item['gross_charge_source'] = {'effective': '2020-01-01'}
        if n % 50 == 0:
            item['code'] = ''
        items.append(item)
    return items


class Reader(unittest.TestCase):
    def read(self, text, chunk):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'c.json')
            with open(path, 'w') as handle:
                handle.write(text)
            header = {}
            return list(stream_items(path, header, chunk=chunk)), header

    def test_same_as_json_load_at_every_chunk_edge(self):
        for text in (
            '{"a":"x \\u2028 \\" ] }","n":12345,"f":-1.5e+3,"items":[{"p":[1,2.25,{"q":"}]"}]}, 7 ,null,"s",[]],'
            '"tail":{"items":[1]},"t":true}',
            ' {\n "items" : [ ] ,\n "row_count" : 3 }\n ', '{}', '{"a":1}',
        ):
            whole = json.loads(text)
            items = whole.pop('items', [])
            for chunk in (1, 2, 3, 7, 64, 1 << 20):
                self.assertEqual(self.read(text, chunk), (items, whole), (text, chunk))

    def test_bad_or_truncated_json_is_refused(self):
        for text in ('', '{', '{"items":[1,', '{"items":[1]', '{"items":[1]}x', '{"items":[1,]}', '{"a":1,}',
                     '{"a" 1}', '{a:1}', '{"items":[1 2]}', '{"a":1.}', '\ufeff{}', '{"items":[1],"items":[2]}',
                     '{"items":{"a":1}}'):
            for chunk in (1, 5, 1 << 20):
                with self.assertRaises(json.JSONDecodeError, msg=(text, chunk)):
                    self.read(text, chunk)


class SameOutput(unittest.TestCase):
    def run_script(self, script, documents):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            tree(root)
            for ccn, text in documents.items():
                with gzip.open(root / f'data/parsed/{ccn}.json.gz', 'wt') as handle:
                    handle.write(text)
            done = subprocess.run([sys.executable, str(root / 'scripts' / script)], cwd=root, capture_output=True, text=True,
                                  env=slim_env(','.join(documents)))
            files = {str(p.relative_to(root)): p.read_bytes() for d in ('public', 'data') for p in (root / d).rglob('*')
                     if p.is_file() and p.suffix != '.gz'}
            return done, files

    def test_every_output_file_is_byte_identical(self):
        head = {'hospital_name': 'Fixture', 'source_url': 'https://h.example/f.csv', 'source_updated': '2026-01-01'}
        documents = {'000001': json.dumps({**head, 'items': tricky_items(), 'row_count': 401, 'format_detected': 'csv'}),
                     '000002': json.dumps({**head, 'items': [], 'row_count': 0})}
        plain, want = self.run_script('slim_parsed.py', documents)
        large, got = self.run_script('slim_large.py', documents)
        self.assertEqual((plain.returncode, large.returncode), (0, 0), plain.stderr + large.stderr)
        self.assertEqual(large.stdout.count('streaming'), 2)
        self.assertIn('public/data/prices/000001.json', want)
        self.assertGreater(json.loads(want['public/data/prices/000001.json'])['n_slim'], 50)
        self.assertEqual(got, want)

    def test_a_truncated_file_fails_and_writes_no_price_file(self):
        done, files = self.run_script('slim_large.py', {'000001': '{"items":[{"code":"99213","gross_charge":1}'})
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn('public/data/prices/000001.json', files)

    def test_a_full_run_is_refused(self):
        for ccns in ('', ' , '):
            done = subprocess.run([sys.executable, str(REPO / 'scripts/slim_large.py')], env=slim_env(ccns), capture_output=True)
            self.assertIn(b'set CCNS', done.stderr)


class Stats(unittest.TestCase):
    def test_same_numbers_on_both_sides_of_the_threshold(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'c.json.gz')
            with gzip.open(path, 'wt') as handle:
                json.dump({'items': tricky_items() + [{'code': 'x'}], 'source_updated': '2026-01-01'}, handle)
            whole = mini_consume.canonical_stats(path)
            with mock.patch.object(mini_consume, 'STREAM_ABOVE', 0), \
                    mock.patch.object(mini_consume.json, 'load', side_effect=AssertionError('loaded whole')):
                self.assertEqual(mini_consume.canonical_stats(path), whole)
            self.assertEqual(whole['rows'], 401)


class SizeHold(unittest.TestCase):
    def test_the_override_needs_exactly_one_named_hospital(self):
        import cloud_consume
        for args in ([], ['--ccns', '100151,000001'], ['--reparse', 'jobs.json', '--ccns', '100151']):
            with mock.patch.object(sys, 'argv', ['cloud_consume.py', *args]), \
                    mock.patch.dict(os.environ, {'HL_MAX_RAW_CANONICAL': '4000000000'}), \
                    self.assertRaisesRegex(SystemExit, 'one hospital'):
                cloud_consume.main()


class BoundedMemory(unittest.TestCase):
    """300 items are 7 MB raw and 3,000 are 70 MB; a whole-file load grows by several hundred MB between them."""
    ALLOWED_GROWTH = 60 << 20

    def growth(self, measure):
        peaks = []
        for items in (300, 3000):
            with tempfile.TemporaryDirectory() as directory:
                peaks.append(measure(Path(directory), items))
        return peaks[1] - peaks[0]

    def test_slim_large(self):
        def measure(root, items):
            tree(root)
            big_canonical(root / 'data/parsed/000001.json.gz', items)
            rss = peak(str(root / 'scripts/slim_large.py'), cwd=root, env=slim_env('000001'))
            prices = json.loads((root / 'public/data/prices/000001.json').read_text())
            self.assertEqual((prices['n_slim'], prices['counts']['raw'], prices['n_total_raw']), (50, items, items))
            return rss
        self.assertLess(self.growth(measure), self.ALLOWED_GROWTH)

    def test_canonical_stats(self):
        def measure(root, items):
            big_canonical(root / 'c.json.gz', items)
            return peak('-c', STATS, str(REPO / 'ops/probe'), str(root / 'c.json.gz'))
        self.assertLess(self.growth(measure), self.ALLOWED_GROWTH)


if __name__ == '__main__':
    unittest.main()
