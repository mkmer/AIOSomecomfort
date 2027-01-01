"""Unit tests for bounded concurrency in Location and discover()."""

import asyncio
import datetime
import unittest
from unittest import mock

from aiosomecomfort import AIOSomeComfort
from aiosomecomfort.location import Location


def _live_reply(device_id):
    return {
        "success": True,
        "deviceLive": True,
        "communicationLost": False,
        "latestData": {"uiData": {"DispTemperature": 70 + device_id}},
    }


class TestBoundedDiscoveryConcurrency(unittest.IsolatedAsyncioTestCase):
    """Device refreshes during discovery run concurrently up to max_concurrency."""

    async def test_location_bounds_device_concurrency_and_preserves_order(self):
        """Location.from_api_response overlaps refreshes without exceeding semaphore."""
        in_flight = 0
        peak = 0

        async def slow_thermostat(device_id):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.02)
                return _live_reply(device_id)
            finally:
                in_flight -= 1

        client = mock.MagicMock()
        client.next_login = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
        client.get_thermostat_data = mock.AsyncMock(side_effect=slow_thermostat)
        client.get_data = mock.AsyncMock(return_value={})

        raw = {
            "LocationID": 1,
            "Devices": [
                {"DeviceID": i, "MacID": f"M{i}", "Name": f"T{i}"}
                for i in range(1, 6)
            ],
        }
        location = await Location.from_api_response(
            client, raw, semaphore=asyncio.Semaphore(2)
        )

        self.assertEqual(peak, 2)
        self.assertEqual(list(location.devices_by_id.keys()), [1, 2, 3, 4, 5])

    async def test_discover_bounds_concurrency_across_locations(self):
        """AIOSomeComfort.discover shares one semaphore across all locations."""
        in_flight = 0
        peak = 0

        async def slow_thermostat(device_id):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            try:
                await asyncio.sleep(0.02)
                return _live_reply(device_id)
            finally:
                in_flight -= 1

        client = AIOSomeComfort("user", "pass")
        client.get_thermostat_data = mock.AsyncMock(side_effect=slow_thermostat)
        client.get_data = mock.AsyncMock(return_value={})

        saved = [
            {
                "LocationID": 1,
                "Devices": [
                    {"DeviceID": 10, "MacID": "M10", "Name": "A"},
                    {"DeviceID": 11, "MacID": "M11", "Name": "B"},
                ],
            },
            {
                "LocationID": 2,
                "Devices": [
                    {"DeviceID": 20, "MacID": "M20", "Name": "C"},
                    {"DeviceID": 21, "MacID": "M21", "Name": "D"},
                ],
            },
        ]
        await client.discover(location_list=saved, max_concurrency=2)

        self.assertEqual(peak, 2)
        self.assertEqual(list(client.locations_by_id.keys()), [1, 2])
        self.assertEqual(list(client.locations_by_id[1].devices_by_id.keys()), [10, 11])
        self.assertEqual(list(client.locations_by_id[2].devices_by_id.keys()), [20, 21])

    async def test_discover_rejects_invalid_max_concurrency(self):
        """max_concurrency < 1 raises ValueError."""
        client = AIOSomeComfort("user", "pass")
        with self.assertRaises(ValueError):
            await client.discover(location_list=[], max_concurrency=0)


if __name__ == "__main__":
    unittest.main()
