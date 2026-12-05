"""Personal chatbot setup (M8.8): cloud API wizard + local Ollama hardware/model helper.

Supports two paths when Ask isn't configured via HOMEBASE_LLM_URL / HOMEBASE_LLM_MODEL:
  1. Cloud API (OpenAI, Anthropic, Google Gemini, xAI, or any OpenAI-compatible URL) with an
     explicit disclosure that questions and matching note passages go to that provider.
  2. Local Ollama: checks Ollama installation/daemon, detects GPU memory (NVIDIA, AMD, Apple
     unified memory, or CPU-only fallback), filters a curated model catalog by available memory
     with safe headroom, and streams pull progress before saving Ollama as the Ask backend.

Secrets are persisted only to cfg.api_settings_path (mode 0600) and are never logged or echoed.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import aiohttp
from aiohttp import web

from homebase import ollama_web
from homebase.config import Config

log = logging.getLogger("homebase.chatbot_setup")

DEFAULT_OLLAMA_HOST = "http://127.0.0.1:11434"
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
CLOUD_DISCLOSURE = (
    "When you enable a cloud model, your questions and matching passages from your study notes "
    "are sent to that provider's servers."
)


@dataclass(frozen=True)
class HardwareInfo:
    vendor: str          # "nvidia" | "amd" | "apple" | "cpu"
    gpu_name: str        # human-readable GPU name, or "CPU only"
    vram_gb: float       # usable GPU memory in GiB (0.0 for CPU-only)
    ram_gb: float        # system RAM in GiB (0.0 if unknown)
    note: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "vendor": self.vendor,
            "gpu_name": self.gpu_name,
            "vram_gb": round(self.vram_gb, 1),
            "ram_gb": round(self.ram_gb, 1),
            "note": self.note,
        }


@dataclass(frozen=True)
class LocalModel:
    id: str
    label: str
    size_gb: float
    min_vram_gb: float
    recommended_context: str
    notes: str
    cpu_ok: bool = False
    min_ram_gb: float = 0.0

    def public(self, *, installed: bool = False) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "size_gb": self.size_gb,
            "min_vram_gb": self.min_vram_gb,
            "recommended_context": self.recommended_context,
            "notes": self.notes,
            "cpu_ok": self.cpu_ok,
            "installed": installed,
        }


# Curated local models filtered by detected VRAM (or RAM for CPU-only). Never list a model
# that will not fit the detected memory with safe headroom.
LOCAL_MODEL_CATALOG: tuple[LocalModel, ...] = (
    LocalModel(
        id="qwen3:32b",
        label="Qwen 3 32B",
        size_gb=20.0,
        min_vram_gb=22.0,
        recommended_context="32K–64K",
        notes="High-capacity reasoning and coding model for 24 GB+ GPUs.",
    ),
    LocalModel(
        id="gpt-oss:20b",
        label="gpt-oss 20B",
        size_gb=13.8,
        min_vram_gb=15.0,
        recommended_context="32K–64K (tight at 64K; not 128K on 16 GB)",
        notes="Faster and stronger at coding; fits 16 GB cards at 32K–64K context with tight headroom.",
    ),
    LocalModel(
        id="qwen3.5:9b",
        label="Qwen 3.5 9B",
        size_gb=6.6,
        min_vram_gb=8.0,
        recommended_context="up to 128K on 16 GB (32K on 8 GB)",
        notes="Smaller, fits a 128K context on 16 GB, and scores well on reasoning, STEM, and long context.",
    ),
    LocalModel(
        id="gemma4:12b",
        label="Gemma 4 12B",
        size_gb=8.5,
        min_vram_gb=10.5,
        recommended_context="32K–64K",
        notes="Solid backup model with balanced speed and quality.",
    ),
    LocalModel(
        id="qwen3:4b",
        label="Qwen 3 4B",
        size_gb=2.6,
        min_vram_gb=4.0,
        recommended_context="16K–32K",
        notes="Compact 4B model that fits 4–8 GB GPUs or an 8 GB+ CPU-only machine.",
        cpu_ok=True,
        min_ram_gb=8.0,
    ),
    LocalModel(
        id="llama3.2:3b",
        label="Llama 3.2 3B",
        size_gb=2.0,
        min_vram_gb=3.0,
        recommended_context="16K–32K",
        notes="Fast lightweight 3B model for small GPUs or modest CPU-only setups.",
        cpu_ok=True,
        min_ram_gb=6.0,
    ),
    LocalModel(
        id="qwen3:1.7b",
        label="Qwen 3 1.7B",
        size_gb=1.4,
        min_vram_gb=0.0,
        recommended_context="8K–16K",
        notes="Smallest general model; runs on CPU-only machines (expect slower replies).",
        cpu_ok=True,
        min_ram_gb=4.0,
    ),
)


def _run_cmd(argv: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def _read_system_ram_gb() -> float:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb / (1024 * 1024)
        except (OSError, ValueError, IndexError):
            pass
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and size > 0:
            return (pages * size) / (1024**3)
    except (OSError, ValueError, AttributeError):
        pass
    return 0.0


def _read_amd_sysfs_vram_gb(drm_root: Path = Path("/sys/class/drm")) -> float:
    best = 0.0
    if not drm_root.is_dir():
        return 0.0
    for path in sorted(drm_root.glob("card*/device/mem_info_vram_total")):
        try:
            total_bytes = int(path.read_text(encoding="utf-8").strip())
            gb = total_bytes / (1024**3)
            if gb > best:
                best = gb
        except (OSError, ValueError):
            continue
    return best


def detect_hardware(
    *,
    run_cmd: Callable[[list[str]], tuple[int, str]] | None = None,
    system: str | None = None,
    machine: str | None = None,
    ram_gb: float | None = None,
    amd_sysfs_gb: float | None = None,
) -> HardwareInfo:
    """Detect GPU memory (NVIDIA, AMD, Apple unified, or CPU-only fallback) without loading models."""
    runner = run_cmd or _run_cmd
    sys_name = (system or platform.system()).lower()
    arch = (machine or platform.machine()).lower()
    total_ram = _read_system_ram_gb() if ram_gb is None else float(ram_gb)

    # 1. NVIDIA via nvidia-smi (MiB -> GiB; pick the largest discrete GPU).
    rc, out = runner(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"])
    if rc == 0 and out:
        best_gb = 0.0
        best_name = "NVIDIA GPU"
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                try:
                    mib = float(parts[1])
                except ValueError:
                    continue
                gb = mib / 1024.0
                if gb > best_gb:
                    best_gb = gb
                    best_name = parts[0] or "NVIDIA GPU"
        if best_gb > 0:
            return HardwareInfo(vendor="nvidia", gpu_name=best_name, vram_gb=best_gb, ram_gb=total_ram)

    # 2. AMD ROCm via rocm-smi JSON, or Linux DRM sysfs fallback.
    rc, out = runner(["rocm-smi", "--showmeminfo", "vram", "--json"])
    if rc == 0 and out:
        try:
            parsed = json.loads(out)
        except ValueError:
            parsed = {}
        best_gb = 0.0
        if isinstance(parsed, dict):
            for entry in parsed.values():
                if not isinstance(entry, dict):
                    continue
                for key, val in entry.items():
                    if "total" in str(key).lower():
                        try:
                            gb = float(val) / (1024**3)
                            if gb > best_gb:
                                best_gb = gb
                        except (TypeError, ValueError):
                            continue
        if best_gb > 0:
            return HardwareInfo(vendor="amd", gpu_name="AMD Radeon GPU", vram_gb=best_gb, ram_gb=total_ram)
    sysfs_gb = _read_amd_sysfs_vram_gb() if amd_sysfs_gb is None else float(amd_sysfs_gb)
    if sysfs_gb >= 1.0:
        return HardwareInfo(vendor="amd", gpu_name="AMD GPU", vram_gb=sysfs_gb, ram_gb=total_ram)

    # 3. Apple Silicon unified memory (usable Metal GPU budget ~75% of unified RAM).
    if sys_name == "darwin" and arch in {"arm64", "aarch64"}:
        rc, out = runner(["sysctl", "-n", "hw.memsize"])
        unified_gb = total_ram
        if rc == 0 and out:
            try:
                unified_gb = int(out.splitlines()[0].strip()) / (1024**3)
            except ValueError:
                pass
        if unified_gb > 0:
            usable = unified_gb * 0.75
            return HardwareInfo(
                vendor="apple",
                gpu_name=f"Apple Silicon ({unified_gb:.0f} GB unified)",
                vram_gb=usable,
                ram_gb=unified_gb,
                note="Unified memory shared with macOS; ~75% is usable for local models.",
            )

    # 4. CPU-only fallback.
    note = (
        "No supported GPU detected; showing only small models that can reasonably run on CPU "
        "(expect slower responses)."
    )
    return HardwareInfo(vendor="cpu", gpu_name="CPU only", vram_gb=0.0, ram_gb=total_ram, note=note)


def recommend_models(hw: HardwareInfo, installed: set[str] | None = None) -> list[dict[str, Any]]:
    """Return curated models that fit the detected GPU VRAM (or CPU RAM fallback)."""
    have = set(installed or ())
    if hw.vram_gb >= 3.0:
        fitting = [m for m in LOCAL_MODEL_CATALOG if m.min_vram_gb <= hw.vram_gb]
    else:
        ram = hw.ram_gb if hw.ram_gb > 0 else 4.0
        fitting = [m for m in LOCAL_MODEL_CATALOG if m.cpu_ok and m.min_ram_gb <= ram]
        if not fitting:
            fitting = [m for m in LOCAL_MODEL_CATALOG if m.cpu_ok][-1:]
    return [m.public(installed=m.id in have) for m in fitting]


def ollama_install_steps(system: str | None = None) -> list[str]:
    sys_name = (system or platform.system()).lower()
    if sys_name == "darwin":
        return [
            "Install Ollama: brew install ollama  (or download from https://ollama.com/download)",
            "Start the local server: ollama serve",
            "Click Re-check below once Ollama is running.",
        ]
    return [
        "Install Ollama (Linux/WSL): curl -fsSL https://ollama.com/install.sh | sh",
        "Start the local server if not already running: ollama serve",
        "Click Re-check below once Ollama is running.",
    ]


def normalize_ollama_host(raw: str | None = None) -> str:
    host = (raw or os.environ.get("OLLAMA_HOST") or DEFAULT_OLLAMA_HOST).strip().rstrip("/")
    if not host:
        return DEFAULT_OLLAMA_HOST
    if "://" not in host:
        host = "http://" + host
    parsed = urlparse(host)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return DEFAULT_OLLAMA_HOST
    return host


def validate_custom_base_url(raw: str) -> tuple[str, bool]:
    """Validate an OpenAI-compatible base URL; return (normalized_base_with_slash, is_cloud)."""
    text = (raw or "").strip()
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Enter a valid http:// or https:// base URL (e.g. https://api.example.com/v1/).")
    if parsed.username or parsed.password:
        raise ValueError("Put credentials in the API key field, not in the URL.")
    host = parsed.hostname.lower()
    is_loopback = host == "localhost"
    if not is_loopback:
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = False
    if not is_loopback and parsed.scheme != "https":
        raise ValueError("Use https:// for remote OpenAI-compatible URLs (http:// is allowed for localhost only).")
    base = text.rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")]
    return base + "/", not is_loopback


def validate_ollama_model_name(raw: str) -> str:
    name = (raw or "").strip()
    if not MODEL_NAME_RE.fullmatch(name):
        raise ValueError("Invalid Ollama model name.")
    return name


async def detect_ollama(
    session: aiohttp.ClientSession,
    *,
    host: str | None = None,
    which: Callable[[str], str | None] | None = None,
    system: str | None = None,
) -> dict[str, Any]:
    """Check whether Ollama is installed and reachable, listing already-pulled local models."""
    base = normalize_ollama_host(host)
    which_fn = which or shutil.which
    installed = bool(which_fn("ollama"))
    running = False
    models: list[str] = []
    try:
        timeout = aiohttp.ClientTimeout(total=2.5)
        async with session.get(f"{base}/api/tags", timeout=timeout) as resp:
            if resp.status == 200:
                payload = await resp.json(content_type=None)
                if isinstance(payload, dict) and isinstance(payload.get("models"), list):
                    for item in payload["models"]:
                        if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"].strip():
                            models.append(item["name"].strip())
                running = True
                installed = True
    except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
        running = False
    return {
        "installed": installed,
        "running": running,
        "host": base,
        "installed_models": models,
        "install_steps": [] if running else ollama_install_steps(system),
    }


async def pull_ollama_model(
    session: aiohttp.ClientSession,
    model: str,
    *,
    host: str | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
) -> dict[str, Any]:
    """Stream `POST /api/pull` progress from local Ollama without touching real models in tests."""
    clean = validate_ollama_model_name(model)
    base = normalize_ollama_host(host)
    last_status = "starting"
    saw_success = False
    timeout = aiohttp.ClientTimeout(total=None, sock_read=300)
    try:
        async with session.post(f"{base}/api/pull", json={"name": clean, "stream": True}, timeout=timeout) as resp:
            if resp.status != 200:
                text = (await resp.text())[:300].strip()
                raise RuntimeError(text or f"Ollama pull failed ({resp.status}).")
            buf = bytearray()
            async for chunk in resp.content.iter_any():
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    raw_line = bytes(buf[:idx]).strip()
                    del buf[: idx + 1]
                    if not raw_line:
                        continue
                    try:
                        event = json.loads(raw_line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("error"):
                        raise RuntimeError(str(event["error"])[:300])
                    status = str(event.get("status") or last_status)
                    last_status = status
                    total = event.get("total")
                    completed = event.get("completed")
                    percent = None
                    if isinstance(total, (int, float)) and total > 0 and isinstance(completed, (int, float)):
                        percent = max(0, min(100, int(round(100.0 * completed / total))))
                    if status.lower() == "success":
                        saw_success = True
                    update = {
                        "status": status,
                        "completed": completed if isinstance(completed, (int, float)) else None,
                        "total": total if isinstance(total, (int, float)) else None,
                        "percent": percent,
                    }
                    if on_progress is not None:
                        res = on_progress(update)
                        if hasattr(res, "__await__"):
                            await res
            if buf.strip():
                try:
                    event = json.loads(buf.strip())
                    if isinstance(event, dict):
                        if event.get("error"):
                            raise RuntimeError(str(event["error"])[:300])
                        if str(event.get("status") or "").lower() == "success":
                            saw_success = True
                            last_status = "success"
                except ValueError:
                    pass
    except (TimeoutError, aiohttp.ClientError) as exc:
        raise RuntimeError(f"Couldn't reach Ollama at {base}.") from exc
    if not saw_success:
        raise RuntimeError(f"Ollama pull ended before finishing ({last_status}).")
    return {"model": clean, "status": "success", "host": base}


# --------------------------------------------------------------------------- HTTP handlers (admin-only)


async def handle_setup_status(request: web.Request, cfg: Config) -> web.Response:
    from homebase import chat

    session = await chat._http(request.app, cfg)
    hw = await asyncio.to_thread(detect_hardware)
    ollama = await detect_ollama(session)
    ollama["manage"] = await asyncio.to_thread(
        lambda: request.app[ollama_web.INSTALLER]().state(ollama_present=ollama["installed"] or ollama["running"]))
    recommended = recommend_models(hw, set(ollama["installed_models"]))
    saved = chat.load_api_settings(cfg)
    active = chat.resolve_ask_backend(cfg)
    return web.json_response({
        "configured": chat.is_ask_configured(cfg),
        "active": {
            "source": active["source"],
            "provider": active["provider"],
            "model": active["model"],
            "is_cloud": active["is_cloud"],
        } if active else None,
        "saved": chat.public_api_settings(cfg),
        "disclosure": CLOUD_DISCLOSURE,
        "providers": chat.setup_provider_choices(),
        "hardware": hw.public(),
        "ollama": ollama,
        "recommended_models": recommended,
        "cloud_disclosure_accepted": bool(saved.get("cloud_disclosure_accepted")),
    })


async def handle_setup_cloud_test(request: web.Request, cfg: Config) -> web.Response:
    from homebase import chat

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="request body must be a JSON object")
    provider_id = str(body.get("provider") or "").strip().lower()
    if provider_id not in chat.CLOUD_PROVIDER_IDS:
        raise web.HTTPBadRequest(text="Pick a supported provider (OpenAI, Anthropic, Gemini, xAI, or Custom).")
    base_url = None
    is_cloud = True
    if provider_id == "custom":
        try:
            base_url, is_cloud = validate_custom_base_url(str(body.get("base_url") or ""))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
    key = str(body.get("api_key") or "").strip()
    old = chat.load_api_settings(cfg)
    if not key and old.get("provider") == provider_id and old.get("api_key"):
        key = old["api_key"]
    if not key:
        if is_cloud:
            raise web.HTTPBadRequest(text="Paste your API key to test the connection.")
    elif not chat.API_KEY_SHAPE.fullmatch(key):
        raise web.HTTPBadRequest(text="That doesn't look like an API key: paste just the key.")
    models = await chat.fetch_api_models(request.app, cfg, provider_id, key, base_url=base_url)
    default_model = chat.pick_provider_model(provider_id, models)
    return web.json_response({
        "ok": True,
        "provider": provider_id,
        "models": models,
        "default_model": default_model,
        "is_cloud": is_cloud,
        "disclosure": CLOUD_DISCLOSURE if is_cloud else "",
    })


async def handle_setup_cloud_save(request: web.Request, cfg: Config) -> web.Response:
    from homebase import chat

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="request body must be a JSON object")
    provider_id = str(body.get("provider") or "").strip().lower()
    if provider_id not in chat.CLOUD_PROVIDER_IDS:
        raise web.HTTPBadRequest(text="Pick a supported provider (OpenAI, Anthropic, Gemini, xAI, or Custom).")
    base_url = None
    is_cloud = True
    if provider_id == "custom":
        try:
            base_url, is_cloud = validate_custom_base_url(str(body.get("base_url") or ""))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
    if is_cloud and body.get("disclosure_accepted") is not True:
        raise web.HTTPBadRequest(text=f"Confirm cloud disclosure first: {CLOUD_DISCLOSURE}")
    old = chat.load_api_settings(cfg)
    key = str(body.get("api_key") or "").strip()
    if not key and old.get("provider") == provider_id and old.get("api_key"):
        key = old["api_key"]
    if is_cloud and not key:
        raise web.HTTPBadRequest(text="Paste your API key.")
    if key and not chat.API_KEY_SHAPE.fullmatch(key):
        raise web.HTTPBadRequest(text="That doesn't look like an API key: paste just the key.")
    models = await chat.fetch_api_models(request.app, cfg, provider_id, key, base_url=base_url)
    model = str(body.get("model") or "").strip()
    if model not in models:
        model = chat.pick_provider_model(provider_id, models)
    settings: dict[str, Any] = {
        "provider": provider_id,
        "api_key": key,
        "model": model,
        "use_for_ask": True,
        "cloud_disclosure_accepted": bool(is_cloud),
    }
    if base_url:
        settings["base_url"] = base_url
    chat._write_api_settings(cfg, settings)
    return web.json_response({
        "ok": True,
        "configured": True,
        "models": models,
        **chat.public_api_settings(cfg),
    })


async def handle_setup_ollama_select(request: web.Request, cfg: Config) -> web.Response:
    from homebase import chat

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="request body must be a JSON object")
    try:
        model = validate_ollama_model_name(str(body.get("model") or ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    host = normalize_ollama_host()
    settings = {
        "provider": "ollama",
        "api_key": "",
        "model": model,
        "base_url": host + "/v1/",
        "use_for_ask": True,
        "cloud_disclosure_accepted": False,
    }
    chat._write_api_settings(cfg, settings)
    return web.json_response({"ok": True, "configured": True, **chat.public_api_settings(cfg)})


async def handle_setup_ollama_pull(request: web.Request, cfg: Config) -> web.StreamResponse:
    from homebase import chat

    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="request body must be a JSON object")
    try:
        model = validate_ollama_model_name(str(body.get("model") or ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from None
    host = normalize_ollama_host()
    session = await chat._http(request.app, cfg)

    response = web.StreamResponse(
        status=200,
        headers={"Content-Type": "application/x-ndjson; charset=utf-8", "Cache-Control": "no-store"},
    )
    await response.prepare(request)

    async def send(obj: dict[str, Any]) -> None:
        await response.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    try:
        await pull_ollama_model(session, model, host=host, on_progress=lambda u: send({"t": "progress", **u}))
        settings = {
            "provider": "ollama",
            "api_key": "",
            "model": model,
            "base_url": host + "/v1/",
            "use_for_ask": True,
            "cloud_disclosure_accepted": False,
        }
        chat._write_api_settings(cfg, settings)
        await send({"t": "done", "configured": True, "model": model, "provider": "ollama"})
    except Exception as exc:
        await send({"t": "error", "error": str(exc)[:300]})
    return response


async def handle_setup_clear(request: web.Request, cfg: Config) -> web.Response:
    from homebase import chat

    chat.forget_api_settings(cfg)
    return web.json_response({"ok": True, "configured": chat.is_ask_configured(cfg)})
