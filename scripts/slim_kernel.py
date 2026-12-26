"""Shell-out to the hl-slim kernel for slim_parsed.py's per-file loop.

run() returns {path: result} for the files the kernel handled. Anything missing
from it (kernel absent, disabled, crashed, or a file it calls unsupported) is
processed by the Python loop exactly as before, so the kernel can only make the
run faster, never change which files are published.

  HL_SLIM_KERNEL=0        disable
  HL_SLIM_KERNEL=/path    use that binary (default ~/.local/bin/hl-slim)
  HL_SLIM_JOBS            threads (default 4)
  HL_SLIM_INFLIGHT_MB     cap on uncompressed input held at once (default 1200)
"""
import atexit
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

DEFAULT_BINARY = '~/.local/bin/hl-slim'
# Per-file base for CPT stream sequence numbers; the sort only needs order.
SEQ_STRIDE = 10_000_000_000


def binary():
    value = os.environ.get('HL_SLIM_KERNEL', '').strip()
    if value == '0':
        return None
    path = os.path.expanduser(value or DEFAULT_BINARY)
    return path if os.access(path, os.X_OK) else None


# One chunk's staged files are consumed and removed before the next is built,
# which bounds the extra disk and the results held in memory.
CHUNK_FILES = 64
CHUNK_BYTES = 40 << 20  # compressed; roughly 1 GB of JSON
PREFIX = 'hl_slim_'


def _sweep(parent):
    """Remove stage directories left by runs that were killed."""
    for name in os.listdir(parent):
        parts = name.split('_')
        if not name.startswith(PREFIX) or len(parts) < 4 or not parts[2].isdigit():
            continue
        try:
            os.kill(int(parts[2]), 0)
        except ProcessLookupError:
            shutil.rmtree(os.path.join(parent, name), ignore_errors=True)
        except OSError:
            pass


def _stat(path):
    try:
        st = os.stat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


class Kernel:
    """take(i) returns file i's verified result, or None for Python to do it."""

    def __init__(self, paths, ccn_of, stage_parent, cpt, script):
        self.paths, self.ccn_of, self.parent, self.cpt = paths, ccn_of, stage_parent, cpt
        self.exe = binary()
        self.stage, self.end, self.results, self.before = None, 0, {}, {}
        if self.exe:
            try:
                _sweep(stage_parent)
                with open(script, 'rb') as handle:
                    self.script_sha = hashlib.sha256(handle.read()).hexdigest()
                atexit.register(self.close)
            except OSError as error:
                self._off(error)

    def close(self):
        if self.stage:
            shutil.rmtree(self.stage, ignore_errors=True)
            self.stage = None

    def _off(self, error):
        print(f'slim kernel unavailable, using Python for the remaining files: {error}', file=sys.stderr)
        self.exe, self.results = None, {}
        self.close()

    def _next_chunk(self, start):
        self.close()
        end, size = start, 0
        while end < len(self.paths) and end - start < CHUNK_FILES and size < CHUNK_BYTES:
            size += (_stat(self.paths[end]) or (0, 0))[0]
            end += 1
        self.end, self.results = end, {}
        self.before = {i: _stat(self.paths[i]) for i in range(start, end)}
        try:
            self.stage = tempfile.mkdtemp(prefix=f'{PREFIX}{os.getpid()}_', dir=self.parent)
            spec = {
                'stage_dir': self.stage, 'cpt': self.cpt, 'script_sha256': self.script_sha,
                'files': [{'ccn': self.ccn_of(self.paths[i]), 'path': self.paths[i], 'index': i}
                          for i in range(start, end)],
            }
            proc = subprocess.run([self.exe], input=json.dumps(spec), capture_output=True, text=True,
                                  encoding='utf-8',
                                  timeout=float(os.environ.get('HL_SLIM_TIMEOUT_S', '900')))
            if proc.returncode != 0:
                raise RuntimeError(f'exit {proc.returncode}: {proc.stderr[-300:]}')
            # split on newline only: names may carry U+2028 / U+0085
            rows = [json.loads(line) for line in proc.stdout.split('\n') if line]
            self.results = {r['ccn']: r for r in rows}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as error:
            self._off(error)

    def take(self, index, out_dir):
        """Move file `index`'s staged price file into place and return its rows."""
        if self.exe and index >= self.end:
            self._next_chunk(index)
        path = self.paths[index]
        result = self.results.get(self.ccn_of(path))
        if not result:
            return None
        try:
            if not result.get('ok'):
                raise ValueError(result.get('why'))
            if _stat(path) != self.before[index]:
                raise ValueError('input changed while the kernel ran')
            with open(result['price_file'], 'rb') as handle:
                if hashlib.sha256(handle.read()).hexdigest() != result['sha256']:
                    raise ValueError('output hash mismatch')
            os.replace(result['price_file'], os.path.join(out_dir, self.ccn_of(path) + '.json'))
        except (OSError, ValueError, KeyError) as error:
            print(f'slim kernel: {self.ccn_of(path)} handled by Python ({error})', file=sys.stderr)
            return None
        return result
