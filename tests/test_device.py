"""Unit tests for aiosomecomfort.device.Device."""

import copy
import datetime
import unittest
from unittest import mock

from aiosomecomfort import AIOSomeComfort
from aiosomecomfort.device import Device
from aiosomecomfort.exceptions import APIError, UnexpectedResponse

MARKER = "reply-marker"
NOT_OBJECTS = ([], [1], [MARKER], "", "x", MARKER, 0, 5, True, False)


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

    async def test_non_empty_gdata_without_humidity_fetched_only_once(self):
        """A non-empty GetData reply without humidifier/dehumidifier is fetched once."""
        no_iaq = {"Humidifier": None, "Dehumidifier": None}
        device, client = _make_refresh_device(_live_thermostat_reply(), no_iaq)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_thermostat_data.await_count, 2)
        self.assertEqual(client.get_data.await_count, 1)
        self.assertFalse(device.has_humidifier)
        self.assertFalse(device.has_dehumidifier)
        self.assertTrue(device.has_live_data)

    async def test_empty_gdata_retried_on_next_poll(self):
        """An empty {} GetData reply leaves _gdata_fetched unset so the next poll retries."""
        device, client = _make_refresh_device(_live_thermostat_reply(), {})
        client.get_data.side_effect = [
            {},
            {"Humidifier": {"Mode": 1, "Setpoint": 40}},
        ]

        await device.refresh()
        self.assertFalse(device.has_humidifier)
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertTrue(device.has_humidifier)
        self.assertEqual(device.humidifier_mode, 1)
        self.assertEqual(device.humidifier_setpoint, 40)

    async def test_none_gdata_retried_on_next_poll(self):
        """A JSON null (None) GetData reply is retried until a non-empty dict arrives."""
        no_iaq = {"Humidifier": None, "Dehumidifier": None}
        device, client = _make_refresh_device(_live_thermostat_reply(), None)
        client.get_data.side_effect = [None, no_iaq]

        await device.refresh()
        self.assertEqual(device.raw_data, {})
        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertFalse(device.has_humidifier)

    async def test_empty_or_null_gdata_preserves_known_humidifier_and_recovers(self):
        """Transient {} or null GetData replies keep known humidifier data and retry."""
        initial = {"Humidifier": {"Mode": 1, "Setpoint": 40}}
        recovered = {"Humidifier": {"Mode": 0, "Setpoint": 45}}
        device, client = _make_refresh_device(_live_thermostat_reply(), initial)
        client.get_data.side_effect = [initial, {}, None, recovered]

        await device.refresh()
        self.assertEqual(device.humidifier_mode, 1)
        self.assertEqual(device.humidifier_setpoint, 40)

        await device.refresh()
        self.assertTrue(device.has_humidifier)
        self.assertEqual(device.humidifier_mode, 1)
        self.assertEqual(device.humidifier_setpoint, 40)

        await device.refresh()
        self.assertTrue(device.has_humidifier)
        self.assertEqual(device.humidifier_mode, 1)
        self.assertEqual(device.humidifier_setpoint, 40)

        await device.refresh()
        self.assertEqual(client.get_data.await_count, 4)
        self.assertEqual(device.humidifier_mode, 0)
        self.assertEqual(device.humidifier_setpoint, 45)

    async def test_empty_or_null_gdata_preserves_known_dehumidifier_and_recovers(self):
        """Transient {} or null GetData replies keep known dehumidifier data and retry."""
        initial = {"Dehumidifier": {"Mode": 1, "Setpoint": 55}}
        recovered = {"Dehumidifier": {"Mode": 0, "Setpoint": 50}}
        device, client = _make_refresh_device(_live_thermostat_reply(), initial)
        client.get_data.side_effect = [initial, {}, None, recovered]

        await device.refresh()
        await device.refresh()
        self.assertTrue(device.has_dehumidifier)
        self.assertEqual(device.dehumidifier_mode, 1)
        self.assertEqual(device.dehumidifier_setpoint, 55)

        await device.refresh()
        self.assertEqual(device.dehumidifier_mode, 1)
        self.assertEqual(device.dehumidifier_setpoint, 55)

        await device.refresh()
        self.assertEqual(client.get_data.await_count, 4)
        self.assertEqual(device.dehumidifier_mode, 0)
        self.assertEqual(device.dehumidifier_setpoint, 50)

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
        no_iaq = {"Humidifier": None, "Dehumidifier": None}
        device, client = _make_refresh_device(minimal_reply, no_iaq)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 1)
        self.assertFalse(device.has_live_data)

    async def test_gdata_error_retries_on_next_refresh(self):
        """If GetData raises on the first refresh, the next refresh retries it."""
        no_iaq = {"Humidifier": None, "Dehumidifier": None}
        device, client = _make_refresh_device(_live_thermostat_reply(), no_iaq)
        client.get_data.side_effect = [RuntimeError("boom"), no_iaq]

        with self.assertRaises(RuntimeError):
            await device.refresh()
        self.assertFalse(device.has_live_data)

        await device.refresh()
        await device.refresh()

        self.assertEqual(client.get_data.await_count, 2)
        self.assertTrue(device.has_live_data)


class TestReplyIsNotAnObject(unittest.IsolatedAsyncioTestCase):
    """A reply that isn't a JSON object raises one of the library's own errors."""

    async def test_refresh_raises_unexpected_response(self):
        """Lists, strings, numbers and booleans: one ERROR line, no GetData request."""
        for reply in NOT_OBJECTS:
            with self.subTest(reply=reply):
                device, client = _make_refresh_device(reply, {})
                with (
                    self.assertLogs("somecomfort", "ERROR") as logs,
                    self.assertRaises(UnexpectedResponse) as caught,
                ):
                    await device.refresh()
                self.assertEqual(
                    [record.getMessage() for record in logs.records],
                    ["API reply for device 10 is not a JSON object"],
                )
                self.assertNotIn(MARKER, str(caught.exception))
                client.get_data.assert_not_awaited()
                self.assertFalse(device.has_live_data)

    async def _live_device(self):
        """A device after one good refresh, and its stored state."""
        device, client = _make_refresh_device(_live_thermostat_reply(), {})
        await device.refresh()
        self.assertTrue(device.has_live_data)
        device._last_refresh = 1
        return device, client, self._state(device)

    def _state(self, device):
        return copy.deepcopy(
            (device._data, device._alive, device._commslost, device._last_refresh)
        )

    async def test_refresh_keeps_the_last_good_data(self):
        """After a good refresh, a list reply changes nothing but has_live_data."""
        device, client, before = await self._live_device()
        client.get_thermostat_data.return_value = []
        with self.assertRaises(UnexpectedResponse):
            await device.refresh()
        self.assertEqual(self._state(device), before)
        self.assertFalse(device.has_live_data)

    async def test_refresh_still_accepts_null(self):
        """A null reply doesn't raise: the data is kept, but isn't live."""
        device, client, before = await self._live_device()
        client.get_thermostat_data.return_value = None
        await device.refresh()
        self.assertEqual(self._state(device), before)
        self.assertFalse(device.has_live_data)

    async def test_discovery_from_a_saved_list_raises_unexpected_response(self):
        """discover() passes the error on, so callers can catch it."""
        client = AIOSomeComfort("user", "pass")
        client.get_thermostat_data = mock.AsyncMock(return_value=[])
        saved = [{"LocationID": 1, "Devices": [{"DeviceID": 10}]}]
        with self.assertRaises(UnexpectedResponse):
            await client.discover(location_list=saved)

    async def _set(self, reply):
        client = AIOSomeComfort("user", "pass")
        client._post_json = mock.AsyncMock(return_value=reply)
        await client.set_thermostat_settings(10, {"HeatSetpoint": 20})

    async def test_settings_raise_api_error(self):
        """Settings are rejected for a non-object, null or unsuccessful reply."""
        for reply in (*NOT_OBJECTS, None, {}, {"success": 0}):
            with self.subTest(reply=reply), self.assertRaises(APIError):
                await self._set(reply)

    async def test_settings_accept_a_successful_reply(self):
        """success 1 is accepted."""
        await self._set({"success": 1})


if __name__ == "__main__":
    unittest.main()
