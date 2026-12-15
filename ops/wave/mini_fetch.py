#!/usr/bin/env python3
"""Fetch one URL from the Mac mini's egress over SSH (the wave's `mrf_mini` leg).

2026-12-15 (bead home-128ef): hl_wave.py's fetch_via_mini() has shelled out
to a sibling `mini_fetch.py` since 2026-09-29, but that helper was never
tracked in the repo, and fetch_via_mini() turned every failure into a bare
None. Result: the route sat dead for a month with last_ok=null and no cause
anywhere. This file is the tracked, testable helper. Contract (unchanged
from what fetch_via_mini() parses):

    mini_fetch.py URL [--via-proxy] [--timeout SECS]
    stdout: one JSON object
        {"status": int|null, "headers": {lower-name: value},
         "body_b64": str, "error": str|null}
    exit 0 when an HTTP status came back (any status), 2 otherwise.

The fetch executes ON THE MINI (curl), so the VM process's only peer is the
Mini's sshd -- no hospital domain is named to the VM's egress gateway (the
2026-11-15 approval-card rule). The CORS key, when used, travels on curl's
stdin (`-H @-`), never on a command line.

Environment overrides (tests, alternate hosts):
    HL_MINI_SSH_CONFIG  ssh config file   (default ~/.ssh/mini_ssh_config)
    HL_MINI_SSH_HOST    host alias        (default mini)
    HL_ENV_FILE         env file holding HL_CORS_PROXY_KEY (default ~/hospital-ledger.env)
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import urllib.parse
from pathlib import Path

PROXY_BASE = "https://hospital-ledger-cors-proxy.barkleesanders.workers.dev"
UA = "hospital-ledger-wave/2.0"
MARK = "--HL-MINI-FETCH-BODY--"


def _cors_key():
    path = Path(os.environ.get("HL_ENV_FILE", str(Path.home() / "hospital-ledger.env")))
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            line = line.removeprefix("export ")
            if line.startswith("HL_CORS_PROXY_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"") or None
    except OSError:
        return None
    return None


def remote_script(url, timeout):
    """Shell run on the Mini. Prints: http_code, curl rc, headers, MARK, base64 body."""
    q = shlex.quote(url)
    return (
        "d=$(mktemp -d) || exit 97; "
        f"curl -sS -L --max-redirs 10 --max-time {int(timeout)} -A {shlex.quote(UA)} -H @- "
        f"-D \"$d/h\" -o \"$d/b\" -w '%{{http_code}}' {q} > \"$d/code\" 2> \"$d/err\"; "
        "rc=$?; cat \"$d/code\"; printf '\\n%s\\n' \"$rc\"; "
        "head -c 300 \"$d/err\" | tr '\\n' ' '; printf '\\n'; "
        "cat \"$d/h\" 2>/dev/null; "
        f"printf '\\n{MARK}\\n'; base64 < \"$d/b\" 2>/dev/null; rm -rf \"$d\""
    )


def parse_output(text):
    """Parse remote_script() output into the JSON contract."""
    head, sep, body = text.partition("\n" + MARK + "\n")
    if not sep:
        return {"status": None, "headers": {}, "body_b64": "",
                "error": "malformed mini output (no body marker): " + text[:160]}
    lines = head.split("\n")
    code = lines[0].strip() if lines else ""
    rc = lines[1].strip() if len(lines) > 1 else "?"
    err = lines[2].strip() if len(lines) > 2 else ""
    headers = {}
    # curl -D keeps every hop's header block on redirects; the last block wins.
    for line in lines[3:]:
        if line.upper().startswith("HTTP/"):
            headers = {}
        elif ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    status = int(code) if code.isdigit() and code != "000" else None
    if status is None:
        return {"status": None, "headers": {}, "body_b64": "",
                "error": f"mini curl rc={rc} {err}".strip()[:300]}
    if rc != "0":
        # Headers can arrive (even a 200) before the transfer truncates or
        # times out (curl rc=18 partial file, rc=28 timeout). A nonzero exit
        # means the body is not the complete object: never let it satisfy
        # the wave's probe gate or mark the route healthy.
        return {"status": None, "headers": {}, "body_b64": "",
                "error": f"mini curl rc={rc} after HTTP {status} {err}".strip()[:300]}
    return {"status": status, "headers": headers,
            "body_b64": "".join(body.split()), "error": None}


def fetch(url, via_proxy=False, timeout=300, runner=subprocess.run):
    cfg = os.environ.get("HL_MINI_SSH_CONFIG", str(Path.home() / ".ssh/mini_ssh_config"))
    host = os.environ.get("HL_MINI_SSH_HOST", "mini")
    stdin_headers = ""
    target = url
    if via_proxy:
        key = _cors_key()
        if key:
            target = PROXY_BASE + "/?url=" + urllib.parse.quote(url, safe="")
            stdin_headers = f"x-cors-key: {key}\n"
        # No key: fetch direct from the Mini -- its egress is the point of the leg.
    cmd = ["ssh", "-F", cfg, "-o", "ConnectTimeout=15", "-o", "BatchMode=yes",
           host, remote_script(target, timeout)]
    try:
        r = runner(cmd, input=stdin_headers, capture_output=True, text=True,
                   timeout=timeout + 60)
    except subprocess.TimeoutExpired:
        return {"status": None, "headers": {}, "body_b64": "",
                "error": f"ssh to mini timed out after {timeout + 60}s"}
    except OSError as exc:
        return {"status": None, "headers": {}, "body_b64": "",
                "error": f"ssh not runnable: {exc}"}
    if r.returncode != 0 and MARK not in (r.stdout or ""):
        return {"status": None, "headers": {}, "body_b64": "",
                "error": f"ssh rc={r.returncode}: {(r.stderr or '').strip()[:240]}"}
    return parse_output(r.stdout or "")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--via-proxy", action="store_true")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args(argv)
    res = fetch(a.url, via_proxy=a.via_proxy, timeout=a.timeout)
    sys.stdout.write(json.dumps(res))
    return 0 if res.get("status") else 2


if __name__ == "__main__":
    sys.exit(main())
