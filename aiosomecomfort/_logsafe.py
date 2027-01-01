"""Log-safe summaries of TCC Mobile API responses.

Log lines use these summaries instead of raw response objects or URLs so that
session tokens, credentials, redirect targets, and device/user IDs in URLs
never reach a log record.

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
        "/WebApi/api/Session",
        "/WebApi/api/locations",
        "/WebApi/api/devices/{id}",
        "/WebApi/api/devices/{id}/thermostat/changeableValues",
        "/WebApi/api/devices/{id}/fan/changeableValues",
        "/WebApi/api/devices/{id}/humidifier",
        "/WebApi/api/devices/{id}/humidifier/changeableValues",
        "/WebApi/api/devices/{id}/dehumidifier",
        "/WebApi/api/devices/{id}/dehumidifier/changeableValues",
    }
)
_DEVICE_ID_SEGMENT = re.compile(r"^(/WebApi/api/devices/)[^/]+(/.*)?$")
_CONTENT_TYPES = frozenset(
    {"application/json", "application/octet-stream", "text/html", "text/plain"}
)


def safe_path(url) -> str:
    """The request's endpoint as a fixed template, without IDs or query."""
    path = URL(str(url)).path
    if path in _PATHS:
        return path
    match = _DEVICE_ID_SEGMENT.match(path)
    if match:
        template = f"{match.group(1)}{{id}}{match.group(2) or ''}"
        if template in _PATHS:
            return template
    return "<unlisted>"


def _content_type(resp: aiohttp.ClientResponse) -> str:
    return resp.content_type if resp.content_type in _CONTENT_TYPES else "other"


def redirects(resp: aiohttp.ClientResponse) -> str:
    """The redirect hops' status codes only: ``redirected 302 -> 200``."""
    if not resp.history:
        return "no redirect"
    statuses = [str(hop.status) for hop in resp.history] + [str(resp.status)]
    return "redirected " + " -> ".join(statuses)


def describe(method: str, path: str, resp: aiohttp.ClientResponse) -> str:
    """``GET /WebApi/api/devices/{id} -> 200 application/json``.

    ``path`` is the request's ``safe_path()``.
    """
    text = f"{method.upper()} {path} -> {resp.status} {_content_type(resp)}"
    if resp.history:
        text += f" ({redirects(resp)})"
    return text


def loggable(result):
    """A raw response (an octet-stream reply) as a summary; anything else as is."""
    if isinstance(result, aiohttp.ClientResponse):
        return f"<response {result.status} {_content_type(result)}>"
    return result
