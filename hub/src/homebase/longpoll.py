"""Long-poll waits for MCP tools: hold one call until something is ready, instead of the caller polling.

A waiting tool runs in a worker thread like every tool, checks `ready()` about once a second and
returns as soon as it is true or the timeout passes. At most MAX_WAITERS waits run at once, so waits
can't use up the hub's worker threads; past that, a wait is refused and the caller uses the matching
check tool. When the hub shuts down, every wait returns at once (the MCP app calls stop_all), so a
restart never hangs on a held request.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

# MCP clients give up on a tool call after a few minutes (claude.ai after about 240 s). A wait that returns
# after the client has gone would have its answer lost, so the longest wait stays well inside that.
DEFAULT_WAIT_S = 200
MAX_WAIT_S = 200
MAX_WAITERS = 8
POLL_S = 1.0

_slots = threading.BoundedSemaphore(MAX_WAITERS)
_stop = threading.Event()

TIMEOUT_SCHEMA = {
    "type": "integer",
    "minimum": 1,
    "maximum": MAX_WAIT_S,
    "default": DEFAULT_WAIT_S,
    "description": f"Seconds to wait at most (default {DEFAULT_WAIT_S}, max {MAX_WAIT_S}).",
}


class Busy(Exception):
    """Too many waits are already running."""


def timeout_arg(args: dict) -> int:
    """The timeout_s argument: DEFAULT_WAIT_S when absent, capped at MAX_WAIT_S."""
    value = args.get("timeout_s", DEFAULT_WAIT_S)
    if type(value) is not int or value < 1:
        raise ValueError(f"timeout_s must be a whole number of seconds from 1 to {MAX_WAIT_S}.")
    return min(value, MAX_WAIT_S)


def wait(ready: Callable[[], bool], timeout_s: float, *, poll_s: float | None = None) -> bool:
    """Block until ready() is true (True) or timeout_s passes or the hub stops (False)."""
    if not _slots.acquire(blocking=False):
        raise Busy(f"{MAX_WAITERS} waits are already running; use the check tool instead, or wait again shortly.")
    try:
        deadline = time.monotonic() + timeout_s
        while True:
            if ready():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0 or _stop.wait(min(poll_s or POLL_S, remaining)):
                return ready()
    finally:
        _slots.release()


def stop_all() -> None:
    """Release every wait now (hub shutdown)."""
    _stop.set()


def reset() -> None:
    """Allow waits again (hub startup)."""
    _stop.clear()
