"""homebox_status: fixed commands only, short timeouts, failures reported instead of raised."""

from __future__ import annotations

import json
import subprocess

import pytest

from study_hub.mcp_tools import ToolContext, ops

SYSTEMCTL_SHOW = "\n\n".join(
    [
        "Id=study-hub.service\nActiveState=active\nSubState=running\nResult=success\nUnitFileState=enabled\nActiveEnterTimestamp=Tue",
        "Id=b2t-viewer.service\nActiveState=failed\nSubState=failed\nResult=exit-code\nUnitFileState=enabled\nActiveEnterTimestamp=",
        "Id=cache-prune.timer\nActiveState=active\nSubState=waiting\nResult=success\nUnitFileState=enabled\nNextElapseUSecRealtime=Tue 2026-12-01\nLastTriggerUSec=",
    ]
)


class FakeRun:
    def __init__(self):
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        assert kwargs.get("timeout") and kwargs["timeout"] <= 10
        assert not kwargs.get("shell")
        out = ""
        if args[0] == "systemctl" and args[2] == "show":
            out = SYSTEMCTL_SHOW
        elif args[0] == "systemctl":
            out = "b2t-viewer.service loaded failed failed B2T viewer\n"
        elif "--query-gpu" in " ".join(args):
            out = "0, NVIDIA GeForce RTX 5070 Ti, 97, 14000, 16303, 88\n"
        elif "--query-compute-apps" in " ".join(args):
            out = "4242, /home/u/code/.venv/bin/python, 13000\n"
        return subprocess.CompletedProcess(args, 0, out, "")


@pytest.fixture
def fake(monkeypatch):
    run = FakeRun()
    monkeypatch.setattr(ops.subprocess, "run", run)
    monkeypatch.setattr(ops, "_nvidia_smi", lambda: "/usr/bin/nvidia-smi")
    monkeypatch.setattr(ops, "site", lambda url: {"url": url, "status": 200, "ok": True, "ms": 5})
    return run


def test_status_sections_and_problems(fake):
    text, err = ops.tool_homebox_status(ToolContext(notes=None), {})
    assert not err
    data = json.loads(text)
    assert data["host"]["memory_gib"]["total"] > 0 and "/" in data["host"]["disk"]
    assert data["gpu"]["processes"] == [{"pid": 4242, "name": "python", "mem_mib": 13000.0}]
    units = data["systemd"]["units"]
    assert units["study-hub.service"]["active"] == "active"
    assert units["cache-prune.timer"]["next"].startswith("Tue")
    assert data["systemd"]["failed"] == ["b2t-viewer.service"]
    assert "b2t-viewer.service is failed" in data["problems"]
    assert "b2t-viewer.service failed" not in data["problems"]
    assert any(p.startswith("GPU 0") for p in data["problems"])
    # every command is from the fixed list
    for args, _ in fake.calls:
        assert args[0] in ("systemctl", "/usr/bin/nvidia-smi")


def test_status_survives_broken_commands(monkeypatch):
    def boom(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 5)

    monkeypatch.setattr(ops.subprocess, "run", boom)
    monkeypatch.setattr(ops, "_nvidia_smi", lambda: None)
    monkeypatch.setattr(ops, "site", lambda url: {"url": url, "ok": False, "error": "URLError"})
    text, err = ops.tool_homebox_status(ToolContext(notes=None), {})
    assert not err
    data = json.loads(text)
    assert data["gpu"] == {"available": False, "error": "nvidia-smi not found"}
    assert "error" in data["systemd"]
    assert len([p for p in data["problems"] if "unreachable" in p]) == 2
