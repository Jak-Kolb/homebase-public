"""In-memory party-game room relay and routes (game-agnostic).

Routes:
- GET /games/party              host HTML shell (normal login + Games access)
- GET /games/party/ws           host WebSocket (login + Games access + Origin check)
- GET /games/join               phone HTML shell (no login, tailnet-only, fail closed)
- GET /games/join/ws            phone WebSocket (no login, Origin check, tailnet-only, fail closed)
- GET /games/party-assets/{...} static files under hub/static/party/ only (no login, tailnet-only)

Open rooms are written to one private state file only on a clean shutdown, so a deploy can restore them. Player names are never logged.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import logging
import mimetypes
import re
import secrets
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from aiohttp import WSMsgType, web

from homebase.ratelimit import SlidingWindowLimiter

log = logging.getLogger("homebase.party_games")

TAILNET_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)

MAX_PLAYERS = 12
ROOM_SNAPSHOT_NAME = "party-rooms.json"
ROOM_SNAPSHOT_MAX_AGE_SEC = 10 * 60
SERVICE_RESTART_CLOSE_CODE = 1012
MAX_ROOMS = 5
MAX_PHONE_MSG_BYTES = 48 * 1024
MAX_VIEW_BYTES = 64 * 1024
MAX_STORE_BYTES = 256 * 1024
MAX_HOST_FRAME_BYTES = 300 * 1024
PHONE_MSGS_PER_SEC = 12
WRONG_CODES_PER_MIN_PER_IP = 10
WRONG_CODES_PER_MIN_GLOBAL = 60
ROOM_IDLE_TTL_SEC = 4 * 3600.0
ROOM_EMPTY_TTL_SEC = 15 * 60.0
PHONE_SEND_TIMEOUT_SEC = 2.0
REPLACED_CLOSE_CODE = 4001
HEARTBEAT_SEC = 20.0
SWEEP_INTERVAL_SEC = 60.0
MAX_NAME_LEN = 14
COLOR_SLOTS = 12
AVATAR_SLOTS = 12

_SAFE_HOST = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,255}$")
_DEV_ONLY_NAMES = frozenset({"dev.html", "dev.js", "devserver.py"})

_STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

_HOST_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Party Games — Host</title>
<link rel="stylesheet" href="/games/party-assets/base.css">
</head>
<body>
<div id="app"></div>
<script type="module" src="/games/party-assets/host.js"></script>
</body>
</html>
"""

_JOIN_FALLBACK_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<title>Party Games — Join</title>
<link rel="stylesheet" href="/games/party-assets/base.css">
</head>
<body>
<div id="app"></div>
<script type="module" src="/games/party-assets/join.js"></script>
</body>
</html>
"""


def party_static_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "static" / "party"


def is_tailnet_request(request: web.Request) -> bool:
    """True only for tailnet addresses (100.64.0.0/10, fd7a:115c:a1e0::/48) or unproxied loopback.

    Fails closed: rejects any Tailscale-Funnel-Request header, any malformed/missing address,
    and any public or non-tailnet address. Does not check tailnet membership so shared machines
    from other tailnets work over tcp:443.
    """
    if request.headers.get("Tailscale-Funnel-Request"):
        return False
    # Use the connection peer, which the PROXY-protocol TLS listener rewrites to
    # the address the edge router reported. Not client_ip(): that trusts
    # X-Forwarded-For when the peer is loopback, and a PROXY UNKNOWN preamble
    # leaves the peer as the loopback router, so a client could set the header.
    ip_str = request.remote or ""
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped is not None:
        addr = mapped
    if any(addr in net for net in TAILNET_NETS):
        return True
    if addr.is_loopback:
        return True
    return False


def require_tailnet(request: web.Request) -> None:
    if not is_tailnet_request(request):
        raise web.HTTPForbidden(text="Tailnet access only.")


def sanitize_name(raw: Any) -> str | None:
    """Strip control/format characters and validate 1..14 character length."""
    if not isinstance(raw, str):
        return None
    cleaned = "".join(
        ch for ch in raw
        if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    ).strip()
    if not cleaned or len(cleaned) > MAX_NAME_LEN:
        return None
    return cleaned


def deduplicate_name(base: str, existing_names: list[str]) -> str:
    """Return base if unused (case-insensitive), else 'base 2', 'base 3', ... fitting in MAX_NAME_LEN."""
    taken = {n.casefold() for n in existing_names}
    if base.casefold() not in taken:
        return base
    n = 2
    while True:
        suffix = f" {n}"
        trimmed = base[: MAX_NAME_LEN - len(suffix)].rstrip()
        candidate = f"{trimmed}{suffix}"
        if candidate.casefold() not in taken:
            return candidate
        n += 1


def _json_byte_len(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _party_csp(request: web.Request) -> str:
    host = request.host or ""
    if _SAFE_HOST.fullmatch(host):
        connect = f"'self' ws://{host} wss://{host}"
    else:
        connect = "'self' ws: wss:"
    return (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        f"connect-src {connect}; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )


def _abort_transport(ws: web.WebSocketResponse | None) -> None:
    """Drop a stuck socket immediately. A graceful close can wait on the same full buffer."""
    if ws is None:
        return
    writer = getattr(ws, "_writer", None)
    transport = getattr(writer, "transport", None) if writer is not None else None
    if transport is None:
        req = getattr(ws, "_req", None)
        transport = getattr(req, "transport", None) if req is not None else None
    if transport is not None:
        transport.abort()


async def _send_json(
    ws: web.WebSocketResponse | None,
    payload: dict[str, Any],
    *,
    phone: bool = False,
) -> bool:
    if ws is None or ws.closed:
        return False
    data = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    try:
        if phone:
            await asyncio.wait_for(ws.send_str(data), timeout=PHONE_SEND_TIMEOUT_SEC)
        else:
            await ws.send_str(data)
        return True
    except asyncio.TimeoutError:
        _abort_transport(ws)
        return False
    except (ConnectionResetError, RuntimeError, OSError):
        return False


async def _send_phone(ws: web.WebSocketResponse | None, payload: dict[str, Any]) -> bool:
    return await _send_json(ws, payload, phone=True)



_BACKGROUND_CLOSES: set[asyncio.Task[None]] = set()
OLD_SOCKET_CLOSE_TIMEOUT_SEC = 1.0


async def _close_replaced(ws: web.WebSocketResponse | None) -> None:
    """Close a replaced socket, and abort it if the close handshake does not finish in 1 second."""
    if ws is None:
        return
    try:
        await asyncio.wait_for(
            _safe_close(ws, code=REPLACED_CLOSE_CODE, message=b"replaced"),
            timeout=OLD_SOCKET_CLOSE_TIMEOUT_SEC,
        )
    except Exception:
        _abort_transport(ws)


def _schedule_replaced_close(ws: web.WebSocketResponse | None) -> None:
    if ws is None:
        return
    task = asyncio.create_task(_close_replaced(ws))
    _BACKGROUND_CLOSES.add(task)
    task.add_done_callback(_BACKGROUND_CLOSES.discard)


async def _safe_close(ws: web.WebSocketResponse | None, code: int = 1000, message: bytes = b"") -> None:
    if ws is None or ws.closed:
        return
    try:
        await ws.close(code=code, message=message)
    except Exception:
        pass


@dataclass
class PlayerSeat:
    id: str
    name: str
    color: int
    avatar: int
    token: str
    connected: bool = True
    view: Any = None
    ws: web.WebSocketResponse | None = None
    limiter: SlidingWindowLimiter = field(default_factory=lambda: SlidingWindowLimiter(PHONE_MSGS_PER_SEC, 1.0))

    def public_info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "color": self.color,
            "avatar": self.avatar,
            "connected": self.connected,
        }

    def me_info(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "color": self.color,
            "avatar": self.avatar,
        }


@dataclass
class PartyRoom:
    code: str
    host_token: str
    owner_user_id: int
    last_activity: float
    host_ws: web.WebSocketResponse | None = None
    players: list[PlayerSeat] = field(default_factory=list)
    store: Any = None
    next_player_num: int = 1
    closed: bool = False
    empty_since: float | None = None

    def host_connected(self) -> bool:
        return self.host_ws is not None and not self.host_ws.closed

    def phone_connected(self) -> bool:
        return any(p.connected and p.ws is not None and not p.ws.closed for p in self.players)

    def refresh_empty(self, now: float) -> None:
        if self.host_connected() or self.phone_connected():
            self.empty_since = None
        elif self.empty_since is None:
            self.empty_since = now

    def is_empty(self) -> bool:
        return not self.host_connected() and not self.phone_connected()

    def touch(self, now: float) -> None:
        self.last_activity = now

    def players_payload(self) -> list[dict[str, Any]]:
        return [p.public_info() for p in self.players]

    def find_by_id(self, player_id: str) -> PlayerSeat | None:
        for p in self.players:
            if p.id == player_id:
                return p
        return None

    def find_by_token(self, token: str) -> PlayerSeat | None:
        if not token:
            return None
        for p in self.players:
            if secrets.compare_digest(p.token, token):
                return p
        return None

    def _pick_index(self, used: set[int], total: int) -> int:
        free = [i for i in range(total) if i not in used]
        if free:
            return free[0]
        return secrets.randbelow(total)

    def add_player(self, raw_name: Any, ws: web.WebSocketResponse, clock: Callable[[], float]) -> PlayerSeat | None:
        cleaned = sanitize_name(raw_name)
        if cleaned is None:
            return None
        name = deduplicate_name(cleaned, [p.name for p in self.players])
        pid = f"p{self.next_player_num}"
        self.next_player_num += 1
        color = self._pick_index({p.color for p in self.players}, COLOR_SLOTS)
        avatar = self._pick_index({p.avatar for p in self.players}, AVATAR_SLOTS)
        seat = PlayerSeat(
            id=pid,
            name=name,
            color=color,
            avatar=avatar,
            token=secrets.token_urlsafe(24),
            connected=True,
            view=None,
            ws=ws,
            limiter=SlidingWindowLimiter(PHONE_MSGS_PER_SEC, 1.0, clock=clock),
        )
        self.players.append(seat)
        return seat


class PartyRoomManager:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.rooms_by_code: dict[str, PartyRoom] = {}
        self.wrong_code_ip = SlidingWindowLimiter(WRONG_CODES_PER_MIN_PER_IP, 60.0, clock=clock)
        self.wrong_code_global = SlidingWindowLimiter(WRONG_CODES_PER_MIN_GLOBAL, 60.0, clock=clock)
        self._sweep_task: asyncio.Task[None] | None = None
        self.state_path: Path | None = None

    def _generate_code(self) -> str:
        for _ in range(200):
            code = f"{secrets.randbelow(9000) + 1000}"
            if code not in self.rooms_by_code:
                return code
        raise RuntimeError("unable to allocate room code")

    def find_by_host_token(self, host_token: str, owner_user_id: int) -> PartyRoom | None:
        if not host_token:
            return None
        for room in self.rooms_by_code.values():
            if room.owner_user_id == owner_user_id and secrets.compare_digest(room.host_token, host_token):
                return room
        return None

    async def prune_idle(self) -> int:
        now = self.clock()
        expired = []
        for room in list(self.rooms_by_code.values()):
            room.refresh_empty(now)
            if (now - room.last_activity) >= ROOM_IDLE_TTL_SEC:
                expired.append(room)
            elif (
                room.is_empty()
                and room.empty_since is not None
                and (now - room.empty_since) >= ROOM_EMPTY_TTL_SEC
            ):
                expired.append(room)
        for room in expired:
            await self.close_room(room)
        return len(expired)

    async def open_room(
        self,
        owner_user_id: int,
        ws: web.WebSocketResponse,
        host_token: str | None = None,
    ) -> PartyRoom | None:
        await self.prune_idle()
        now = self.clock()
        if isinstance(host_token, str) and host_token:
            existing = self.find_by_host_token(host_token, owner_user_id)
            if existing is not None and not existing.closed:
                old_ws = existing.host_ws
                existing.host_ws = ws
                existing.touch(now)
                existing.refresh_empty(now)
                for p in list(existing.players):
                    if p.connected and p.ws is not None:
                        await _send_phone(p.ws, {"t": "host", "connected": True})
                if old_ws is not None and old_ws is not ws:
                    # Caller sends the room message next. Do not wait on a half-open old socket.
                    _schedule_replaced_close(old_ws)
                return existing
        if len(self.rooms_by_code) >= MAX_ROOMS:
            empty = [room for room in self.rooms_by_code.values() if room.is_empty() and not room.closed]
            if not empty:
                return None
            victim = min(empty, key=lambda room: room.last_activity)
            await self.close_room(victim)
        code = self._generate_code()
        room = PartyRoom(
            code=code,
            host_token=secrets.token_urlsafe(24),
            owner_user_id=owner_user_id,
            last_activity=now,
            host_ws=ws,
        )
        self.rooms_by_code[code] = room
        log.info("party room %s opened (active=%d)", code, len(self.rooms_by_code))
        return room

    async def close_room(self, room: PartyRoom) -> None:
        if room.closed:
            return
        room.closed = True
        self.rooms_by_code.pop(room.code, None)
        players = list(room.players)
        room.players.clear()
        for p in players:
            p.connected = False
            pws = p.ws
            p.ws = None
            if pws is not None and not pws.closed:
                await _send_phone(pws, {"t": "closed"})
                await _safe_close(pws, code=1000, message=b"room closed")
        room.host_ws = None
        log.info("party room %s closed (active=%d)", room.code, len(self.rooms_by_code))

    def snapshot_path(self) -> Path | None:
        return self.state_path

    def save_rooms(self) -> None:
        """Write open rooms to one private file. Atomic: temp file, mode 0600, replace."""
        path = self.state_path
        if path is None:
            return
        rooms = []
        for room in self.rooms_by_code.values():
            if room.closed:
                continue
            rooms.append({
                "code": room.code,
                "host_token": room.host_token,
                "owner_user_id": room.owner_user_id,
                "next_player_num": room.next_player_num,
                "store": room.store,
                "players": [
                    {
                        "id": seat.id,
                        "name": seat.name,
                        "color": seat.color,
                        "avatar": seat.avatar,
                        "token": seat.token,
                        "view": seat.view,
                    }
                    for seat in room.players
                ],
            })
        payload = json.dumps({"saved_at": time.time(), "rooms": rooms}, separators=(",", ":")).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
        log.info("party rooms saved for restart (active=%d)", len(rooms))

    def load_rooms(self) -> None:
        """Load a snapshot younger than 10 minutes, then delete it. Older snapshots are deleted unused."""
        path = self.state_path
        if path is None or not path.exists():
            return
        try:
            age = time.time() - path.stat().st_mtime
            if age < 0 or age >= ROOM_SNAPSHOT_MAX_AGE_SEC:
                log.info("party room snapshot expired; not loaded")
                return
            data = json.loads(path.read_text(encoding="utf-8"))
            now = self.clock()
            loaded = 0
            for item in data.get("rooms", []):
                if not isinstance(item, dict):
                    continue
                code = item.get("code")
                host_token = item.get("host_token")
                owner = item.get("owner_user_id")
                if not isinstance(code, str) or not isinstance(host_token, str) or not isinstance(owner, int):
                    continue
                room = PartyRoom(
                    code=code,
                    host_token=host_token,
                    owner_user_id=owner,
                    last_activity=now,
                    store=item.get("store"),
                    next_player_num=int(item.get("next_player_num") or 1),
                )
                for seat in item.get("players") or []:
                    if not isinstance(seat, dict):
                        continue
                    room.players.append(PlayerSeat(
                        id=str(seat.get("id")),
                        name=str(seat.get("name") or ""),
                        color=int(seat.get("color") or 0),
                        avatar=int(seat.get("avatar") or 0),
                        token=str(seat.get("token") or ""),
                        connected=False,
                        view=seat.get("view"),
                        ws=None,
                        limiter=SlidingWindowLimiter(PHONE_MSGS_PER_SEC, 1.0, clock=self.clock),
                    ))
                room.empty_since = now
                self.rooms_by_code[code] = room
                loaded += 1
            log.info("party rooms restored after restart (active=%d)", loaded)
        except Exception:
            log.exception("party room snapshot could not be loaded")
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.exception("party room snapshot could not be deleted")
            tmp = path.with_name(path.name + ".tmp")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    async def close_all(self) -> None:
        if self._sweep_task is not None:
            self._sweep_task.cancel()
            try:
                await self._sweep_task
            except asyncio.CancelledError:
                pass
            self._sweep_task = None
        try:
            self.save_rooms()
        except Exception:
            log.exception("party rooms could not be saved")
        sockets = []
        for room in list(self.rooms_by_code.values()):
            if room.host_ws is not None:
                sockets.append(room.host_ws)
            for seat in room.players:
                if seat.ws is not None:
                    sockets.append(seat.ws)
            room.closed = True
            room.host_ws = None
            for seat in room.players:
                seat.ws = None
                seat.connected = False
            self.rooms_by_code.pop(room.code, None)

        async def _close_one(sock: web.WebSocketResponse) -> None:
            try:
                await asyncio.wait_for(
                    _safe_close(sock, code=SERVICE_RESTART_CLOSE_CODE, message=b"service restart"),
                    timeout=OLD_SOCKET_CLOSE_TIMEOUT_SEC,
                )
            except Exception:
                _abort_transport(sock)

        if sockets:
            await asyncio.gather(*(_close_one(sock) for sock in sockets), return_exceptions=True)

    def start_sweeper(self) -> None:
        if self._sweep_task is not None:
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(SWEEP_INTERVAL_SEC)
                try:
                    await self.prune_idle()
                except Exception:
                    log.exception("party room idle sweep error")

        self._sweep_task = asyncio.create_task(_loop())

    def check_wrong_code_limit(self, ip: str) -> bool:
        """Return True if this IP or global wrong-code budget is already exhausted."""
        # Peek without consuming if already at limit? SlidingWindowLimiter.hit records an event,
        # so we check both limiters on a wrong code and also block if already over limit.
        now = self.clock()
        with self.wrong_code_ip._lock:
            hits = self.wrong_code_ip._hits.get(ip)
            if hits:
                cutoff = now - self.wrong_code_ip.window
                while hits and hits[0] <= cutoff:
                    hits.popleft()
                if len(hits) >= self.wrong_code_ip.limit:
                    return True
        with self.wrong_code_global._lock:
            ghits = self.wrong_code_global._hits.get("global")
            if ghits:
                cutoff = now - self.wrong_code_global.window
                while ghits and ghits[0] <= cutoff:
                    ghits.popleft()
                if len(ghits) >= self.wrong_code_global.limit:
                    return True
        return False

    def record_wrong_code(self, ip: str) -> bool:
        """Record one wrong-code attempt. Returns True if rate-limited."""
        ip_wait = self.wrong_code_ip.hit(ip)
        glob_wait = self.wrong_code_global.hit("global")
        return ip_wait is not None or glob_wait is not None


PARTY_MGR = web.AppKey("party_games_manager", PartyRoomManager)


def _require_games_host(request: web.Request, *, redirect: bool) -> Any:
    from homebase.server import current_user

    user = current_user(request)
    if user is None:
        if redirect:
            raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
        raise web.HTTPUnauthorized(text=json.dumps({"error": "login required"}), content_type="application/json")
    if not user.can("games"):
        raise web.HTTPForbidden(text=json.dumps({"error": "no access to Games"}), content_type="application/json")
    return user


def _serve_shell_html(request: web.Request, filename: str, fallback: str) -> web.Response:
    path = party_static_dir() / filename
    if path.is_file():
        body = path.read_text(encoding="utf-8")
    else:
        body = fallback
    return web.Response(
        text=body,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Content-Security-Policy": _party_csp(request),
            "Cache-Control": "no-store",
        },
    )


async def page_party_host(request: web.Request) -> web.Response:
    _require_games_host(request, redirect=True)
    return _serve_shell_html(request, "host.html", _HOST_FALLBACK_HTML)


async def page_party_join(request: web.Request) -> web.Response:
    require_tailnet(request)
    return _serve_shell_html(request, "join.html", _JOIN_FALLBACK_HTML)


async def page_party_join_slash(request: web.Request) -> web.StreamResponse:
    require_tailnet(request)
    raise web.HTTPFound("/games/join")


async def party_asset(request: web.Request) -> web.StreamResponse:
    require_tailnet(request)
    rest = request.match_info.get("rest", "")
    if not rest or "\x00" in rest or "\\" in rest:
        raise web.HTTPNotFound(text="not found")
    parts = rest.split("/")
    if any(p in ("", ".", "..") or p.startswith(".") for p in parts):
        raise web.HTTPNotFound(text="not found")
    root = party_static_dir().resolve()
    target = (root / Path(*parts)).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise web.HTTPNotFound(text="not found") from None
    # Local test-bench files stay in the repo for game builders, but are never served live.
    if target.name.lower() in _DEV_ONLY_NAMES or any(part.lower() in _DEV_ONLY_NAMES for part in parts):
        raise web.HTTPNotFound(text="not found")
    if not target.is_file():
        raise web.HTTPNotFound(text="not found")
    ctype = _STATIC_TYPES.get(target.suffix.lower()) or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return web.Response(
        body=target.read_bytes(),
        headers={
            "Content-Type": ctype,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-cache",
        },
    )


async def ws_party_host(request: web.Request) -> web.StreamResponse:
    from homebase.server import origin_ok

    if not origin_ok(request):
        raise web.HTTPForbidden(text="cross-origin request refused")
    user = _require_games_host(request, redirect=False)
    ws = web.WebSocketResponse(max_msg_size=MAX_HOST_FRAME_BYTES, heartbeat=HEARTBEAT_SEC)
    await ws.prepare(request)

    mgr = request.app[PARTY_MGR]
    room: PartyRoom | None = None

    try:
        async for raw in ws:
            if raw.type == WSMsgType.ERROR:
                break
            if raw.type != WSMsgType.TEXT:
                continue
            try:
                msg = json.loads(raw.data)
            except (ValueError, TypeError):
                await _send_json(ws, {"t": "error", "code": "bad_message", "text": "Invalid JSON."})
                continue
            if not isinstance(msg, dict):
                await _send_json(ws, {"t": "error", "code": "bad_message", "text": "Message must be a JSON object."})
                continue
            mtype = msg.get("t")

            if mtype == "ping":
                if room is not None and not room.closed:
                    room.touch(mgr.clock())
                await _send_json(ws, {"t": "pong"})
                continue

            if mtype == "open":
                if room is not None and not room.closed and room.host_ws is ws:
                    room.host_ws = None
                req_token = msg.get("hostToken")
                opened = await mgr.open_room(user.id, ws, req_token if isinstance(req_token, str) else None)
                if opened is None:
                    await _send_json(ws, {"t": "error", "code": "full", "text": "Maximum active rooms reached (5)."})
                    continue
                room = opened
                await _send_json(ws, {
                    "t": "room",
                    "code": room.code,
                    "hostToken": room.host_token,
                    "players": room.players_payload(),
                    "store": room.store,
                })
                continue

            if room is None or room.closed:
                await _send_json(ws, {"t": "error", "code": "closed", "text": "No open room."})
                continue

            room.touch(mgr.clock())

            if mtype == "view":
                target = msg.get("to")
                view = msg.get("view")
                if _json_byte_len(view) > MAX_VIEW_BYTES:
                    await _send_json(ws, {"t": "error", "code": "view_too_large", "text": "View exceeds 64 KB."})
                    continue
                if target == "all":
                    sends = []
                    for p in list(room.players):
                        p.view = view
                        if p.connected and p.ws is not None:
                            sends.append(_send_phone(p.ws, {"t": "view", "view": view}))
                    if sends:
                        await asyncio.gather(*sends)
                elif isinstance(target, str):
                    seat = room.find_by_id(target)
                    if seat is not None:
                        seat.view = view
                        if seat.connected and seat.ws is not None:
                            await _send_phone(seat.ws, {"t": "view", "view": view})
                else:
                    await _send_json(ws, {"t": "error", "code": "bad_message", "text": "Invalid view target."})
            elif mtype == "kick":
                pid = msg.get("id")
                if isinstance(pid, str):
                    seat = room.find_by_id(pid)
                    if seat is not None:
                        room.players = [p for p in room.players if p.id != pid]
                        pws = seat.ws
                        seat.ws = None
                        seat.connected = False
                        if pws is not None and not pws.closed:
                            await _send_phone(pws, {"t": "kicked"})
                            await _safe_close(pws, code=1000, message=b"kicked")
                        await _send_json(ws, {"t": "players", "players": room.players_payload()})
            elif mtype == "store":
                data = msg.get("data")
                if _json_byte_len(data) > MAX_STORE_BYTES:
                    await _send_json(ws, {"t": "error", "code": "store_too_large", "text": "Store exceeds 256 KB."})
                    continue
                room.store = data
            elif mtype == "close":
                await mgr.close_room(room)
                room = None
            else:
                await _send_json(ws, {"t": "error", "code": "bad_message", "text": "Unknown host message."})
    finally:
        if room is not None and not room.closed and room.host_ws is ws:
            room.host_ws = None
            room.refresh_empty(mgr.clock())
            for p in list(room.players):
                if p.connected and p.ws is not None:
                    await _send_phone(p.ws, {"t": "host", "connected": False})
    return ws


async def ws_party_join(request: web.Request) -> web.StreamResponse:
    from homebase.server import origin_ok

    require_tailnet(request)
    if not origin_ok(request):
        raise web.HTTPForbidden(text="cross-origin request refused")
    ws = web.WebSocketResponse(max_msg_size=MAX_PHONE_MSG_BYTES, heartbeat=HEARTBEAT_SEC)
    await ws.prepare(request)

    mgr = request.app[PARTY_MGR]
    ip = request.remote or "unknown"
    room: PartyRoom | None = None
    seat: PlayerSeat | None = None

    try:
        async for raw in ws:
            if raw.type == WSMsgType.ERROR:
                break
            if raw.type != WSMsgType.TEXT:
                continue
            if len(raw.data.encode("utf-8")) > MAX_PHONE_MSG_BYTES:
                await _send_phone(ws, {"t": "error", "code": "slow_down", "text": "Message exceeds 48 KB."})
                continue
            try:
                msg = json.loads(raw.data)
            except (ValueError, TypeError):
                await _send_phone(ws, {"t": "error", "code": "bad_message", "text": "Invalid JSON."})
                continue
            if not isinstance(msg, dict):
                await _send_phone(ws, {"t": "error", "code": "bad_message", "text": "Message must be a JSON object."})
                continue
            mtype = msg.get("t")

            if mtype == "ping":
                if room is not None and not room.closed:
                    room.touch(mgr.clock())
                await _send_phone(ws, {"t": "pong"})
                continue

            if mtype == "join":
                if seat is not None and room is not None and not room.closed:
                    # Already joined on this socket; re-send current joined snapshot
                    await _send_phone(ws, {
                        "t": "joined",
                        "me": seat.me_info(),
                        "token": seat.token,
                        "view": seat.view,
                        "host": room.host_ws is not None,
                    })
                    continue
                await mgr.prune_idle()
                if mgr.check_wrong_code_limit(ip):
                    await _send_phone(ws, {"t": "error", "code": "slow_down", "text": "Too many wrong codes; wait a minute."})
                    continue
                raw_code = msg.get("code")
                code = raw_code.strip() if isinstance(raw_code, str) else ""
                target_room = mgr.rooms_by_code.get(code)
                if target_room is None or target_room.closed:
                    if mgr.record_wrong_code(ip):
                        await _send_phone(ws, {"t": "error", "code": "slow_down", "text": "Too many wrong codes; wait a minute."})
                    else:
                        await _send_phone(ws, {"t": "error", "code": "bad_code", "text": "Room code not found."})
                    continue

                req_token = msg.get("token")
                existing_seat = target_room.find_by_token(req_token) if isinstance(req_token, str) and req_token else None
                if existing_seat is not None:
                    old_ws = existing_seat.ws
                    existing_seat.ws = ws
                    existing_seat.connected = True
                    room = target_room
                    seat = existing_seat
                    room.touch(mgr.clock())
                    room.refresh_empty(mgr.clock())
                    await _send_phone(ws, {
                        "t": "joined",
                        "me": seat.me_info(),
                        "token": seat.token,
                        "view": seat.view,
                        "host": room.host_ws is not None,
                    })
                    if old_ws is not None and old_ws is not ws:
                        _schedule_replaced_close(old_ws)
                    await _send_json(room.host_ws, {"t": "players", "players": room.players_payload()})
                    continue

                if len(target_room.players) >= MAX_PLAYERS:
                    await _send_phone(ws, {"t": "error", "code": "full", "text": "Room is full (12 players max)."})
                    continue

                new_seat = target_room.add_player(msg.get("name"), ws, mgr.clock)
                if new_seat is None:
                    await _send_phone(ws, {"t": "error", "code": "bad_name", "text": "Name must be 1 to 14 characters."})
                    continue

                room = target_room
                seat = new_seat
                room.touch(mgr.clock())
                room.refresh_empty(mgr.clock())
                await _send_phone(ws, {
                    "t": "joined",
                    "me": seat.me_info(),
                    "token": seat.token,
                    "view": seat.view,
                    "host": room.host_ws is not None,
                })
                await _send_json(room.host_ws, {"t": "players", "players": room.players_payload()})
                continue

            if mtype == "msg":
                if room is None or seat is None or room.closed:
                    await _send_phone(ws, {"t": "error", "code": "closed", "text": "Not in a room."})
                    continue
                if seat.limiter.hit(seat.id) is not None:
                    await _send_phone(ws, {"t": "error", "code": "slow_down", "text": "Too many messages; slow down."})
                    continue
                room.touch(mgr.clock())
                await _send_json(room.host_ws, {"t": "msg", "from": seat.id, "msg": msg.get("msg")})
                continue

            if mtype == "leave":
                if room is not None and seat is not None and not room.closed:
                    pid = seat.id
                    room.players = [p for p in room.players if p.id != pid]
                    seat.ws = None
                    seat.connected = False
                    room.touch(mgr.clock())
                    room.refresh_empty(mgr.clock())
                    await _send_json(room.host_ws, {"t": "players", "players": room.players_payload()})
                room = None
                seat = None
                await _safe_close(ws, code=1000, message=b"left")
                break

            # Any other message type (including host-only types like open/view/kick/store/close) is refused.
            await _send_phone(ws, {"t": "error", "code": "bad_message", "text": "Unsupported message type."})
    finally:
        if room is not None and seat is not None and not room.closed and seat.ws is ws:
            seat.ws = None
            seat.connected = False
            room.refresh_empty(mgr.clock())
            await _send_json(room.host_ws, {"t": "players", "players": room.players_payload()})
    return ws


async def close_all(app: web.Application) -> None:
    mgr = app.get(PARTY_MGR)
    if mgr is None or getattr(mgr, "_shutdown_done", False):
        return
    mgr._shutdown_done = True
    await mgr.close_all()


def routes(app: web.Application, *, clock: Callable[[], float] = time.monotonic) -> None:
    mgr = PartyRoomManager(clock=clock)
    app[PARTY_MGR] = mgr
    from homebase.server import CFG
    mgr.state_path = app[CFG].data_dir / ROOM_SNAPSHOT_NAME

    async def _on_startup(_app: web.Application) -> None:
        mgr.load_rooms()
        mgr.start_sweeper()

    app.on_startup.append(_on_startup)
    app.add_routes(
        [
            web.get("/games/party", page_party_host),
            web.get("/games/party/ws", ws_party_host),
            web.get("/games/join", page_party_join),
            web.get("/games/join/", page_party_join_slash),
            web.get("/games/join/ws", ws_party_join),
            web.get("/games/party-assets/{rest:.*}", party_asset),
        ]
    )
