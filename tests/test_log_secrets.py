"""Session cookies and response headers must never reach a log record.

aiohttp's ``repr`` of a ``ClientResponse`` prints every response header, and a
formatted ``resp.cookies`` or ``resp.history`` prints ``Set-Cookie`` values, so
these tests run against a real local aiohttp server rather than mocks. Each test
plants random markers where a server controls the value (cookie values and
names, a query string, a redirect path, a content type, a device ID) and asserts
that no log record, and no exception text, contains one.

Response bodies are not covered: the DEBUG lines still print them, as before.
The server's bodies here never contain a marker.
"""

import logging
import secrets
import unittest

import aiohttp
from aiohttp import web
from yarl import URL

from aiosomecomfort import (
    AUTH_COOKIE,
    AIOSomeComfort,
    APIError,
    AuthError,
    ConnectionError,
    UnexpectedResponse,
)
from aiosomecomfort.device import Device

FUTURE = "Wed, 01 Jan 2099 00:00:00 GMT"


def _marker() -> str:
    """A random lowercase marker (aiohttp lowercases media types)."""
    return secrets.token_hex(8)


class _Records(logging.Handler):
    """Collect every formatted record from the ``somecomfort`` logger."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {self.format(record)}")


class LogSecretsTestCase(unittest.IsolatedAsyncioTestCase):
    """A local portal, a client pointed at it, and captured log records."""

    async def asyncSetUp(self) -> None:
        self.auth = _marker()
        self.sess = _marker()
        self.name = "c" + _marker()
        self.routes: dict = {}
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._dispatch)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{self.runner.addresses[0][1]}"
        # The default jar refuses cookies from an IP address.
        self.session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        self.client = AIOSomeComfort("user", "pass", timeout=10, session=self.session)
        self.client._baseurl = self.base
        self.records = _Records()
        logger = logging.getLogger("somecomfort")
        self._old_level = logger.level
        logger.addHandler(self.records)
        logger.setLevel(logging.DEBUG)

    async def asyncTearDown(self) -> None:
        logger = logging.getLogger("somecomfort")
        logger.removeHandler(self.records)
        logger.setLevel(self._old_level)
        await self.session.close()
        await self.runner.cleanup()

    async def _dispatch(self, request: web.Request) -> web.StreamResponse:
        handler = self.routes.get((request.method, request.path))
        if handler is None:
            return web.Response(status=404, text="not found")
        return handler(request)

    def _with_cookies(self, resp: web.StreamResponse) -> web.StreamResponse:
        resp.set_cookie(AUTH_COOKIE, self.auth, expires=FUTURE)
        resp.set_cookie(self.name, self.sess)
        return resp

    def json_reply(self, data) -> web.Response:
        return self._with_cookies(web.json_response(data))

    def redirect(self, location: str) -> web.Response:
        return self._with_cookies(
            web.Response(status=302, headers={"Location": location})
        )

    def assert_no_marker(self, *markers: str, extra: str = "") -> None:
        text = "\n".join(self.records.lines) + "\n" + extra
        for marker in markers:
            self.assertNotIn(marker, text, f"marker {marker} reached the log")

    def cookie_markers(self) -> tuple:
        return (self.auth, self.sess, self.name)


class TestLoginCookies(LogSecretsTestCase):
    """The cookie line names the auth cookie's state, never a value or a name."""

    def _login_routes(self, get_cookie=None) -> None:
        def post(request):
            return self._with_cookies(web.Response(text="ok"))

        def get(request):
            resp = web.Response(text="portal")
            if get_cookie is not None:
                resp.set_cookie(AUTH_COOKIE, get_cookie)
            return resp

        self.routes[("POST", "/portal")] = post
        self.routes[("GET", "/portal")] = get

    async def test_login_logs_no_cookie_value_or_name(self):
        """Login at DEBUG: no cookie value or cookie name in any record."""
        self._login_routes()
        await self.client.login()
        self.assert_no_marker(*self.cookie_markers())

    async def test_login_logs_cookie_state(self):
        """The cookie line says the auth cookie was set, and counts the rest."""
        self._login_routes()
        await self.client.login()
        self.assertIn(
            "DEBUG Cookies in response: auth cookie set, 1 other", self.records.lines
        )

    async def test_jar_keeps_auth_cookie_with_expiry_cleared(self):
        """The jar still stores the auth cookie, its expiry cleared, for the portal."""
        self._login_routes()
        await self.client.login()
        stored = [m for m in self.session.cookie_jar if m.key == AUTH_COOKIE]
        self.assertEqual([m.value for m in stored], [self.auth])
        self.assertEqual(stored[0]["expires"], "")
        sent = self.session.cookie_jar.filter_cookies(URL(self.base + "/portal"))
        self.assertEqual(sent[AUTH_COOKIE].value, self.auth)

    async def test_null_cookie_still_raises_auth_error(self):
        """An empty auth cookie on the follow-up GET is still an AuthError."""
        self._login_routes(get_cookie="")
        with self.assertRaises(AuthError):
            await self.client.login()

    async def test_cookie_line_for_each_mix(self):
        """Each mix of cookies has its own line, with no name or value in it."""
        auth, other1, other2 = _marker(), "c" + _marker(), "c" + _marker()
        cases = [
            ({AUTH_COOKIE: auth}, "auth cookie set"),
            ({AUTH_COOKIE: ""}, "auth cookie empty"),
            ({other1: auth}, "no auth cookie, 1 other"),
            (
                {AUTH_COOKIE: auth, other1: auth, other2: auth},
                "auth cookie set, 2 others",
            ),
            ({other1: auth, other2: auth}, "no auth cookie, 2 others"),
            ({}, None),
        ]
        for jar, expected in cases:
            with self.subTest(cookies=expected):
                self.records.lines.clear()

                def reply(request, jar=jar):
                    resp = web.json_response({})
                    for name, value in jar.items():
                        resp.set_cookie(name, value)
                    return resp

                self.routes[("GET", "/portal/Device/CheckDataSession/1")] = reply
                await self.client._get_json(
                    f"{self.base}/portal/Device/CheckDataSession/1"
                )
                lines = [l for l in self.records.lines if "Cookies in response" in l]
                if expected is None:
                    self.assertEqual(lines, [])
                else:
                    self.assertEqual(lines, [f"DEBUG Cookies in response: {expected}"])
                self.assert_no_marker(auth, other1, other2)


class TestRequestJson(LogSecretsTestCase):
    """Request summaries carry fixed values only."""

    def poll_url(self, devid: str, query: str = "1") -> str:
        return f"{self.base}/portal/Device/CheckDataSession/{devid}?_={query}"

    async def test_json_reply_logs_no_cookie(self):
        """A JSON reply with cookies: no marker reaches the log."""
        devid, query = _marker(), _marker()
        path = f"/portal/Device/CheckDataSession/{devid}"
        self.routes[("GET", path)] = lambda r: self.json_reply({"success": True})
        result = await self.client._get_json(self.poll_url(devid, query))
        self.assertEqual(result, {"success": True})
        self.assert_no_marker(*self.cookie_markers(), devid, query)

    async def test_json_reply_summary(self):
        """The summary names the method, the endpoint template, status and type."""
        devid = _marker()
        path = f"/portal/Device/CheckDataSession/{devid}"
        self.routes[("GET", path)] = lambda r: self.json_reply({"success": True})
        await self.client._get_json(self.poll_url(devid))
        summaries = [
            line for line in self.records.lines if "request json response" in line
        ]
        self.assertEqual(len(summaries), 1)
        self.assertIn(
            "GET /portal/Device/CheckDataSession/{id} -> 200 application/json",
            summaries[0],
        )

    async def test_unexpected_reply_logs_no_cookie_or_query(self):
        """A 200 HTML reply: UnexpectedResponse, with no marker in logs or its text."""
        devid, query = _marker(), _marker()
        path = f"/portal/Device/CheckDataSession/{devid}"
        self.routes[("GET", path)] = lambda r: self._with_cookies(
            web.Response(text="<html></html>", content_type="text/html")
        )
        with self.assertRaises(UnexpectedResponse) as caught:
            await self.client._get_json(self.poll_url(devid, query))
        self.assert_no_marker(
            *self.cookie_markers(), devid, query, extra=str(caught.exception)
        )
        self.assertIn("/portal/Device/CheckDataSession/{id}", str(caught.exception))

    async def test_redirect_logs_no_cookie_or_path(self):
        """A 302 to an error page: ConnectionError, and the ERROR line is clean."""
        devid, pathmark = _marker(), _marker()
        path = f"/portal/Device/CheckDataSession/{devid}"
        self.routes[("GET", path)] = lambda r: self.redirect(f"/error/{pathmark}")
        self.routes[("GET", f"/error/{pathmark}")] = lambda r: web.Response(
            text="<html>error</html>", content_type="text/html"
        )
        with self.assertRaises(ConnectionError):
            await self.client._get_json(self.poll_url(devid))
        self.assert_no_marker(*self.cookie_markers(), devid, pathmark)
        errors = [line for line in self.records.lines if line.startswith("ERROR ")]
        self.assertEqual(
            errors, ["ERROR Service Unavailable 200, redirected 302 -> 200."]
        )

    async def test_two_hop_redirect(self):
        """Each hop's status is listed, and nothing else from the hops."""
        pathmark = _marker()
        self.routes[("GET", "/portal/Device/CheckDataSession/1")] = lambda r: (
            self.redirect(f"/hop/{pathmark}")
        )
        self.routes[("GET", f"/hop/{pathmark}")] = lambda r: self.redirect(
            f"/error/{pathmark}"
        )
        self.routes[("GET", f"/error/{pathmark}")] = lambda r: web.Response(
            text="<html>error</html>", content_type="text/html"
        )
        with self.assertRaises(ConnectionError):
            await self.client._get_json(self.poll_url("1"))
        self.assert_no_marker(*self.cookie_markers(), pathmark)
        self.assertIn(
            "ERROR Service Unavailable 200, redirected 302 -> 302 -> 200.",
            self.records.lines,
        )

    async def test_service_unavailable_without_redirect(self):
        """A direct 503 still raises ConnectionError and says there was no redirect."""
        self.routes[("GET", "/portal/Device/CheckDataSession/1")] = lambda r: (
            self._with_cookies(web.Response(status=503, text="busy"))
        )
        with self.assertRaises(ConnectionError):
            await self.client._get_json(self.poll_url("1"))
        self.assert_no_marker(*self.cookie_markers())
        self.assertIn("ERROR Service Unavailable 503, no redirect.", self.records.lines)

    async def test_redirect_to_json_still_succeeds(self):
        """A redirect that ends in JSON is accepted, as before."""
        pathmark = _marker()
        self.routes[("GET", "/portal/Device/CheckDataSession/1")] = lambda r: (
            self.redirect(f"/moved/{pathmark}")
        )
        self.routes[("GET", f"/moved/{pathmark}")] = lambda r: self.json_reply(
            {"ok": 1}
        )
        self.assertEqual(await self.client._get_json(self.poll_url("1")), {"ok": 1})
        self.assert_no_marker(*self.cookie_markers(), pathmark)
        self.assertTrue(
            any(
                "GET /portal/Device/CheckDataSession/{id} -> 200 application/json"
                " (redirected 302 -> 200)" in line
                for line in self.records.lines
            ),
            self.records.lines,
        )

    async def test_unlisted_path_is_not_logged(self):
        """A path outside the known endpoints logs as "<unlisted>", never itself."""
        mark = _marker()
        path = f"/portal/Device/CheckDataSession/123/{mark}"
        self.routes[("GET", path)] = lambda r: self._with_cookies(
            web.Response(text="<html></html>", content_type="text/html")
        )
        with self.assertRaises(UnexpectedResponse) as caught:
            await self.client._get_json(f"{self.base}{path}")
        self.assert_no_marker(mark, *self.cookie_markers(), extra=str(caught.exception))
        self.assertIn("<unlisted>", str(caught.exception))
        self.assertTrue(
            any(
                "GET <unlisted> -> 200 text/html" in line for line in self.records.lines
            ),
            self.records.lines,
        )

    async def test_content_type_is_bounded(self):
        """An unknown content type logs as "other", never the server's string."""
        typemark = _marker()
        self.routes[("GET", "/portal/Device/CheckDataSession/1")] = lambda r: (
            self._with_cookies(
                web.Response(
                    body=b"x", headers={"Content-Type": f"application/x-{typemark}"}
                )
            )
        )
        with self.assertRaises(UnexpectedResponse):
            await self.client._get_json(self.poll_url("1"))
        self.assert_no_marker(*self.cookie_markers(), typemark)
        self.assertTrue(
            any("-> 200 other" in line for line in self.records.lines),
            self.records.lines,
        )


class TestLocations(LogSecretsTestCase):
    """The location request's redirect line is clean too."""

    async def test_location_redirect_logs_no_cookie_or_path(self):
        """discover() on a 302: ConnectionError, and the ERROR line is clean."""
        pathmark = _marker()
        self.routes[("POST", "/portal/Location/GetLocationListData/")] = lambda r: (
            self.redirect(f"/error/{pathmark}")
        )
        self.routes[("GET", f"/error/{pathmark}")] = lambda r: web.Response(
            text="<html>error</html>", content_type="text/html"
        )
        with self.assertRaises(ConnectionError):
            await self.client.discover()
        self.assert_no_marker(*self.cookie_markers(), pathmark)
        self.assertIn(
            "ERROR Service unavailable fetching locations 200, redirected 302 -> 200.",
            self.records.lines,
        )

    async def test_device_id_from_discovery_is_templated(self):
        """A device ID the portal supplies never reaches a poll's log or error text."""
        devid = _marker()
        location = {
            "LocationID": 1,
            "Devices": [{"DeviceID": devid, "MacID": "mac", "Name": "name"}],
        }
        pages = iter([[location], [], [], []])
        replies = iter(
            [
                self.json_reply({"success": True, "latestData": {}}),
                self._with_cookies(
                    web.Response(text="<html></html>", content_type="text/html")
                ),
            ]
        )
        self.routes[("POST", "/portal/Location/GetLocationListData/")] = lambda r: (
            self.json_reply(next(pages))
        )
        self.routes[("GET", f"/portal/Device/CheckDataSession/{devid}")] = lambda r: (
            next(replies)
        )
        self.routes[("POST", "/portal/Device/Menu/GetData")] = lambda r: (
            self.json_reply({})
        )
        await self.client.discover()
        device = self.client.get_device(devid)
        # Discovery polled the device and fetched GetData?deviceID=<id>: no ID in either.
        self.assert_no_marker(devid, *self.cookie_markers())
        self.assertTrue(
            any(
                "POST /portal/Device/Menu/GetData -> 200 application/json" in line
                for line in self.records.lines
            ),
            self.records.lines,
        )
        # A JSON result is still logged as it is.
        self.assertIn(
            "DEBUG Refresh data {'success': True, 'latestData': {}}", self.records.lines
        )
        self.records.lines.clear()
        with self.assertRaises(UnexpectedResponse) as caught:
            await device.refresh()
        self.assert_no_marker(
            devid, *self.cookie_markers(), extra=str(caught.exception)
        )


class TestOctetStream(LogSecretsTestCase):
    """An octet-stream reply returns the response object; callers must not log it."""

    def octet(self, request) -> web.Response:
        return self._with_cookies(
            web.Response(body=b"raw", content_type="application/octet-stream")
        )

    def device(self) -> Device:
        device = Device(self.client, None)
        device._deviceid = 1
        device._gdata = {"Humidifier": {}, "Dehumidifier": {}}
        return device

    async def test_refresh_logs_no_cookie(self):
        """refresh() refuses the raw reply, with no cookie in the log or the error."""
        self.routes[("GET", "/portal/Device/CheckDataSession/1")] = self.octet
        with self.assertRaises(UnexpectedResponse) as caught:
            await self.device().refresh()
        self.assert_no_marker(*self.cookie_markers(), extra=str(caught.exception))
        self.assertIn(
            "DEBUG Refresh data <response 200 application/octet-stream>",
            self.records.lines,
        )

    async def test_thermostat_settings_log_no_cookie(self):
        """set_thermostat_settings() refuses the raw reply, and logs no cookie."""
        self.routes[("POST", "/portal/Device/SubmitControlScreenChanges")] = self.octet
        with self.assertRaises(APIError) as caught:
            await self.client.set_thermostat_settings(1, {"HeatSetpoint": 20})
        self.assert_no_marker(*self.cookie_markers(), extra=str(caught.exception))
        self.assertIn(
            "DEBUG Received setting response <response 200 application/octet-stream>",
            self.records.lines,
        )

    async def test_humidity_setters_log_no_cookie(self):
        """Each humidity setter accepts the raw reply, as before, and logs no cookie."""
        self.routes[("POST", "/portal/Device/Menu/Humidifier")] = self.octet
        self.routes[("POST", "/portal/Device/Menu/Dehumidifier")] = self.octet
        calls = {
            "set_humidifier_setpoint": (40,),
            "set_humidifier_auto": (),
            "set_humidifier_off": (),
            "set_dehumidifier_setpoint": (40,),
            "set_dehumidifier_auto": (),
            "set_dehumidifier_off": (),
        }
        for name, args in calls.items():
            with self.subTest(setter=name):
                self.records.lines.clear()
                await getattr(self.device(), name)(*args)
                self.assertTrue(
                    any("setting response" in line for line in self.records.lines),
                    self.records.lines,
                )
                self.assert_no_marker(*self.cookie_markers())


if __name__ == "__main__":
    unittest.main()
