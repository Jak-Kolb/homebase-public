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


def client_ip(request: web.Request) -> str:
    """The real client address. Behind `tailscale serve`/Funnel the peer is loopback and
    Tailscale appends the client to X-Forwarded-For, so its last entry is the one to trust."""
    peer = request.remote or ""
    try:
        loopback = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        loopback = False
    if loopback:
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
        if forwarded:
            return forwarded
    return peer or "unknown"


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
