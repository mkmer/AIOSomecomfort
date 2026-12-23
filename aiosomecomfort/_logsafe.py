"""Log-safe summaries of portal responses.

The portal's session cookie arrives in a ``Set-Cookie`` header, and aiohttp's
``repr`` of a response, its ``cookies`` and its redirect ``history`` all print
that header with its value. Log lines use these summaries instead: every part of
one is a fixed string or a number, so nothing the server sends (a cookie, a
header, a redirect path, a device ID in a URL) reaches a log record.

Response bodies are not covered: some DEBUG lines still print them, and they
carry account and device details.
"""

from __future__ import annotations

import re

import aiohttp
from yarl import URL

# The paths the library requests, with IDs as "{id}". Any other path is "<unlisted>".
_PATHS = frozenset(
    {
        "/portal",
        "/portal/Account/LogOff",
        "/portal/Location/GetLocationListData/",
        "/portal/Device/SubmitControlScreenChanges",
        "/portal/Device/Menu/Humidifier",
        "/portal/Device/Menu/Dehumidifier",
        "/portal/Device/Menu/GetData",
        "/portal/Device/CheckDataSession/{id}",
        "/portal/Device/Menu/GetHumData/{id}",
        "/portal/Device/Menu/GetDehumData/{id}",
    }
)
_ID_SEGMENT = re.compile(r"/[^/]+$")
_CONTENT_TYPES = frozenset(
    {"application/json", "application/octet-stream", "text/html", "text/plain"}
)


def safe_path(url) -> str:
    """The request's endpoint as a fixed template, without IDs or query."""
    path = URL(str(url)).path
    if path in _PATHS:
        return path
    template = _ID_SEGMENT.sub("/{id}", path)
    return template if template in _PATHS else "<unlisted>"


def _content_type(resp: aiohttp.ClientResponse) -> str:
    return resp.content_type if resp.content_type in _CONTENT_TYPES else "other"


def redirects(resp: aiohttp.ClientResponse) -> str:
    """The redirect hops' status codes only: ``redirected 302 -> 200``."""
    if not resp.history:
        return "no redirect"
    statuses = [str(hop.status) for hop in resp.history] + [str(resp.status)]
    return "redirected " + " -> ".join(statuses)


def describe(method: str, path: str, resp: aiohttp.ClientResponse) -> str:
    """``GET /portal/Device/CheckDataSession/{id} -> 200 application/json``.

    ``path`` is the request's ``safe_path()``.
    """
    text = f"{method.upper()} {path} -> {resp.status} {_content_type(resp)}"
    if resp.history:
        text += f" ({redirects(resp)})"
    return text


def cookies(resp: aiohttp.ClientResponse, auth_cookie: str) -> str | None:
    """The auth cookie's state and a count of the others, never a name or value."""
    received = resp.cookies
    if not received:
        return None
    if auth_cookie in received:
        state = (
            "auth cookie set" if received[auth_cookie].value else "auth cookie empty"
        )
        others = len(received) - 1
    else:
        state = "no auth cookie"
        others = len(received)
    if others:
        state += f", {others} other" + ("s" if others > 1 else "")
    return state


def loggable(result):
    """A raw response (an octet-stream reply) as a summary; anything else as is."""
    if isinstance(result, aiohttp.ClientResponse):
        return f"<response {result.status} {_content_type(result)}>"
    return result
