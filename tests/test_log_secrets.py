"""Unit tests verifying secrets and IDs never appear in logs."""

import logging
import unittest
from unittest import mock

from aiosomecomfort import AIOSomeComfort, _logsafe
from aiosomecomfort.exceptions import UnauthorizedError


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(f"{record.levelname} {record.getMessage()}")


class TestLogSafePaths(unittest.TestCase):
    """_logsafe.safe_path templates all Mobile API routes and strips IDs/queries."""

    def test_templates_known_mobile_api_paths(self):
        cases = [
            (
                "https://mytotalconnectcomfort.com/WebApi/api/Session",
                "/WebApi/api/Session",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/locations?userId=99999&allData=True",
                "/WebApi/api/locations",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/devices/123456?allData=True",
                "/WebApi/api/devices/{id}",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/devices/123456/thermostat/changeableValues",
                "/WebApi/api/devices/{id}/thermostat/changeableValues",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/devices/123456/fan/changeableValues",
                "/WebApi/api/devices/{id}/fan/changeableValues",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/devices/123456/humidifier/changeableValues",
                "/WebApi/api/devices/{id}/humidifier/changeableValues",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/devices/123456/dehumidifier/changeableValues",
                "/WebApi/api/devices/{id}/dehumidifier/changeableValues",
            ),
            (
                "https://mytotalconnectcomfort.com/WebApi/api/unknown/123456",
                "<unlisted>",
            ),
        ]
        for url, expected in cases:
            self.assertEqual(_logsafe.safe_path(url), expected)


class TestNoSecretsInLogs(unittest.IsolatedAsyncioTestCase):
    """Login and device requests never log passwords, sessionIds, or device IDs."""

    def setUp(self):
        self._logger = logging.getLogger("somecomfort")
        self._prev_level = self._logger.level
        self._handler = _ListHandler()
        self._logger.setLevel(logging.DEBUG)
        self._logger.addHandler(self._handler)

    def tearDown(self):
        self._logger.removeHandler(self._handler)
        self._logger.setLevel(self._prev_level)

    async def test_login_and_401_never_log_secrets_or_ids(self):
        secret_pw = "SUPER-SECRET-PW-999"
        secret_session = "SESSION-TOKEN-XYZ-777"
        secret_dev = "87654321"

        login_resp = mock.MagicMock()
        login_resp.status = 200
        login_resp.content_type = "application/json"
        login_resp.history = ()
        login_resp.json = mock.AsyncMock(
            return_value={
                "sessionId": secret_session,
                "userInfo": {"userID": 5551234},
            }
        )
        login_resp.release = mock.MagicMock()

        unauth_resp = mock.MagicMock()
        unauth_resp.status = 401
        unauth_resp.content_type = "text/plain"
        unauth_resp.history = ()
        unauth_resp.release = mock.MagicMock()

        session = mock.MagicMock()
        session.post = mock.AsyncMock(return_value=login_resp)
        session.get = mock.AsyncMock(return_value=unauth_resp)

        client = AIOSomeComfort("alice@example.com", secret_pw, session=session)
        await client.login()
        with self.assertRaises(UnauthorizedError):
            await client.get_device_data(secret_dev)

        combined = "\n".join(self._handler.lines)
        self.assertNotIn(secret_pw, combined)
        self.assertNotIn(secret_session, combined)
        self.assertNotIn(secret_dev, combined)
        self.assertIn("/WebApi/api/devices/{id}", combined)


if __name__ == "__main__":
    unittest.main()
