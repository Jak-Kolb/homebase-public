"""Talk to approverd, the root service that runs agents' proposals once the owner approves them.

The hub only relays: it lists proposals for the /approvals page and forwards the owner's decision
with the code they typed. approverd checks the code (its secret is root-only, never in the hub)
and the fingerprint of what was shown, then runs the frozen proposal. approverd knows the hub
is the owner from the kernel (the hub runs as their Unix user).
"""

from __future__ import annotations

import json
import socket
from pathlib import Path


class ApproverdError(Exception):
    """approverd refused, or isn't running. The message is safe to show."""


class Unavailable(ApproverdError):
    pass


def call(path: Path, req: dict, timeout: float = 3700) -> dict:
    """One request, one reply. Approving waits for the proposal to finish running (up to an hour)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            sock.connect(str(path))
        except OSError as exc:
            raise Unavailable(f"The approval service isn't running ({path}: {exc.strerror or exc}).") from None
        sock.sendall((json.dumps(req) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    try:
        reply = json.loads(data)
    except ValueError:
        raise ApproverdError("The approval service sent no usable reply.") from None
    if not reply.get("ok"):
        raise ApproverdError(str(reply.get("error") or "refused"))
    return reply
