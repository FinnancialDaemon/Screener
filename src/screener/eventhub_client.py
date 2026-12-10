"""EventHub publish client (stdlib only): `POST /v1/events {"events": [...]}` with a bearer token from a mode-600 file.

Returns the HTTP status; the caller (outbox.drain) decides what each status means. Network failures raise
`HubUnavailable`. No redirects are followed, the token is never put in an exception or a log line, and the same URL rules
as the DataFeeder client apply (http on loopback with an explicit port, or https).
"""
from __future__ import annotations

import http.client
import json
from urllib.parse import urlsplit

from .errors import FeederConfigError, HubConfigError, HubUnavailable
from .feeder_client import check_base_url, read_token

MAX_RESPONSE = 65536


def _renamed(e: FeederConfigError) -> HubConfigError:
    return HubConfigError(e.reason.replace("DataFeeder", "EventHub").replace("8701", "8704"))


class HubClient:
    def __init__(self, base_url: str, token_file, *, timeout_s: float = 10):
        try:
            self.base = check_base_url(base_url)
            self._token = read_token(token_file)
        except FeederConfigError as e:
            raise _renamed(e) from None
        self.timeout_s = timeout_s
        parts = urlsplit(self.base)
        self._https = parts.scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._https else 80)
        self._prefix = parts.path

    def __repr__(self):
        return f"HubClient({self.base})"

    def post_events(self, events: list[dict]) -> int:
        body = json.dumps({"events": events}, separators=(",", ":")).encode()
        cls = http.client.HTTPSConnection if self._https else http.client.HTTPConnection
        conn = cls(self._host, self._port, timeout=self.timeout_s)
        try:
            conn.request("POST", self._prefix + "/v1/events", body,
                         {"Authorization": "Bearer " + self._token, "Content-Type": "application/json",
                          "Content-Length": str(len(body)), "Accept": "application/json"})
            resp = conn.getresponse()
            resp.read(MAX_RESPONSE)
            return resp.status
        except (OSError, http.client.HTTPException):
            raise HubUnavailable("EventHub unreachable or timed out") from None
        finally:
            conn.close()
