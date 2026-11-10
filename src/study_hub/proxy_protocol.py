"""PROXY protocol v1 support for the Study Hub TLS listener.

Opt-in via STUDY_HUB_TLS_PROXY_PROTOCOL=1. The preamble is trusted only when
the TCP peer is loopback (127.0.0.1 / ::1 / IPv4-mapped localhost), which is
the SNI router's connection after cutover. A wrapping transport makes
aiohttp's request.remote return the advertised client address so login
lockout keys off the real tailnet IP.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import ssl
from typing import Callable

from aiohttp import web
from yarl import URL

log = logging.getLogger("study_hub")

# HAProxy PROXY protocol version 1: the line including CRLF is at most 107 bytes.
PROXY_V1_MAX = 107
_PROXY_PREFIX = b"PROXY "


def is_trusted_proxy_peer(peername: object) -> bool:
    """True if the TCP peer is allowed to send a trusted PROXY v1 header."""
    host = _peer_host(peername)
    if host is None:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped is not None and mapped.is_loopback


def _peer_host(peername: object) -> str | None:
    if peername is None:
        return None
    if isinstance(peername, (list, tuple)) and peername:
        return str(peername[0])
    if isinstance(peername, str):
        return peername
    return None


def parse_proxy_v1_line(line: bytes) -> tuple[str, int] | None:
    """Parse a PROXY v1 line without the trailing CRLF.

    Returns (src_addr, src_port), or None for PROXY UNKNOWN.
    Raises ValueError if the line is not valid PROXY v1.
    """
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("PROXY v1 line is not ASCII") from exc
    parts = text.split(" ")
    if len(parts) < 2 or parts[0] != "PROXY":
        raise ValueError(f"not a PROXY v1 line: {text!r}")
    family = parts[1]
    if family == "UNKNOWN":
        return None
    if family not in {"TCP4", "TCP6"} or len(parts) != 6:
        raise ValueError(f"invalid PROXY v1 line: {text!r}")
    src, dst, src_port_s, dst_port_s = parts[2], parts[3], parts[4], parts[5]
    try:
        src_ip = ipaddress.ip_address(src)
        dst_ip = ipaddress.ip_address(dst)
        src_port = int(src_port_s)
        dst_port = int(dst_port_s)
    except ValueError as exc:
        raise ValueError(f"invalid PROXY v1 addresses or ports: {text!r}") from exc
    if not (0 <= src_port <= 65535 and 0 <= dst_port <= 65535):
        raise ValueError(f"PROXY v1 port out of range: {text!r}")
    if family == "TCP4" and (src_ip.version != 4 or dst_ip.version != 4):
        raise ValueError(f"PROXY TCP4 requires IPv4 addresses: {text!r}")
    if family == "TCP6" and (src_ip.version != 6 or dst_ip.version != 6):
        raise ValueError(f"PROXY TCP6 requires IPv6 addresses: {text!r}")
    return (str(src_ip), src_port)


def split_proxy_preamble(buf: bytes) -> tuple[tuple[str, int] | None, bytes] | None:
    """Try to split a PROXY v1 preamble from the start of *buf*.

    Returns None if more bytes are needed. Returns (peer_or_None, remainder)
    when the decision is made: a complete PROXY line (peer is None for
    UNKNOWN) or data that cannot be a PROXY header (peer is None and
    remainder is the original buffer, to be treated as TLS).
    Raises ValueError for a complete but invalid PROXY line, or if the
    buffer exceeds the PROXY v1 size limit without a CRLF.
    """
    if not buf:
        return None
    if _PROXY_PREFIX.startswith(buf) and len(buf) < len(_PROXY_PREFIX):
        return None
    if buf.startswith(_PROXY_PREFIX):
        idx = buf.find(b"\r\n")
        if idx < 0:
            if len(buf) > PROXY_V1_MAX:
                raise ValueError("PROXY v1 header too long")
            return None
        if idx + 2 > PROXY_V1_MAX:
            raise ValueError("PROXY v1 header too long")
        peer = parse_proxy_v1_line(buf[:idx])
        return peer, buf[idx + 2 :]
    return None, buf


class _PeernameTransport:
    """Delegate to an inner transport but report an overridden peername."""

    def __init__(self, inner: asyncio.BaseTransport, peername: object) -> None:
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_peername", peername)

    def get_extra_info(self, name: str, default: object = None) -> object:
        if name == "peername":
            return self._peername
        return self._inner.get_extra_info(name, default)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


class _PeernameRewriteProtocol(asyncio.Protocol):
    def __init__(self, inner: asyncio.Protocol, peername: object) -> None:
        self._inner = inner
        self._peername = peername

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._inner.connection_made(_PeernameTransport(transport, self._peername))

    def connection_lost(self, exc: Exception | None) -> None:
        self._inner.connection_lost(exc)

    def data_received(self, data: bytes) -> None:
        self._inner.data_received(data)

    def eof_received(self) -> bool | None:
        return self._inner.eof_received()

    def pause_writing(self) -> None:
        pause = getattr(self._inner, "pause_writing", None)
        if pause is not None:
            pause()

    def resume_writing(self) -> None:
        resume = getattr(self._inner, "resume_writing", None)
        if resume is not None:
            resume()


class _ProxyPreambleProtocol(asyncio.Protocol):
    """Read an optional PROXY v1 line from a trusted peer, then start TLS."""

    def __init__(
        self,
        app_factory: Callable[[], asyncio.Protocol],
        ssl_context: ssl.SSLContext,
        header_timeout_sec: float = 5.0,
    ) -> None:
        self._app_factory = app_factory
        self._ssl_context = ssl_context
        self._header_timeout_sec = header_timeout_sec
        self._transport: asyncio.Transport | None = None
        self._peer: object = None
        self._trusted = False
        self._buf = bytearray()
        self._upgrade_task: asyncio.Task[None] | None = None
        self._timeout_handle: asyncio.TimerHandle | None = None
        self._handed_off = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]
        self._peer = transport.get_extra_info("peername")
        self._trusted = is_trusted_proxy_peer(self._peer)
        loop = asyncio.get_running_loop()
        self._timeout_handle = loop.call_later(self._header_timeout_sec, self._on_timeout)
        if not self._trusted:
            self._begin_upgrade(None)

    def data_received(self, data: bytes) -> None:
        if self._handed_off or self._transport is None:
            return
        self._buf.extend(data)
        if self._upgrade_task is not None:
            return
        if not self._trusted:
            return
        try:
            result = split_proxy_preamble(bytes(self._buf))
        except ValueError:
            log.warning("invalid PROXY v1 header from %s", self._peer)
            self._close()
            return
        if result is None:
            return
        override, leftover = result
        self._buf = bytearray(leftover)
        self._begin_upgrade(override)

    def connection_lost(self, exc: Exception | None) -> None:
        self._cancel_timeout()
        if self._upgrade_task is not None and not self._upgrade_task.done():
            self._upgrade_task.cancel()

    def _on_timeout(self) -> None:
        if self._upgrade_task is None:
            log.warning("timed out waiting for PROXY/TLS preamble from %s", self._peer)
            self._close()

    def _begin_upgrade(self, override: tuple[str, int] | None) -> None:
        if self._upgrade_task is not None:
            return
        self._cancel_timeout()
        self._upgrade_task = asyncio.get_running_loop().create_task(self._upgrade(override))

    async def _upgrade(self, override: tuple[str, int] | None) -> None:
        assert self._transport is not None
        loop = asyncio.get_running_loop()
        self._transport.pause_reading()
        leftover = bytes(self._buf)
        self._buf.clear()
        inner = self._app_factory()
        peername: object = override if override is not None else self._peer
        app_proto = _PeernameRewriteProtocol(inner, peername)
        waiter: asyncio.Future[None] = loop.create_future()
        # Private API: same SSLProtocol that loop.start_tls uses. We construct
        # it ourselves so leftover ClientHello bytes already read past the
        # PROXY line can be injected via data_received before the handshake.
        ssl_protocol = asyncio.sslproto.SSLProtocol(  # type: ignore[attr-defined]
            loop,
            app_proto,
            self._ssl_context,
            waiter,
            True,
            None,
            ssl_handshake_timeout=None,
            ssl_shutdown_timeout=None,
            call_connection_made=True,
        )
        self._transport.set_protocol(ssl_protocol)
        self._handed_off = True
        # Same order as asyncio.BaseEventLoop.start_tls: leftover bytes go into
        # the SSL incoming BIO before connection_made starts the handshake.
        if leftover:
            ssl_protocol._incoming.write(leftover)
        loop.call_soon(ssl_protocol.connection_made, self._transport)
        loop.call_soon(self._transport.resume_reading)
        try:
            await waiter
        except Exception:
            log.exception("TLS handshake after PROXY preamble failed (peer=%s)", self._peer)
            self._close()

    def _cancel_timeout(self) -> None:
        if self._timeout_handle is not None:
            self._timeout_handle.cancel()
            self._timeout_handle = None

    def _close(self) -> None:
        self._cancel_timeout()
        if self._transport is not None and not self._transport.is_closing():
            self._transport.close()


class ProxyProtocolTLSSite(web.BaseSite):
    """TLS TCP site that optionally accepts PROXY v1 from loopback peers."""

    __slots__ = ("_host", "_port", "_bound_port")

    def __init__(
        self,
        runner: web.BaseRunner,
        host: str,
        port: int,
        ssl_context: ssl.SSLContext,
        *,
        backlog: int = 128,
    ) -> None:
        if ssl_context is None:
            raise ValueError("ssl_context is required")
        super().__init__(runner, ssl_context=ssl_context, backlog=backlog)
        self._host = host
        self._port = port
        self._bound_port: int | None = None

    @property
    def port(self) -> int:
        if self._bound_port is not None:
            return self._bound_port
        return self._port

    @property
    def name(self) -> str:
        host = self._host or "0.0.0.0"
        return str(URL.build(scheme="https", host=host, port=self.port))

    async def start(self) -> None:
        await super().start()
        loop = asyncio.get_running_loop()
        app_factory = self._runner.server
        assert app_factory is not None
        ssl_context = self._ssl_context
        assert ssl_context is not None

        def protocol_factory() -> asyncio.Protocol:
            return _ProxyPreambleProtocol(app_factory, ssl_context)

        self._server = await loop.create_server(
            protocol_factory,
            host=self._host,
            port=self._port,
            backlog=self._backlog,
        )
        if self._server.sockets:
            self._bound_port = self._server.sockets[0].getsockname()[1]
        else:
            self._bound_port = self._port
