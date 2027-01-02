"""Unit tests for aiosomecomfort.device.Device (TCC Mobile API)."""

import datetime
import unittest
from unittest import mock

from aiosomecomfort.device import Device
from aiosomecomfort.exceptions import APIError, SomeComfortError, UnexpectedResponse


def _sample_device_payload(
    *,
    equipment_output_status="Off",
    fan_running=False,
    fan_mode="Auto",
    mode="Heat",
    status="Scheduled",
    next_time="2000-01-01T14:00:00",
    heat_sp=68.0,
    cool_sp=76.0,
    deadband=0.0,
    units="Fahrenheit",
    humidifier=None,
    dehumidifier=None,
):
    payload = {
        "deviceID": 1001,
        "macID": "00D02D000001",
        "name": "Living Room",
        "isAlive": True,
        "thermostat": {
            "units": units,
            "indoorTemperature": 68.0,
            "outdoorTemperature": 37.0,
            "outdoorTemperatureAvailable": True,
            "outdoorHumidity": 81.0,
            "outdootHumidityAvailable": True,
            "indoorHumidity": 38.0,
            "indoorHumidityStatus": "Measured",
            "allowedModes": ["Cool", "Heat", "Off", "Auto"],
            "deadband": deadband,
            "minHeatSetpoint": 40.0,
            "maxHeatSetpoint": 76.0,
            "minCoolSetpoint": 75.0,
            "maxCoolSetpoint": 99.0,
            "changeableValues": {
                "mode": mode,
                "heatSetpoint": {"value": heat_sp},
                "coolSetpoint": {"value": cool_sp},
                "status": status,
                "nextTime": next_time,
                "vacationHoldDays": 0,
            },
            "equipmentOutputStatus": equipment_output_status,
        },
        "fan": {
            "allowedModes": ["Auto", "On", "Circulate", "FollowSchedule"],
            "changeableValues": {"mode": fan_mode},
            "fanRunning": fan_running,
        },
        "drEvents": [],
    }
    if humidifier is not None:
        payload["humidifier"] = humidifier
    if dehumidifier is not None:
        payload["dehumidifier"] = dehumidifier
    return payload


def _make_device(**kwargs):
    client = mock.MagicMock()
    client.next_login = datetime.datetime(2000, 1, 1, tzinfo=datetime.timezone.utc)
    client.get_device_data = mock.AsyncMock(return_value=_sample_device_payload(**kwargs))
    client.set_thermostat_changeable_values = mock.AsyncMock()
    client.set_fan_changeable_values = mock.AsyncMock()
    client.set_humidifier_changeable_values = mock.AsyncMock()
    client.set_dehumidifier_changeable_values = mock.AsyncMock()
    device = Device.from_api_data(client, None, _sample_device_payload(**kwargs))
    return device, client


class TestEquipmentOutputStatus(unittest.TestCase):
    """Tests for the equipment_output_status property."""

    def test_never_reported_returns_none(self):
        device, _ = _make_device(equipment_output_status=None)
        self.assertIsNone(device.equipment_output_status)

    def test_genuine_idle_returns_off(self):
        device, _ = _make_device(equipment_output_status="Off")
        self.assertEqual(device.equipment_output_status, "off")

    def test_never_reported_with_fan_returns_fan(self):
        device, _ = _make_device(equipment_output_status=None, fan_running=True)
        self.assertEqual(device.equipment_output_status, "fan")

    def test_idle_with_fan_returns_fan(self):
        device, _ = _make_device(equipment_output_status="Off", fan_running=True)
        self.assertEqual(device.equipment_output_status, "fan")

    def test_heating(self):
        device, _ = _make_device(equipment_output_status="Heating")
        self.assertEqual(device.equipment_output_status, "heat")

    def test_cooling(self):
        device, _ = _make_device(equipment_output_status="Cooling")
        self.assertEqual(device.equipment_output_status, "cool")


class TestDeviceProperties(unittest.TestCase):
    """Tests for telemetry, modes, holds, and units parsed from Mobile API payloads."""

    def test_telemetry_and_units(self):
        device, _ = _make_device()
        self.assertTrue(device.has_live_data)
        self.assertTrue(device.is_alive)
        self.assertEqual(device.deviceid, 1001)
        self.assertEqual(device.mac_address, "00D02D000001")
        self.assertEqual(device.name, "Living Room")
        self.assertEqual(device.temperature_unit, "F")
        self.assertEqual(device.current_temperature, 68.0)
        self.assertEqual(device.current_humidity, 38.0)
        self.assertEqual(device.outdoor_temperature, 37.0)
        self.assertEqual(device.outdoor_humidity, 81.0)
        self.assertEqual(device.system_mode, "heat")
        self.assertEqual(device.fan_mode, "auto")
        self.assertFalse(device.fan_running)
        self.assertEqual(device.setpoint_heat, 68.0)
        self.assertEqual(device.setpoint_cool, 76.0)
        self.assertFalse(device.hold_heat)
        self.assertFalse(device.hold_cool)

    def test_celsius_unit(self):
        device, _ = _make_device(units="Celsius")
        self.assertEqual(device.temperature_unit, "C")

    def test_hold_states(self):
        perm, _ = _make_device(status="Hold")
        self.assertTrue(perm.hold_heat)
        self.assertTrue(perm.hold_cool)

        temp, _ = _make_device(status="Temporary", next_time="2000-01-01T14:30:00")
        self.assertEqual(temp.hold_heat, datetime.time(14, 30))

        sched, _ = _make_device(status="Scheduled")
        self.assertFalse(sched.hold_heat)

    def test_humidifier_and_dehumidifier_properties(self):
        device, _ = _make_device(
            humidifier={
                "upperLimit": 60,
                "lowerLimit": 15,
                "changeableValues": {"mode": "Auto", "setpoint": 40},
            },
            dehumidifier={
                "upperLimit": 70,
                "lowerLimit": 35,
                "changeableValues": {"mode": "Off", "setpoint": 55},
            },
        )
        self.assertTrue(device.has_humidifier)
        self.assertEqual(device.humidifier_upper_limit, 60)
        self.assertEqual(device.humidifier_lower_limit, 15)
        self.assertEqual(device.humidifier_setpoint, 40)
        self.assertEqual(device.humidifier_mode, 1)

        self.assertTrue(device.has_dehumidifier)
        self.assertEqual(device.dehumidifier_upper_limit, 70)
        self.assertEqual(device.dehumidifier_lower_limit, 35)
        self.assertEqual(device.dehumidifier_setpoint, 55)
        self.assertEqual(device.dehumidifier_mode, 0)

    def test_homeassistant_compat_raw_data_keys(self):
        """raw_ui_data, raw_fan_data, raw_dr_data, and _data expose HA-expected keys."""
        payload = _sample_device_payload(
            status="Temporary",
            next_time="2000-01-01T14:30:00",
            fan_running=True,
        )
        payload["drEvents"] = [{"eventID": 1, "phase": "NotStarted"}]
        device = Device.from_api_data(None, None, payload)

        ui = device.raw_ui_data
        self.assertTrue(ui["SwitchOffAllowed"])
        self.assertTrue(ui["SwitchAutoAllowed"])
        self.assertTrue(ui["SwitchCoolAllowed"])
        self.assertTrue(ui["SwitchHeatAllowed"])
        self.assertFalse(ui["SwitchEmergencyHeatAllowed"])
        self.assertEqual(ui["CoolLowerSetptLimit"], 75.0)
        self.assertEqual(ui["CoolUpperSetptLimit"], 99.0)
        self.assertEqual(ui["HeatLowerSetptLimit"], 40.0)
        self.assertEqual(ui["HeatUpperSetptLimit"], 76.0)
        self.assertEqual(ui["StatusHeat"], 1)
        self.assertEqual(ui["StatusCool"], 1)
        self.assertEqual(ui["HeatNextPeriod"], 58)
        self.assertEqual(ui["CoolNextPeriod"], 58)

        fan = device.raw_fan_data
        self.assertTrue(fan["fanModeAutoAllowed"])
        self.assertTrue(fan["fanModeOnAllowed"])
        self.assertTrue(fan["fanModeCirculateAllowed"])
        self.assertTrue(fan["fanModeFollowScheduleAllowed"])
        self.assertTrue(fan["fanIsRunning"])

        self.assertTrue(device._data.get("hasFan"))
        self.assertFalse(device._data.get("canControlHumidification"))
        self.assertEqual(device.raw_dr_data.get("Phase"), "NotStarted")


class TestDeviceControls(unittest.IsolatedAsyncioTestCase):
    """Tests for async control setters sending PUT requests to Mobile API."""

    async def test_set_system_mode(self):
        device, client = _make_device(mode="Heat")
        await device.set_system_mode("cool")
        client.set_thermostat_changeable_values.assert_awaited_once()
        _, payload = client.set_thermostat_changeable_values.call_args.args
        self.assertEqual(payload["mode"], "Cool")
        self.assertEqual(device.system_mode, "cool")

    async def test_set_fan_mode(self):
        device, client = _make_device(fan_mode="Auto")
        await device.set_fan_mode("follow schedule")
        client.set_fan_changeable_values.assert_awaited_once_with(
            1001, {"mode": "FollowSchedule"}
        )
        self.assertEqual(device.fan_mode, "follow schedule")

    async def test_set_setpoint_heat_sets_temporary_hold_and_deadband(self):
        device, client = _make_device(heat_sp=68.0, cool_sp=76.0, deadband=3.0)
        await device.set_setpoint_heat(75.0)
        _, payload = client.set_thermostat_changeable_values.call_args.args
        self.assertEqual(payload["heatSetpoint"], {"value": 75.0})
        self.assertEqual(payload["coolSetpoint"], {"value": 78.0})
        self.assertEqual(payload["status"], "Temporary")
        self.assertEqual(device.setpoint_heat, 75.0)

    async def test_set_hold_until_time(self):
        device, client = _make_device()
        await device.set_hold_heat(datetime.time(16, 15), temperature=70.0)
        _, payload = client.set_thermostat_changeable_values.call_args.args
        self.assertEqual(payload["status"], "Temporary")
        self.assertEqual(payload["nextTime"], "2000-01-01T16:15:00")
        self.assertEqual(payload["heatSetpoint"], {"value": 70.0})

    async def test_set_humidifier_and_dehumidifier(self):
        device, client = _make_device(
            humidifier={
                "upperLimit": 60,
                "lowerLimit": 15,
                "changeableValues": {"mode": "Off", "setpoint": 35},
            },
            dehumidifier={
                "upperLimit": 70,
                "lowerLimit": 35,
                "changeableValues": {"mode": "Auto", "setpoint": 55},
            },
        )
        await device.set_humidifier_setpoint(43)
        client.set_humidifier_changeable_values.assert_awaited_with(
            1001, {"mode": "Off", "setpoint": 45}
        )
        await device.set_humidifier_auto()
        self.assertEqual(device.humidifier_mode, 1)

        await device.set_dehumidifier_off()
        self.assertEqual(device.dehumidifier_mode, 0)
        await device.set_dehumidifier_setpoint(52)
        self.assertEqual(device.dehumidifier_setpoint, 50)

    async def test_invalid_mode_raises(self):
        device, _ = _make_device()
        with self.assertRaises(SomeComfortError):
            await device.set_system_mode("turbo")
        with self.assertRaises(SomeComfortError):
            await device.set_fan_mode("warp")

    async def test_refresh_non_object_reply_raises_and_keeps_last_good_data(self):
        """Non-dict JSON replies raise UnexpectedResponse without clobbering data."""
        for bad_reply in ([], "ok", 123, True):
            with self.subTest(reply=bad_reply):
                device, client = _make_device()
                client.get_device_data = mock.AsyncMock(return_value=bad_reply)
                with self.assertRaises(UnexpectedResponse):
                    await device.refresh()
                self.assertFalse(device.has_live_data)
                self.assertEqual(device.current_temperature, 68.0)

    async def test_refresh_empty_or_incomplete_dict_keeps_last_good_data(self):
        """Transient {}, None, or missing-thermostat replies keep last good data."""
        for bad_reply in ({}, None, {"deviceID": 1001, "thermostat": {}}):
            with self.subTest(reply=bad_reply):
                device, client = _make_device(
                    humidifier={
                        "upperLimit": 60,
                        "lowerLimit": 15,
                        "changeableValues": {"mode": "Auto", "setpoint": 40},
                    }
                )
                client.get_device_data = mock.AsyncMock(return_value=bad_reply)
                await device.refresh()
                self.assertFalse(device.has_live_data)
                self.assertEqual(device.current_temperature, 68.0)
                self.assertTrue(device.has_humidifier)
                self.assertEqual(device.humidifier_mode, 1)
                self.assertEqual(device.humidifier_setpoint, 40)


if __name__ == "__main__":
    unittest.main()
