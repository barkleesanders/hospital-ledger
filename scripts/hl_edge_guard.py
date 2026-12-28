"""Fail-closed edge requirement for the discovery loop (see ops/edge-fetch.md).

Kept apart from hl_edge.py so a host can take the guard without replacing its
installed hl_edge.py.
"""
import os
import sys
import time

import hl_edge

# Exit status of a run refused for lack of a working edge proxy (2 and 3 are
# the harvest/promote transport-dead codes).
EDGE_REQUIRED_EXIT = 4
# A congested egress gateway can stall one CONNECT past any single timeout
# (2026-12-28: the expand preflight timed out right after a harvest burst).
PREFLIGHT_TIMEOUT_S = 60
PREFLIGHT_WAITS_S = (30, 90)


def _parsable(entry: str) -> bool:
    """False for a no_proxy entry that makes httpx raise while building a client."""
    if "://" in entry:
        return True
    if "[" in entry or "]" in entry or entry.count(":") > 1:
        return False  # IPv6 literal; some forms are "Invalid port" to httpx
    _, colon, port = entry.partition(":")
    return not colon or port.isdigit()


def sanitize_no_proxy() -> None:
    """Drop unparsable no_proxy/NO_PROXY entries from this process's environment.

    The cron environment on the harvest host carries "[::1]", on which httpx
    raises "Invalid port: ':1]'". Dropping an entry can only send more traffic
    through the environment proxy, never around it.
    """
    for key in ("no_proxy", "NO_PROXY"):
        raw = os.environ.get(key)
        if not raw:
            continue
        entries = [e.strip() for e in raw.split(",") if e.strip()]
        dropped = [e for e in entries if not _parsable(e)]
        if dropped:
            os.environ[key] = ",".join(e for e in entries if e not in dropped)
            print(f"  {key}: ignoring unparsable {','.join(dropped)}",
                  file=sys.stderr, flush=True)


def _preflight() -> str:
    """hl_edge.preflight, retried on transport errors only: a refusal is final."""
    import httpx

    waits = list(PREFLIGHT_WAITS_S)
    override = os.environ.get("HL_PREFLIGHT_WAIT_S")
    if override is not None:
        waits = [float(override)] * len(waits)
    while True:
        try:
            return hl_edge.preflight(timeout=PREFLIGHT_TIMEOUT_S)
        except httpx.TransportError as e:
            if not waits:
                raise
            wait = waits.pop(0)
            print(f"  edge preflight: {type(e).__name__}: {e}; retrying in {wait:g}s",
                  file=sys.stderr, flush=True)
            time.sleep(wait)


def require(env_file: str = "~/hospital-ledger.env") -> str:
    """Fail closed: a bulk discovery run goes through the proxy or does not run.

    Loads HL_FETCH_PROXY/HL_FETCH_TOKEN from `env_file` (the environment wins),
    prints the preflight line and returns it. Missing config or a refused
    preflight exits EDGE_REQUIRED_EXIT before any hospital request. Added after
    the 2026-12-27 weekly harvest fetched hospital domains directly.
    """
    sanitize_no_proxy()
    path = os.path.expanduser(env_file)
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                k, _, v = line.strip().removeprefix("export ").partition("=")
                v = v.strip().strip("\"'")
                if k.strip() in (hl_edge.ENV_URL, hl_edge.ENV_TOKEN) and v:
                    os.environ.setdefault(k.strip(), v)
    try:
        if not hl_edge.enabled():
            raise hl_edge.EdgeConfigError(f"{hl_edge.ENV_URL} is not set (environment or {env_file})")
        line = _preflight()
    except Exception as e:
        print(f"REFUSED: edge proxy required, no hospital fetch made: {e}",
              file=sys.stderr)
        raise SystemExit(EDGE_REQUIRED_EXIT)
    print(f"  {line}", file=sys.stderr, flush=True)
    return line
