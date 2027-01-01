"""Unit tests for debug-gated response reading in AIOSomeComfort._request_json."""

import logging
import unittest
from unittest import mock

import aiosomecomfort
from aiosomecomfort import AIOSomeComfort
from aiosomecomfort.exceptions import UnauthorizedError, UnexpectedResponse


def _make_response(status=200, content_type="application/json", payload=None):
    resp = mock.MagicMock()
    resp.status = status
    resp.content_type = content_type
    resp.cookies = {}
    resp.history = ()
    resp.text = mock.AsyncMock(return_value='{"ok": true}')
    resp.json = mock.AsyncMock(return_value={"ok": True} if payload is None else payload)
    resp.release = mock.MagicMock()
    return resp


class TestRequestJsonDebugGuard(unittest.IsolatedAsyncioTestCase):
    """_request_json avoids resp.text() when DEBUG logging is disabled."""

    def setUp(self):
        self._logger = logging.getLogger("somecomfort")
        self._prev_level = self._logger.level

    def tearDown(self):
        self._logger.setLevel(self._prev_level)

    async def test_skips_resp_text_when_debug_disabled(self):
        """With INFO logging, 200 JSON calls resp.json() without resp.text()."""
        self._logger.setLevel(logging.INFO)
        resp = _make_response(status=200, content_type="application/json")
        session = mock.MagicMock()
        session.get = mock.AsyncMock(return_value=resp)
        client = AIOSomeComfort("user", "pass", session=session)

        result = await client._get_json(
            "https://mytotalconnectcomfort.com/portal/Device/CheckDataSession/10"
        )

        self.assertEqual(result, {"ok": True})
        resp.text.assert_not_awaited()
        resp.json.assert_awaited_once()

    async def test_reads_resp_text_when_debug_enabled(self):
        """With DEBUG logging, resp.text() is still read for debug output."""
        self._logger.setLevel(logging.DEBUG)
        resp = _make_response(status=200, content_type="application/json")
        session = mock.MagicMock()
        session.get = mock.AsyncMock(return_value=resp)
        client = AIOSomeComfort("user", "pass", session=session)

        result = await client._get_json(
            "https://mytotalconnectcomfort.com/portal/Device/CheckDataSession/10"
        )

        self.assertEqual(result, {"ok": True})
        resp.text.assert_awaited_once()
        resp.json.assert_awaited_once()

    async def test_releases_response_on_401_when_debug_disabled(self):
        """Non-200 responses release the connection when resp.text() is skipped."""
        self._logger.setLevel(logging.INFO)
        resp = _make_response(status=401, content_type="text/html")
        session = mock.MagicMock()
        session.get = mock.AsyncMock(return_value=resp)
        client = AIOSomeComfort("user", "pass", session=session)

        with self.assertRaises(UnauthorizedError):
            await client._get_json(
                "https://mytotalconnectcomfort.com/portal/Device/CheckDataSession/10"
            )

        resp.text.assert_not_awaited()
        resp.release.assert_called_once()

    async def test_releases_response_on_unexpected_status_when_debug_disabled(self):
        """Unexpected status releases the connection when DEBUG is disabled."""
        self._logger.setLevel(logging.INFO)
        resp = _make_response(status=418, content_type="text/plain")
        session = mock.MagicMock()
        session.get = mock.AsyncMock(return_value=resp)
        client = AIOSomeComfort("user", "pass", session=session)

        with self.assertRaises(UnexpectedResponse):
            await client._get_json(
                "https://mytotalconnectcomfort.com/portal/Device/CheckDataSession/10"
            )

        resp.text.assert_not_awaited()
        resp.release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
