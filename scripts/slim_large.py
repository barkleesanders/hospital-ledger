"""Run slim_parsed.py, unchanged, on canonicals too large to load whole.

    CCNS=100151 python3 scripts/slim_large.py        (publish_mini.py calls it for large files)

slim_parsed.py must stay byte-identical: the hl-slim kernel refuses any other version of it and every run
would fall back to Python. So this runs that very file and changes only what json.load returns for a parsed
canonical: a record whose items are read from disk as slim_parsed.py loops over them.

Each item's payer_rates is cut to the rates slim_parsed.py can publish (its top five) while still reporting
the full count, because the de-duplication map keeps one item per published row and the full lists are most
of the file. scripts/test_canonical_stream.py fails if slim_parsed.py starts reading more than that.
"""
import json
import os
import runpy
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from canonical_stream import stream_items

SCRIPT = os.path.join(HERE, 'slim_parsed.py')
PARSED = os.path.join(os.path.dirname(HERE), 'data', 'parsed')
KEEP = 5   # slim_parsed.py publishes the five highest rate_dollar payers


def shared_keys(row):
    """json.load keeps one copy of each key for the whole file; item-by-item reading makes one per item."""
    return {sys.intern(key): value for key, value in row.items()}


class CutRates(list):
    """The rates that can be published; len() is the number the file states."""

    def __init__(self, rates):
        best = sorted((p for p in rates if p.get('rate_dollar')), key=lambda p: p.get('rate_dollar', 0), reverse=True)
        super().__init__(shared_keys(p) for p in best[:KEEP])
        self.total = len(rates)

    def __len__(self):
        return self.total


class Items:
    """What slim_parsed.py does with `items`: loop once, then take the length."""

    def __init__(self, path, header):
        self.path, self.header, self.count, self.started = path, header, None, False

    def __iter__(self):
        if self.started:
            raise RuntimeError('a streamed canonical can be read only once')
        self.started = True
        count = 0
        for item in stream_items(self.path, self.header):
            count += 1
            item = shared_keys(item)
            if item.get('payer_rates'):
                item['payer_rates'] = CutRates(item['payer_rates'])
            yield item
        self.count = count

    def __len__(self):
        if self.count is None:
            raise RuntimeError('the length is known only after every item was read')
        return self.count


class Canonical(dict):
    """The other top-level keys arrive while the items are read, so an earlier look at one is an error."""

    def __init__(self, path):
        super().__init__()
        self.items_read = Items(path, self)

    def get(self, key, default=None):
        if key == 'items':
            return self.items_read
        if self.items_read.count is None:
            raise RuntimeError(f'{key} was read before the items')
        return super().get(key, default)


def main():
    if not os.environ.get('CCNS', '').replace(',', ' ').split():
        sys.exit('slim_large.py: set CCNS; a full run belongs to slim_parsed.py')
    os.environ['HL_SLIM_KERNEL'] = '0'   # the kernel holds whole files in memory
    load = json.load

    def load_or_stream(handle, *args, **kwargs):
        name = getattr(getattr(handle, 'buffer', None), 'name', None) or getattr(handle, 'name', '')
        path = os.path.abspath(name) if isinstance(name, str) and name else ''
        if os.path.dirname(path) == PARSED:
            print(f'  streaming {os.path.basename(path)}', flush=True)
            return Canonical(path)
        return load(handle, *args, **kwargs)

    json.load = load_or_stream
    try:
        runpy.run_path(SCRIPT, run_name='__main__')
    finally:
        json.load = load


if __name__ == '__main__':
    main()
