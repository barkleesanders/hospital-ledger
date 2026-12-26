#!/usr/bin/env python3
"""GET every URL in the live sitemap; fail on anything but a direct 200.

Read-only. Run after a deploy (`npm run audit:sitemap:live`). The unit guard
(src/lib/sitemap.test.ts) covers route logic; this covers live data.
"""

import collections
import concurrent.futures
import re
import sys
import time
import urllib.error
import urllib.request

SITE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "https://hospitalledger.com"
HEADERS = {"User-Agent": "sitemap-check/1.0"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def fetch(url):
    """Return (status, body); retry throttling, 5xx and transport errors."""
    status = None
    for attempt in range(3):
        try:
            with OPENER.open(urllib.request.Request(url, headers=HEADERS), timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            status = e.code
            if status != 429 and status < 500:
                return status, b""
        except OSError as e:
            status = type(e).__name__
        time.sleep(3 * (attempt + 1))
    return status, b""


def main():
    status, body = fetch(f"{SITE}/sitemap.xml?check={int(time.time())}")
    urls = re.findall(r"<loc>([^<]+)</loc>", body.decode()) if status == 200 else []
    if not urls:
        print(f"SITEMAP: FAIL - no URLs (sitemap status {status})")
        return 1
    with concurrent.futures.ThreadPoolExecutor(10) as pool:
        results = list(zip(urls, pool.map(lambda u: fetch(u)[0], urls)))
    counts = collections.Counter(str(s) for _, s in results)
    bad = [(s, u) for u, s in results if s != 200]
    for s, u in bad[:50]:
        print(f"{s}\t{u}")
    print(f"SITEMAP: {'FAIL' if bad else 'PASS'} - {len(urls)} urls, status {dict(counts)}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
