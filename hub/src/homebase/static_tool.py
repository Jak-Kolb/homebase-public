"""Serve kind=static tools and persist a per-user key/value store for them."""

from __future__ import annotations

import json
import mimetypes
from pathlib import Path

from aiohttp import web

from homebase.auth import User, iso, now
from homebase.db import Database
from homebase.tools import Tool

FORBIDDEN_PARTS = {".git", "__pycache__", ".venv", "node_modules"}
FORBIDDEN_SUFFIXES = {".py", ".pyc", ".toml"}


def get_store(db: Database, user_id: int, tool_id: str) -> dict[str, str]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT key, value FROM tool_kv WHERE user_id = ? AND tool_id = ?",
            (user_id, tool_id),
        ).fetchall()
    return {row["key"]: row["value"] for row in rows}


def put_store(db: Database, user_id: int, tool_id: str, keys: dict[str, str]) -> None:
    ts = iso(now())
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM tool_kv WHERE user_id = ? AND tool_id = ?",
            (user_id, tool_id),
        )
        for key, value in keys.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("store keys and values must be strings")
            if len(key) > 256 or len(value) > 2_000_000:
                raise ValueError("store entry too large")
            conn.execute(
                "INSERT INTO tool_kv (user_id, tool_id, key, value, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (user_id, tool_id, key, value, ts),
            )


def allowed_rel(rel: Path) -> bool:
    parts = rel.parts
    if any(p.startswith(".") or p in FORBIDDEN_PARTS for p in parts):
        return False
    if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
        return False
    return True


def safe_file(root: Path, url_path: str) -> Path | None:
    """Resolve url_path against root. None if it escapes or is forbidden."""
    relative = url_path.lstrip("/")
    if relative == "":
        relative = "index.html"
    candidate = (root / relative).resolve()
    root_resolved = root.resolve()
    if candidate != root_resolved and root_resolved not in candidate.parents:
        return None
    try:
        rel = candidate.relative_to(root_resolved)
    except ValueError:
        return None
    if rel != Path(".") and not allowed_rel(rel):
        return None
    if candidate.is_dir():
        index = candidate / "index.html"
        return index if index.is_file() and allowed_rel(index.relative_to(root_resolved)) else None
    return candidate if candidate.is_file() else None


def inject_shim(html: str, tool_id: str, user: User, store: dict[str, str], tool: Tool | None = None) -> str:
    from homebase.server import version_static  # server imports this module, so not at the top

    payload = json.dumps(store, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
    snippet = (
        "\n<!-- homebase-shim -->\n"
        f'<script type="application/json" id="homebase-store">{payload}</script>\n'
        + version_static(
            f'<script src="/static/storage_shim.js" data-tool-id="{_esc(tool_id)}" '
            f'data-user-id="{user.id}"></script>\n'
        )
    )
    if tool is not None and tool.kind == "static" and tool.chat.enabled and tool.chat.widget:
        snippet += version_static(
            f'<link rel="stylesheet" href="/static/chat_widget.css">\n'
            f'<link rel="stylesheet" href="/static/vendor/katex/katex.min.css">\n'
            f'<link rel="stylesheet" href="/static/vendor/highlight-github-dark.min.css">\n'
            f'<script src="/static/vendor/marked.min.js"></script>\n'
            f'<script src="/static/vendor/katex/katex.min.js"></script>\n'
            f'<script src="/static/vendor/purify.min.js"></script>\n'
            f'<script src="/static/vendor/highlight.min.js"></script>\n'
            f'<script src="/static/chat_markdown.js"></script>\n'
            f'<script src="/static/chat_widget.js" data-tool-id="{_esc(tool.id)}" '
            f'data-tool-name="{_esc(tool.name)}"></script>\n'
        )
    lower = html.lower()
    marker = "<head>"
    idx = lower.find(marker)
    if idx != -1:
        at = idx + len(marker)
        return html[:at] + snippet + html[at:]
    idx = lower.find("<head ")
    if idx != -1:
        end = lower.find(">", idx)
        if end != -1:
            return html[: end + 1] + snippet + html[end + 1 :]
    return snippet + html


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def content_type(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    if path.suffix.lower() == ".js":
        return "text/javascript; charset=utf-8"
    if path.suffix.lower() == ".mjs":
        return "text/javascript; charset=utf-8"
    if path.suffix.lower() == ".css":
        return "text/css; charset=utf-8"
    if path.suffix.lower() in {".html", ".htm"}:
        return "text/html; charset=utf-8"
    if path.suffix.lower() == ".json":
        return "application/json; charset=utf-8"
    return guessed or "application/octet-stream"


async def send_static_file(
    request: web.Request,
    root: Path,
    url_path: str,
    tool_id: str,
    user: User,
    db: Database,
    tool: Tool | None = None,
) -> web.StreamResponse:
    path = safe_file(root, url_path)
    if path is None:
        raise web.HTTPNotFound(text="Not found")
    if path.suffix.lower() in {".html", ".htm"}:
        html = path.read_text(encoding="utf-8")
        store = get_store(db, user.id, tool_id)
        body = inject_shim(html, tool_id, user, store, tool)
        return web.Response(text=body, content_type="text/html", charset="utf-8")
    return web.FileResponse(path, headers={"Content-Type": content_type(path)})
