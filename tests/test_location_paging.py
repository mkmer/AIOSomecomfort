"""Tests for how discovery pages through the portal's location list."""

import asyncio
import unittest

import aiohttp
from aiohttp import web

import aiosomecomfort

WATCHDOG_SECONDS = 8


def _location(location_id):
    """A location in the live shape, with no devices (so no device requests)."""
    return {"LocationID": location_id, "Devices": []}


def _html():
    """A page that isn't JSON."""
    return web.Response(text="<html>", content_type="text/html")


class TestLocationPaging(unittest.IsolatedAsyncioTestCase):
    """Discovery against a local portal that serves a configured list of pages."""

    async def asyncSetUp(self):
        self.pages = []
        self.requested = []
        app = web.Application()
        app.router.add_post("/portal/Location/GetLocationListData/", self._page)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        self.client = aiosomecomfort.AIOSomeComfort("user", "pass", session=session)
        self.client._baseurl = f"http://127.0.0.1:{runner.addresses[0][1]}"

    async def _page(self, request):
        """Serve the configured page (JSON, or a callable), or [] past the end."""
        page = int(request.query["page"])
        self.requested.append(page)
        body = self.pages[page - 1] if page <= len(self.pages) else []
        return body() if callable(body) else web.json_response(body)

    async def _discover(self):
        await asyncio.wait_for(self.client.discover(), WATCHDOG_SECONDS)

    async def test_one_page_stops_at_the_empty_second_page(self):
        """One location on page 1, then [] → pages 1 and 2 only."""
        self.pages = [[_location(1)], []]
        await self._discover()
        self.assertEqual(self.requested, [1, 2])
        self.assertEqual(list(self.client.locations_by_id), [1])

    async def test_two_pages_stop_at_the_empty_third_page(self):
        """Locations on pages 1 and 2, then [] → pages 1 to 3, both locations."""
        self.pages = [[_location(1)], [_location(2)], []]
        await self._discover()
        self.assertEqual(self.requested, [1, 2, 3])
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2])

    async def test_more_than_four_pages_are_all_found(self):
        """Locations on pages 1 to 5, then [] → pages 1 to 6, all five locations."""
        self.pages = [[_location(n)] for n in range(1, 6)]
        await self._discover()
        self.assertEqual(self.requested, [1, 2, 3, 4, 5, 6])
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2, 3, 4, 5])

    async def test_paging_stops_at_page_20(self):
        """Locations on 21 pages → pages 1 to 20; page 21 is never asked for."""
        self.pages = [[_location(n)] for n in range(1, 22)]
        await self._discover()
        self.assertEqual(self.requested, list(range(1, 21)))
        self.assertEqual(sorted(self.client.locations_by_id), list(range(1, 21)))

    async def test_a_portal_with_no_usable_page_gets_four_requests(self):
        """The same non-list answer to every page → pages 1 to 4, as before."""
        for answer in (_html, {}, {"error": "busy"}):
            with self.subTest(answer=answer):
                self.requested.clear()
                self.pages = [answer] * 20
                await asyncio.wait_for(self.client._get_locations(), WATCHDOG_SECONDS)
                self.assertEqual(self.requested, [1, 2, 3, 4])

    async def test_a_bad_page_after_good_ones_ends_paging(self):
        """Locations, then non-list pages from 4 or 5 on → stop there, keep them all."""
        cases = [(3, _html), (3, {})]
        cases += [(4, answer) for answer in (_html, {}, {"error": "busy"}, None)]
        for good, answer in cases:
            with self.subTest(good=good, answer=answer):
                self.requested.clear()
                self.client._locations.clear()
                self.pages = [[_location(n)] for n in range(1, good + 1)]
                self.pages += [answer] * 20
                await self._discover()
                self.assertEqual(self.requested, list(range(1, good + 2)))
                self.assertEqual(
                    sorted(self.client.locations_by_id), list(range(1, good + 1))
                )

    async def test_empty_first_page_finds_nothing(self):
        """[] on page 1 → only page 1 is asked for, and no location is found."""
        self.pages = [[]]
        await self._discover()
        self.assertEqual(self.requested, [1])
        self.assertEqual(self.client.locations_by_id, {})

    async def test_empty_first_page_returns_none(self):
        """_get_locations() still returns None, not [], when nothing is found."""
        self.pages = [[]]
        result = await asyncio.wait_for(self.client._get_locations(), WATCHDOG_SECONDS)
        self.assertIsNone(result)
        self.assertEqual(self.requested, [1])

    async def test_null_page_is_not_read_as_the_end(self):
        """A JSON null page raises as today, rather than ending paging quietly.

        This pins only that a malformed page is not taken for the end of the
        list, not that TypeError is the right error for it.
        """
        self.pages = [[_location(1)], None]
        with self.assertRaises(TypeError):
            await self._discover()
        self.assertEqual(self.requested, [1, 2])

    async def test_empty_object_page_does_not_stop_paging(self):
        """An empty JSON object is not the end: paging continues as today."""
        self.pages = [[_location(1)], {}, [_location(2)], []]
        await self._discover()
        self.assertEqual(self.requested, [1, 2, 3, 4])
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2])


if __name__ == "__main__":
    unittest.main()
