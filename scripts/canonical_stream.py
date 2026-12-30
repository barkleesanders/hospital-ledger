"""Read a parsed canonical one item at a time, for files too large to json.load.

A whole-file load costs 5 to 7 bytes of memory per raw byte (measured 2026-12-29: 4.3 GB for 637 MB;
about 18.7 GB for the 3.65 GB of CCN 100151). Used only for large canonicals: mini_consume.canonical_stats
above STREAM_ABOVE, and scripts/slim_large.py. Smaller files keep the plain json.load.
"""
import gzip
import json
import re

_WS = re.compile(r'[ \t\n\r]*')


class _Stream:
    """A text file read one JSON value at a time; holds one value plus one chunk."""

    def __init__(self, handle, chunk):
        self.handle, self.chunk = handle, chunk
        self.buf, self.pos, self.eof = '', 0, False
        self.decode = json.JSONDecoder().raw_decode

    def more(self):
        if self.eof:
            return False
        rest = self.buf[self.pos:]
        # Grow with the unread part, so one huge value is not re-parsed once per chunk.
        data = self.handle.read(max(self.chunk, len(rest)))
        self.eof = not data
        self.buf, self.pos = rest + data, 0
        return bool(data)

    def fail(self, message):
        raise json.JSONDecodeError(message, self.buf[self.pos:self.pos + 80], 0)

    def peek(self):
        """Next non-space character, or '' at end of file."""
        while True:
            self.pos = _WS.match(self.buf, self.pos).end()
            if self.pos < len(self.buf):
                return self.buf[self.pos]
            if not self.more():
                return ''

    def take(self, allowed):
        char = self.peek()
        if not char or char not in allowed:
            self.fail(f'expected one of {allowed!r}')
        self.pos += 1
        return char

    def value(self):
        self.peek()
        while True:
            try:
                value, end = self.decode(self.buf, self.pos)
            except json.JSONDecodeError:
                if not self.more():
                    raise
                continue
            # A number cut by the chunk edge ("12" of "123", "1." of "1.5") decodes
            # short, so a value counts only once a delimiter or end of file follows it.
            after = _WS.match(self.buf, end).end()
            if (after < len(self.buf) and self.buf[after] in ',:]}') or not self.more():
                self.pos = end
                return value

    def array(self):
        self.take('[')
        if self.peek() == ']':
            self.pos += 1
            return
        while True:
            yield self.value()
            if self.take(',]') == ']':
                return


def stream_items(path, header, chunk=1 << 20):
    """Yield the items of the canonical at `path`, and fill the dict `header` with every other top-level
    key. `header` is complete only when the generator is exhausted (some keys follow the items). Raises
    json.JSONDecodeError on bad or truncated JSON, possibly after some items; "items" must be one array."""
    with (gzip.open if str(path).endswith('.gz') else open)(path, 'rt') as handle:
        stream, seen = _Stream(handle, chunk), False
        stream.take('{')
        closed = stream.peek() == '}'
        if closed:
            stream.pos += 1
        while not closed:
            if stream.peek() != '"':
                stream.fail('expected a key')
            key = stream.value()
            stream.take(':')
            if key == 'items':
                if seen:
                    stream.fail('"items" appears twice')
                seen = True
                yield from stream.array()
            else:
                header[key] = stream.value()
            closed = stream.take(',}') == '}'
        if stream.peek():
            stream.fail('extra data')
