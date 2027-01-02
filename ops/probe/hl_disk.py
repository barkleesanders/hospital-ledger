#!/usr/bin/env python3
"""hl_disk — the one disk limit for everything Hospital Ledger writes on this host.

Two limits, both checked before a large write (and every few seconds during a download):
  CAP    bytes all Hospital Ledger folders (ROOTS) may hold together
  FLOOR  bytes that stay free on the disk, whoever used the rest
When a write does not fit, `require` first removes sources that a dead run left behind (they are downloaded again
from their URL), then waits, then raises NoRoom: the caller puts the page off to the next run. Nothing is cut short.

Measured 2027-01-02 on this 48 GB disk:
  FLOOR 10 GiB. The host raises its disk alarm and holds back new runs at 80 % used, which is 9.5 GiB free. Other
        work used about 1 GB an hour between the hourly cleanups.
  CAP   8 GiB. 1.6 GiB of files that stay (run records, state), and the largest single source the build takes
        (4.6 GiB, cloud_consume.fit_build) with SPARE: 7.2 GiB. An ordinary batch (3 GB of sources) needs 3.8 GiB, so a
        second one starts only if it fits too.
  SPARE 1.1 GB for what is built from the sources: as much as the sources, but at most this. Over 218 runs the packed
        result was at most 1.03 GB; for batches over 2.5 GB it was 0.08 times the sources (median), 0.17 (95th percentile).
        The exact size is checked again when each archive is about to be written.

  hl_disk.py status | evict [--apply]
"""
import fcntl, glob, json, os, re, shutil, sys, time

GIB = 1024 ** 3
CAP = int(os.environ.get("HL_DISK_CAP_BYTES") or 8 * GIB)
FLOOR = int(os.environ.get("HL_DISK_RESERVE_BYTES") or 10 * GIB)
SPARE = 11 * 10 ** 8
UNKNOWN_BYTES = 5 * 10 ** 8                 # a source whose server never gave a size
WAIT_S = int(os.environ.get("HL_DISK_WAIT_S") or 600)
DEAD_AFTER_S = 1800                         # a run without an owner is dead only when nothing in it changed for this long
SHARE = os.path.expanduser("~/.local/share")
STATE = os.path.expanduser("~/.local/state")
ROOTS = [p for p in (os.environ.get("HL_DISK_ROOTS") or ":".join(
    [os.path.join(SHARE, n) for n in ("hl-cloud", "hl-state")] +
    [os.path.join(STATE, n) for n in ("hl-reparse", "hl-probe", "hl-counts", "hl-discovery", "hl-ingest", "hl-follow")])).split(":") if p]
RUNS = os.environ.get("HL_RUNS_DIR") or os.path.join(ROOTS[0], "runs")
BOOK = os.environ.get("HL_DISK_BOOK") or os.path.join(STATE, "hl-probe", "disk-claims.json")
LOG = os.path.join(os.path.dirname(BOOK), "disk.jsonl")
OWNER = ".owner"                            # in a run folder: "<pid> <start time>" of the process that works on it
_seen = {"at": 0.0, "bytes": 0}
_others = {}                                # {folder: (when read, bytes promised to other runs)}


class NoRoom(OSError):
    """The write would pass a limit. An OSError: callers treat it as host trouble, never as the file's fault."""


def size_of(path):
    """Bytes on disk of a file or folder; a file with several names counts once. What vanishes meanwhile counts 0."""
    total, todo, links = 0, [path], set()
    while todo:
        p = todo.pop()
        try:
            st = os.lstat(p)
            if os.path.isdir(p) and not os.path.islink(p):
                with os.scandir(p) as it: todo += [e.path for e in it]
            elif st.st_nlink > 1:
                if (st.st_dev, st.st_ino) in links: continue
                links.add((st.st_dev, st.st_ino))
            total += st.st_blocks * 512
        except (FileNotFoundError, NotADirectoryError):
            pass
    return total


def used(fresh=False):
    """Bytes all ROOTS hold now. A walk takes about 0.1 s here, so a download loop sees a value up to 3 s old."""
    if fresh or time.monotonic() - _seen["at"] > 3 or not _seen["at"]:
        _seen.update(bytes=sum(size_of(r) for r in ROOTS), at=time.monotonic())
    return _seen["bytes"]


def born(pid):
    """Start time of a process (so that a reused pid is not taken for it), or None when it is gone."""
    try:
        with open(f"/proc/{pid}/stat") as f: rest = f.read().rsplit(")", 1)[1].split()
        return None if rest[0] == "Z" else rest[19]
    except (OSError, IndexError):
        return None


def alive(mark):
    return bool(mark) and born(mark[0]) == str(mark[1])


def me():
    return [os.getpid(), born(os.getpid())]


def _book(change=None):
    """Claims of live processes: [{run, bytes, mark}]. `change` edits the list under the lock."""
    os.makedirs(os.path.dirname(BOOK), exist_ok=True)
    with open(BOOK + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(BOOK) as f: rows = json.load(f)
        except (FileNotFoundError, ValueError):
            rows = []
        rows = [r for r in rows if alive(r["mark"])]
        if change:
            rows = change(rows)
            with open(BOOK + ".tmp", "w") as f: json.dump(rows, f)
            os.replace(BOOK + ".tmp", BOOK)
        return rows


def _in(path, folder):
    return (path + os.sep).startswith(folder + os.sep)


def promised(path=None, rows=None):
    """Bytes other work claimed and has not written yet. A claim inside a claimed folder (one sandbox's results in its run)
    uses up what the folder claimed, so of the two the larger one counts."""
    path = os.path.realpath(path) if path else ""
    rows = [r for r in (_book() if rows is None else rows) if not _in(path, r["run"])]
    rest = [max(0, r["bytes"] - size_of(r["run"])) for r in rows]
    total = 0
    for i, r in enumerate(rows):
        if any(_in(r["run"], o["run"]) for o in rows if o is not r): continue
        total += max(rest[i], sum(rest[k] for k, o in enumerate(rows) if o is not r and _in(o["run"], r["run"])))
    return total


def budget(path, fresh=False):
    """Bytes that may still be written at `path`: the smaller of what CAP and FLOOR leave. 0 or less: nothing."""
    at = path
    while not os.path.isdir(at): at = os.path.dirname(at) or "/"
    when, other = _others.get(at, (0.0, 0))
    if fresh or not when or time.monotonic() - when > 3:
        other = promised(path)
        _others[at] = (time.monotonic(), other)
    return min(shutil.disk_usage(at).free - FLOOR, CAP - used(fresh)) - other


def note(kind, **more):
    try:
        os.makedirs(os.path.dirname(LOG), exist_ok=True)
        with open(LOG, "a") as f: f.write(json.dumps({"at": time.strftime("%FT%TZ", time.gmtime()), "kind": kind, **more}) + "\n")
    except OSError:
        pass


def own(run):
    """Mark a run folder as worked on by this process."""
    with open(os.path.join(run, OWNER), "w") as f: f.write("%d %s" % tuple(me()))


def dead_sources(now=None):
    """[(path, bytes)] of sources that a dead run left: <run>/src and <run>/daytona of a run without a result or a finished
    build, whose owner is gone. Everything there is downloaded or built again from jobs.json, which stays."""
    now, out = now or time.time(), []
    for run in sorted(glob.glob(os.path.join(RUNS, "*"))):
        try: out += _dead(run, now)
        except FileNotFoundError: pass              # another process removed it during the look
    return out


def _dead(run, now):
    has = lambda n: os.path.exists(os.path.join(run, n))
    if has("prepared.json") or not has("jobs.json"): return []
    parts = [os.path.join(run, n) for n in ("src", "daytona") if os.path.isdir(os.path.join(run, n))]
    if not parts: return []
    if has(OWNER):
        with open(os.path.join(run, OWNER)) as f: mark = f.read().split()
        if len(mark) != 2 or alive(mark): return []
    elif running("cloud_consume.py"): return []     # made before this file existed: no consumer of any kind may be running
    newest = max((os.lstat(os.path.join(d, n)).st_mtime for p in parts for d, _, ns in os.walk(p) for n in ns), default=0)
    if now - max(newest, os.stat(run).st_mtime) < DEAD_AFTER_S: return []
    return [(p, size_of(p)) for p in parts]


def running(name):
    """True when a process on this host runs `name` (or its arguments cannot be read)."""
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        if p.split("/")[2] == str(os.getpid()): continue
        try:
            with open(p, "rb") as f: args = f.read().split(b"\0")
        except FileNotFoundError: continue
        except OSError: return True
        if any(os.path.basename(a) == name.encode() for a in args[:4]): return True
    return False


def evict(need=None, apply=True):
    """Remove dead sources, oldest run first, until `need` bytes are free of both limits (all of them when None). -> bytes"""
    freed = 0
    for path, n in dead_sources():
        if need is not None and freed >= need: break
        if apply:
            shutil.rmtree(path, ignore_errors=True)
            if os.path.exists(path): continue
            note("evicted", path=path, bytes=n, why="sources of a dead run; jobs.json beside them names every URL")
        freed += n
    if freed and apply: _seen["at"] = 0.0
    return freed


def make_room(path, need):
    """Remove dead sources until `need` bytes may be written at `path` or none is left. -> bytes that may be written.
    Measured again after each round: removing one of two names of a file (cloud_consume links them) frees nothing."""
    left = budget(path, fresh=True)
    while need > left and evict(need - left): left = budget(path, fresh=True)
    return left


def require(path, need, what, wait=None):
    """Return when `need` bytes may be written at `path`; evict, then wait, then raise NoRoom."""
    wait = WAIT_S if wait is None else wait
    end = time.monotonic() + wait
    while True:
        left = make_room(path, need)
        if need <= left: return left
        if time.monotonic() >= end: break
        time.sleep(min(15, max(0.05, end - time.monotonic())))
    note("no-room", what=what, need=need, left=left, cap=CAP, floor=FLOOR, used=_seen["bytes"])
    raise NoRoom(f"no room for {what}: needs {need} bytes, {max(left, 0)} may be written (limit {CAP} for Hospital Ledger files, "
                 f"{FLOOR} must stay free)")


def claim(run, need, what, wait=None):
    """Keep `need` bytes for a run folder while this process lives, or raise NoRoom. Two runs cannot both take the last room."""
    run, end = os.path.realpath(run), time.monotonic() + (WAIT_S if wait is None else wait)
    while True:
        require(run, need, what, max(0, end - time.monotonic()))
        got = []

        def add(rows):
            others, at = promised(run, rows), os.path.dirname(run)
            if min(shutil.disk_usage(at).free - FLOOR, CAP - used(True)) - others < need: return rows
            got.append(1)
            return [r for r in rows if r["run"] != run] + [{"run": run, "bytes": size_of(run) + need, "mark": me(), "what": what}]
        _book(add)
        if got: return
        if time.monotonic() >= end: raise NoRoom(f"no room for {what}: another run took it first")
        time.sleep(1)


def release(run):
    run = os.path.realpath(run)
    _book(lambda rows: [r for r in rows if r["run"] != run])


def need_of(jobs):
    """Disk a batch needs: its sources and what is built from them."""
    size = sum(j.get("total") or UNKNOWN_BYTES for j in jobs)
    return size + min(size, SPARE)


def sources_for(room):
    """The other way round: source bytes that `room` bytes of disk can take with what is built from them."""
    return max(0, room - SPARE if room >= 2 * SPARE else room // 2)


def most():
    """Largest source bytes one run could ever take: CAP without the files that stay. What a run without a result holds
    is work in progress: it goes away, so it is a reason to wait and not to give up."""
    passing = sum(size_of(r) for r in glob.glob(os.path.join(RUNS, "*")) if not os.path.exists(os.path.join(r, "report.json")))
    passing += sum(size_of(r) for root in ROOTS for r in glob.glob(os.path.join(root, "hl-submission-*")))      # an upload being read
    return sources_for(CAP - used(True) + passing)


def fit(jobs, left):
    """(jobs that fit `left` bytes together, the rest), in their order. Every page's source is its own download."""
    keep, rest = [], []
    for j in jobs: (keep if need_of(keep + [j]) <= left else rest).append(j)
    return keep, rest


def told(text, name):
    """The number a sandbox step printed as `name=N`. Without one the size is unknown: no write may start on a guess."""
    m = re.search(rf"^{name}=(\d+)\s*$", text or "", re.M)
    if not m: raise NoRoom(f"the sandbox gave no {name}; nothing is written without a size")
    return int(m.group(1))


def about_room(text):
    """True when a page was put off because of this disk: it says nothing about the page, so it costs no try."""
    return bool(re.search(r"\bno room for |source does not fit: ", text or ""))


def waiting(folder, who, pages, mark=False):
    """Keep or end the note that `who` has pages waiting for room, with the time it began. hl-monitor reports one that lasts.
    One note for each writer: the consumer, whose pages all fit, must not end the wait of the re-run. With `mark` the note
    counts only while this process lives."""
    path = os.path.join(folder, "disk-wait" + who)
    if not pages:
        if os.path.exists(path): os.remove(path)
    elif who not in waits(folder):
        with open(path, "w") as f: f.write(" ".join([time.strftime("%FT%T+00:00", time.gmtime()), *(map(str, me()) if mark else ())]))


def waits(folder):
    """{who: since} of the notes that count now."""
    out = {}
    for path in glob.glob(os.path.join(folder, "disk-wait*")):
        try:
            with open(path) as f: since, *mark = f.read().split()
        except (FileNotFoundError, ValueError): continue
        if not mark or alive(mark): out[os.path.basename(path)[len("disk-wait"):]] = since
    return out


def status():
    free = shutil.disk_usage(ROOTS[0] if os.path.isdir(ROOTS[0]) else "/").free
    return {"used": used(True), "cap": CAP, "free": free, "floor": FLOOR, "may_write": budget(ROOTS[0], True),
            "claims": _book(), "dead_sources": dead_sources()}


if __name__ == "__main__":
    if sys.argv[1:2] == ["evict"]: print(json.dumps({"bytes": evict(None, "--apply" in sys.argv), "applied": "--apply" in sys.argv}))
    elif sys.argv[1:] == ["status"]: print(json.dumps(status(), indent=1))
    else: sys.exit(__doc__)
