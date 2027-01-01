"""Tests for building discovery from a saved location list."""

import asyncio
import datetime
import json
import socket
import unittest

import aiohttp
from aiohttp import web

import aiosomecomfort
from aiosomecomfort import canonical_location_list, normalize_location_list
from aiosomecomfort.exceptions import ConnectionError as SomeComfortConnectionError
from aiosomecomfort.exceptions import (
    IncompleteLocationList,
    UnauthorizedError,
    UnexpectedResponse,
)

WATCHDOG_SECONDS = 8
LOCATIONS_PATH = "/portal/Location/GetLocationListData/"


def _device(device_id, name="Hall", mac="00D02D000001", **extra):
    """A device entry in the portal's shape, with extra fields it also sends."""
    return {
        "DeviceID": device_id,
        "Name": name,
        "MacID": mac,
        "ThermostatModel": 1,
        **extra,
    }


def _location(location_id, *devices, **extra):
    """A location entry in the portal's shape, with extra fields it also sends."""
    return {"LocationID": location_id, "Devices": list(devices), "Alerts": [], **extra}


def _live_reply(**ui):
    """A successful CheckDataSession reply."""
    return {
        "success": True,
        "deviceLive": True,
        "communicationLost": False,
        "latestData": {"uiData": {"DispTemperature": 68, **ui}, "hasFan": False},
    }


class TestNormalizeLocationList(unittest.TestCase):
    """The one inventory format shared by saving, loading and checking."""

    def test_keeps_only_the_fields_discovery_needs(self):
        """Locations keep LocationID and Devices; devices keep ID, MAC and name."""
        entries, complete = normalize_location_list([_location(1, _device(10))])
        self.assertTrue(complete)
        self.assertEqual(
            entries,
            [
                {
                    "LocationID": 1,
                    "Devices": [
                        {"DeviceID": 10, "MacID": "00D02D000001", "Name": "Hall"}
                    ],
                }
            ],
        )

    def test_invalid_ids_are_dropped_and_mark_the_list_incomplete(self):
        """Booleans, URL characters, zero, negatives and oversized IDs are refused."""
        for bad in (
            True,
            "1/2",
            "?",
            "#x",
            "",
            "0",
            "000",
            "\u0661",
            "\u00b2",
            "1" * 21,
            10**20,
            0,
            -5,
            1.5,
            None,
        ):
            with self.subTest(location_id=bad):
                entries, complete = normalize_location_list([_location(bad)])
                self.assertEqual(entries, [])
                self.assertFalse(complete)
            with self.subTest(device_id=bad):
                entries, complete = normalize_location_list(
                    [_location(1, _device(bad))]
                )
                self.assertEqual(entries, [{"LocationID": 1, "Devices": []}])
                self.assertFalse(complete)

    def test_valid_ids_include_digit_strings_and_large_integers(self):
        """1, "1", a 20-digit string and 10**20 - 1 are valid IDs."""
        for good in (1, "1", "1" * 20, 10**20 - 1, 1739602):
            with self.subTest(location_id=good):
                entries, complete = normalize_location_list([_location(good)])
                self.assertTrue(complete)
                self.assertEqual(entries[0]["LocationID"], good)

    def test_wrong_shapes_are_dropped(self):
        """A non-list input, non-dict entries and non-list Devices are dropped."""
        self.assertEqual(normalize_location_list({}), ([], False))
        self.assertEqual(normalize_location_list(None), ([], False))
        for raw in (
            ["x"],
            [{"LocationID": 1}],
            [{"LocationID": 1, "Devices": None}],
            [{"LocationID": 1, "Devices": {}}],
            [_location(1, "x")],
        ):
            with self.subTest(raw=raw):
                _, complete = normalize_location_list(raw)
                self.assertFalse(complete)

    def test_non_string_mac_and_name_are_left_out(self):
        """MacID and Name are kept only if they are strings."""
        entries, complete = normalize_location_list(
            [_location(1, {"DeviceID": 10, "MacID": 5, "Name": None})]
        )
        self.assertTrue(complete)
        self.assertEqual(entries[0]["Devices"], [{"DeviceID": 10}])

    def test_duplicates_keep_the_last_entry_in_the_first_position(self):
        """As locations_by_id does, the last duplicate wins in the first slot."""
        entries, _ = normalize_location_list(
            [
                _location(1, _device(10, "Old")),
                _location(2),
                _location(1, _device(10, "New")),
            ]
        )
        self.assertEqual([e["LocationID"] for e in entries], [1, 2])
        self.assertEqual(entries[0]["Devices"][0]["Name"], "New")

    def test_duplicate_devices_keep_the_last_entry_in_the_first_position(self):
        """Within a location, a duplicate DeviceID keeps the last entry, first slot."""
        entries, _ = normalize_location_list(
            [_location(1, _device(10, "Old"), _device(11), _device(10, "New"))]
        )
        devices = entries[0]["Devices"]
        self.assertEqual([d["DeviceID"] for d in devices], [10, 11])
        self.assertEqual(devices[0]["Name"], "New")

    def test_canonical_order_sorts_devices_too(self):
        """The same thermostats in a different order compare equal."""
        a, _ = normalize_location_list([_location(1, _device(11), _device(10))])
        b, _ = normalize_location_list([_location(1, _device(10), _device(11))])
        self.assertNotEqual(a, b)
        self.assertEqual(canonical_location_list(a), canonical_location_list(b))

    def test_changed_inventories_compare_unequal(self):
        """An added, removed or renamed thermostat changes the canonical form."""
        base, _ = normalize_location_list([_location(1, _device(10), _device(11))])
        for changed_raw in (
            [_location(1, _device(10), _device(11), _device(12))],
            [_location(1, _device(10))],
            [_location(1, _device(10), _device(11, "Renamed"))],
            [_location(1, _device(10), _device(11, mac="00D02D0000FF"))],
            [_location(1, _device(10), _device(11)), _location(2)],
        ):
            with self.subTest(changed=changed_raw):
                changed, _ = normalize_location_list(changed_raw)
                self.assertNotEqual(
                    canonical_location_list(base), canonical_location_list(changed)
                )

    def test_order_is_kept_and_canonical_order_is_deterministic(self):
        """Entries keep their order; canonical order sorts by type, then ID."""
        entries, _ = normalize_location_list(
            [_location(2), _location("1"), _location(1)]
        )
        self.assertEqual([e["LocationID"] for e in entries], [2, "1", 1])
        reordered, _ = normalize_location_list(
            [_location(1), _location(2), _location("1")]
        )
        self.assertEqual(
            canonical_location_list(entries), canonical_location_list(reordered)
        )
        self.assertEqual(
            [e["LocationID"] for e in canonical_location_list(entries)], [1, 2, "1"]
        )

    def test_returns_a_copy(self):
        """Changing the result doesn't change the input."""
        raw = [_location(1, _device(10))]
        entries, _ = normalize_location_list(raw)
        entries[0]["Devices"][0]["Name"] = "Changed"
        self.assertEqual(raw[0]["Devices"][0]["Name"], "Hall")


class PortalTestCase(unittest.IsolatedAsyncioTestCase):
    """A local portal serving configured location pages and device replies."""

    async def asyncSetUp(self):
        self.pages = [[_location(1, _device(10))]]
        self.page_responses = {}  # page number -> callable making the response
        self.device_replies = {}  # device ID -> JSON reply
        self.requests = []
        app = web.Application()
        app.router.add_post(LOCATIONS_PATH, self._page)
        app.router.add_get("/portal/Device/CheckDataSession/{device}", self._thermostat)
        app.router.add_post("/portal/Device/Menu/GetData", self._gdata)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        self.base_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        self.client = self._make_client()

    def _make_client(self):
        session = aiohttp.ClientSession()
        self.addAsyncCleanup(session.close)
        client = aiosomecomfort.AIOSomeComfort("user", "pass", session=session)
        client._baseurl = self.base_url
        return client

    async def _page(self, request):
        override = getattr(self, "_page_override", None)
        if override is not None:
            return await override(request)
        page = int(request.query["page"])
        self.requests.append(("page", page))
        if page in self.page_responses:
            return self.page_responses[page]()
        body = self.pages[page - 1] if page <= len(self.pages) else []
        return web.json_response(body)

    async def _thermostat(self, request):
        device = request.match_info["device"]
        self.requests.append(("device", device))
        return web.json_response(self.device_replies.get(device, _live_reply()))

    async def _gdata(self, request):
        self.requests.append(("gdata", request.query["deviceID"]))
        return web.json_response({})

    def page_requests(self):
        return [r for r in self.requests if r[0] == "page"]

    async def within_watchdog(self, coro):
        return await asyncio.wait_for(coro, WATCHDOG_SECONDS)


class TestLocationListSnapshot(PortalTestCase):
    """location_list after a portal discovery."""

    async def test_none_before_any_discovery(self):
        """Nothing has been discovered yet."""
        self.assertIsNone(self.client.location_list)

    async def test_is_the_normalized_list_of_built_locations(self):
        """It holds the built locations' trimmed entries, and survives JSON."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20, "Den"))]]
        await self.within_watchdog(self.client.discover())
        saved = self.client.location_list
        self.assertEqual(saved, normalize_location_list(self.pages[0])[0])
        self.assertEqual(json.loads(json.dumps(saved)), saved)

    async def test_each_read_is_a_new_copy(self):
        """Changing a nested field of one read doesn't change the next read."""
        await self.within_watchdog(self.client.discover())
        first = self.client.location_list
        first[0]["Devices"][0]["Name"] = "Changed"
        self.assertEqual(self.client.location_list[0]["Devices"][0]["Name"], "Hall")

    async def test_follows_each_call_while_locations_accumulate(self):
        """Without replace, locations_by_id keeps a removed location, as today."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        self.pages = [[_location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2])
        self.assertEqual([e["LocationID"] for e in self.client.location_list], [2])

    async def test_replace_drops_locations_from_earlier_calls(self):
        """With replace=True only this call's locations remain."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        self.pages = [[_location(2, _device(20))]]
        await self.within_watchdog(self.client.discover(replace=True))
        self.assertEqual(list(self.client.locations_by_id), [2])

    async def test_a_failed_replacement_keeps_the_previous_locations(self):
        """replace=True publishes nothing when the call fails."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        self.page_responses[1] = lambda: web.Response(status=503)
        with self.assertRaises(SomeComfortConnectionError):
            await self.within_watchdog(self.client.discover(replace=True))
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2])
        self.assertIsNotNone(self.client.default_device)

    async def test_a_replacement_failing_partway_publishes_nothing(self):
        """The first location builds, the second's device fails: nothing changes."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        before = self.client.location_list
        self.pages = [[_location(3, _device(30)), _location(4, _device(40))]]
        real = self.client.get_thermostat_data

        async def fail_on_40(device_id):
            if device_id == 40:
                raise UnauthorizedError("401")
            return await real(device_id)

        self.client.get_thermostat_data = fail_on_40
        with self.assertRaises(UnauthorizedError):
            await self.within_watchdog(self.client.discover(replace=True))
        self.assertEqual(sorted(self.client.locations_by_id), [1, 2])
        self.assertEqual(self.client.location_list, before)

    async def test_a_plain_discovery_adds_to_the_current_set(self):
        """A plain discover() ending after a replacement adds only what it found."""
        self.pages = [[_location(1, _device(10)), _location(2, _device(20))]]
        await self.within_watchdog(self.client.discover())
        paused = asyncio.Event()
        release = asyncio.Event()
        real_page = self._page

        async def slow_page(request):
            paused.set()
            await release.wait()
            return await real_page(request)

        self._page_override = slow_page
        plain = asyncio.ensure_future(self.client.discover())
        await self.within_watchdog(paused.wait())
        self._page_override = None
        await self.within_watchdog(
            self.client.discover(
                location_list=[_location(5, _device(50))], replace=True
            )
        )
        self.assertEqual(list(self.client.locations_by_id), [5])
        self.pages = [[_location(6, _device(60))]]
        release.set()
        await self.within_watchdog(plain)
        self.assertEqual(sorted(self.client.locations_by_id), [5, 6])

    async def test_a_failed_discovery_leaves_it_unchanged(self):
        """The snapshot is committed only when discover() returns."""
        await self.within_watchdog(self.client.discover())
        before = self.client.location_list
        self.page_responses[1] = lambda: web.Response(status=500)
        with self.assertRaises(SomeComfortConnectionError):
            await self.within_watchdog(self.client.discover())
        self.assertEqual(self.client.location_list, before)

    async def test_a_skipped_location_makes_it_none(self):
        """A location dropped by the KeyError handler is an incomplete list."""
        self.pages = [[_location(1, _device(10)), {"LocationID": 2}]]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(list(self.client.locations_by_id), [1])
        self.assertIsNone(self.client.location_list)

    async def test_a_location_that_builds_but_fails_normalization_makes_it_none(self):
        """LocationID 0 builds as today but isn't a valid ID: nothing to save."""
        self.pages = [[_location(1, _device(10)), _location(0)]]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(sorted(self.client.locations_by_id), [0, 1])
        self.assertIsNone(self.client.location_list)

    async def test_a_skipped_page_makes_it_none(self):
        """Page 2 as HTML: page 1's location is still found, but nothing to save."""
        self.pages = [[_location(1, _device(10))], [], []]
        self.page_responses[2] = lambda: web.Response(
            text="<html>", content_type="text/html"
        )
        await self.within_watchdog(self.client.discover())
        self.assertEqual(list(self.client.locations_by_id), [1])
        self.assertIsNone(self.client.location_list)

    async def test_an_unread_page_gives_its_connection_back(self):
        """A large HTML page 1 is skipped unread, and page 2 still arrives.

        The session has one connection. A body too big to buffer holds it
        until the response is released, so without the release page 2 waits
        for good.
        """
        session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=1))
        self.addAsyncCleanup(session.close)
        self.client._session = session
        self.pages = [[], [_location(2, _device(20))], []]
        self.page_responses[1] = lambda: web.Response(
            text="x" * (4 * 1024 * 1024), content_type="text/html"
        )
        await self.within_watchdog(self.client.discover())
        self.assertEqual(list(self.client.locations_by_id), [2])
        self.assertEqual(self.page_requests(), [("page", 1), ("page", 2), ("page", 3)])

    async def test_an_incomplete_discovery_clears_an_earlier_snapshot(self):
        """A valid snapshot, then an incomplete discovery: nothing left to save."""
        for replace in (False, True):
            with self.subTest(replace=replace):
                self.pages = [[_location(1, _device(10))]]
                await self.within_watchdog(self.client.discover())
                self.assertIsNotNone(self.client.location_list)
                self.pages = [[_location(2, _device(20)), {"LocationID": 3}]]
                await self.within_watchdog(self.client.discover(replace=replace))
                self.assertIsNone(self.client.location_list)
                # Replace keeps only what this call built; otherwise it adds.
                self.assertEqual(
                    sorted(self.client.locations_by_id), [2] if replace else [1, 2]
                )

    async def test_a_list_past_four_pages_can_be_saved(self):
        """Five pages, then an empty one: all of it is offered for saving."""
        self.pages = [[_location(n, _device(n * 10))] for n in range(1, 6)]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(
            [entry["LocationID"] for entry in self.client.location_list],
            [1, 2, 3, 4, 5],
        )

    async def test_twenty_full_pages_make_it_none(self):
        """Twenty pages, none empty: there may be more, so nothing to save."""
        self.pages = [[_location(n, _device(n * 10))] for n in range(1, 21)]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(sorted(self.client.locations_by_id), list(range(1, 21)))
        self.assertIsNone(self.client.location_list)

    async def test_invalid_json_still_fails_discovery(self):
        """A JSON page that can't be parsed raises the decoding error, as today."""
        self.page_responses[1] = lambda: web.Response(
            text="[", content_type="application/json"
        )
        with self.assertRaises(ValueError):
            await self.within_watchdog(self.client.discover())

    async def test_an_object_page_makes_it_none(self):
        """A JSON object page adds nothing, as today, and marks the list incomplete."""
        self.pages = [[_location(1, _device(10))], {}]
        await self.within_watchdog(self.client.discover())
        self.assertEqual(list(self.client.locations_by_id), [1])
        self.assertIsNone(self.client.location_list)


class TestDiscoverFromSavedList(PortalTestCase):
    """discover(location_list=...) builds from the saved list."""

    async def test_makes_no_location_request_and_matches_a_portal_discovery(self):
        """Same locations, devices, names and order; only device requests are made."""
        self.pages = [
            [_location(1, _device(10), _device(11, "Den")), _location(2, _device(20))]
        ]
        await self.within_watchdog(self.client.discover())
        saved = self.client.location_list
        expected = {
            lid: [(d.deviceid, d.name) for d in loc.devices_by_id.values()]
            for lid, loc in self.client.locations_by_id.items()
        }

        cached = self._make_client()
        self.requests.clear()
        await self.within_watchdog(cached.discover(location_list=saved))
        self.assertEqual(self.page_requests(), [])
        self.assertEqual(
            {
                lid: [(d.deviceid, d.name) for d in loc.devices_by_id.values()]
                for lid, loc in cached.locations_by_id.items()
            },
            expected,
        )
        self.assertEqual(list(cached.locations_by_id), [1, 2])
        self.assertEqual(cached.location_list, saved)
        self.assertEqual(
            [r[1] for r in self.requests if r[0] == "device"], ["10", "11", "20"]
        )

    async def test_does_not_change_the_callers_list(self):
        """The saved list passed in is left as it was."""
        saved = [_location(1, _device(10))]
        before = json.dumps(saved)
        await self.within_watchdog(self.client.discover(location_list=saved))
        self.assertEqual(json.dumps(saved), before)

    async def test_an_empty_list_makes_no_request(self):
        """[] is a list: no location request, nothing found."""
        await self.within_watchdog(self.client.discover(location_list=[]))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.client.locations_by_id, {})
        self.assertEqual(self.client.location_list, [])

    async def test_an_empty_portal_account_is_an_empty_list_not_none(self):
        """No locations on the portal is a complete, empty inventory."""
        self.pages = []
        await self.within_watchdog(self.client.discover())
        self.assertEqual(self.client.location_list, [])

    async def test_malformed_entries_are_dropped_before_any_request(self):
        """A null Devices or an ID with a slash never reaches the portal."""
        saved = [
            {"LocationID": 1, "Devices": None},
            _location(2, _device("1/2"), _device(20)),
        ]
        await self.within_watchdog(self.client.discover(location_list=saved))
        self.assertEqual(list(self.client.locations_by_id), [2])
        self.assertEqual(self.requests, [("device", "20"), ("gdata", "20")])
        self.assertIsNone(self.client.location_list)


class TestHasLiveData(PortalTestCase):
    """Device.has_live_data: a successful reply with thermostat data."""

    async def _devices(self, replies):
        self.device_replies = replies
        self.pages = [[_location(1, *(_device(int(d)) for d in replies))]]
        await self.within_watchdog(self.client.discover())
        return self.client.locations_by_id[1].devices_by_id

    async def test_basic_and_capability_rich_thermostats_are_live(self):
        """Optional equipment doesn't matter: both replies count as live."""
        rich = _live_reply(OutdoorTemperature=40)
        rich["latestData"].update(hasFan=True, fanData={"fanIsRunning": False})
        devices = await self._devices({"10": _live_reply(), "11": rich})
        self.assertTrue(devices[10].has_live_data)
        self.assertTrue(devices[11].has_live_data)

    async def test_unsuccessful_or_empty_replies_are_not_live(self):
        """success false, a null reply, a missing latestData and a non-dict uiData."""
        failed = _live_reply()
        failed["success"] = False
        missing = _live_reply()
        del missing["latestData"]
        empty = _live_reply()
        empty["latestData"] = {}
        no_ui = _live_reply()
        no_ui["latestData"]["uiData"] = {}
        string_false = _live_reply()
        string_false["success"] = "false"
        string_zero = _live_reply()
        string_zero["success"] = "0"
        numeric_one = _live_reply()
        numeric_one["success"] = 1
        float_one = _live_reply()
        float_one["success"] = 1.0
        string_ui = _live_reply()
        string_ui["latestData"]["uiData"] = "unavailable"
        list_ui = _live_reply()
        list_ui["latestData"]["uiData"] = [1]
        devices = await self._devices(
            {
                "10": failed,
                "11": None,
                "12": missing,
                "13": _live_reply(),
                "14": empty,
                "15": no_ui,
                "16": string_false,
                "17": string_zero,
                "18": numeric_one,
                "19": float_one,
                "20": string_ui,
                "21": list_ui,
            }
        )
        self.assertFalse(devices[20].has_live_data)
        self.assertFalse(devices[21].has_live_data)
        self.assertFalse(devices[19].has_live_data)
        self.assertFalse(devices[16].has_live_data)
        self.assertFalse(devices[17].has_live_data)
        self.assertTrue(devices[18].has_live_data)
        self.assertFalse(devices[14].has_live_data)
        self.assertFalse(devices[15].has_live_data)
        self.assertFalse(devices[10].has_live_data)
        self.assertFalse(devices[11].has_live_data)
        self.assertFalse(devices[12].has_live_data)
        self.assertTrue(devices[13].has_live_data)


class TestHasLiveDataAfterAFailure(PortalTestCase):
    """has_live_data describes the last refresh, even one that raised."""

    async def test_it_is_false_while_a_refresh_is_running(self):
        """Live before, then false until the next refresh has finished."""
        await self.within_watchdog(self.client.discover())
        device = self.client.default_device
        self.assertTrue(device.has_live_data)
        started = asyncio.Event()
        release = asyncio.Event()
        real = self.client.get_thermostat_data

        async def slow(device_id):
            started.set()
            await release.wait()
            return await real(device_id)

        self.client.get_thermostat_data = slow
        refresh = asyncio.ensure_future(device.refresh())
        await self.within_watchdog(started.wait())
        self.assertFalse(device.has_live_data)
        release.set()
        await self.within_watchdog(refresh)
        self.assertTrue(device.has_live_data)

    async def test_a_failure_in_the_second_request_clears_it(self):
        """A good CheckDataSession reply, then GetData fails: not live."""
        await self.within_watchdog(self.client.discover())
        device = self.client.default_device
        device._gdata = {}  # so refresh() asks for GetData again

        async def unauthorized(_device_id):
            raise UnauthorizedError("401")

        self.client.get_data = unauthorized
        with self.assertRaises(UnauthorizedError):
            await self.within_watchdog(device.refresh())
        self.assertFalse(device.has_live_data)

    async def test_a_rate_limited_refresh_clears_it(self):
        """Live, then the login cooldown blocks the next refresh: no longer live."""
        await self.within_watchdog(self.client.discover())
        device = self.client.default_device
        self.assertTrue(device.has_live_data)
        self.client._next_login += datetime.timedelta(hours=1)
        with self.assertRaises(aiosomecomfort.APIRateLimited):
            await self.within_watchdog(device.refresh())
        self.assertFalse(device.has_live_data)

    async def test_a_refresh_that_raises_clears_it(self):
        """Live, then a 401 on the next refresh: no longer live."""
        await self.within_watchdog(self.client.discover())
        device = self.client.default_device
        self.assertTrue(device.has_live_data)

        async def unauthorized(_device_id):
            raise UnauthorizedError("401")

        self.client.get_thermostat_data = unauthorized
        with self.assertRaises(UnauthorizedError):
            await self.within_watchdog(device.refresh())
        self.assertFalse(device.has_live_data)


class TestGetLocationList(PortalTestCase):
    """get_location_list(): the strict inventory fetch."""

    async def test_returns_the_normalized_list_without_device_requests(self):
        """It fetches pages only and returns trimmed entries."""
        self.pages = [[_location(1, _device(10))], [_location(2, _device(20))]]
        self.assertEqual(
            await self.within_watchdog(self.client.get_location_list()),
            normalize_location_list(self.pages[0] + self.pages[1])[0],
        )
        # Pages 1 and 2, then the empty page 3 ends paging.
        self.assertEqual([r[0] for r in self.requests], ["page"] * 3)

    async def test_an_empty_account_is_an_empty_list(self):
        """No locations at all is [], not None."""
        self.pages = []
        self.assertEqual(
            await self.within_watchdog(self.client.get_location_list()), []
        )

    async def test_malformed_pages_and_records_raise(self):
        """HTML on page 1 or 2, an object, null, bad JSON or a bad record raise."""

        def html():
            return web.Response(text="<html>", content_type="text/html")

        def bad_json():
            return web.Response(text="[", content_type="application/json")

        cases = {
            "html page 1": ({1: html}, None),
            "html page 2": ({2: html}, None),
            "object page": ({}, [{}]),
            "null page": ({}, [None]),
            "invalid json": ({1: bad_json}, None),
            "bad record": ({}, [[_location(1, _device(10)), {"LocationID": 2}]]),
        }
        for name, (responses, pages) in cases.items():
            with self.subTest(name):
                self.page_responses = dict(responses)
                self.pages = pages if pages is not None else [[_location(1)], []]
                with self.assertRaises(UnexpectedResponse):
                    await self.within_watchdog(self.client.get_location_list())

    async def test_a_refused_connection_is_the_library_connection_error(self):
        """aiohttp errors are converted, as in discover()."""
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        self.client._baseurl = f"http://127.0.0.1:{closed_port}"
        with self.assertRaises(SomeComfortConnectionError):
            await self.within_watchdog(self.client.get_location_list())

    async def test_twenty_full_pages_raise(self):
        """A list that may go past page 20 is never taken for the inventory."""
        self.pages = [[_location(n, _device(n * 10))] for n in range(1, 21)]
        with self.assertRaisesRegex(IncompleteLocationList, "past page 20"):
            await self.within_watchdog(self.client.get_location_list())

    async def test_only_lasting_problems_are_incomplete_lists(self):
        """A malformed record is IncompleteLocationList; HTML, bad JSON and 504 aren't."""
        self.pages = [[_location(1, _device(10)), {"LocationID": 2}]]
        with self.assertRaises(IncompleteLocationList):
            await self.within_watchdog(self.client.get_location_list())
        passing = {
            "html": lambda: web.Response(text="<html>", content_type="text/html"),
            "bad json": lambda: web.Response(text="[", content_type="application/json"),
            "504": lambda: web.Response(status=504),
        }
        for name, respond in passing.items():
            with self.subTest(name):
                self.page_responses = {1: respond}
                with self.assertRaises(UnexpectedResponse) as caught:
                    await self.within_watchdog(self.client.get_location_list())
                self.assertNotIsInstance(caught.exception, IncompleteLocationList)

    async def test_status_handling_matches_discovery(self):
        """Same status order as today: 401/403, then 5xx or redirect, then other."""
        cases = {
            401: UnauthorizedError,
            403: UnauthorizedError,
            500: SomeComfortConnectionError,
            502: SomeComfortConnectionError,
            503: SomeComfortConnectionError,
            504: UnexpectedResponse,
        }
        for status, expected in cases.items():
            with self.subTest(status=status):
                self.page_responses = {1: lambda s=status: web.Response(status=s)}
                with self.assertRaises(expected):
                    await self.within_watchdog(self.client.get_location_list())


class TestGetLocationListMessages(PortalTestCase):
    """What a strict refusal says about the page."""

    async def test_an_unlisted_content_type_is_not_repeated(self):
        """The server's own content type stays out of the error text."""
        self.page_responses[1] = lambda: web.Response(
            text="x", content_type="x-proxy/m4rk3r"
        )
        with self.assertRaises(UnexpectedResponse) as caught:
            await self.within_watchdog(self.client.get_location_list())
        self.assertEqual(str(caught.exception), "Location page 1 is other, not JSON.")


class TestRedirects(PortalTestCase):
    """Redirect handling is today's, in today's order."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        # A second app, so redirects can land on a 401 or a 200.
        app = web.Application()

        async def unauthorized(request):
            return web.Response(status=401)

        async def ok(request):
            return web.json_response([])

        app.router.add_get("/401", unauthorized)
        app.router.add_get("/ok", ok)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        self.other = f"http://127.0.0.1:{runner.addresses[0][1]}"

    def _redirect_to(self, path):
        def respond():
            raise web.HTTPFound(f"{self.other}{path}")

        return respond

    async def test_a_redirect_ending_in_401_is_unauthorized(self):
        """401 is checked before the redirect history, as today."""
        self.page_responses = {1: self._redirect_to("/401")}
        with self.assertRaises(UnauthorizedError):
            await self.within_watchdog(self.client.get_location_list())

    async def test_a_redirect_ending_in_200_is_a_connection_error(self):
        """Any redirect history is Service Unavailable, as today."""
        self.page_responses = {1: self._redirect_to("/ok")}
        with self.assertRaises(SomeComfortConnectionError):
            await self.within_watchdog(self.client.get_location_list())


if __name__ == "__main__":
    unittest.main()
