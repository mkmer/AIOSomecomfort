from __future__ import annotations

import copy
import datetime
import functools
import logging

import aiohttp

from . import _logsafe
from .exceptions import *
from .location import Location

_LOG = logging.getLogger("somecomfort")

DOMAIN = "mytotalconnectcomfort.com"
APPLICATION_ID = "a0c7a795-ff44-4bcd-9a99-420fac57ff04"
MIN_LOGIN_TIME = datetime.timedelta(minutes=10)
MAX_LOGIN_ATTEMPTS = 3
MAX_ID_DIGITS = 20


def _valid_id(value) -> bool:
    """Whether value is a location or device ID that is safe to put in a URL."""
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return 0 < value < 10**MAX_ID_DIGITS
    if isinstance(value, str):
        return (
            0 < len(value) <= MAX_ID_DIGITS
            and value.isascii()
            and value.isdigit()
            and int(value) > 0
        )
    return False


def _pick(entry: dict, *keys):
    for key in keys:
        if key in entry:
            return entry[key]
    return None


def normalize_location_list(raw) -> tuple[list[dict], bool]:
    """Reduce location entries to the fields discovery needs.

    Accepts both Mobile API camelCase (``locationID``, ``devices``, ``deviceID``,
    ``macID``, ``name``) and legacy PascalCase (``LocationID``, ``Devices``,
    ``DeviceID``, ``MacID``, ``Name``) entries.

    Returns the entries and whether the input was complete: False if any
    location or device was dropped.
    """
    if not isinstance(raw, list):
        return [], False
    complete = True
    locations: dict = {}
    for entry in raw:
        if not isinstance(entry, dict):
            complete = False
            continue
        loc_id = _pick(entry, "locationID", "LocationID")
        raw_devices = _pick(entry, "devices", "Devices")
        if not _valid_id(loc_id) or not isinstance(raw_devices, list):
            complete = False
            continue
        devices: dict = {}
        for device in raw_devices:
            if not isinstance(device, dict):
                complete = False
                continue
            dev_id = _pick(device, "deviceID", "DeviceID")
            if not _valid_id(dev_id):
                complete = False
                continue
            kept = {"DeviceID": dev_id}
            mac = _pick(device, "macID", "MacID")
            if isinstance(mac, str):
                kept["MacID"] = mac
            name = _pick(device, "name", "Name")
            if isinstance(name, str):
                kept["Name"] = name
            devices[dev_id] = kept
        locations[loc_id] = {
            "LocationID": loc_id,
            "Devices": list(devices.values()),
        }
    return list(locations.values()), complete


def canonical_location_list(entries: list[dict]) -> list[dict]:
    """Sort normalized entries so that equal inventories compare equal."""

    def key(value):
        return (type(value).__name__, str(value))

    return sorted(
        (
            {
                **location,
                "Devices": sorted(
                    location["Devices"], key=lambda device: key(device["DeviceID"])
                ),
            }
            for location in entries
        ),
        key=lambda location: key(location["LocationID"]),
    )


def _convert_errors(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except aiohttp.ClientError as ex:
            _LOG.error("Connection Timeout")
            raise ConnectionError("Connection Timeout") from ex

    return wrapper


class AIOSomeComfort(object):
    """AIOSomeComfort API Class backed by the TCC Mobile WebApi."""

    def __init__(
        self,
        username: str | None,
        password: str | None,
        timeout=30,
        session: aiohttp.ClientSession = None,
        application_id: str = APPLICATION_ID,
    ) -> None:
        self._username = username
        self._password = password
        self._session = session
        self._timeout = timeout
        self._application_id = application_id
        self._session_id: str | None = None
        self._user_id: int | None = None
        self._headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "applicationId": application_id,
        }
        self._locations: dict = {}
        self._location_list: list[dict] | None = None
        self._baseurl = f"https://{DOMAIN}/WebApi/api"
        self._null_cookie_count = 0
        self._next_login = datetime.datetime.now(datetime.timezone.utc)

    @property
    def next_login(self) -> datetime.datetime:
        """Return next allowed login time for rate limit."""
        return self._next_login

    def _set_null_count(self) -> None:
        """Increment failed-login count and apply cooldown after MAX_LOGIN_ATTEMPTS."""
        self._null_cookie_count += 1
        if self._null_cookie_count >= MAX_LOGIN_ATTEMPTS:
            self._next_login = (
                datetime.datetime.now(datetime.timezone.utc) + MIN_LOGIN_TIME
            )

    @_convert_errors
    async def login(self) -> None:
        """Login to Honeywell TCC Mobile WebApi."""
        if self._next_login > datetime.datetime.now(datetime.timezone.utc):
            raise APIRateLimited(f"Rate limit on login: Waiting {MIN_LOGIN_TIME}")

        url = f"{self._baseurl}/Session"
        payload = {
            "Username": self._username,
            "Password": self._password,
            "ApplicationId": self._application_id,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "applicationId": self._application_id,
        }
        resp: aiohttp.ClientResponse = await self._session.post(
            url, json=payload, timeout=self._timeout, headers=headers
        )
        req = _logsafe.safe_path(url)
        if _LOG.isEnabledFor(logging.DEBUG):
            _LOG.debug("Login response %s", _logsafe.describe("post", req, resp))

        if resp.status in (401, 403):
            resp.release()
            _LOG.error("Login failed (%s)", resp.status)
            self._set_null_count()
            raise AuthError(f"Login failed ({resp.status})")

        if resp.status == 429:
            resp.release()
            _LOG.error("Login rate limited (429)")
            self._set_null_count()
            raise APIRateLimited("Rate limit on login (429)")

        if resp.status != 200:
            resp.release()
            _LOG.error("Connection error %s", resp.status)
            raise ConnectionError(f"Connection error {resp.status}")

        if resp.content_type != "application/json":
            resp.release()
            raise UnexpectedResponse(f"Login returned non-JSON ({resp.content_type})")

        data = await resp.json()
        session_id = data.get("sessionId") if isinstance(data, dict) else None
        user_info = data.get("userInfo") if isinstance(data, dict) else None
        user_id = user_info.get("userID") if isinstance(user_info, dict) else None

        if not session_id or not user_id:
            _LOG.error("Login response missing sessionId or userID")
            self._set_null_count()
            raise AuthError("Login response missing sessionId or userID")

        self._session_id = session_id
        self._user_id = user_id
        self._headers["sessionId"] = session_id
        self._null_cookie_count = 0

    @_convert_errors
    async def logoff(self) -> None:
        """Log off from Honeywell TCC Mobile WebApi."""
        if not self._session_id:
            return
        url = f"{self._baseurl}/Session"
        resp: aiohttp.ClientResponse = await self._session.delete(
            url, timeout=self._timeout, headers=self._headers
        )
        if _LOG.isEnabledFor(logging.DEBUG):
            _LOG.debug(
                "LogOff response %s",
                _logsafe.describe("delete", _logsafe.safe_path(url), resp),
            )
        resp.release()
        self._session_id = None
        self._user_id = None
        self._headers.pop("sessionId", None)

    async def _request_json(self, method: str, url: str, **kwargs):
        if "timeout" not in kwargs:
            kwargs["timeout"] = self._timeout
        kwargs["headers"] = self._headers
        resp: aiohttp.ClientResponse = await getattr(self._session, method)(
            url, **kwargs
        )
        req = _logsafe.safe_path(url)
        if _LOG.isEnabledFor(logging.DEBUG):
            _LOG.debug(
                "request json response %s",
                _logsafe.describe(method, req, resp),
            )

        if resp.status in (200, 201, 204):
            self._null_cookie_count = 0
            if resp.status == 204:
                resp.release()
                return None
            if resp.content_type == "application/json":
                return await resp.json()
            if resp.content_type == "application/octet-stream":
                return resp
            resp.release()
            return None

        if resp.status in (401, 403):
            resp.release()
            _LOG.error("%s Error at %s (session expired?).", resp.status, req)
            raise UnauthorizedError(f"{resp.status} Error at update (session expired?).")

        if resp.status == 429:
            resp.release()
            _LOG.error("429 Rate limited at %s.", req)
            raise APIRateLimited(f"Rate limited at {req}.")

        if resp.status in (500, 502, 503) or len(resp.history) > 0:
            resp.release()
            _LOG.error(
                "Service Unavailable %s, %s.", resp.status, _logsafe.redirects(resp)
            )
            raise ConnectionError(f"Service Unavailable {resp.status}.")

        resp.release()
        _LOG.info("API returned %s from %s request", resp.status, req)
        raise UnexpectedResponse(f"API returned {resp.status}, {req}")

    async def _get_json(self, url: str, **kwargs):
        return await self._request_json("get", url, **kwargs)

    async def _put_json(self, url: str, **kwargs):
        return await self._request_json("put", url, **kwargs)

    async def _fetch_locations(self) -> list[dict]:
        """Fetch all locations and full device states in a single request."""
        if self._user_id is None:
            raise UnauthorizedError("Not logged in (missing userID).")
        url = f"{self._baseurl}/locations"
        params = {"userId": self._user_id, "allData": "True"}
        result = await self._get_json(url, params=params)
        if not isinstance(result, list):
            raise UnexpectedResponse("Locations response is not a list.")
        return result

    @_convert_errors
    async def get_location_list(self) -> list[dict]:
        """Fetch the account's locations and devices, without building devices."""
        raw = await self._fetch_locations()
        entries, complete = normalize_location_list(raw)
        if not complete:
            raise IncompleteLocationList("The location list has a malformed record.")
        return entries

    @_convert_errors
    async def get_device_data(self, device_id) -> dict:
        """Fetch a single device's full payload."""
        url = f"{self._baseurl}/devices/{device_id}"
        return await self._get_json(url, params={"allData": "True"})

    @_convert_errors
    async def set_thermostat_changeable_values(self, device_id, payload: dict) -> None:
        """Update thermostat changeableValues (mode, setpoints, hold)."""
        url = f"{self._baseurl}/devices/{device_id}/thermostat/changeableValues"
        await self._put_json(url, json=payload)

    @_convert_errors
    async def set_fan_changeable_values(self, device_id, payload: dict) -> None:
        """Update fan changeableValues."""
        url = f"{self._baseurl}/devices/{device_id}/fan/changeableValues"
        await self._put_json(url, json=payload)

    @_convert_errors
    async def get_humidifier_data(self, device_id) -> dict | None:
        """Fetch humidifier state for a device (None if not supported / 404)."""
        url = f"{self._baseurl}/devices/{device_id}/humidifier"
        try:
            return await self._get_json(url)
        except UnexpectedResponse:
            return None

    @_convert_errors
    async def set_humidifier_changeable_values(self, device_id, payload: dict) -> None:
        """Update humidifier changeableValues."""
        url = f"{self._baseurl}/devices/{device_id}/humidifier/changeableValues"
        await self._put_json(url, json=payload)

    @_convert_errors
    async def get_dehumidifier_data(self, device_id) -> dict | None:
        """Fetch dehumidifier state for a device (None if not supported / 404)."""
        url = f"{self._baseurl}/devices/{device_id}/dehumidifier"
        try:
            return await self._get_json(url)
        except UnexpectedResponse:
            return None

    @_convert_errors
    async def set_dehumidifier_changeable_values(
        self, device_id, payload: dict
    ) -> None:
        """Update dehumidifier changeableValues."""
        url = f"{self._baseurl}/devices/{device_id}/dehumidifier/changeableValues"
        await self._put_json(url, json=payload)

    @_convert_errors
    async def refresh(self) -> None:
        """Batch-refresh all discovered devices in a single /locations?allData=True call."""
        if self._next_login > datetime.datetime.now(datetime.timezone.utc):
            raise APIRateLimited(
                f"Rate limit on login: Waiting {self._next_login - datetime.datetime.now(datetime.timezone.utc)}"
            )
        raw_locations = await self._fetch_locations()
        by_device_id: dict = {}
        for raw_location in raw_locations:
            if not isinstance(raw_location, dict):
                continue
            for raw_device in raw_location.get("devices") or []:
                if isinstance(raw_device, dict) and "deviceID" in raw_device:
                    by_device_id[raw_device["deviceID"]] = raw_device

        for location in self._locations.values():
            for dev_id, device in location.devices_by_id.items():
                if dev_id in by_device_id:
                    device.update_from_api(by_device_id[dev_id])
                else:
                    device._live_reply = False

    @_convert_errors
    async def discover(
        self, location_list: list | None = None, *, replace: bool = False
    ) -> None:
        """Discover all locations and devices in a single /locations?allData=True call.

        When ``location_list`` is passed, builds locations from it and performs a
        single batch refresh if logged in (otherwise refreshes each device).
        """
        replacement: dict = {}
        if location_list is None:
            raw_locations = await self._fetch_locations()
            complete = True
        else:
            raw_locations, complete = normalize_location_list(location_list)
        built = []
        for raw_location in raw_locations:
            try:
                location = await Location.from_api_response(self, raw_location)
            except KeyError as ex:
                _LOG.exception(
                    "Failed to process location `%s`: missing %s element",
                    _pick(raw_location, "locationID", "LocationID") or "unknown",
                    ex.args[0],
                )
                complete = False
            else:
                target = replacement if replace else self._locations
                target[location.locationid] = location
                built.append(raw_location)
        if replace:
            self._locations = replacement
        entries, built_complete = normalize_location_list(built)
        self._location_list = entries if complete and built_complete else None

    @property
    def location_list(self) -> list[dict] | None:
        """The locations the last successful ``discover()`` built, for saving."""
        return copy.deepcopy(self._location_list)

    @property
    def locations_by_id(self) -> dict:
        """A dict of all locations indexed by id."""
        return self._locations

    @property
    def default_device(self):
        """Return the first device found, or None if none exist."""
        for location in self.locations_by_id.values():
            for device in location.devices_by_id.values():
                return device
        return None

    def get_device(self, device_id):
        """Find a device by id, or return None."""
        for location in self.locations_by_id.values():
            for ident, device in location.devices_by_id.items():
                if ident == device_id:
                    return device
        return None
