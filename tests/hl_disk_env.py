"""The disk limit (ops/probe/hl_disk.py) for one test: its own folders, its own claims book, and no waiting.

hl_disk reads its environment once, when it is first imported. `unittest discover` runs every file of this folder in one
process, so the first file that imports it decides for all: a variable set in a later file does nothing (2027-01-02: the
website build stood still in a real 600 s wait). So a test sets the limit here, on the module, and gets it back after.
"""
import os
import tempfile
from unittest import mock

GIB = 1024 ** 3


def own_disk_limit(case, hl_disk, free=None):
    """`free`: bytes the disk says are free, so that a small test machine gives the same answer. None: the real number."""
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    at = lambda *p: os.path.join(tmp.name, *p)
    os.makedirs(at("hl", "runs"))
    patches = [mock.patch.multiple(hl_disk, ROOTS=[at("hl")], RUNS=at("hl", "runs"), BOOK=at("book", "claims.json"),
                                   LOG=at("book", "disk.jsonl"), WAIT_S=0, CAP=8 * GIB, FLOOR=10 * GIB,
                                   _seen={"at": 0.0, "bytes": 0}, _others={})]
    if free is not None:
        real = hl_disk.shutil.disk_usage
        patches.append(mock.patch.object(hl_disk.shutil, "disk_usage", lambda path: real(path)._replace(free=free)))
    for p in patches:
        p.start()
        case.addCleanup(p.stop)
