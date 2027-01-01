from __future__ import annotations

from .device import Device


class Location(object):
    """Location class for Honeywell Total Connect Comfort (Mobile API)."""

    def __init__(self, client):
        self._client = client
        self._devices = {}
        self._locationid = "unknown"
        self._name = None

    @classmethod
    async def from_api_response(cls, client, api_response: dict) -> Location:
        """Process a location object from /WebApi/api/locations?allData=True."""
        self = cls(client)
        if "locationID" in api_response:
            self._locationid = api_response["locationID"]
        else:
            self._locationid = api_response["LocationID"]
        self._name = api_response.get("name") or api_response.get("Name")
        if "devices" in api_response:
            devices = api_response["devices"]
        else:
            devices = api_response["Devices"]
        _devices = [
            await Device.from_location_response(client, self, dev) for dev in devices
        ]
        self._devices = {dev.deviceid: dev for dev in _devices}
        return self

    @property
    def devices_by_id(self) -> dict:
        """A dict of devices indexed by DeviceID."""
        return self._devices

    @property
    def devices_by_name(self) -> dict:
        """A dict of devices indexed by name.

        Note that if you have multiple devices with the same name,
        this may not return them all!
        """
        return {dev.name: dev for dev in self._devices.values()}

    @property
    def locationid(self):
        """The location identifier."""
        return self._locationid

    @property
    def name(self) -> str | None:
        """The location name, if provided."""
        return self._name

    def __repr__(self) -> str:
        return f"Location<{self.locationid}>"
