"""Shared helpers for core MCP tests: a config with MCP on and no plugins, and a JSON-RPC call."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from homebase.config import Config

LOOPBACK_HOST = "127.0.0.1:8811"
LOOPBACK = {"Host": LOOPBACK_HOST}


def make_cfg(tmp_path: Path, **overrides) -> Config:
    cfg = Config(
        bind_host="127.0.0.1",
        bind_port=8080,
        allowed_hosts=frozenset({"127.0.0.1"}),
        data_dir=tmp_path / "data",
        tools_dir=tmp_path / "tools",
        repo_root=tmp_path,
        mcp_on=True,
        plugins=(),
    )
    return replace(cfg, **overrides)


async def rpc(mcp, token: str, method: str, params: dict | None = None, host: dict | None = None,
              extra: dict | None = None):
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json", **(host or LOOPBACK),
               **(extra or {})}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return await mcp.post("/mcp", json=body, headers=headers)
