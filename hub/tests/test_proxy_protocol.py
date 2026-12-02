from __future__ import annotations

import asyncio
import sqlite3
import ssl
import subprocess
from pathlib import Path

import pytest
from aiohttp import web

from homebase.config import Config
from homebase.owner_plugin.proxy_protocol import (
    PROXY_V1_MAX,
    ProxyProtocolTLSSite,
    is_trusted_proxy_peer,
    parse_proxy_v1_line,
    split_proxy_preamble,
)
from homebase.owner_plugin.tls import make_ssl_context
from homebase.server import make_app


def test_parse_proxy_v1_tcp4() -> None:
    assert parse_proxy_v1_line(b"PROXY TCP4 203.0.113.10 127.0.0.1 54321 4443") == (
        "203.0.113.10",
        54321,
    )


def test_parse_proxy_v1_tcp6() -> None:
    assert parse_proxy_v1_line(b"PROXY TCP6 2001:db8::1 ::1 1234 443") == (
        "2001:db8::1",
        1234,
    )


def test_parse_proxy_v1_unknown() -> None:
    assert parse_proxy_v1_line(b"PROXY UNKNOWN") is None
    assert parse_proxy_v1_line(b"PROXY UNKNOWN extra ignored more") is None


def test_parse_proxy_v1_rejects_bad() -> None:
    with pytest.raises(ValueError):
        parse_proxy_v1_line(b"GET / HTTP/1.1")
    with pytest.raises(ValueError):
        parse_proxy_v1_line(b"PROXY TCP4 not-an-ip 127.0.0.1 1 2")
    with pytest.raises(ValueError):
        parse_proxy_v1_line(b"PROXY TCP4 203.0.113.10 127.0.0.1 70000 443")
    with pytest.raises(ValueError):
        parse_proxy_v1_line(b"PROXY TCP4 2001:db8::1 127.0.0.1 1 2")


def test_split_proxy_preamble_complete_and_partial() -> None:
    rest = b"\x16\x03\x01hello"
    line = b"PROXY TCP4 198.51.100.9 127.0.0.1 9 443\r\n"
    assert split_proxy_preamble(line + rest) == (("198.51.100.9", 9), rest)
    assert split_proxy_preamble(b"PRO") is None
    assert split_proxy_preamble(b"PROXY TCP4 198.51.100.9 127.0.0.1 9 443") is None
    assert split_proxy_preamble(rest) == (None, rest)
    assert split_proxy_preamble(b"PROXY UNKNOWN\r\n" + rest) == (None, rest)


def test_split_proxy_preamble_too_long() -> None:
    with pytest.raises(ValueError):
        split_proxy_preamble(b"PROXY " + b"A" * PROXY_V1_MAX)


def test_is_trusted_proxy_peer() -> None:
    assert is_trusted_proxy_peer(("127.0.0.1", 40000)) is True
    assert is_trusted_proxy_peer(("::1", 40000, 0, 0)) is True
    assert is_trusted_proxy_peer(("::ffff:127.0.0.1", 40000)) is True
    assert is_trusted_proxy_peer(("100.64.0.10", 443)) is False
    assert is_trusted_proxy_peer(("203.0.113.10", 1234)) is False
    assert is_trusted_proxy_peer(None) is False
    assert is_trusted_proxy_peer("not-an-ip") is False


def test_tls_proxy_protocol_defaults_off(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("HOMEBASE_TLS_PROXY_PROTOCOL", raising=False)
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_proxy_protocol is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("YES", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("", False),
    ],
)
def test_tls_proxy_protocol_from_env(monkeypatch, tmp_path: Path, value: str, expected: bool) -> None:
    monkeypatch.setenv("HOMEBASE_TLS_PROXY_PROTOCOL", value)
    monkeypatch.setenv("HOMEBASE_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_proxy_protocol is expected


def _make_cert(tmp_path: Path) -> tuple[Path, Path]:
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:homebase.example.com",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return cert, key


def _cfg(data_dir: Path, tools_dir: Path, cert: Path, key: Path, **overrides) -> Config:
    values = dict(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1", "localhost", "homebase.example.com"}),
        data_dir=data_dir,
        tools_dir=tools_dir,
        repo_root=data_dir,
        tls_cert=cert,
        tls_key=key,
        tls_port=0,
        tls_bind="127.0.0.1",
        tls_hostnames=frozenset({"homebase.example.com"}),
        tls_proxy_protocol=True,
    )
    values.update(overrides)
    return Config(**values)


def _client_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def _http_json(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    method: str,
    path: str,
    host: str,
    origin: str,
    payload: str,
) -> tuple[int, str]:
    body = payload.encode()
    request = (
        f"{method} {path} HTTP/1.1\r\n"
        f"Host: {host}\r\n"
        f"Origin: {origin}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n"
        "\r\n"
    ).encode() + body
    writer.write(request)
    await writer.drain()
    raw = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    head, _, rest = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode()
    status = int(status_line.split()[1])
    return status, rest.decode()


async def test_proxy_login_failure_records_advertised_ip(data_dir, tools_dir, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    cfg = _cfg(data_dir, tools_dir, cert, key)
    app = make_app(cfg)
    runner = web.AppRunner(app)
    await runner.setup()
    http_site = web.TCPSite(runner, "127.0.0.1", 0)
    await http_site.start()
    tls_site = ProxyProtocolTLSSite(runner, "127.0.0.1", 0, make_ssl_context(cert, key))
    await tls_site.start()
    try:
        http_host = f"127.0.0.1:{http_site.port}"
        reader, writer = await asyncio.open_connection("127.0.0.1", http_site.port)
        status, body = await _http_json(
            reader,
            writer,
            "POST",
            "/api/signup",
            http_host,
            f"http://{http_host}",
            '{"username":"alice","pin":"1234"}',
        )
        assert status == 201, body

        advertised = "203.0.113.50"
        reader, writer = await asyncio.open_connection("127.0.0.1", tls_site.port)
        writer.write(f"PROXY TCP4 {advertised} 127.0.0.1 54321 {tls_site.port}\r\n".encode())
        await writer.drain()
        await writer.start_tls(_client_ctx())
        tls_host = f"127.0.0.1:{tls_site.port}"
        status, body = await _http_json(
            reader,
            writer,
            "POST",
            "/api/login",
            tls_host,
            f"https://{tls_host}",
            '{"username":"alice","pin":"0000"}',
        )
        assert status == 401, body
        rows = sqlite3.connect(cfg.db_path).execute(
            "SELECT client_ip FROM auth_failures ORDER BY at"
        ).fetchall()
        assert rows == [(advertised,)]
    finally:
        await runner.cleanup()


async def test_proxy_direct_tls_records_loopback(data_dir, tools_dir, tmp_path: Path) -> None:
    cert, key = _make_cert(tmp_path)
    cfg = _cfg(data_dir, tools_dir, cert, key)
    app = make_app(cfg)
    runner = web.AppRunner(app)
    await runner.setup()
    http_site = web.TCPSite(runner, "127.0.0.1", 0)
    await http_site.start()
    tls_site = ProxyProtocolTLSSite(runner, "127.0.0.1", 0, make_ssl_context(cert, key))
    await tls_site.start()
    try:
        http_host = f"127.0.0.1:{http_site.port}"
        reader, writer = await asyncio.open_connection("127.0.0.1", http_site.port)
        status, body = await _http_json(
            reader,
            writer,
            "POST",
            "/api/signup",
            http_host,
            f"http://{http_host}",
            '{"username":"bob","pin":"1234"}',
        )
        assert status == 201, body

        reader, writer = await asyncio.open_connection(
            "127.0.0.1", tls_site.port, ssl=_client_ctx(), server_hostname="localhost"
        )
        tls_host = f"127.0.0.1:{tls_site.port}"
        status, body = await _http_json(
            reader,
            writer,
            "POST",
            "/api/login",
            tls_host,
            f"https://{tls_host}",
            '{"username":"bob","pin":"0000"}',
        )
        assert status == 401, body
        rows = sqlite3.connect(cfg.db_path).execute(
            "SELECT client_ip FROM auth_failures"
        ).fetchall()
        assert rows == [("127.0.0.1",)]
    finally:
        await runner.cleanup()
