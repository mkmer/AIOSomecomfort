"""Unit tests for aiosomecomfort.device.Device."""

import datetime
import unittest
from unittest import mock

from aiosomecomfort.device import Device


def _make_device(equipment_output_status, has_fan=False, fan_is_running=False):
    """Build a Device with a minimal _data payload for property testing."""
    device = Device(client=None, location=None)
    device._data = {
        "uiData": {"EquipmentOutputStatus": equipment_output_status},
        "hasFan": has_fan,
        "fanData": {"fanIsRunning": fan_is_running},
    }
    return device


def _live_thermostat_reply():
    return {
        "success": True,
        "deviceLive": True,
        "communicationLost": False,
        "latestData": {"uiData": {"DispTemperature": 70}},
    }


def _make_refresh_device(thermostat_reply, gdata_reply):
    """Build a Device wired to an async mock client for refresh() tests."""
    client = mock.MagicMock()
    client.next_login = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    client.get_thermostat_data = mock.AsyncMock(return_value=thermostat_reply)
    client.get_data = mock.AsyncMock(return_value=gdata_reply)
    device = Device(client=client, location=None)
    device._deviceid = 10
    return device, client


class TestEquipmentOutputStatus(unittest.TestCase):
    """Tests for the equipment_output_status property."""

    def test_never_reported_returns_none(self):
        """A raw value of None (never reported) should return None, not "off"."""
        device = _make_device(None)
        self.assertIsNone(device.equipment_output_status)

    def test_genuine_idle_returns_off(self):
        """A raw value of 0 (genuinely idle) should still return "off"."""
        device = _make_device(0)
        self.assertEqual(device.equipment_output_status, "off")

    def test_never_reported_with_fan_returns_fan(self):
        """A running fan is a known state even when the raw value is None."""
        device = _make_device(None, has_fan=True, fan_is_running=True)
        self.assertEqual(device.equipment_output_status, "fan")

    def test_idle_with_fan_returns_fan(self):
        """A running fan while idle (raw 0) returns "fan"."""
        device = _make_device(0, has_fan=True, fan_is_running=True)
        self.assertEqual(device.equipment_output_status, "fan")

    def test_heating(self):
        """A raw value of 1 maps to "heat"."""
        device = _make_device(1)
        self.assertEqual(device.equipment_output_status, "heat")

    def test_cooling(self):
        """A raw value of 2 maps to "cool"."""
        device = _make_device(2)
        self.assertEqual(device.equipment_output_status, "cool")


class TestRefreshGetData(unittest.IsolatedAsyncioTestCase):
    """Tests for Menu/GetData polling behavior inside Device.refresh()."""

    async def test_empty_gdata_fetched_only_once(self):
        """An empty {} GetData reply should not trigger GetData on subsequent polls."""
        device, client = _make_refresh_device(_live_thermostat_reply(), {})

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_thermostat_data.await_count, 2)
        self.assertEqual(client.get_data.await_count, 1)
        self.assertFalse(device.has_humidifier)
        self.assertFalse(device.has_dehumidifier)
        self.assertTrue(device.has_live_data)

    async def test_none_gdata_fetched_only_once(self):
        """A None GetData reply normalizes to {} and is not re-fetched."""
        device, client = _make_refresh_device(_live_thermostat_reply(), None)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 1)
        self.assertEqual(device.raw_data, {})
        self.assertFalse(device.has_humidifier)

    async def test_humidifier_keeps_refreshing_gdata(self):
        """Devices with a Humidifier still refresh GetData on every poll."""
        gdata = {"Humidifier": {"Mode": 1, "Setpoint": 40}}
        device, client = _make_refresh_device(_live_thermostat_reply(), gdata)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertTrue(device.has_humidifier)

    async def test_dehumidifier_keeps_refreshing_gdata(self):
        """Devices with a Dehumidifier still refresh GetData on every poll."""
        gdata = {"Dehumidifier": {"Mode": 1, "Setpoint": 55}}
        device, client = _make_refresh_device(_live_thermostat_reply(), gdata)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertTrue(device.has_dehumidifier)

    async def test_failed_thermostat_reply_skips_gdata(self):
        """A failed CheckDataSession reply should not fire a wasted GetData call."""
        failed_reply = {
            "success": False,
            "deviceLive": False,
            "communicationLost": True,
            "latestData": {},
        }
        device, client = _make_refresh_device(failed_reply, {})

        await device.refresh()

        self.assertEqual(client.get_thermostat_data.await_count, 1)
        self.assertEqual(client.get_data.await_count, 0)
        self.assertFalse(device.has_live_data)

    async def test_success_without_ui_data_still_fetches_gdata_once(self):
        """A successful CheckDataSession reply without uiData still fetches GetData once."""
        minimal_reply = {"success": True, "latestData": {}}
        device, client = _make_refresh_device(minimal_reply, {})

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 1)
        self.assertFalse(device.has_live_data)

    async def test_gdata_error_retries_on_next_refresh(self):
        """If GetData raises on the first refresh, the next refresh retries it."""
        device, client = _make_refresh_device(_live_thermostat_reply(), {})
        client.get_data.side_effect = [RuntimeError("boom"), {}]

        with self.assertRaises(RuntimeError):
            await device.refresh()
        self.assertFalse(device.has_live_data)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertTrue(device.has_live_data)


if __name__ == "__main__":
    unittest.main()
