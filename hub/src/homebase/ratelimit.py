"""In-process sliding-window rate limits for the public MCP listener, and a query-free access log."""

from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import deque

from aiohttp import web
from aiohttp.abc import AbstractAccessLogger


class SlidingWindowLimiter:
    """At most `limit` events per `window` seconds per key. limit <= 0 disables it."""

    MAX_KEYS = 20_000

    def __init__(self, limit: int, window: float = 60.0, clock=time.monotonic) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> float | None:
        """Record one event. Returns None if allowed, else seconds until the next one is allowed."""
        if self.limit <= 0:
            return None
        clock = self.clock()
        cutoff = clock - self.window
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self.MAX_KEYS:
                    self._prune(cutoff)
                hits = self._hits[key] = deque()
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(0.0, hits[0] + self.window - clock)
            hits.append(clock)
            return None

    def _prune(self, cutoff: float) -> None:
        for key in [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]:
            del self._hits[key]


# Proxies whose X-Forwarded-For / X-Forwarded-Proto are believed (HOMEBASE_TRUSTED_PROXIES); none by
# default, so a client can't pick its own address. configure() sets it when an app is built.
TRUSTED_PROXIES: tuple = ()


def configure(trusted: tuple) -> None:
    global TRUSTED_PROXIES
    TRUSTED_PROXIES = tuple(trusted)


def from_trusted_proxy(request: web.Request) -> bool:
    try:
        peer = ipaddress.ip_address(request.remote or "")
    except ValueError:
        return False
    return any(peer in net for net in TRUSTED_PROXIES)


def client_ip(request: web.Request) -> str:
    """The real client address: the last X-Forwarded-For entry when the connection comes from a
    trusted proxy (which appends the client it saw), otherwise the connecting peer."""
    peer = request.remote or ""
    if from_trusted_proxy(request):
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        if forwarded:
            return forwarded
    return peer or "unknown"


def is_https(request: web.Request) -> bool:
    """TLS here, or a trusted proxy in front that says it received HTTPS."""
    if request.secure:
        return True
    return from_trusted_proxy(request) and request.headers.get("X-Forwarded-Proto", "").lower() == "https"


def too_many(retry_after: float, what: str) -> web.Response:
    seconds = max(1, math.ceil(retry_after))
    return web.json_response(
        {"error": "rate_limited", "error_description": f"Too many {what}; retry in {seconds} s."},
        status=429,
        headers={"Retry-After": str(seconds), "Cache-Control": "no-store"},
    )


class PathOnlyAccessLogger(AbstractAccessLogger):
    """Access log without query strings, so search terms (?q=...) and OAuth parameters
    never reach the main log."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        self.logger.info(
            '%s "%s %s" %s %s %.0fms "%s"',
            client_ip(request),  # type: ignore[arg-type]
            request.method,
            request.path,
            response.status,
            response.body_length,
            time * 1000,
            request.headers.get("User-Agent", "-"),
        )
