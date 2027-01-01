from __future__ import annotations

import copy
import datetime
import logging
import time

from . import _logsafe
from .exceptions import *

FAN_MODES = ["auto", "on", "circulate", "follow schedule"]
SYSTEM_MODES = ["emheat", "heat", "off", "cool", "auto"]
HOLD_TYPES = ["schedule", "temporary", "permanent"]
EQUIPMENT_OUTPUT_STATUS = ["off/fan", "heat", "cool"]
_LOG = logging.getLogger("somecomfort")
HUMIDITY_STEP = 5

_SYSTEM_MODE_FROM_API = {
    "emergencyheat": "emheat",
    "emheat": "emheat",
    "heat": "heat",
    "off": "off",
    "cool": "cool",
    "auto": "auto",
    "autoheat": "auto",
    "autocool": "auto",
}
_SYSTEM_MODE_TO_API = {
    "emheat": "EmergencyHeat",
    "heat": "Heat",
    "off": "Off",
    "cool": "Cool",
    "auto": "Auto",
}

_FAN_MODE_FROM_API = {
    "auto": "auto",
    "on": "on",
    "circulate": "circulate",
    "followschedule": "follow schedule",
    "follow schedule": "follow schedule",
}
_FAN_MODE_TO_API = {
    "auto": "Auto",
    "on": "On",
    "circulate": "Circulate",
    "follow schedule": "FollowSchedule",
}

_EQUIPMENT_STATUS_FROM_API = {
    "off": "off",
    "heating": "heat",
    "heat": "heat",
    "cooling": "cool",
    "cool": "cool",
    0: "off",
    1: "heat",
    2: "cool",
}

_HUMIDITY_MODE_FROM_API = {
    "off": 0,
    "auto": 1,
    "on": 1,
    0: 0,
    1: 1,
}
_HUMIDITY_MODE_TO_API = {
    0: "Off",
    1: "Auto",
}


def _hold_quarter_hours(deadline: datetime.time) -> int:
    if deadline.minute not in (0, 15, 30, 45):
        raise SomeComfortError("Invalid time: must be on a 15-minute boundary")
    return int(((deadline.hour * 60) + deadline.minute) / 15)


def _hold_deadline(quarter_hours: int) -> datetime.time:
    minutes = quarter_hours * 15
    return datetime.time(hour=int(minutes / 60), minute=minutes % 60)


def _parse_next_time(value) -> datetime.time:
    """Parse ISO nextTime (e.g. '2000-01-01T14:00:00') or quarter-hours into time."""
    if isinstance(value, int):
        return _hold_deadline(value)
    if isinstance(value, str) and value:
        try:
            return datetime.datetime.fromisoformat(value).time().replace(second=0, microsecond=0)
        except ValueError:
            pass
    return datetime.time(0, 0)


def _format_next_time(deadline: datetime.time) -> str:
    """Format a 15-minute-aligned time as the TCC Mobile API nextTime string."""
    _hold_quarter_hours(deadline)
    return f"2000-01-01T{deadline.hour:02d}:{deadline.minute:02d}:00"


def _humidity_step(value: int) -> int:
    """Round value to steps of 5."""
    return HUMIDITY_STEP * round(value / HUMIDITY_STEP)


def _get_ci(mapping: dict | None, *keys, default=None):
    """Return the first matching key from a dict (for camelCase/PascalCase fields)."""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping:
            return mapping[key]
    return default


def _parse_humidity_mode(raw) -> int:
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in _HUMIDITY_MODE_FROM_API:
            return _HUMIDITY_MODE_FROM_API[key]
    elif raw in _HUMIDITY_MODE_FROM_API:
        return _HUMIDITY_MODE_FROM_API[raw]
    return int(raw)


class Device(object):
    """Device class for Honeywell Total Connect Comfort (Mobile API)."""

    def __init__(self, client, location):
        self._client = client
        self._location = location
        self._data: dict = {}
        self._last_refresh = 0.0
        self._deviceid = None
        self._macid = None
        self._name = None
        self._alive = None
        self._live_reply = False

    @classmethod
    def from_api_data(cls, client, location, response: dict) -> Device:
        """Create a Device directly from an allData=True device payload (no HTTP call)."""
        self = cls(client, location)
        self._deviceid = _get_ci(response, "deviceID", "DeviceID")
        self._macid = _get_ci(response, "macID", "MacID")
        self._name = _get_ci(response, "name", "Name")
        self.update_from_api(response)
        return self

    @classmethod
    async def from_location_response(cls, client, location, response: dict) -> Device:
        """Extract device from a location response; refresh only if state is absent."""
        self = cls(client, location)
        self._deviceid = _get_ci(response, "deviceID", "DeviceID")
        self._macid = _get_ci(response, "macID", "MacID")
        self._name = _get_ci(response, "name", "Name")
        if isinstance(response.get("thermostat"), dict) and response["thermostat"]:
            self.update_from_api(response)
        else:
            await self.refresh()
        return self

    def update_from_api(self, data: dict | None) -> None:
        """Apply a device payload returned by /locations?allData=True or /devices/{id}."""
        thermostat = data.get("thermostat") if isinstance(data, dict) else None
        live = isinstance(data, dict) and isinstance(thermostat, dict) and len(thermostat) > 0
        if isinstance(data, dict):
            if _get_ci(data, "macID", "MacID") is not None:
                self._macid = _get_ci(data, "macID", "MacID")
            if _get_ci(data, "name", "Name") is not None:
                self._name = _get_ci(data, "name", "Name")
            self._alive = data.get("isAlive")
            self._data = dict(data)
            self._data.setdefault("hasFan", bool(data.get("fan")))
            self._data.setdefault(
                "canControlHumidification",
                bool(
                    _get_ci(data, "humidifier", "Humidifier")
                    or _get_ci(data, "dehumidifier", "Dehumidifier")
                ),
            )
            self._last_refresh = time.time()
        self._live_reply = live

    async def refresh(self) -> None:
        """Refresh this single device via /WebApi/api/devices/{id}?allData=True."""
        self._live_reply = False
        if self._client.next_login > datetime.datetime.now(datetime.timezone.utc):
            raise APIRateLimited(
                f"Rate limit on login: Waiting {self._client.next_login - datetime.datetime.now(datetime.timezone.utc)}"
            )
        data = await self._client.get_device_data(self.deviceid)
        if _LOG.isEnabledFor(logging.DEBUG):
            _LOG.debug("Refresh data %s", _logsafe.loggable(data))
        # Checked before anything is stored, so the last good data is kept.
        if data is not None and not isinstance(data, dict):
            _LOG.error("API reply for device %s is not a JSON object", self.deviceid)
            raise UnexpectedResponse("The thermostat reply is not a JSON object.")
        self.update_from_api(data)

    @property
    def _thermostat(self) -> dict:
        return self._data.get("thermostat") or {}

    @property
    def _changeable(self) -> dict:
        return self._thermostat.get("changeableValues") or {}

    @property
    def _fan(self) -> dict:
        return self._data.get("fan") or {}

    @property
    def _humidifier_block(self) -> dict | None:
        block = _get_ci(self._data, "humidifier", "Humidifier")
        return block if isinstance(block, dict) else None

    @property
    def _dehumidifier_block(self) -> dict | None:
        block = _get_ci(self._data, "dehumidifier", "Dehumidifier")
        return block if isinstance(block, dict) else None

    @property
    def has_live_data(self) -> bool:
        """Whether the last refresh completed with a non-empty thermostat payload."""
        return self._live_reply

    @property
    def deviceid(self):
        """The device identifier."""
        return self._deviceid

    @property
    def mac_address(self) -> str | None:
        """The MAC address of the device."""
        return self._macid

    @property
    def name(self) -> str | None:
        """The user-set name of this device."""
        return self._name

    @property
    def is_alive(self) -> bool:
        """Whether the device is connected."""
        return bool(self._alive)

    @property
    def fan_running(self) -> bool:
        """Whether the fan is currently running."""
        return bool(self._fan.get("fanRunning", False))

    @property
    def fan_mode(self) -> str | None:
        """Returns one of FAN_MODES indicating the current setting."""
        fan = self._fan
        if not fan:
            return None
        raw = (fan.get("changeableValues") or {}).get("mode")
        if raw is None:
            return None
        key = str(raw).strip().lower()
        if key not in _FAN_MODE_FROM_API:
            raise APIError(f"Unknown fan mode {raw}")
        return _FAN_MODE_FROM_API[key]

    async def set_fan_mode(self, mode: str) -> None:
        """Set the fan mode async."""
        if mode not in _FAN_MODE_TO_API:
            raise SomeComfortError(f"Invalid fan mode {mode}")
        api_mode = _FAN_MODE_TO_API[mode]
        allowed = {
            str(m).strip().lower() for m in (self._fan.get("allowedModes") or [])
        }
        if allowed and api_mode.lower() not in allowed and mode not in allowed:
            raise SomeComfortError(f"Device does not support {mode}")
        payload = {"mode": api_mode}
        await self._client.set_fan_changeable_values(self.deviceid, payload)
        self._data.setdefault("fan", {}).setdefault("changeableValues", {})["mode"] = (
            api_mode
        )

    @property
    def system_mode(self) -> str:
        """Returns one of SYSTEM_MODES indicating the current setting."""
        raw = self._changeable.get("mode")
        if raw is None:
            raise APIError("Unknown system mode None")
        key = str(raw).strip().lower()
        if key not in _SYSTEM_MODE_FROM_API:
            raise APIError(f"Unknown system mode {raw}")
        return _SYSTEM_MODE_FROM_API[key]

    def _build_changeable_payload(self, **updates) -> dict:
        """Copy current changeableValues and apply updates for PUT."""
        payload = copy.deepcopy(self._changeable)
        for key, value in updates.items():
            if key in ("heatSetpoint", "coolSetpoint") and not isinstance(value, dict):
                payload[key] = {"value": value}
            else:
                payload[key] = value
        return payload

    async def set_system_mode(self, mode: str) -> None:
        """Async set the system mode."""
        if mode not in _SYSTEM_MODE_TO_API:
            raise SomeComfortError(f"Invalid system mode {mode}")
        api_mode = _SYSTEM_MODE_TO_API[mode]
        allowed = {
            _SYSTEM_MODE_FROM_API.get(str(m).strip().lower(), str(m).strip().lower())
            for m in (self._thermostat.get("allowedModes") or [])
        }
        if allowed and mode not in allowed:
            raise SomeComfortError(f"Device does not support {mode}")
        payload = self._build_changeable_payload(mode=api_mode)
        await self._client.set_thermostat_changeable_values(self.deviceid, payload)
        self._data.setdefault("thermostat", {})["changeableValues"] = payload

    @property
    def setpoint_cool(self) -> float:
        """The target temperature when in cooling mode."""
        sp = self._changeable.get("coolSetpoint")
        return sp["value"] if isinstance(sp, dict) else sp

    async def set_setpoint_cool(self, temp: float) -> None:
        """Async set the target temperature when in cooling mode."""
        lower = self._thermostat["minCoolSetpoint"]
        upper = self._thermostat["maxCoolSetpoint"]
        deadband = self._thermostat.get("deadband", 0) or 0
        heatsp = self.setpoint_heat

        if temp > upper or temp < lower:
            raise SomeComfortError(f"Setpoint outside range {lower}-{upper}")
        updates: dict = {"coolSetpoint": temp}
        if deadband > 0 and heatsp is not None and (heatsp + deadband) >= temp:
            updates["heatSetpoint"] = temp - deadband
        if not self._get_hold("Heat") and not self._get_hold("Cool"):
            updates["status"] = "Temporary"

        payload = self._build_changeable_payload(**updates)
        await self._client.set_thermostat_changeable_values(self.deviceid, payload)
        self._data.setdefault("thermostat", {})["changeableValues"] = payload

    @property
    def setpoint_heat(self) -> float:
        """The target temperature when in heating mode."""
        sp = self._changeable.get("heatSetpoint")
        return sp["value"] if isinstance(sp, dict) else sp

    async def set_setpoint_heat(self, temp: float | None) -> None:
        """Async set the target temperature when in heating mode."""
        lower = self._thermostat["minHeatSetpoint"]
        upper = self._thermostat["maxHeatSetpoint"]
        deadband = self._thermostat.get("deadband", 0) or 0
        coolsp = self.setpoint_cool
        # HA sometimes doesn't send the temp, so set to current
        if temp is None:
            temp = self.setpoint_heat
            _LOG.error("Didn't receive the temp to set. Setting to current temp.")
        if temp > upper or temp < lower:
            raise SomeComfortError(f"Setpoint outside range {lower}-{upper}")
        updates: dict = {"heatSetpoint": temp}
        if deadband > 0 and coolsp is not None and (coolsp - deadband) <= temp:
            updates["coolSetpoint"] = temp + deadband
        if not self._get_hold("Heat") and not self._get_hold("Cool"):
            updates["status"] = "Temporary"

        payload = self._build_changeable_payload(**updates)
        await self._client.set_thermostat_changeable_values(self.deviceid, payload)
        self._data.setdefault("thermostat", {})["changeableValues"] = payload

    def _get_hold(self, _which: str) -> bool | datetime.time:
        raw_status = self._changeable.get("status")
        if raw_status is None:
            raise APIError("Unknown hold mode None")
        status = str(raw_status).strip().lower()
        if status in ("scheduled", "nohold", "followschedule"):
            return False
        if status in ("hold", "permanenthold", "permanent", "vacationhold"):
            return True
        if status in ("temporary", "temporaryhold", "holduntil"):
            return _parse_next_time(self._changeable.get("nextTime"))
        raise APIError(f"Unknown hold mode {raw_status}")

    async def _set_hold(
        self, which: str, hold: bool | datetime.time, temperature: float | None = None
    ) -> None:
        updates: dict = {}
        if hold is True:
            updates["status"] = "Hold"
        elif hold is False:
            updates["status"] = "Scheduled"
        elif isinstance(hold, datetime.time):
            updates["status"] = "Temporary"
            updates["nextTime"] = _format_next_time(hold)
        else:
            raise SomeComfortError("Hold should be True, False, or datetime.time")

        if temperature is not None:
            lower = self._thermostat[f"min{which}Setpoint"]
            upper = self._thermostat[f"max{which}Setpoint"]
            deadband = self._thermostat.get("deadband", 0) or 0
            coolsp = self.setpoint_cool
            heatsp = self.setpoint_heat
            if temperature > upper or temperature < lower:
                raise SomeComfortError(f"Setpoint outside range {lower}-{upper}")
            if (
                which == "Heat"
                and deadband > 0
                and coolsp is not None
                and (coolsp - deadband) <= temperature
            ):
                updates["coolSetpoint"] = temperature + deadband
            if (
                which == "Cool"
                and deadband > 0
                and heatsp is not None
                and (heatsp + deadband) >= temperature
            ):
                updates["heatSetpoint"] = temperature - deadband
            updates[f"{which.lower()}Setpoint"] = temperature

        payload = self._build_changeable_payload(**updates)
        await self._client.set_thermostat_changeable_values(self.deviceid, payload)
        self._data.setdefault("thermostat", {})["changeableValues"] = payload

    @property
    def hold_heat(self) -> bool | datetime.time:
        """Return hold heat mode."""
        return self._get_hold("Heat")

    async def set_hold_heat(self, value, temperature=None) -> None:
        """Async set hold heat mode."""
        await self._set_hold("Heat", value, temperature)

    @property
    def hold_cool(self) -> bool | datetime.time:
        """Return hold cool mode."""
        return self._get_hold("Cool")

    async def set_hold_cool(self, value, temperature=None) -> None:
        """Async set hold cool mode."""
        await self._set_hold("Cool", value, temperature)

    @property
    def current_temperature(self) -> float:
        """The current measured ambient temperature."""
        return self._thermostat["indoorTemperature"]

    @property
    def has_humidifier(self) -> bool:
        """System has humidifier."""
        return self._humidifier_block is not None

    @property
    def humidifier_upper_limit(self) -> int:
        """Humidifier upper limit."""
        return int(_get_ci(self._humidifier_block, "upperLimit", "UpperLimit"))

    @property
    def humidifier_lower_limit(self) -> int:
        """Humidifier lower limit."""
        return int(_get_ci(self._humidifier_block, "lowerLimit", "LowerLimit"))

    @property
    def humidifier_setpoint(self) -> int:
        """Humidifier current setpoint."""
        block = self._humidifier_block
        cv = _get_ci(block, "changeableValues", "ChangeableValues") or block
        return int(_get_ci(cv, "setpoint", "Setpoint"))

    @property
    def humidifier_mode(self) -> int:
        """Humidifier mode: 1 = auto, 0 = off."""
        block = self._humidifier_block
        cv = _get_ci(block, "changeableValues", "ChangeableValues") or block
        return _parse_humidity_mode(_get_ci(cv, "mode", "Mode"))

    @property
    def has_dehumidifier(self) -> bool:
        """System has dehumidifier."""
        return self._dehumidifier_block is not None

    @property
    def dehumidifier_upper_limit(self) -> int:
        """Dehumidifier upper limit."""
        return int(_get_ci(self._dehumidifier_block, "upperLimit", "UpperLimit"))

    @property
    def dehumidifier_lower_limit(self) -> int:
        """Dehumidifier lower limit."""
        return int(_get_ci(self._dehumidifier_block, "lowerLimit", "LowerLimit"))

    @property
    def dehumidifier_setpoint(self) -> int:
        """Dehumidifier current setpoint."""
        block = self._dehumidifier_block
        cv = _get_ci(block, "changeableValues", "ChangeableValues") or block
        return int(_get_ci(cv, "setpoint", "Setpoint"))

    @property
    def dehumidifier_mode(self) -> int:
        """Dehumidifier mode: 1 = auto, 0 = off."""
        block = self._dehumidifier_block
        cv = _get_ci(block, "changeableValues", "ChangeableValues") or block
        return _parse_humidity_mode(_get_ci(cv, "mode", "Mode"))

    @property
    def current_humidity(self) -> float | None:
        """The current measured ambient humidity."""
        if self._thermostat.get("indoorHumidityStatus") == "Measured":
            return self._thermostat.get("indoorHumidity")
        return None

    @property
    def equipment_output_status(self) -> str | None:
        """The current equipment output status.

        Returns ``None`` when the device never reports equipmentOutputStatus
        (the raw value is ``None``) and the fan is not running, so callers can
        distinguish "unknown" from a genuine idle ("off") report.
        """
        raw_status = self._thermostat.get("equipmentOutputStatus")
        key = raw_status.strip().lower() if isinstance(raw_status, str) else raw_status
        mapped = _EQUIPMENT_STATUS_FROM_API.get(key)
        if mapped in ("off", None):
            if self.fan_running:
                return "fan"
            return None if raw_status is None else "off"
        return mapped

    @property
    def outdoor_temperature(self) -> float | None:
        """The current measured outdoor temperature."""
        if self._thermostat.get("outdoorTemperatureAvailable"):
            return self._thermostat.get("outdoorTemperature")
        return None

    @property
    def outdoor_humidity(self) -> float | None:
        """The current measured outdoor humidity."""
        # Honeywell's API spells this "outdootHumidityAvailable" on live payloads.
        if self._thermostat.get("outdootHumidityAvailable") or self._thermostat.get(
            "outdoorHumidityAvailable"
        ):
            return self._thermostat.get("outdoorHumidity")
        return None

    @property
    def temperature_unit(self) -> str:
        """The temperature unit currently in use. Either 'F' or 'C'."""
        units = str(self._thermostat.get("units", ""))
        if units.lower().startswith("f"):
            return "F"
        if units.lower().startswith("c"):
            return "C"
        return units

    def _build_humidity_payload(self, block: dict | None, **updates) -> dict:
        if block is None:
            raise SomeComfortError("Device does not support humidity control")
        cv = _get_ci(block, "changeableValues", "ChangeableValues")
        payload = copy.deepcopy(cv if isinstance(cv, dict) else block)
        payload.update(updates)
        return payload

    def _store_humidity_update(self, key: str, payload: dict) -> None:
        block = self._data.get(key)
        if isinstance(block, dict):
            if isinstance(block.get("changeableValues"), dict):
                block["changeableValues"] = payload
            else:
                block.update(payload)

    async def set_humidifier_setpoint(self, humidity: int) -> None:
        """Set humidifier setpoint."""
        payload = self._build_humidity_payload(
            self._humidifier_block, setpoint=_humidity_step(humidity)
        )
        await self._client.set_humidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("humidifier", payload)

    async def set_humidifier_auto(self) -> None:
        """Set humidifier mode to auto."""
        payload = self._build_humidity_payload(
            self._humidifier_block, mode=_HUMIDITY_MODE_TO_API[1]
        )
        await self._client.set_humidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("humidifier", payload)

    async def set_humidifier_off(self) -> None:
        """Set humidifier mode to off."""
        payload = self._build_humidity_payload(
            self._humidifier_block, mode=_HUMIDITY_MODE_TO_API[0]
        )
        await self._client.set_humidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("humidifier", payload)

    async def set_dehumidifier_setpoint(self, humidity: int) -> None:
        """Set dehumidifier setpoint."""
        payload = self._build_humidity_payload(
            self._dehumidifier_block, setpoint=_humidity_step(humidity)
        )
        await self._client.set_dehumidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("dehumidifier", payload)

    async def set_dehumidifier_auto(self) -> None:
        """Set dehumidifier mode to auto."""
        payload = self._build_humidity_payload(
            self._dehumidifier_block, mode=_HUMIDITY_MODE_TO_API[1]
        )
        await self._client.set_dehumidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("dehumidifier", payload)

    async def set_dehumidifier_off(self) -> None:
        """Set dehumidifier mode to off."""
        payload = self._build_humidity_payload(
            self._dehumidifier_block, mode=_HUMIDITY_MODE_TO_API[0]
        )
        await self._client.set_dehumidifier_changeable_values(self.deviceid, payload)
        self._store_humidity_update("dehumidifier", payload)

    def _hold_status_code(self) -> int:
        raw_status = self._changeable.get("status")
        status = str(raw_status).strip().lower() if raw_status is not None else ""
        if status in ("temporary", "temporaryhold", "holduntil"):
            return 1
        if status in ("hold", "permanenthold", "permanent", "vacationhold"):
            return 2
        return 0

    def _next_period_quarter_hours(self) -> int:
        next_time = _parse_next_time(self._changeable.get("nextTime"))
        return ((next_time.hour * 60) + next_time.minute) // 15

    @property
    def raw_ui_data(self) -> dict:
        """The raw thermostat structure with legacy uiData compatibility keys."""
        thermostat = self._thermostat
        data = copy.deepcopy(thermostat)
        allowed = {
            _SYSTEM_MODE_FROM_API.get(str(m).strip().lower(), str(m).strip().lower())
            for m in (thermostat.get("allowedModes") or [])
        }
        status_code = self._hold_status_code()
        next_period = self._next_period_quarter_hours()
        data.update(
            {
                "SwitchOffAllowed": "off" in allowed,
                "SwitchAutoAllowed": "auto" in allowed,
                "SwitchCoolAllowed": "cool" in allowed,
                "SwitchHeatAllowed": "heat" in allowed,
                "SwitchEmergencyHeatAllowed": "emheat" in allowed,
                "CoolLowerSetptLimit": thermostat.get("minCoolSetpoint"),
                "CoolUpperSetptLimit": thermostat.get("maxCoolSetpoint"),
                "HeatLowerSetptLimit": thermostat.get("minHeatSetpoint"),
                "HeatUpperSetptLimit": thermostat.get("maxHeatSetpoint"),
                "StatusHeat": status_code,
                "StatusCool": status_code,
                "HeatNextPeriod": next_period,
                "CoolNextPeriod": next_period,
                "Deadband": thermostat.get("deadband", 0.0),
                "DispTemperature": thermostat.get("indoorTemperature"),
                "HeatSetpoint": self.setpoint_heat,
                "CoolSetpoint": self.setpoint_cool,
                "DisplayUnits": self.temperature_unit,
            }
        )
        return data

    @property
    def raw_fan_data(self) -> dict:
        """The raw fan structure with legacy fanData compatibility keys."""
        fan = self._fan
        data = copy.deepcopy(fan)
        allowed = {
            _FAN_MODE_FROM_API.get(str(m).strip().lower(), str(m).strip().lower())
            for m in (fan.get("allowedModes") or [])
        }
        data.update(
            {
                "fanModeOnAllowed": "on" in allowed,
                "fanModeAutoAllowed": "auto" in allowed,
                "fanModeCirculateAllowed": "circulate" in allowed,
                "fanModeFollowScheduleAllowed": "follow schedule" in allowed,
                "fanIsRunning": self.fan_running,
            }
        )
        return data

    @property
    def raw_dr_data(self) -> dict:
        """The active demand-response event as a dict with legacy ``Phase`` key."""
        events = self._data.get("drEvents")
        if isinstance(events, dict):
            data = copy.deepcopy(events)
            if "Phase" not in data and "phase" in data:
                data["Phase"] = data["phase"]
            return data
        if isinstance(events, list) and events and isinstance(events[0], dict):
            data = copy.deepcopy(events[0])
            if "Phase" not in data and "phase" in data:
                data["Phase"] = data["phase"]
            return data
        return {}

    @property
    def raw_data(self) -> dict:
        """The raw device structure from the API (read-only copy)."""
        return copy.deepcopy(self._data)

    def __repr__(self) -> str:
        return f"Device<{self.deviceid}:{self.name}>"
