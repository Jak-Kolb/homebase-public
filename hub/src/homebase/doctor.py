"""homebase doctor: check this install and say exactly how to fix what's wrong.

    homebase doctor            every check (the model check asks the model server for its model list)
    homebase doctor --offline  skip anything that talks to the network

Exit status 1 if any check fails. Safe to run any time, including while the hub runs; it never loads
a model (it only lists them).
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import shutil
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

OK, WARN, FAIL = "ok", "warn", "fail"


@dataclass
class Check:
    status: str
    name: str
    message: str
    fix: str = ""


def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_data_dir(cfg) -> Check:
    path: Path = cfg.data_dir
    if str(path).startswith("/mnt/") and len(path.parts) > 2 and len(path.parts[2]) == 1:
        return Check(WARN, "data folder", f"{path} is on a Windows drive (slow, and file permissions don't apply).",
                     "Use a Linux-side folder, e.g. HOMEBASE_DATA_DIR=~/.local/share/homebase")
    try:
        if not path.exists():
            path.mkdir(parents=True)
            path.chmod(0o700)
        probe = path / ".doctor-write-test"
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        return Check(FAIL, "data folder", f"{path} is not writable ({exc.strerror}).",
                     "Set HOMEBASE_DATA_DIR to a folder you own.")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return Check(WARN, "data folder", f"{path} can be read by other users (mode {mode:o}).", f"chmod 700 {path}")
    return Check(OK, "data folder", str(path))


def check_owner(cfg) -> Check:
    if not cfg.db_path.exists():
        return Check(FAIL, "owner account", "No owner yet (no database).", "homebase create-owner YOUR-NAME")
    from homebase.auth import Auth
    from homebase.db import Database

    db = Database(cfg.db_path)
    try:
        has = Auth(db, cfg).has_owner()
    finally:
        db.close()
    if not has:
        return Check(FAIL, "owner account", "No owner yet.", "homebase create-owner YOUR-NAME")
    return Check(OK, "owner account", "set")


def _listening(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _next_free(host: str, port: int) -> int | None:
    for candidate in range(port + 1, port + 50):
        if not _listening(host, candidate):
            return candidate
    return None


def check_port(cfg) -> Check:
    host, port = cfg.bind_host, cfg.bind_port
    if not _listening(host, port):
        return Check(OK, "web port", f"{host}:{port} is free")
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=3) as resp:
            if resp.status == 200 and b"ok" in resp.read(200).lower():
                return Check(OK, "web port", f"homebase is running at http://{host}:{port}/")
    except (OSError, urllib.error.URLError, ValueError):
        pass
    nxt = _next_free(host, port)
    return Check(FAIL, "web port", f"{host}:{port} is used by another program.",
                 f"HOMEBASE_PORT={nxt}" if nxt else "Set HOMEBASE_PORT to a free port.")


def check_binding(cfg) -> Check:
    if os.environ.get("HOMEBASE_CONTAINER") == "1":
        return Check(OK, "network", "inside a container; docker-compose publishes it on 127.0.0.1 only")
    if _is_loopback(cfg.bind_host):
        return Check(OK, "network", f"only this machine can reach it ({cfg.bind_host})")
    return Check(WARN, "network", f"listening on {cfg.bind_host}, beyond this machine, over plain HTTP.",
                 "Put a reverse proxy with HTTPS in front (docs/reverse-proxy.md), or bind 127.0.0.1.")


def _models_url(chat_url: str) -> str:
    base = chat_url.rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if base.endswith(suffix):
            return base[: -len(suffix)] + "/models"
    return base + "/models"


def check_model(cfg, offline: bool) -> Check:
    if not cfg.llm_url or not cfg.llm_model:
        from homebase.chat import resolve_ask_backend

        saved = resolve_ask_backend(cfg)
        if saved:
            return Check(OK, "model", f"{saved['model']} via {saved['provider']} (personal chatbot setup)")
        return Check(WARN, "model", "No model set, so Ask is off (optional).",
                     "Open any Ask panel to run Set up personal chatbot, or set HOMEBASE_LLM_URL and HOMEBASE_LLM_MODEL.")
    if offline:
        return Check(OK, "model", f"{cfg.llm_model} at {cfg.llm_url} (not checked: --offline)")
    headers = {}
    try:
        key = cfg.llm_key_file.read_text(encoding="utf-8").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
    except OSError:
        pass
    url = _models_url(cfg.llm_url)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10) as resp:
            listed = json.loads(resp.read(1_000_000) or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return Check(FAIL, "model", f"The model server refused the API key ({exc.code}).",
                         f"Put the right key in {cfg.llm_key_file}")
        return Check(FAIL, "model", f"The model server answered {exc.code} at {url}.", "Check HOMEBASE_LLM_URL.")
    except (OSError, urllib.error.URLError, ValueError) as exc:
        return Check(FAIL, "model", f"Couldn't reach the model server at {url} ({exc}).",
                     "Start it (e.g. `ollama serve`) or fix HOMEBASE_LLM_URL.")
    names = {str(m.get("id") or m.get("name") or "") for m in listed.get("data") or listed.get("models") or []}
    if names and cfg.llm_model not in names:
        return Check(WARN, "model", f"{cfg.llm_model} is not in the server's model list.",
                     f"ollama pull {cfg.llm_model}   (or set HOMEBASE_LLM_MODEL to one of: {', '.join(sorted(names)[:8])})")
    return Check(OK, "model", f"{cfg.llm_model} at {cfg.llm_url}")


def check_ocr() -> Check:
    try:
        import rapidocr_onnxruntime  # noqa: F401
    except Exception as exc:  # noqa: BLE001 - any import problem means OCR is off
        return Check(WARN, "OCR", f"OCR is off ({type(exc).__name__}); scanned PDFs and images won't be searchable.",
                     "uv sync (reinstall), or ignore if you only upload text documents.")
    return Check(OK, "OCR", "RapidOCR available")


def check_libreoffice() -> Check:
    if shutil.which("soffice") or shutil.which("libreoffice"):
        return Check(OK, "LibreOffice", "available (.doc, .ppt and OpenDocument files are indexed)")
    return Check(WARN, "LibreOffice", "not installed: .doc, .ppt and OpenDocument files are stored but not searchable.",
                 "Optional: sudo apt install libreoffice-core  (Ubuntu/WSL)")


def check_mcp(cfg) -> Check:
    if not cfg.mcp_enabled:
        return Check(OK, "MCP", "off (HOMEBASE_MCP=1 turns it on for agents)")
    if not _is_loopback(cfg.mcp_bind):
        return Check(WARN, "MCP", f"listening on {cfg.mcp_bind}:{cfg.mcp_port}, beyond this machine.",
                     "Keep HOMEBASE_MCP_BIND=127.0.0.1 unless a proxy with HTTPS is in front.")
    return Check(OK, "MCP", f"on at http://{cfg.mcp_bind}:{cfg.mcp_port}/mcp (agent tokens only)")


def check_update(cfg) -> Check:
    """From the last `homebase update --check` (by hand or by the auto-update timer); never fetches."""
    from homebase import updater

    if not (cfg.repo_root.parent / ".git").exists():
        return Check(OK, "updates", "not a git clone: update this install the way it was installed")
    mode = updater.autoupdate_mode()
    status = updater.read_status(cfg.data_dir)
    text = updater.notice(cfg.data_dir)
    if text:
        return Check(WARN, "updates", text, "homebase update")
    checked = status.get("checked_at")
    when = f"; last checked {checked}" if checked else "; never checked"
    fix = "" if mode != "off" else "homebase update --check, or homebase autoupdate notify for a daily check"
    return Check(OK, "updates", f"auto-update {mode}{when}", fix)


def check_service(cfg) -> Check:
    """Whether homebase keeps running in the background (homebase service on|off)."""
    from homebase import service

    svc = service.for_config(cfg)
    status = svc.status()
    if status["managed"] == "other":
        return Check(OK, "background", f"{status['unit']} is managed outside homebase")
    if not status["supported"]:
        return Check(OK, "background", status["reason"])
    if status["on"] and not status["active"]:
        return Check(WARN, "background", "the service is on but not running",
                     f"systemctl --user status {status['unit']}")
    fix = "" if status["on"] else "homebase service on"
    if status["on"] and not status["linger"]:
        fix = status["linger_command"] + "  (to keep it running while you're logged out)"
    return Check(OK, "background", service.describe(status), fix)


def run(cfg, offline: bool = False) -> list[Check]:
    return [
        check_data_dir(cfg), check_owner(cfg), check_port(cfg), check_binding(cfg), check_model(cfg, offline),
        check_ocr(), check_libreoffice(), check_mcp(cfg), check_update(cfg),
        check_service(cfg),
    ]


def main(argv: list[str] | None = None) -> int:
    import homebase
    from homebase import envfile
    from homebase.config import Config

    parser = argparse.ArgumentParser(prog="homebase doctor", description=__doc__.split("\n\n")[0])
    parser.add_argument("--offline", action="store_true", help="skip checks that use the network")
    args = parser.parse_args(argv)
    env = envfile.load()
    homebase._accept_legacy_env()
    cfg = Config.from_env()
    print(f"homebase doctor{f' (settings from {env})' if env else ''}")
    marks = {OK: "  ok  ", WARN: " warn ", FAIL: " FAIL "}
    checks = run(cfg, offline=args.offline or os.environ.get("HOMEBASE_DOCTOR_OFFLINE") == "1")
    for c in checks:
        print(f"[{marks[c.status]}] {c.name}: {c.message}")
        if c.fix and c.status != OK:
            print(f"         fix: {c.fix}")
    failed = sum(c.status == FAIL for c in checks)
    print("All good." if not failed else f"{failed} problem(s) to fix.")
    return 1 if failed else 0
