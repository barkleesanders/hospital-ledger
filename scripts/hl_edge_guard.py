"""Fail-closed edge requirement for the discovery loop (see ops/edge-fetch.md).

Kept apart from hl_edge.py so a host can take the guard without replacing its
installed hl_edge.py.
"""
import os
import sys

import hl_edge

# Exit status of a run refused for lack of a working edge proxy (2 and 3 are
# the harvest/promote transport-dead codes).
EDGE_REQUIRED_EXIT = 4


def require(env_file: str = "~/hospital-ledger.env") -> str:
    """Fail closed: a bulk discovery run goes through the proxy or does not run.

    Loads HL_FETCH_PROXY/HL_FETCH_TOKEN from `env_file` (the environment wins),
    prints the preflight line and returns it. Missing config or a refused
    preflight exits EDGE_REQUIRED_EXIT before any hospital request. Added after
    the 2026-12-27 weekly harvest fetched hospital domains directly.
    """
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
        line = hl_edge.preflight()
    except Exception as e:
        print(f"REFUSED: edge proxy required, no hospital fetch made: {e}",
              file=sys.stderr)
        raise SystemExit(EDGE_REQUIRED_EXIT)
    print(f"  {line}", file=sys.stderr, flush=True)
    return line
