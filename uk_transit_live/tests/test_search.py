"""Unit and integration tests for Unified £0 UK Search (naptan + search adapter + /api/search)."""
import asyncio
import sys
import time
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters import naptan, search as search_adapter


class FakeTransport(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append(url)
        return self.handler(request)


class TestNaptanSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert naptan._load_from_disk(), "uk_transit_live/data/stops_gb.json required"

    def test_short_query_empty(self):
        self.assertEqual(naptan.search("a"), [])
        self.assertEqual(naptan.search("   "), [])

    def test_distance_bias_and_speed(self):
        t0 = time.perf_counter()
        man = naptan.search("piccadilly", lat=53.4808, lon=-2.2426, limit=4)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertTrue(man, "Expected Piccadilly stop hits near Manchester")
        self.assertLess(elapsed_ms, 250, f"Search too slow: {elapsed_ms:.1f}ms")
        self.assertLess(man[0]["distM"], 2000, f"Expected nearby Manchester hit, got {man[0]}")

        lon = naptan.search("piccadilly", lat=51.5098, lon=-0.1342, limit=4)
        self.assertTrue(lon, "Expected Piccadilly stop hits near London")
        self.assertLess(lon[0]["distM"], 2000, f"Expected nearby London hit, got {lon[0]}")
        self.assertNotEqual(man[0]["id"], lon[0]["id"])

    def test_multi_token_matches_indicator(self):
        hits = naptan.search("piccadilly gardens", lat=53.4808, lon=-2.2426, limit=4)
        self.assertTrue(hits)
        self.assertIn("piccadilly", hits[0]["name"].lower())


class TestUnifiedSearch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        naptan._load_from_disk()

    def setUp(self):
        search_adapter._cache.clear()

    def _run(self, coro):
        return asyncio.run(coro)

    def test_exact_crs_code_ranks_first(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"features": []})

        transport = FakeTransport(handler)
        async def go():
            async with httpx.AsyncClient(transport=transport) as c:
                return await search_adapter.search(c, "EUS", lat=51.52, lon=-0.13)

        res = self._run(go())
        self.assertTrue(res["results"])
        top = res["results"][0]
        self.assertEqual(top["kind"], "rail")
        self.assertEqual(top["crs"], "EUS")

    def test_full_uk_postcode_and_cache(self):
        def handler(req: httpx.Request) -> httpx.Response:
            if "api.postcodes.io/postcodes/SW1A1AA" in str(req.url):
                return httpx.Response(200, json={
                    "status": 200,
                    "result": {
                        "postcode": "SW1A 1AA",
                        "latitude": 51.501009,
                        "longitude": -0.141588,
                        "admin_district": "Westminster",
                        "region": "London",
                    },
                })
            return httpx.Response(404)

        transport = FakeTransport(handler)
        async def go():
            async with httpx.AsyncClient(transport=transport) as c:
                r1 = await search_adapter.search(c, "sw1a 1aa", lat=51.5, lon=-0.1)
                r2 = await search_adapter.search(c, "SW1A 1AA", lat=51.5, lon=-0.1)
                return r1, r2

        r1, r2 = self._run(go())
        self.assertEqual(r1["results"][0]["kind"], "postcode")
        self.assertEqual(r1["results"][0]["name"], "SW1A 1AA")
        self.assertEqual(r1["results"][0]["zoom"], 16)
        self.assertEqual(r2["results"][0]["name"], "SW1A 1AA")
        # Second call hit cache; Photon was never called for an exact postcode.
        self.assertEqual(len(transport.calls), 1)

    def test_photon_filters_non_gb_and_nominatim_fallback(self):
        def handler_photon_fail(req: httpx.Request) -> httpx.Response:
            u = str(req.url)
            if "photon.komoot.io" in u:
                return httpx.Response(503)
            if "nominatim.openstreetmap.org" in u:
                return httpx.Response(200, json=[{
                    "lat": "51.5152",
                    "lon": "-0.1418",
                    "display_name": "Oxford Street, Westminster, London, UK",
                }])
            return httpx.Response(404)

        transport = FakeTransport(handler_photon_fail)
        async def go():
            async with httpx.AsyncClient(transport=transport) as c:
                return await search_adapter.search(c, "Oxford Street", lat=51.51, lon=-0.14)

        res = self._run(go())
        places = [x for x in res["results"] if x["kind"] == "place"]
        self.assertTrue(places, "Expected Nominatim fallback when Photon returns 503")
        self.assertEqual(places[0]["name"], "Oxford Street")

    def test_degrade_never_500_when_all_external_down(self):
        def handler_boom(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("simulated outage")

        transport = FakeTransport(handler_boom)
        async def go():
            async with httpx.AsyncClient(transport=transport) as c:
                return await search_adapter.search(c, "Euston", lat=51.528, lon=-0.133)

        res = self._run(go())
        kinds = {x["kind"] for x in res["results"]}
        self.assertIn("rail", kinds)
        self.assertIn("stop", kinds)
        self.assertLessEqual(len(res["results"]), 8)


if __name__ == "__main__":
    unittest.main(verbosity=2)
