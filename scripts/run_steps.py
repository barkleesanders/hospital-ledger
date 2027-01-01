#!/usr/bin/env python3
"""Run the queued gate checks side by side, slowest first. Used by scripts/verify.sh.

  run_steps.py QUEUE        one shell command per line

Every command runs, also after a failure, so one pass shows every red check. The whole output of a
check is printed when it ends. Exit 0 only when every queued command ran and returned 0.
Order comes from the seconds in scripts/step_times.json; a command not listed there runs first.
VERIFY_RECORD=1 rewrites that file from this run (commit it: verify.sh ends red while it differs). VERIFY_JOBS sets how many run at once (default:
the processors this machine may really use). VERIFY_STEP_TIMEOUT_S (default 300) ends a check that hangs;
`npm run build` gets six times that, because it copies public/, which can hold many GB before a deploy.
"""
import concurrent.futures
import json
import math
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TIMES = Path(__file__).resolve().parent / "step_times.json"


def processors(cgroup=Path("/sys/fs/cgroup/cpu.max")):
    """A container limited to 4 processors can still report 64 (Daytona, measured 2027-01-01)."""
    n = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    try:
        quota, period = cgroup.read_text().split()
        if quota != "max":
            n = min(n, math.ceil(int(quota) / int(period)))
    except (OSError, ValueError):
        pass
    return max(1, n)


def name(command):
    """The command without the machine's own interpreter path, so times match on every host."""
    words = shlex.split(command)
    if os.path.basename(words[0]).startswith("python"):
        words[0] = "python"
    return " ".join(words)


def order(commands, times):
    return sorted(commands, key=lambda c: -times.get(name(c), float("inf")))


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
running, lock, stopping = set(), threading.Lock(), threading.Event()


def stop_all(*_):
    # Ctrl-C reaches this process twice: from the terminal and from verify.sh. A second signal inside this handler
    # could wait for ever on the locks the first one holds, so ignore it from here on.
    for s in STOP_SIGNALS:
        signal.signal(s, signal.SIG_IGN)
    stopping.set()
    with lock:
        for p in running:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):   # macOS answers EPERM for a group that just ended
                pass
    if _:
        os._exit(143)


def run(command, limit, env):
    began = time.monotonic()
    with tempfile.TemporaryFile() as out:
        with lock:
            if stopping.is_set():
                return command, None, 0.0, b""
            p = subprocess.Popen(["bash", "-c", command], stdin=subprocess.DEVNULL, stdout=out,
                                 stderr=subprocess.STDOUT, start_new_session=True, env=env)
            running.add(p)
        try:
            rc = p.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            rc = 124
            out.write(f"\nstopped after {limit:g} s\n".encode())
        finally:
            with lock:
                running.discard(p)
        out.seek(0)
        return command, rc, time.monotonic() - began, out.read()


def finished(futures):
    """Each result as it comes. Python runs a signal handler only when the main thread is awake, and a signal that
    lands on another thread does not wake it (the gate hung in 7 of 32 Ctrl-C tries, 2027-01-01). So never wait long."""
    waiting = set(futures)
    while waiting:
        done, waiting = concurrent.futures.wait(waiting, timeout=0.2, return_when=concurrent.futures.FIRST_COMPLETED)
        for f in done:
            yield f.result()


def main(queue, times_path=TIMES):
    commands = [line for line in Path(queue).read_text().splitlines() if line.strip()]
    if not commands:
        print("gate steps: FAIL - no step was queued", file=sys.stderr)
        return 1
    if len(set(commands)) != len(commands):
        print("gate steps: FAIL - a step is queued twice", file=sys.stderr)
        return 1
    try:
        times = json.loads(times_path.read_text())
    except (OSError, ValueError):
        times = {}
    jobs = int(os.environ.get("VERIFY_JOBS") or processors())
    limit = float(os.environ.get("VERIFY_STEP_TIMEOUT_S") or 300)
    # Each suite would otherwise start one worker per processor it can see.
    env = {"VITEST_MAX_WORKERS": "2", **os.environ}
    for s in STOP_SIGNALS:
        signal.signal(s, stop_all)
    began, done = time.monotonic(), {}
    with concurrent.futures.ThreadPoolExecutor(jobs) as pool:
        for command, rc, seconds, out in finished([pool.submit(run, c, limit * (6 if c.split() == ["npm", "run", "build"] else 1), env) for c in order(commands, times)]):
            done[command] = (rc, seconds)
            sys.stdout.buffer.write(f"\n> {name(command)}\n".encode() + out)
            print(f"step {'PASS' if rc == 0 else 'FAIL'} {seconds:6.1f} s  {name(command)}", flush=True)
    wall = time.monotonic() - began
    bad = [c for c in commands if done.get(c, (None, 0))[0] != 0]
    print(f"\ngate steps: {len(commands) - len(bad)} of {len(commands)} passed in {wall:.1f} s "
          f"({sum(s for _, s in done.values()):.1f} s of work, {jobs} at a time). Slowest:")
    for command, (_, seconds) in sorted(done.items(), key=lambda kv: -kv[1][1])[:5]:
        print(f"  {seconds:6.1f} s  {name(command)}")
    for command in bad:
        rc = done.get(command, (None, 0))[0]
        print(f"gate steps: FAIL - {name(command)} (exit {rc})", file=sys.stderr)
    if os.environ.get("VERIFY_RECORD") == "1" and not bad:
        kept = {name(c): round(done[c][1], 1) for c in commands}
        times_path.write_text(json.dumps(dict(sorted(kept.items(), key=lambda kv: -kv[1])), indent=1) + "\n")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
