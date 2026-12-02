"""Ops tool: homebox_status, an agent-callable version of Jak's `jakstatus` script (~/.local/bin/jakstatus).

Read-only. It takes no arguments, runs a fixed set of commands (systemctl --user, nvidia-smi) with
short timeouts, reads /proc, and probes the two public HTTPS sites. Nothing from the caller reaches a
command line. GPU processes are reported by executable name, pid and memory only (no command lines).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from study_hub.api_tokens import OPS_READ
from study_hub.mcp_tools import McpTool, ToolContext

CMD_TIMEOUT_S = 5
HTTP_TIMEOUT_S = 5
UNITS = (
    "study-hub.service",
    "homebox-llm-api.service",
    "ollama.service",
    "homebox-edge-caddy.service",
    "homebox-edge-router.service",
    "b2t-viewer.service",
    "cache-prune.timer",
    "homebox-certs-renew.timer",
)
SITES = ("https://studyhub.example.com", "https://b2t.example.com")
CODE_DIR = Path.home() / "code"


def _run(args: list[str]) -> str:
    out = subprocess.run(args, capture_output=True, text=True, timeout=CMD_TIMEOUT_S, check=False)
    if out.returncode and not out.stdout:
        raise RuntimeError((out.stderr or f"exit {out.returncode}").strip()[:200])
    return out.stdout


def _nvidia_smi() -> str | None:
    return shutil.which("nvidia-smi") or next(
        (p for p in ("/usr/lib/wsl/lib/nvidia-smi", "/usr/bin/nvidia-smi") if Path(p).exists()), None)


def _num(text):
    try:
        return round(float(text), 1)
    except (TypeError, ValueError):
        return None


def host() -> dict:
    up = float(Path("/proc/uptime").read_text().split()[0])
    load = os.getloadavg()
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            mem[key] = int(rest.split()[0]) / 1024 / 1024  # GiB
    out = {
        "uptime_h": round(up / 3600, 1),
        "load_1_5_15": [round(x, 2) for x in load],
        "cpus": os.cpu_count(),
        "memory_gib": {"total": round(mem.get("MemTotal", 0), 1),
                       "used": round(mem.get("MemTotal", 0) - mem.get("MemAvailable", 0), 1),
                       "available": round(mem.get("MemAvailable", 0), 1),
                       "swap_used": round(mem.get("SwapTotal", 0) - mem.get("SwapFree", 0), 1)},
    }
    disks = {}
    root_dev = os.stat("/").st_dev
    for label, path in (("/", Path("/")), ("~/code", CODE_DIR)):
        if not path.exists():
            continue
        usage = shutil.disk_usage(path)
        disks[label] = {"size_gib": round(usage.total / 2**30), "used_gib": round(usage.used / 2**30),
                        "free_gib": round(usage.free / 2**30), "used_pct": round(100 * usage.used / usage.total, 1)}
        if label != "/":
            disks[label]["same_filesystem_as_root"] = os.stat(path).st_dev == root_dev
    out["disk"] = disks
    return out


def gpu() -> dict:
    exe = _nvidia_smi()
    if not exe:
        return {"available": False, "error": "nvidia-smi not found"}
    fmt = "--format=csv,noheader,nounits"
    gpus = []
    for line in _run([exe, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu", fmt]).splitlines():
        cols = [c.strip() for c in line.split(",")]
        if len(cols) >= 6:
            gpus.append({"index": int(cols[0]), "name": cols[1][:60], "util_pct": _num(cols[2]),
                         "mem_used_mib": _num(cols[3]), "mem_total_mib": _num(cols[4]), "temp_c": _num(cols[5])})
    procs = []
    try:
        for line in _run([exe, "--query-compute-apps=pid,process_name,used_memory", fmt]).splitlines():
            cols = [c.strip() for c in line.split(",")]
            if len(cols) >= 3 and cols[0].isdigit():
                procs.append({"pid": int(cols[0]), "name": Path(cols[1]).name[:60], "mem_mib": _num(cols[2])})
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        pass
    note = None
    if not procs and any((g["mem_used_mib"] or 0) > 1500 for g in gpus):
        note = "GPU memory is in use but WSL hides the processes; see gpu_status for b2t job locks."
    return {"available": True, "gpus": gpus, "processes": procs, "note": note}


def units() -> dict:
    props = "Id,ActiveState,SubState,Result,UnitFileState,ActiveEnterTimestamp,NextElapseUSecRealtime,LastTriggerUSec"
    text = _run(["systemctl", "--user", "show", "--no-pager", f"--property={props}", *UNITS])
    states = {}
    for block in text.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        uid = fields.get("Id")
        if not uid:
            continue
        entry = {"active": fields.get("ActiveState"), "sub": fields.get("SubState"),
                 "enabled": fields.get("UnitFileState") or None}
        if fields.get("Result") not in (None, "", "success"):
            entry["result"] = fields["Result"]
        if uid.endswith(".timer"):
            entry["last"] = fields.get("LastTriggerUSec") or None
            entry["next"] = fields.get("NextElapseUSecRealtime") or None
        elif fields.get("ActiveEnterTimestamp"):
            entry["since"] = fields["ActiveEnterTimestamp"]
        states[uid] = entry
    failed_text = _run(["systemctl", "--user", "list-units", "--failed", "--plain", "--no-legend", "--no-pager"])
    failed = [line.split()[0] for line in failed_text.splitlines() if line.strip()]
    return {"units": states, "failed": failed}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def site(url: str) -> dict:
    opener = urllib.request.build_opener(_NoRedirect)
    started = time.monotonic()
    try:
        with opener.open(urllib.request.Request(url, method="HEAD"), timeout=HTTP_TIMEOUT_S) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        code = exc.code
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return {"url": url, "ok": False, "error": type(exc).__name__}
    return {"url": url, "status": code, "ok": code < 500, "ms": round((time.monotonic() - started) * 1000)}


def collect() -> dict:
    sections = {"host": host, "gpu": gpu, "systemd": units}
    result: dict = {"checked": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    with ThreadPoolExecutor(max_workers=len(sections) + len(SITES)) as pool:
        futures = {name: pool.submit(fn) for name, fn in sections.items()}
        site_futures = [pool.submit(site, url) for url in SITES]
        for name, fut in futures.items():
            try:
                result[name] = fut.result(timeout=CMD_TIMEOUT_S + 3)
            except Exception as exc:  # noqa: BLE001
                result[name] = {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        result["https"] = []
        for fut in site_futures:
            try:
                result["https"].append(fut.result(timeout=HTTP_TIMEOUT_S + 3))
            except Exception as exc:  # noqa: BLE001
                result["https"].append({"ok": False, "error": type(exc).__name__})
    problems = []
    sysd = result.get("systemd") or {}
    for uid, st in (sysd.get("units") or {}).items():
        if st.get("active") not in ("active", "activating"):
            problems.append(f"{uid} is {st.get('active')}")
    problems += [f"{u} failed" for u in sysd.get("failed") or [] if f"{u} is failed" not in problems]
    for disk, d in ((result.get("host") or {}).get("disk") or {}).items():
        if d.get("used_pct", 0) >= 90:
            problems.append(f"disk {disk} {d['used_pct']}% full")
    for g in (result.get("gpu") or {}).get("gpus") or []:
        if (g.get("temp_c") or 0) >= 85:
            problems.append(f"GPU {g['index']} at {g['temp_c']} C")
    problems += [f"{s.get('url')} unreachable or 5xx" for s in result["https"] if not s.get("ok")]
    result["problems"] = problems
    return result


def tool_homebox_status(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    result = collect()
    ctx.meta["results"] = len(result["problems"])
    return json.dumps(result, indent=1), False


TOOLS = [
    McpTool(
        name="homebox_status",
        title="homebox health",
        description="One-call health check of Jak's PC (homebox): uptime, load, memory, disk use of / and ~/code, GPU "
        "utilization/memory/temperature and compute processes, the state of its services (study-hub, homebox-llm-api, "
        "ollama, edge caddy and router, b2t-viewer, cache-prune and cert timers), any failed user units, and whether "
        "studyhub/b2t.example.com answer. 'problems' lists anything wrong. Use it before starting heavy work, when a "
        "service seems down, or to answer 'is homebox ok / busy'. Read-only; takes a few seconds.",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        func=tool_homebox_status,
        scope=OPS_READ,
    ),
]
