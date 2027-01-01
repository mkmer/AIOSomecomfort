"""Unit tests for AIOSomeComfort Mobile API client (login, discover, refresh)."""

import unittest
from unittest import mock

from aiosomecomfort import (
    AIOSomeComfort,
    APPLICATION_ID,
    canonical_location_list,
    normalize_location_list,
)
from aiosomecomfort.exceptions import APIRateLimited, AuthError, UnauthorizedError


def _mock_response(status=200, content_type="application/json", json_data=None):
    resp = mock.MagicMock()
    resp.status = status
    resp.content_type = content_type
    resp.history = ()
    resp.json = mock.AsyncMock(return_value=json_data)
    resp.release = mock.MagicMock()
    return resp


def _locations_payload(temp1=68.0, temp2=72.0):
    return [
        {
            "locationID": 100,
            "name": "Home",
            "devices": [
                {
                    "deviceID": 1001,
                    "macID": "MAC1",
                    "name": "Downstairs",
                    "isAlive": True,
                    "thermostat": {
                        "units": "Fahrenheit",
                        "indoorTemperature": temp1,
                        "changeableValues": {
                            "mode": "Heat",
                            "heatSetpoint": {"value": 68.0},
                            "coolSetpoint": {"value": 76.0},
                            "status": "Scheduled",
                        },
                        "equipmentOutputStatus": "Off",
                    },
                    "fan": {
                        "allowedModes": ["Auto", "On"],
                        "changeableValues": {"mode": "Auto"},
                        "fanRunning": False,
                    },
                },
                {
                    "deviceID": 1002,
                    "macID": "MAC2",
                    "name": "Upstairs",
                    "isAlive": True,
                    "thermostat": {
                        "units": "Fahrenheit",
                        "indoorTemperature": temp2,
                        "changeableValues": {
                            "mode": "Cool",
                            "heatSetpoint": {"value": 65.0},
                            "coolSetpoint": {"value": 74.0},
                            "status": "Hold",
                        },
                        "equipmentOutputStatus": "Cooling",
                    },
                    "fan": {
                        "allowedModes": ["Auto", "On"],
                        "changeableValues": {"mode": "On"},
                        "fanRunning": True,
                    },
                },
            ],
        }
    ]


class TestMobileAPIClient(unittest.IsolatedAsyncioTestCase):
    """Tests for login, single-call discover(), and single-call refresh()."""

    async def test_login_posts_json_and_sets_session_header(self):
        session = mock.MagicMock()
        session.post = mock.AsyncMock(
            return_value=_mock_response(
                200,
                json_data={
                    "sessionId": "SECRET-SESSION",
                    "userInfo": {"userID": 4242},
                },
            )
        )
        client = AIOSomeComfort("user@example.com", "pw!", session=session)

        await client.login()

        session.post.assert_awaited_once()
        url = session.post.call_args.args[0]
        self.assertTrue(url.endswith("/WebApi/api/Session"))
        self.assertNotIn("user@example.com", url)
        self.assertNotIn("pw!", url)
        self.assertEqual(
            session.post.call_args.kwargs["json"],
            {
                "Username": "user@example.com",
                "Password": "pw!",
                "ApplicationId": APPLICATION_ID,
            },
        )
        self.assertEqual(client._headers["sessionId"], "SECRET-SESSION")
        self.assertEqual(client._user_id, 4242)

    async def test_login_401_raises_auth_error_and_rate_limits_after_3(self):
        session = mock.MagicMock()
        session.post = mock.AsyncMock(return_value=_mock_response(401))
        client = AIOSomeComfort("user@example.com", "wrong", session=session)

        for _ in range(3):
            with self.assertRaises(AuthError):
                await client.login()
        with self.assertRaises(APIRateLimited):
            await client.login()

    async def test_discover_populates_all_devices_in_single_request(self):
        session = mock.MagicMock()
        session.post = mock.AsyncMock(
            return_value=_mock_response(
                200,
                json_data={"sessionId": "S1", "userInfo": {"userID": 4242}},
            )
        )
        session.get = mock.AsyncMock(
            return_value=_mock_response(200, json_data=_locations_payload())
        )
        client = AIOSomeComfort("user@example.com", "pw", session=session)
        await client.login()
        await client.discover()

        # Exactly ONE GET request for all locations and all devices.
        session.get.assert_awaited_once()
        self.assertEqual(
            session.get.call_args.kwargs["params"],
            {"userId": 4242, "allData": "True"},
        )
        self.assertEqual(list(client.locations_by_id.keys()), [100])
        d1 = client.get_device(1001)
        d2 = client.get_device(1002)
        self.assertEqual(d1.current_temperature, 68.0)
        self.assertEqual(d2.current_temperature, 72.0)
        self.assertTrue(d1.has_live_data)
        self.assertTrue(d2.has_live_data)

    async def test_refresh_updates_all_devices_in_single_request(self):
        session = mock.MagicMock()
        session.post = mock.AsyncMock(
            return_value=_mock_response(
                200,
                json_data={"sessionId": "S1", "userInfo": {"userID": 4242}},
            )
        )
        session.get = mock.AsyncMock(
            side_effect=[
                _mock_response(200, json_data=_locations_payload(68.0, 72.0)),
                _mock_response(200, json_data=_locations_payload(70.5, 73.5)),
            ]
        )
        client = AIOSomeComfort("user@example.com", "pw", session=session)
        await client.login()
        await client.discover()
        await client.refresh()

        self.assertEqual(session.get.await_count, 2)
        self.assertEqual(client.get_device(1001).current_temperature, 70.5)
        self.assertEqual(client.get_device(1002).current_temperature, 73.5)

    async def test_logoff_deletes_session_and_clears_state(self):
        session = mock.MagicMock()
        session.post = mock.AsyncMock(
            return_value=_mock_response(
                200,
                json_data={"sessionId": "S1", "userInfo": {"userID": 4242}},
            )
        )
        session.delete = mock.AsyncMock(return_value=_mock_response(204))
        client = AIOSomeComfort("user@example.com", "pw", session=session)
        await client.login()
        await client.logoff()

        session.delete.assert_awaited_once()
        self.assertNotIn("sessionId", client._headers)
        with self.assertRaises(UnauthorizedError):
            await client.discover()

    def test_normalize_location_list_accepts_camel_and_pascal_case(self):
        camel, ok1 = normalize_location_list(_locations_payload())
        pascal, ok2 = normalize_location_list(
            [
                {
                    "LocationID": 100,
                    "Devices": [
                        {"DeviceID": 1002, "MacID": "MAC2", "Name": "Upstairs"},
                        {"DeviceID": 1001, "MacID": "MAC1", "Name": "Downstairs"},
                    ],
                }
            ]
        )
        self.assertTrue(ok1)
        self.assertTrue(ok2)
        self.assertEqual(
            canonical_location_list(camel), canonical_location_list(pascal)
        )


if __name__ == "__main__":
    unittest.main()
