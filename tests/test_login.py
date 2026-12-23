"""Unit tests for login error handling and NullCookieError."""

import unittest

import aiohttp
from aiohttp import web

import aiosomecomfort
from aiosomecomfort import (
    AUTH_COOKIE,
    MAX_LOGIN_ATTEMPTS,
    AIOSomeComfort,
    APIRateLimited,
    AuthError,
    NullCookieError,
    SomeComfortError,
)
import aiosomecomfort.device
import aiosomecomfort.exceptions


class TestNullCookieErrorExports(unittest.TestCase):
    """NullCookieError inherits from AuthError and is exported consistently."""

    def test_exception_hierarchy(self):
        self.assertTrue(issubclass(NullCookieError, AuthError))
        self.assertTrue(issubclass(NullCookieError, SomeComfortError))

    def test_exports(self):
        self.assertIs(aiosomecomfort.NullCookieError, NullCookieError)
        self.assertIs(aiosomecomfort.exceptions.NullCookieError, NullCookieError)
        self.assertIs(aiosomecomfort.device.NullCookieError, NullCookieError)


class TestLoginErrors(unittest.IsolatedAsyncioTestCase):
    """Tests for login() error classification."""

    async def asyncSetUp(self) -> None:
        self.routes: dict = {}
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._dispatch)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        self.client = AIOSomeComfort("user", "pass", timeout=10, session=self.session)
        self.client._baseurl = self.base

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.runner.cleanup()

    async def _dispatch(self, request: web.Request) -> web.StreamResponse:
        handler = self.routes.get((request.method, request.path))
        if handler is None:
            return web.Response(status=404, text="not found")
        return handler(request)

    async def test_null_cookie_raises_null_cookie_error(self):
        """An empty auth cookie on GET /portal raises NullCookieError."""
        self.routes[("POST", "/portal")] = lambda req: web.Response(text="ok")

        def get_portal(req):
            resp = web.Response(text="portal")
            resp.set_cookie(AUTH_COOKIE, "")
            return resp

        self.routes[("GET", "/portal")] = get_portal

        with self.assertRaises(NullCookieError) as ctx:
            await self.client.login()
        self.assertIsInstance(ctx.exception, AuthError)
        self.assertEqual(self.client._null_cookie_count, 1)

    async def test_null_cookie_rate_limits_after_max_attempts(self):
        """Repeated null-cookie responses trigger APIRateLimited after MAX_LOGIN_ATTEMPTS."""
        self.routes[("POST", "/portal")] = lambda req: web.Response(text="ok")

        def get_portal(req):
            resp = web.Response(text="portal")
            resp.set_cookie(AUTH_COOKIE, "")
            return resp

        self.routes[("GET", "/portal")] = get_portal

        for _ in range(MAX_LOGIN_ATTEMPTS):
            with self.assertRaises(NullCookieError):
                await self.client.login()

        with self.assertRaises(APIRateLimited):
            await self.client.login()

    async def test_post_401_raises_plain_auth_error(self):
        """HTTP 401 on POST /portal raises AuthError, not NullCookieError."""
        self.routes[("POST", "/portal")] = lambda req: web.Response(status=401)

        with self.assertRaises(AuthError) as ctx:
            await self.client.login()
        self.assertNotIsInstance(ctx.exception, NullCookieError)

    async def test_get_401_raises_plain_auth_error(self):
        """HTTP 401 on GET /portal raises AuthError, not NullCookieError."""
        self.routes[("POST", "/portal")] = lambda req: web.Response(text="ok")
        self.routes[("GET", "/portal")] = lambda req: web.Response(status=401)

        with self.assertRaises(AuthError) as ctx:
            await self.client.login()
        self.assertNotIsInstance(ctx.exception, NullCookieError)

    async def test_login_success(self):
        """A normal login with a non-empty auth cookie succeeds."""
        def post_portal(req):
            resp = web.Response(text="ok")
            resp.set_cookie(AUTH_COOKIE, "valid-token")
            return resp

        self.routes[("POST", "/portal")] = post_portal
        self.routes[("GET", "/portal")] = lambda req: web.Response(text="portal")

        await self.client.login()


if __name__ == "__main__":
    unittest.main()
