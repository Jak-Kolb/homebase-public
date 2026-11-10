from __future__ import annotations

import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from study_hub.config import COOKIE_NAME, Config
from study_hub.server import (
    https_redirect_location,
    make_app,
    make_ssl_context,
    origin_ok,
    set_session_cookie,
    tls_listen_host,
)


def _cfg(data_dir: Path, tools_dir: Path, **overrides) -> Config:
    values = dict(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset(
            {"127.0.0.1", "100.64.0.10", "homebox.example.ts.net", "homebox", "studyhub.example.com"}
        ),
        data_dir=data_dir,
        tools_dir=tools_dir,
        repo_root=data_dir,
        tls_cert=data_dir / "dummy.crt",
        tls_key=data_dir / "dummy.key",
        tls_port=443,
        tls_hostnames=frozenset({"studyhub.example.com"}),
    )
    values.update(overrides)
    return Config(**values)


def _http_req(host: str, path_qs: str = "/login") -> SimpleNamespace:
    return SimpleNamespace(
        secure=False,
        scheme="http",
        host=host,
        rel_url=SimpleNamespace(path_qs=path_qs),
    )


def _https_req(host: str, path_qs: str = "/login") -> SimpleNamespace:
    return SimpleNamespace(
        secure=True,
        scheme="https",
        host=host,
        rel_url=SimpleNamespace(path_qs=path_qs),
    )


def test_tls_disabled_by_default(monkeypatch, tmp_path):
    monkeypatch.delenv("STUDY_HUB_TLS_CERT", raising=False)
    monkeypatch.delenv("STUDY_HUB_TLS_KEY", raising=False)
    monkeypatch.delenv("STUDY_HUB_TLS_PORT", raising=False)
    monkeypatch.delenv("STUDY_HUB_TLS_HOSTNAMES", raising=False)
    monkeypatch.delenv("STUDY_HUB_TLS_BIND", raising=False)
    monkeypatch.delenv("STUDY_HUB_TLS_PROXY_PROTOCOL", raising=False)
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_cert is None
    assert cfg.tls_key is None
    assert cfg.tls_enabled is False
    assert cfg.tls_port == 443
    assert cfg.tls_hostnames == frozenset({"studyhub.example.com"})
    assert cfg.tls_bind is None
    assert cfg.tls_proxy_protocol is False
    assert tls_listen_host(cfg, "100.64.0.10") == "100.64.0.10"


def test_tls_from_env(monkeypatch, tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("cert")
    key.write_text("key")
    monkeypatch.setenv("STUDY_HUB_TLS_CERT", str(cert))
    monkeypatch.setenv("STUDY_HUB_TLS_KEY", str(key))
    monkeypatch.setenv("STUDY_HUB_TLS_PORT", "8443")
    monkeypatch.setenv("STUDY_HUB_TLS_HOSTNAMES", "studyhub.example.com, extra.example")
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_cert == cert.resolve()
    assert cfg.tls_key == key.resolve()
    assert cfg.tls_enabled is True
    assert cfg.tls_port == 8443
    assert cfg.tls_hostnames == frozenset({"studyhub.example.com", "extra.example"})
    assert cfg.tls_bind is None


def test_tls_bind_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("STUDY_HUB_TLS_BIND", "127.0.0.1")
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_bind == "127.0.0.1"
    assert tls_listen_host(cfg, "100.64.0.10") == "127.0.0.1"


def test_tls_bind_blank_env_is_unset(monkeypatch, tmp_path):
    monkeypatch.setenv("STUDY_HUB_TLS_BIND", "  ")
    monkeypatch.setenv("STUDY_HUB_DATA_DIR", str(tmp_path / "data"))
    cfg = Config.from_env()
    assert cfg.tls_bind is None
    assert tls_listen_host(cfg, "100.64.0.10") == "100.64.0.10"


def test_tls_requires_both_cert_and_key(data_dir, tools_dir):
    assert _cfg(data_dir, tools_dir, tls_key=None).tls_enabled is False
    assert _cfg(data_dir, tools_dir, tls_cert=None).tls_enabled is False


def test_redirect_http_studyhub_to_https(data_dir, tools_dir):
    cfg = _cfg(data_dir, tools_dir)
    loc = https_redirect_location(_http_req("studyhub.example.com", "/login?next=/t/demo/"), cfg)
    assert loc == "https://studyhub.example.com/login?next=/t/demo/"


def test_redirect_skips_ip_and_homebox_names(data_dir, tools_dir):
    cfg = _cfg(data_dir, tools_dir)
    for host in ("100.64.0.10", "homebox.example.ts.net", "homebox"):
        assert https_redirect_location(_http_req(host), cfg) is None


def test_redirect_skips_port_8080(data_dir, tools_dir):
    cfg = _cfg(data_dir, tools_dir)
    assert https_redirect_location(_http_req("studyhub.example.com:8080"), cfg) is None
    assert https_redirect_location(_http_req("studyhub.example.com:80", "/health"), cfg) == (
        "https://studyhub.example.com/health"
    )


def test_redirect_skips_https_and_when_tls_disabled(data_dir, tools_dir):
    cfg = _cfg(data_dir, tools_dir)
    assert https_redirect_location(_https_req("studyhub.example.com"), cfg) is None
    disabled = _cfg(data_dir, tools_dir, tls_cert=None, tls_key=None)
    assert https_redirect_location(_http_req("studyhub.example.com"), disabled) is None


def test_make_ssl_context_requires_tls12(tmp_path):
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
            "/CN=localhost",
        ],
        check=True,
        capture_output=True,
    )
    ctx = make_ssl_context(cert, key)
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert ctx.protocol == ssl.PROTOCOL_TLS_SERVER


def test_cookie_secure_flag_follows_request_scheme(data_dir, tools_dir):
    cfg = _cfg(data_dir, tools_dir, tls_cert=None, tls_key=None)
    https_resp = web.Response()
    set_session_cookie(https_resp, "tok", cfg, SimpleNamespace(secure=True))
    assert bool(https_resp.cookies[COOKIE_NAME]["secure"])

    http_resp = web.Response()
    set_session_cookie(http_resp, "tok", cfg, SimpleNamespace(secure=False))
    assert not http_resp.cookies[COOKIE_NAME]["secure"]


def test_origin_ok_matches_request_scheme():
    https_ok = SimpleNamespace(
        headers={"Origin": "https://studyhub.example.com"},
        scheme="https",
        host="studyhub.example.com",
    )
    http_ok = SimpleNamespace(
        headers={"Origin": "http://100.64.0.10"},
        scheme="http",
        host="100.64.0.10",
    )
    mismatch = SimpleNamespace(
        headers={"Origin": "http://studyhub.example.com"},
        scheme="https",
        host="studyhub.example.com",
    )
    assert origin_ok(https_ok) is True
    assert origin_ok(http_ok) is True
    assert origin_ok(mismatch) is False


async def test_http_studyhub_middleware_redirects(data_dir, tools_dir, aiohttp_client):
    client = await aiohttp_client(make_app(_cfg(data_dir, tools_dir)))
    resp = await client.get(
        "/login?next=/t/demo/",
        headers={"Host": "studyhub.example.com"},
        allow_redirects=False,
    )
    assert resp.status == 308
    assert resp.headers["Location"] == "https://studyhub.example.com/login?next=/t/demo/"


async def test_http_ip_and_8080_not_redirected(data_dir, tools_dir, aiohttp_client):
    client = await aiohttp_client(make_app(_cfg(data_dir, tools_dir)))
    ip = await client.get("/login", headers={"Host": "100.64.0.10"}, allow_redirects=False)
    assert ip.status == 200
    named = await client.get("/login", headers={"Host": "homebox.example.ts.net"}, allow_redirects=False)
    assert named.status == 200
    extra = await client.get(
        "/login",
        headers={"Host": "studyhub.example.com:8080"},
        allow_redirects=False,
    )
    assert extra.status == 200


async def test_no_redirect_without_tls_config(data_dir, tools_dir, aiohttp_client):
    cfg = _cfg(data_dir, tools_dir, tls_cert=None, tls_key=None)
    client = await aiohttp_client(make_app(cfg))
    resp = await client.get("/login", headers={"Host": "studyhub.example.com"}, allow_redirects=False)
    assert resp.status == 200
