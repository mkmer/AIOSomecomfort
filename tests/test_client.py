"""Unit tests for aiosomecomfort.AIOSomeComfort request timeouts."""

import asyncio
import time
import unittest
from unittest import mock

import aiohttp
from aiohttp import web

from aiosomecomfort import AIOSomeComfort

LOCATIONS_PATH = "/portal/Location/GetLocationListData/"

# Stands in for a long session default (aiohttp's is 5 minutes), so a request
# that ignores the client's timeout is still cut off, just much later.
SESSION_TIMEOUT = 5

# Fails the test outright before the session default could fire.
WATCHDOG_SECONDS = 4


class TestLocationRequestTimeout(unittest.IsolatedAsyncioTestCase):
    """The location requests in discover() honour the client's timeout."""

    async def _start_server(self, handler) -> str:
        """Serve handler for the location endpoint on a local port."""
        app = web.Application()
        app.router.add_post(LOCATIONS_PATH, handler)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        return f"http://127.0.0.1:{port}"

    async def _make_client(self, base_url: str, timeout: float) -> AIOSomeComfort:
        """Build a client against base_url with a long session default."""
        session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=SESSION_TIMEOUT)
        )
        self.addAsyncCleanup(session.close)
        client = AIOSomeComfort("user", "pass", timeout=timeout, session=session)
        client._baseurl = base_url
        return client

    async def test_stalled_location_page_times_out(self):
        """A location page that never answers fails at the client's timeout."""
        reached = asyncio.Event()

        async def stall(request):
            reached.set()
            await asyncio.sleep(3600)

        client = await self._make_client(await self._start_server(stall), 0.5)

        start = time.monotonic()
        task = asyncio.ensure_future(client.discover())
        done, _ = await asyncio.wait({task}, timeout=WATCHDOG_SECONDS)
        elapsed = time.monotonic() - start
        if not done:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.fail(f"discover() still waiting after {WATCHDOG_SECONDS} s")

        # asyncio.TimeoutError: distinct from TimeoutError on Python 3.10.
        self.assertIsInstance(task.exception(), asyncio.TimeoutError)
        self.assertTrue(reached.is_set(), "the location request never arrived")
        self.assertLess(elapsed, 2.5)

    async def test_every_location_page_gets_the_client_timeout(self):
        """Every location page is requested with the configured timeout.

        Pages 1 to 4 have a location, so paging goes on to the empty page 5.
        """

        async def full(request):
            page = int(request.query["page"])
            location = {"LocationID": page, "Devices": []}
            return web.json_response([location] if page <= 4 else [])

        client = await self._make_client(await self._start_server(full), 12.34)

        with mock.patch.object(
            client._session, "post", wraps=client._session.post
        ) as post:
            await client.discover()

        self.assertEqual(post.call_count, 5)
        self.assertEqual(
            [call.kwargs["params"]["page"] for call in post.call_args_list],
            [1, 2, 3, 4, 5],
        )
        for call in post.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 12.34)


if __name__ == "__main__":
    unittest.main()
