#!/usr/bin/env python3
"""The 405/403 GET fallback reads no body: a host that ignores Range sends the
whole MRF (up to tens of GB), which OOM-killed a weekly run. Run by verify.sh."""
import asyncio, pathlib, sys, unittest

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import cms_hpt_harvester
import promote_discoveries
import rediscover_mrf_urls

URL = "https://hospital.invalid/standardcharges.csv"


class Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    read = False

    def __iter__(self):
        Body.read = True
        yield b"x" * 1024

    async def __aiter__(self):
        Body.read = True
        yield b"x" * 1024


def handler(request):
    if request.method == "HEAD":
        return httpx.Response(405)
    return httpx.Response(200, headers={"Content-Type": "text/csv"}, stream=Body())


class NoBodyRead(unittest.TestCase):
    def setUp(self):
        Body.read = False

    def check_async(self, verify):
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                return await verify(c)
        self.assertEqual(asyncio.run(run())["alive"], 1)
        self.assertFalse(Body.read)

    def test_harvester(self):
        self.check_async(lambda c: cms_hpt_harvester.head_verify(c, asyncio.Semaphore(1), URL))

    def test_rediscover(self):
        self.check_async(lambda c: rediscover_mrf_urls.head_verify(c, URL))

    def test_promote(self):
        promote_discoveries._CLIENT = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(setattr, promote_discoveries, "_CLIENT", None)
        self.assertEqual(promote_discoveries.head_verify(URL)[:2], (True, 200))
        self.assertFalse(Body.read)


if __name__ == "__main__":
    unittest.main()
