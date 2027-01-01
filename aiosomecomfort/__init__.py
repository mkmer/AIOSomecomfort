from __future__ import annotations
import asyncio
import copy
import datetime
import functools
import logging
import urllib.parse as urllib
import aiohttp
from yarl import URL
from . import _logsafe
from .location import DEFAULT_DISCOVER_CONCURRENCY, Location
from .exceptions import *


_LOG = logging.getLogger("somecomfort")

AUTH_COOKIE = ".ASPXAUTH_TRUEHOME"
DOMAIN = "mytotalconnectcomfort.com"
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


def normalize_location_list(raw) -> tuple[list[dict], bool]:
    """Reduce location entries to the fields discovery needs.

    Returns the entries and whether the input was complete: False if any
    location or device was dropped.  A location keeps only ``LocationID`` and
    ``Devices``; a device only ``DeviceID``, ``MacID`` and ``Name``.  IDs must
    be positive integers or strings of digits (``_valid_id``).  For duplicate
    IDs the last entry wins, keeping the first one's position, as
    ``locations_by_id`` and ``devices_by_id`` do.  The result is a new list
    of plain JSON types.
    """
    if not isinstance(raw, list):
        return [], False
    complete = True
    locations: dict = {}
    for entry in raw:
        if (
            not isinstance(entry, dict)
            or not _valid_id(entry.get("LocationID"))
            or not isinstance(entry.get("Devices"), list)
        ):
            complete = False
            continue
        devices: dict = {}
        for device in entry["Devices"]:
            if not isinstance(device, dict) or not _valid_id(device.get("DeviceID")):
                complete = False
                continue
            kept = {"DeviceID": device["DeviceID"]}
            for key in ("MacID", "Name"):
                if isinstance(device.get(key), str):
                    kept[key] = device[key]
            devices[device["DeviceID"]] = kept
        locations[entry["LocationID"]] = {
            "LocationID": entry["LocationID"],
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
    """AIOSomeComfort API Class."""

    def __init__(
        self,
        username: str | None,
        password: str | None,
        timeout=30,
        session: aiohttp.ClientSession = None,
    ) -> None:
        self._username = username  # = username
        self._password = password  # password
        self._session = session
        self._timeout = timeout
        self._headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "*/*",
            "Connection": "keep-alive",
            "Accept-Encoding": "gzip, deflate",
        }
        self._locations = {}
        self._location_list = None
        self._baseurl = f"https://{DOMAIN}"
        self._null_cookie_count = 0
        self._next_login = datetime.datetime.now(datetime.timezone.utc)
        self._counter = 1700000000000  # sequnce for polling

    @property
    def next_login(self) -> datetime:
        """Return next allowed login time for rate limit."""
        return self._next_login

    def _set_null_count(self) -> None:
        """Set null cookie count and retry timout."""

        self._null_cookie_count += 1
        if self._null_cookie_count >= MAX_LOGIN_ATTEMPTS:
            self._next_login = (
                datetime.datetime.now(datetime.timezone.utc) + MIN_LOGIN_TIME
            )

    def _update_auth_cookie(self, resp: aiohttp.ClientResponse) -> None:
        """Clear the malformed expiry on the auth cookie and store it correctly.

        The API sends a .ASPXAUTH_TRUEHOME cookie with a broken 'expires'
        value that aiohttp cannot parse.  We clear the expiry field before
        handing the cookie to the jar.  We use ``resp.url`` (a fully-formed
        yarl.URL with scheme and host) as the scoping URL so the jar stores
        the cookie against the correct origin.  Previously the code passed
        ``URL(resp.host)`` which produced a relative/path URL (no scheme,
        host=None) because yarl treats a bare hostname string as a path
        component, causing the cookie to be stored under the wrong scope.
        """
        cookies = resp.cookies
        summary = _logsafe.cookies(resp, AUTH_COOKIE)
        if summary is not None:
            _LOG.debug("Cookies in response: %s", summary)
        if AUTH_COOKIE in cookies:
            cookies[AUTH_COOKIE]["expires"] = ""
            self._session.cookie_jar.update_cookies(
                cookies=cookies, response_url=resp.url
            )

    @_convert_errors
    async def login(self) -> None:
        """Login to Honeywell API."""
        url = URL(f"{self._baseurl}/portal")
        # Credentials are sent in the POST body (application/x-www-form-urlencoded)
        # so they never appear in the URL, access logs, proxy logs, or TraceConfig
        # hooks.  urllib.urlencode is used directly so that special characters such
        # as "@" in the username are encoded as "%40" — the encoding the API
        # requires.  aiohttp's built-in params= keyword does not produce that
        # encoding, which is why we build the body string ourselves.
        body_params = {
            "timeOffset": "480",
            "UserName": self._username,
            "Password": self._password,
            "RememberMe": "false",
        }
        self._headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urllib.urlencode(body_params)

        if self._next_login > datetime.datetime.now(datetime.timezone.utc):
            raise APIRateLimited(f"Rate limit on login: Waiting {MIN_LOGIN_TIME}")

        resp = await self._session.post(
            url, data=body, timeout=self._timeout, headers=self._headers
        )
        _LOG.debug("Login Response %s", await resp.text())
        # The TRUEHOME cookie is malformed in some way - need to clear the expiration to make it work with AIOhttp
        self._update_auth_cookie(resp)

        if resp.status == 401:
            # This never seems to happen currently, but
            # I'll leave it here in case they start doing the
            # right thing.
            _LOG.error("Login as %s failed", self._username)
            self._set_null_count()

            raise AuthError(f"Login as %s failed {self._username}")

        elif resp.status != 200:
            _LOG.error("Connection error %s", resp.status)
            raise ConnectionError(f"Connection error {resp.status}")

        self._headers["Content-Type"] = "application/json"
        resp2: aiohttp.ClientResponse = await self._session.get(
            f"{self._baseurl}/portal", timeout=self._timeout, headers=self._headers
        )  # this should redirect if we're logged in

        # if we get null cookies for this, the login has failed.
        if AUTH_COOKIE in resp2.cookies and resp2.cookies[AUTH_COOKIE].value == "":
            _LOG.error("Login null cookie - site may be down")
            self._set_null_count()

            raise NullCookieError(f"Null cookie connection error {resp2.status}")

        if resp2.status == 401:
            _LOG.error(
                "Login as %s failed - Unauthorized %s",
                self._username,
                resp2.status,
            )

            self._set_null_count()

            raise AuthError(
                f"Login as %s failed - Unauthorized {self._username}, {resp2.status}"
            )

        if resp2.status != 200:
            _LOG.error("Connection error %s", resp2.status)
            raise ConnectionError(f"Connection error {resp2.status}")

    @_convert_errors
    async def logoff(self) -> None:
        """Login to Honeywell API."""
        url = f"{self._baseurl}/portal/Account/LogOff"
        resp = await self._session.post(
            url, timeout=self._timeout, headers=self._headers
        )
        _LOG.debug("LogOff Response %s", await resp.text())

    async def _request_json(self, method: str, *args, **kwargs) -> str | None:
        if "timeout" not in kwargs:
            kwargs["timeout"] = self._timeout
        kwargs["headers"] = self._headers
        resp: aiohttp.ClientResponse = await getattr(self._session, method)(
            *args, **kwargs
        )

        # Check again for the deformed cookie
        # API sends a null cookie if really want it to expire
        self._update_auth_cookie(resp)

        req = _logsafe.safe_path(args[0])
        summary = _logsafe.describe(method, req, resp)
        _LOG.debug(
            "request json response %s with payload %s", summary, await resp.text()
        )
        if resp.status == 200 and (
            resp.content_type in ["application/json", "application/octet-stream"]
        ):
            self._null_cookie_count = 0
            if resp.content_type == "application/json":
                return await resp.json()
            return resp

        if resp.status == 401:
            _LOG.error("401 Error at update (Key expired?).")
            raise UnauthorizedError("401 Error at update (Key Expired?).")

        if resp.status == 403:
            _LOG.error("403 Error at update (Key expired?).")
            raise UnauthorizedError("403 Error at update (Key Expired?).")

        if resp.status in [500, 502, 503] or len(resp.history) > 0:
            _LOG.error(
                "Service Unavailable %s, %s.", resp.status, _logsafe.redirects(resp)
            )
            raise ConnectionError(f"Service Unavailable {resp.status}.")

        # Some other non 200 status or 200 but not json.
        _LOG.info("API returned %s from %s request", resp.status, req)
        _LOG.debug(
            "request json response %s with payload %s", summary, await resp.text()
        )
        raise UnexpectedResponse(f"API returned {resp.status}, {req}")

    async def _get_json(self, *args, **kwargs) -> str | None:
        return await self._request_json("get", *args, **kwargs)

    async def _post_json(self, *args, **kwargs) -> str | None:
        return await self._request_json("post", *args, **kwargs)

    async def _get_locations(self) -> list:
        json_responses, _ = await self._fetch_location_pages()
        if len(json_responses) > 0:
            return json_responses
        return None

    async def _fetch_location_pages(self, strict: bool = False) -> tuple[list, bool]:
        """Fetch the location pages; return the entries and whether all pages were used.

        Lenient (discovery): a page that isn't a JSON list is used as today
        (skipped, or extended as given) and marks the result incomplete.
        Strict (``get_location_list``): such a page raises
        ``UnexpectedResponse``.  Status handling is the same in both.  The
        list is complete only if the last page fetched was empty: four full
        pages may not be all of them.
        """
        json_responses: list = []
        complete = True
        url = f"{self._baseurl}/portal/Location/GetLocationListData/"
        ended = False  # whether the last page fetched was an empty list
        for page in range(1, 5):  # pages 1 - 4
            ended = False
            params = {"page": page, "filter": ""}
            resp = await self._session.post(
                url, params=params, timeout=self._timeout, headers=self._headers
            )
            self._update_auth_cookie(resp)

            if resp.status == 401:
                _LOG.error("401 Error fetching locations (session expired?).")
                raise UnauthorizedError(
                    "401 Error fetching locations (session expired?)."
                )

            if resp.status == 403:
                _LOG.error("403 Error fetching locations (access denied).")
                raise UnauthorizedError("403 Error fetching locations (access denied).")

            if resp.status in [500, 502, 503] or len(resp.history) > 0:
                _LOG.error(
                    "Service unavailable fetching locations %s, %s.",
                    resp.status,
                    _logsafe.redirects(resp),
                )
                raise ConnectionError(
                    f"Service unavailable fetching locations {resp.status}."
                )

            if resp.status != 200:
                _LOG.error("Unexpected status fetching locations: %s.", resp.status)
                raise UnexpectedResponse(
                    f"Unexpected status fetching locations: {resp.status}."
                )

            if resp.content_type != "application/json":
                resp.release()  # the body is never read
                if strict:
                    raise UnexpectedResponse(
                        f"Location page {page} is {_logsafe._content_type(resp)}, not JSON."
                    )
                complete = False
                continue

            try:
                page_locations = await resp.json()
            except ValueError as ex:
                if strict:
                    raise UnexpectedResponse(
                        f"Location page {page} is not valid JSON."
                    ) from ex
                raise
            if not isinstance(page_locations, list):
                if strict:
                    raise UnexpectedResponse(f"Location page {page} is not a list.")
                complete = False
            # Pages are contiguous: the first empty page is the last one.
            # Only an empty list ends paging; a malformed page does not.
            if page_locations == []:
                ended = True
                break
            json_responses.extend(page_locations)

        if not ended:
            if strict:
                raise IncompleteLocationList("The location list may go past page 4.")
            complete = False
        return json_responses, complete

    @_convert_errors
    async def get_location_list(self) -> list[dict]:
        """Fetch the account's locations and devices, without building devices.

        Returns the same normalized entries as ``location_list``.  Strict: a
        page that isn't a JSON list raises ``UnexpectedResponse`` instead of
        being skipped, so an incomplete answer is never mistaken for the
        account's inventory.  A malformed record, or a list that may go past
        the last page, raises ``IncompleteLocationList`` (a subclass): asking
        again won't fix those.
        """
        raw, _ = await self._fetch_location_pages(strict=True)
        entries, complete = normalize_location_list(raw)
        if not complete:
            raise IncompleteLocationList("The location list has a malformed record.")
        return entries

    async def get_data(self, thermostat_id: str) -> str:
        """Get device total data structure."""
        url = f"{self._baseurl}/portal/Device/Menu/GetData?deviceID={thermostat_id}"
        return await self._post_json(url)

    async def get_thermostat_data(self, thermostat_id: str) -> str:
        """Get thermostat data from API"""
        url = f"{self._baseurl}/portal/Device/CheckDataSession/{thermostat_id}?_={self._counter}"
        self._counter += 1
        return await self._get_json(url)

    async def get_humidifier_data(self, thermostat_id: str) -> str:
        """Get thermostat data from API"""
        url = f"{self._baseurl}/portal/Device/Menu/GetHumData/{thermostat_id}"
        return await self._post_json(url)

    async def get_dehumidifier_data(self, thermostat_id: str) -> str:
        """Get thermostat data from API"""
        url = f"{self._baseurl}/portal/Device/Menu/GetDehumData/{thermostat_id}"
        return await self._post_json(url)

    async def set_thermostat_settings(
        self, thermostat_id: str, settings: dict[str, str]
    ) -> None:
        """Set thermostat settings from a dict."""
        data = {
            "DeviceID": thermostat_id,
            "SystemSwitch": None,
            "HeatSetpoint": None,
            "CoolSetpoint": None,
            "HeatNextPeriod": None,
            "CoolNextPeriod": None,
            "StatusHeat": None,
            "StatusCool": None,
            "FanMode": None,
        }

        data.update(settings)
        _LOG.debug("Sending Data: %s", data)
        url = f"{self._baseurl}/portal/Device/SubmitControlScreenChanges"
        result = await self._post_json(url, json=data)
        _LOG.debug("Received setting response %s", _logsafe.loggable(result))
        if result is None or result.get("success") != 1:
            raise APIError("API rejected thermostat settings")

    @_convert_errors
    async def discover(
        self,
        location_list: list | None = None,
        *,
        replace: bool = False,
        max_concurrency: int = DEFAULT_DISCOVER_CONCURRENCY,
    ) -> None:
        """Discover devices on the account.

        With ``location_list`` (entries saved from ``location_list``), build
        the locations from it instead of fetching them: no location request
        is made, and each device still makes its first refresh.  With
        ``replace``, the result replaces locations from earlier calls once the
        call succeeds, as a new client's discovery would; ``location_list``
        says whether it was complete.  Without it, found locations are added
        to the current ones, as before.  Device refreshes run concurrently up
        to ``max_concurrency`` at a time.  Concurrent calls on one client are
        not coordinated: each adds or replaces what it found when it ends.
        """
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        replacement = {}
        if location_list is None:
            raw_locations, complete = await self._fetch_location_pages()
        else:
            raw_locations, complete = normalize_location_list(location_list)
        semaphore = asyncio.Semaphore(max_concurrency)

        async def _build_location(raw_location):
            try:
                return await Location.from_api_response(
                    self, raw_location, semaphore=semaphore
                )
            except KeyError as ex:
                _LOG.exception(
                    "Failed to process location `%s`: missing %s element",
                    raw_location.get("LocationID", "unknown"),
                    ex.args[0],
                )
                return None

        results = await asyncio.gather(
            *(_build_location(raw_location) for raw_location in raw_locations)
        )
        built = []
        for raw_location, location in zip(raw_locations, results):
            if location is None:
                complete = False
                continue
            # Without replace, add to whatever is current, as before.
            target = replacement if replace else self._locations
            target[location.locationid] = location
            built.append(raw_location)
        if replace:
            self._locations = replacement
        entries, built_complete = normalize_location_list(built)
        self._location_list = entries if complete and built_complete else None

    @property
    def location_list(self) -> list[dict] | None:
        """The locations the last successful ``discover()`` built, for saving.

        Normalized entries (see ``normalize_location_list``), as a new copy on
        every read.  None before a successful discovery, and None when that
        discovery skipped a page or a record: an incomplete list is never
        offered for saving.  It is not cleared by a failed discovery.
        """
        return copy.deepcopy(self._location_list)

    @property
    def locations_by_id(self) -> dict:
        """A dict of all locations indexed by id"""
        return self._locations

    @property
    def default_device(self) -> str | None:
        """This is the first device found.

        It is only useful if the account has only one device and location
        in your account (which is pretty common). It is None if there
        are no devices in the account.
        """
        for location in self.locations_by_id.values():
            for device in location.devices_by_id.values():
                return device
        return None

    def get_device(self, device_id: str) -> str | None:
        """Find a device by id.

        :returns: None if not found.
        """
        for location in self.locations_by_id.values():
            for ident, device in location.devices_by_id.items():
                if ident == device_id:
                    return device
