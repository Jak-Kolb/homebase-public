"""HTTPS for the owner's install: an opt-in TLS listener (optionally behind an SNI router that sends
PROXY v1), certificate reload on SIGHUP, and a redirect to HTTPS for the configured hostnames.
The public core leaves TLS to a reverse proxy."""

from __future__ import annotations

import asyncio
import logging
import signal
import ssl
from pathlib import Path

from aiohttp import web

from homebase.config import Config
from homebase.owner_plugin.proxy_protocol import ProxyProtocolTLSSite
from homebase.server import hostname_of

log = logging.getLogger("homebase.tls")


def host_header_port(request: web.Request) -> int | None:
    host = request.host
    if host.startswith("[") and "]" in host:
        rest = host[host.index("]") + 1 :]
        if rest.startswith(":"):
            try:
                return int(rest[1:])
            except ValueError:
                return None
        return None
    if host.count(":") == 1:
        _, maybe_port = host.rsplit(":", 1)
        if maybe_port.isdigit():
            return int(maybe_port)
    return None


def https_redirect_location(request: web.Request, cfg: Config) -> str | None:
    """Return a 308 Location if this plain-HTTP request should move to HTTPS.

    Redirects are opt-in (cert and key must be configured) and apply only to
    hostnames in cfg.tls_hostnames on the default HTTP port (missing or 80).
    Requests by IP, homebox names, or extra ports such as 8080 stay on HTTP.
    """
    if not cfg.tls_enabled:
        return None
    if request.secure or request.scheme == "https":
        return None
    host = hostname_of(request)
    if host not in cfg.tls_hostnames:
        return None
    port = host_header_port(request)
    if port is not None and port != 80:
        return None
    path = request.rel_url.path_qs
    if not path.startswith("/"):
        path = "/" + path
    return f"https://{host}{path}"


def make_ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    return ctx


def tls_listen_host(cfg: Config, http_host: str) -> str:
    """Address for the HTTPS listener; defaults to the HTTP bind host."""
    return cfg.tls_bind or http_host




def redirect_guard(request: web.Request, cfg: Config) -> None:
    location = https_redirect_location(request, cfg)
    if location is not None:
        raise web.HTTPPermanentRedirect(location=location)


async def start_tls_site(runner: web.AppRunner, cfg: Config) -> list[str]:
    if not cfg.tls_enabled:
        return []
    ssl_ctx = make_ssl_context(cfg.tls_cert, cfg.tls_key)
    host = tls_listen_host(cfg, cfg.bind_host)
    if cfg.tls_proxy_protocol:
        await ProxyProtocolTLSSite(runner, host, cfg.tls_port, ssl_ctx).start()
    else:
        await web.TCPSite(runner, host, cfg.tls_port, ssl_context=ssl_ctx).start()

    def _reload_cert() -> None:
        try:
            ssl_ctx.load_cert_chain(certfile=str(cfg.tls_cert), keyfile=str(cfg.tls_key))
            log.info("reloaded TLS certificate from %s", cfg.tls_cert)
        except Exception:
            log.exception("failed to reload TLS certificate")

    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, _reload_cert)
    except (NotImplementedError, RuntimeError):
        log.warning("SIGHUP cert reload is not available on this platform")
    return [f"https://{host}:{cfg.tls_port}/"]
