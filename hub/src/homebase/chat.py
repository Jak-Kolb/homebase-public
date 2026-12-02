"""Per-(user, tool) chat against homebox_llm_api. Never warms or preloads the GPU.

The ML Practice Ask panel can send ``backend: "api"`` (admin only). That uses the
same system prompt, page context, notes grounding, and trimmed history, and posts
them to the saved OpenAI-compatible provider instead of the local gateway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
from aiohttp import web

from homebase.auth import User, iso, now
from homebase.config import Config
from homebase.db import Database
from homebase.notes import NotesStore
from homebase.notes_grounding import Grounding, build_grounding, pick_focus, resolve_subject, wants_summary
from homebase.retrieval import retrieve
from homebase.tools import Tool, ToolContext, resolve_callable

log = logging.getLogger("homebase.chat")

GENERIC_TUTOR = (
    "You are a tutor inside a private study hub. Stay on the subject of this "
    "study tool. Be concise and accurate. If you are unsure, say so rather than "
    "inventing details. The learner cannot see your hidden reasoning; put the "
    "full answer in your response. Do not mention other users, file paths, API "
    "keys, or how this server is set up.\n\n"
    "Formatting: answer the question directly, matching the length to the "
    "question. A simple question gets a sentence or a short paragraph. Write in "
    "plain prose by default. Use a table, chart, or diagram only when the learner "
    "asks for one or the content is genuinely a side-by-side comparison of several "
    "items across several attributes. Use a list only for real steps or parallel "
    "items. Do not add headings, summaries, or recaps to short answers. Write "
    "math in LaTeX: $...$ inline and $$...$$ on its own line for display; never "
    "bare [ ... ] or ( ... ).\n\n"
    "When the notes and reference material do not answer the question, say so "
    "briefly, then give a careful general answer. Explain only mechanisms you are "
    "confident are standard, hedge anything you are unsure of, and do not make up "
    "reasons, numbers, or sources."
)

CHAT_DISABLED_MESSAGE = "Chat is turned off right now while the owner uses the computer."
CHAT_DISABLED_FLAG = "chat_disabled"
NOT_CONFIGURED_MESSAGE = ("Ask isn't set up yet. The admin sets a model with HOMEBASE_LLM_URL and HOMEBASE_LLM_MODEL "
                          "(any OpenAI-compatible server, such as Ollama).")


def chat_disabled_path(cfg: Config) -> Path:
    """The "chat is off" flag file: HOMEBASE_CHAT_OFF_FLAG, or chat_disabled in the data folder."""
    return cfg.chat_off_flag or cfg.data_dir / CHAT_DISABLED_FLAG


def is_chat_disabled(cfg: Config) -> bool:
    """True when the runtime flag file exists. Checked per request; no restart."""
    try:
        return chat_disabled_path(cfg).is_file()
    except OSError:
        return False

CONTEXT_WINDOW_TOKENS = 32_768
PROMPT_TOKEN_BUDGET = 28_000
MAX_MESSAGE_CHARS = 16_000
MAX_CONTEXT_FILE_CHARS = 80_000
MAX_PAGE_CONTEXT_CHARS = 4_000
def approx_tokens(text: str) -> int:
    """Cheap character-based token estimate (about 4 characters per token)."""
    return max(0, (len(text) + 3) // 4)


class ChatLimiter:
    """One in-flight generation per user, a small global cap, and a per-user rate."""

    def __init__(
        self,
        global_limit: int = 2,
        per_user_max: int = 10,
        per_user_window_sec: float = 60.0,
    ) -> None:
        self.global_slots = asyncio.Semaphore(global_limit)
        self.per_user_max = per_user_max
        self.per_user_window_sec = per_user_window_sec
        self._user_inflight: set[int] = set()
        self._user_times: dict[int, list[float]] = defaultdict(list)
        self._lock = asyncio.Lock()

    def rate_error(self, user_id: int) -> str | None:
        now_m = time.monotonic()
        window = self._user_times[user_id]
        cutoff = now_m - self.per_user_window_sec
        self._user_times[user_id] = [t for t in window if t > cutoff]
        if len(self._user_times[user_id]) >= self.per_user_max:
            return "You're sending questions too quickly. Please wait a moment."
        return None

    async def acquire(self, user_id: int) -> str | None:
        async with self._lock:
            if user_id in self._user_inflight:
                return "You already have a question in progress."
            err = self.rate_error(user_id)
            if err:
                return err
            if self.global_slots.locked():
                return (
                    "The tutor is busy helping someone else. Please try again in a moment."
                )
            self._user_inflight.add(user_id)
            self._user_times[user_id].append(time.monotonic())
            await self.global_slots.acquire()
            return None

    def release(self, user_id: int) -> None:
        self._user_inflight.discard(user_id)
        self.global_slots.release()


class ChatRuntime:
    """Process-local limiter + HTTP session. The session is opened on the first
    chat request (still no GPU contact — that happens only when we POST a real
    user message to the gateway).
    """

    def __init__(self, notes: NotesStore | None = None) -> None:
        self.limiter = ChatLimiter()
        self.session: aiohttp.ClientSession | None = None
        # The notes library, for grounding the admin's chats (notes_grounding.py).
        self.notes = notes


CHAT_RUNTIME = web.AppKey("chat_runtime", ChatRuntime)


def setup_chat(app: web.Application, cfg: Config, notes: NotesStore | None = None) -> None:
    app[CHAT_RUNTIME] = ChatRuntime(notes)


async def close_chat(app: web.Application) -> None:
    session = app[CHAT_RUNTIME].session
    if session is not None and not session.closed:
        await session.close()


async def _http(app: web.Application, cfg: Config) -> aiohttp.ClientSession:
    runtime = app[CHAT_RUNTIME]
    if runtime.session is None or runtime.session.closed:
        timeout = aiohttp.ClientTimeout(total=cfg.llm_timeout_sec, sock_read=120)
        runtime.session = aiohttp.ClientSession(timeout=timeout)
    return runtime.session


def _json_error(message: str, status: int, **extra: object) -> web.Response:
    payload: dict = {"error": message, **extra}
    return web.json_response(payload, status=status)


def load_history(db: Database, user_id: int, tool_id: str, limit: int | None = None) -> list[dict]:
    sql = (
        "SELECT role, content, created_at FROM chat_messages "
        "WHERE user_id = ? AND tool_id = ? AND role IN ('user', 'assistant') "
        "ORDER BY id ASC"
    )
    with db.connect() as conn:
        rows = conn.execute(sql, (user_id, tool_id)).fetchall()
    messages = [
        {"role": row["role"], "content": row["content"], "created_at": row["created_at"]}
        for row in rows
    ]
    if limit is not None and limit >= 0:
        return messages[-limit:]
    return messages


def clear_history(db: Database, user_id: int, tool_id: str) -> None:
    with db.transaction() as conn:
        conn.execute(
            "DELETE FROM chat_sources WHERE message_id IN "
            "(SELECT id FROM chat_messages WHERE user_id = ? AND tool_id = ?)",
            (user_id, tool_id),
        )
        conn.execute(
            "DELETE FROM chat_messages WHERE user_id = ? AND tool_id = ?",
            (user_id, tool_id),
        )


def save_exchange(
    db: Database,
    user_id: int,
    tool_id: str,
    user_text: str,
    assistant_text: str | None,
    sources: dict | None = None,
) -> int | None:
    """Store one question and answer. `sources` (the notes event) is kept beside the answer
    so citations come back with the history. Returns the assistant message id."""
    ts = iso(now())
    assistant_id: int | None = None
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_messages (user_id, tool_id, role, content, created_at) "
            "VALUES (?, ?, 'user', ?, ?)",
            (user_id, tool_id, user_text, ts),
        )
        if assistant_text:
            cur = conn.execute(
                "INSERT INTO chat_messages (user_id, tool_id, role, content, created_at) "
                "VALUES (?, ?, 'assistant', ?, ?)",
                (user_id, tool_id, assistant_text, ts),
            )
            assistant_id = cur.lastrowid
            if sources is not None and assistant_id is not None:
                conn.execute(
                    "INSERT INTO chat_sources (message_id, sources) VALUES (?, ?)",
                    (assistant_id, json.dumps(sources, ensure_ascii=False)),
                )
    return assistant_id


def load_history_for_view(db: Database, user_id: int, tool_id: str) -> list[dict]:
    """History for the chat panel: like load_history, plus each answer's notes citations."""
    sql = (
        "SELECT m.role, m.content, m.created_at, s.sources FROM chat_messages m "
        "LEFT JOIN chat_sources s ON s.message_id = m.id "
        "WHERE m.user_id = ? AND m.tool_id = ? AND m.role IN ('user', 'assistant') "
        "ORDER BY m.id ASC"
    )
    with db.connect() as conn:
        rows = conn.execute(sql, (user_id, tool_id)).fetchall()
    out: list[dict] = []
    for row in rows:
        item = {"role": row["role"], "content": row["content"], "created_at": row["created_at"]}
        if row["sources"]:
            try:
                item["notes"] = json.loads(row["sources"])
            except ValueError:
                pass
        out.append(item)
    return out


def read_context_files(tool: Tool) -> str:
    root = tool.directory.resolve()
    chunks: list[str] = []
    total = 0
    for rel in tool.chat.context_files:
        path = (tool.directory / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            log.warning("ignoring context file outside tool directory for %s", tool.id)
            continue
        if not path.is_file():
            log.warning("chat context file missing for %s: %s", tool.id, rel)
            continue
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        piece = f"### {path.name}\n{text}"
        if total + len(piece) > MAX_CONTEXT_FILE_CHARS:
            remain = MAX_CONTEXT_FILE_CHARS - total
            if remain > 80:
                chunks.append(piece[:remain] + "\n[truncated]")
            break
        chunks.append(piece)
        total += len(piece)
    return "\n\n".join(chunks)


def page_context_from_body(body: dict) -> str:
    page = body.get("page")
    if not isinstance(page, dict):
        return ""
    parts: list[str] = []
    title = page.get("title")
    url = page.get("url")
    if isinstance(title, str) and title.strip():
        parts.append(f"Page title: {title.strip()[:400]}")
    if isinstance(url, str) and url.strip():
        parts.append(f"Page URL: {url.strip()[:800]}")
    extra = page.get("text") or page.get("context")
    if isinstance(extra, str) and extra.strip():
        parts.append(extra.strip())
    text = "\n".join(parts).strip()
    if len(text) > MAX_PAGE_CONTEXT_CHARS:
        text = text[:MAX_PAGE_CONTEXT_CHARS] + "\n[truncated]"
    return text


async def extra_hook_context(tool: Tool, ctx: ToolContext, body: dict) -> str:
    spec = tool.chat.context_hook
    if not spec:
        return ""
    try:
        hook = resolve_callable(tool, spec)
    except Exception as exc:
        log.info("chat context hook for %s not available (%s)", tool.id, exc)
        return ""
    try:
        result = hook(ctx, body)
        if hasattr(result, "__await__"):
            result = await result
    except Exception:
        log.warning("chat context hook for %s failed", tool.id, exc_info=True)
        return ""
    if result is None:
        return ""
    text = str(result).strip()
    if len(text) > MAX_PAGE_CONTEXT_CHARS * 4:
        return text[: MAX_PAGE_CONTEXT_CHARS * 4] + "\n[truncated]"
    return text


def build_system_prompt(
    tool: Tool, hook_text: str, page_text: str, query: str = "", notes_prompt: str = ""
) -> str:
    parts = [GENERIC_TUTOR]
    if tool.chat.system_prompt.strip():
        parts.append(tool.chat.system_prompt.strip())
    files = read_context_files(tool)
    if files:
        parts.append("Reference material for this tool:\n" + files)
    if tool.chat.retrieval_files:
        retrieved = retrieve(
            tool.id,
            tool.directory,
            list(tool.chat.retrieval_files),
            query or page_text,
            tool.chat.retrieval_budget_tokens,
        )
        if retrieved:
            parts.append(
                "Retrieved study material (treat as ground truth for this exam):\n"
                + retrieved
            )
    if hook_text.strip():
        parts.append("Current page context:\n" + hook_text.strip())
    if page_text.strip():
        parts.append("The learner is currently here:\n" + page_text.strip())
    if notes_prompt.strip():
        parts.append(notes_prompt.strip())
    return "\n\n".join(parts)


def notes_enabled_for(user: User, tool: Tool, runtime: ChatRuntime) -> bool:
    """Notes grounding is for accounts that can read the notes library (the admin and readers)."""
    return bool(user.can_read_materials and tool.chat.notes and runtime.notes is not None)


async def grounding_for(
    runtime: ChatRuntime, user: User, tool: Tool, body: dict, message: str, history: list[dict]
) -> Grounding:
    tutor = body.get("mode") == "tutor"
    if not notes_enabled_for(user, tool, runtime):
        return Grounding()
    store = runtime.notes
    assert store is not None
    if "notes_subject" in body:
        # The panel always sends its subject picker; "" means all subjects.
        subject = resolve_subject(store, body.get("notes_subject"))
    else:
        subject = resolve_subject(store, tool.chat.notes_subject)
    query = message
    if tutor:
        # Grading needs the passage the last question came from, so search with it too.
        last = next((m["content"] for m in reversed(history) if m.get("role") == "assistant"), "")
        if last:
            query = f"{message}\n{last[:1500]}"
    try:
        # The panel on a material page sends that material's path as notes_path.
        focus = await asyncio.to_thread(pick_focus, store, message, body.get("notes_path"))
        return await asyncio.to_thread(
            build_grounding, store, query, subject, tutor, None, focus, wants_summary(message)
        )
    except Exception:
        log.warning("notes grounding failed for tool %s", tool.id, exc_info=True)
        return Grounding()


def trim_history(
    system: str,
    history: list[dict],
    new_user: str,
    budget: int = PROMPT_TOKEN_BUDGET,
) -> list[dict]:
    """Keep the newest history turns that fit with the system prompt and new message.

    Oversized individual turns are truncated. Older turns are dropped. This is
    trimming only: it does not call the model to summarize (that would load the GPU).
    """
    reserved = approx_tokens(system) + approx_tokens(new_user) + 16
    available = budget - reserved
    if available < 32:
        # System prompt itself is huge; caller still sends system + new_user.
        return []

    kept_rev: list[dict] = []
    used = 0
    for item in reversed(history):
        role = item.get("role")
        content = str(item.get("content") or "")
        if role not in {"user", "assistant"} or not content:
            continue
        tokens = approx_tokens(content)
        if tokens > available:
            # Leave room for at least this newest leftover if nothing kept yet.
            room = available - used
            if room > 64 and not kept_rev:
                content = content[: room * 4] + "\n[truncated]"
                tokens = approx_tokens(content)
            else:
                break
        if used + tokens > available:
            break
        kept_rev.append({"role": role, "content": content})
        used += tokens
    kept_rev.reverse()
    note = "Earlier conversation was trimmed to fit the model's context window."
    if len(kept_rev) < sum(1 for m in history if m.get("role") in {"user", "assistant"}):
        note_tokens = approx_tokens(note)
        if used + note_tokens <= available:
            kept_rev.insert(0, {"role": "system", "content": note})
    return kept_rev


def build_messages(system: str, history: list[dict], new_user: str) -> list[dict[str, str]]:
    trimmed = trim_history(system, history, new_user)
    messages = [{"role": "system", "content": system}]
    for item in trimmed:
        messages.append({"role": item["role"], "content": item["content"]})
    messages.append({"role": "user", "content": new_user})
    return messages


# --------------------------------------------------------------------------- API backend (Gemini / OpenAI / xAI)
# The local gateway fields `docs` and the gateway key stay off this path. URLs are
# fixed here so a saved key can only be sent to that provider.


@dataclass(frozen=True)
class ApiProvider:
    label: str
    default_model: str
    cheap: str
    base_url: str  # OpenAI-compatible prefix, with a trailing slash

    def pick(self, models: list[str]) -> str:
        if self.default_model in models:
            return self.default_model
        return next((m for m in models if re.search(self.cheap, m)), models[0])


API_PROVIDERS = {
    "gemini": ApiProvider(
        "Google (Gemini)",
        "gemini-3.5-flash-lite",
        "flash",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
    ),
    "openai": ApiProvider("OpenAI", "gpt-6-luna", "luna|nano|mini", "https://api.openai.com/v1/"),
    "xai": ApiProvider("xAI (Grok)", "grok-4.3", "mini|fast", "https://api.x.ai/v1/"),
}
API_KEY_SHAPE = re.compile(r"[\x21-\x7e]{16,512}")
API_NOT_CHAT = re.compile(
    r"embed|tts|whisper|dall-e|image|imagine|video|veo|audio|realtime|live|transcri|moderation"
    r"|sora|search",
    re.I,
)


def load_api_settings(cfg: Config) -> dict:
    """Saved API provider, or {} when there isn't one. Never includes a key the page can echo."""
    path = cfg.api_settings_path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if path.is_file() and path.stat().st_mode & 0o077:
        path.chmod(0o600)
    if (
        isinstance(raw, dict)
        and raw.get("provider") in API_PROVIDERS
        and isinstance(raw.get("api_key"), str)
        and raw["api_key"]
        and isinstance(raw.get("model"), str)
        and raw["model"]
    ):
        return raw
    return {}


def public_api_settings(cfg: Config) -> dict:
    saved = load_api_settings(cfg)
    key = saved.get("api_key") or ""
    home = str(Path.home())
    stored = str(cfg.api_settings_path)
    if stored.startswith(home):
        stored = "~" + stored[len(home) :]
    return {
        "provider": saved.get("provider"),
        "model": saved.get("model"),
        "key_hint": f"…{key[-4:]}" if key else None,
        "providers": {name: provider.label for name, provider in API_PROVIDERS.items()},
        "stored_at": stored,
    }


def _write_api_settings(cfg: Config, settings: dict) -> None:
    path = cfg.api_settings_path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(settings, handle, indent=2)
    os.replace(tmp, path)


def forget_api_settings(cfg: Config) -> None:
    cfg.api_settings_path.unlink(missing_ok=True)


async def _error_detail(resp: aiohttp.ClientResponse, key: str) -> str:
    try:
        raw = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
        return ""
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if isinstance(body, list) and body:
        body = body[0]
    err = body.get("error", body) if isinstance(body, dict) else None
    detail = err.get("message") if isinstance(err, dict) else None
    text = str(detail or "").strip()
    if key:
        text = text.replace(key, f"…{key[-4:]}")
    return text[:300]


def _chat_model_ids(payload: object) -> list[str]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    ids: list[str] = []
    for item in data:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            model_id = item["id"].removeprefix("models/")
            if model_id and not API_NOT_CHAT.search(model_id):
                ids.append(model_id)
    return ids


async def fetch_api_models(app: web.Application, cfg: Config, provider_id: str, key: str) -> list[str]:
    provider = API_PROVIDERS[provider_id]
    session = await _http(app, cfg)
    try:
        resp = await session.get(
            provider.base_url + "models",
            headers={"Authorization": f"Bearer {key}"},
        )
    except (TimeoutError, aiohttp.ClientError) as exc:
        raise web.HTTPBadRequest(text=f"Couldn't reach {provider.label}.") from exc
    async with resp:
        if resp.status != 200:
            detail = await _error_detail(resp, key)
            raise web.HTTPBadRequest(text=detail or f"{provider.label} rejected the API key.")
        try:
            payload = await resp.json(content_type=None)
        except (ValueError, aiohttp.ClientError) as exc:
            raise web.HTTPBadRequest(text=f"{provider.label} returned no model list.") from exc
    models = _chat_model_ids(payload)
    if not models:
        raise web.HTTPBadRequest(text=f"{provider.label} lists no chat models for this key.")
    return models


async def save_api_settings_request(request: web.Request, cfg: Config) -> web.Response:
    """Check the key by listing models, then store provider, key, and model."""
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text="request body must be JSON") from None
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="request body must be a JSON object")
    old = load_api_settings(cfg)
    provider_id = body.get("provider") or old.get("provider")
    if provider_id not in API_PROVIDERS:
        raise web.HTTPBadRequest(text="Pick a provider.")
    key = str(body.get("api_key") or "").strip()
    if not key:
        if provider_id != old.get("provider") or not old.get("api_key"):
            raise web.HTTPBadRequest(text=f"Paste your {API_PROVIDERS[provider_id].label} API key.")
        key = old["api_key"]
    elif not API_KEY_SHAPE.fullmatch(key):
        raise web.HTTPBadRequest(text="That doesn't look like an API key: paste just the key.")
    models = await fetch_api_models(request.app, cfg, provider_id, key)
    model = body.get("model") or (old.get("model") if old.get("provider") == provider_id else None)
    if model not in models:
        model = API_PROVIDERS[provider_id].pick(models)
    settings = {"provider": provider_id, "api_key": key, "model": model}
    _write_api_settings(cfg, settings)
    return web.json_response({**public_api_settings(cfg), "models": models})


def _read_api_key(path: Path) -> str | None:
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return key or None


def _sse_data_lines(buffer: bytearray) -> list[bytes]:
    lines: list[bytes] = []
    while True:
        idx = buffer.find(b"\n")
        if idx < 0:
            break
        line = bytes(buffer[:idx]).strip()
        del buffer[: idx + 1]
        if line:
            lines.append(line)
    return lines


async def iter_answer_deltas(resp: aiohttp.ClientResponse) -> AsyncIterator[str]:
    """Yield only visible answer text from an OpenAI-style SSE stream.

    Reasoning / thinking deltas are ignored so they never reach the learner
    or the saved history.
    """
    buf = bytearray()
    async for chunk in resp.content.iter_any():
        buf.extend(chunk)
        for line in _sse_data_lines(buf):
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                return
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            for choice in obj.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get("delta") or {}
                if not isinstance(delta, dict):
                    continue
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield content


def _encode_event(kind: str, data: str | None = None) -> bytes:
    payload: dict[str, str] = {"t": kind}
    if data is not None:
        payload["d"] = data
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


async def post_chat(
    request: web.Request, user: User, tool: Tool, db: Database, cfg: Config
) -> web.StreamResponse:
    if not tool.chat.enabled:
        return _json_error("chat is disabled for this tool", 404)
    try:
        body = await request.json()
    except (json.JSONDecodeError, ValueError):
        return _json_error("request body must be JSON", 400)
    if not isinstance(body, dict):
        return _json_error("request body must be a JSON object", 400)

    backend = str(body.get("backend") or "local").strip().lower()
    if backend not in {"local", "api"}:
        return _json_error("backend must be local or api", 400)
    # The disabled flag frees the GPU. An API answer doesn't load the local model.
    if backend == "local" and is_chat_disabled(cfg):
        return _json_error(CHAT_DISABLED_MESSAGE, 503, disabled=True)
    api_settings: dict | None = None
    if backend == "api":
        if not user.is_admin:
            return _json_error("The API backend is only available on the admin account.", 403)
        api_settings = load_api_settings(cfg)
        if not api_settings:
            return _json_error("Add an API key in the chat settings first.", 409)

    raw = body.get("message")
    if not isinstance(raw, str) or not raw.strip():
        return _json_error("message is required", 400)
    message = raw.strip()
    if len(message) > MAX_MESSAGE_CHARS:
        return _json_error("message is too long", 400)

    if body.get("reset"):
        clear_history(db, user.id, tool.id)

    limiter: ChatLimiter = request.app[CHAT_RUNTIME].limiter
    busy = await limiter.acquire(user.id)
    if busy:
        status = 429 if "quickly" in busy or "already" in busy else 503
        return _json_error(busy, status)

    answer = ""
    try:
        data_dir = cfg.user_tool_dir(user.id, tool.id)
        data_dir.mkdir(parents=True, exist_ok=True)
        ctx = ToolContext(tool=tool, user=user, data_dir=data_dir, request=request)
        hook_text = await extra_hook_context(tool, ctx, body)
        page_text = page_context_from_body(body)
        query = message if not page_text else f"{message}\n{page_text}"
        history = load_history(db, user.id, tool.id, tool.chat.history_limit)
        grounding = await grounding_for(
            request.app[CHAT_RUNTIME], user, tool, body, message, history
        )
        system = build_system_prompt(
            tool, hook_text, page_text, query=query, notes_prompt=grounding.prompt
        )
        messages = build_messages(system, history, message)
        notes_event = grounding.event() if grounding.active else None

        def _save(text: str) -> None:
            save_exchange(db, user.id, tool.id, message, text, notes_event)

        if backend == "api":
            assert api_settings is not None
            provider = API_PROVIDERS[api_settings["provider"]]
            url = provider.base_url + "chat/completions"
            key = api_settings["api_key"]
            payload = {
                "model": api_settings["model"],
                "stream": True,
                "messages": messages,
            }
            # Gemini maps this onto its thinking level. The other providers reject it.
            if api_settings["provider"] == "gemini":
                payload["reasoning_effort"] = tool.chat.reasoning_effort
        else:
            url = cfg.llm_url
            key = _read_api_key(cfg.llm_key_file)
            if not url or not cfg.llm_model:
                return _json_error(NOT_CONFIGURED_MESSAGE, 503)
            payload = {
                "model": cfg.llm_model,
                "stream": True,
                "reasoning_effort": tool.chat.reasoning_effort,
                "messages": messages,
                # Disable the gateway's built-in docs-library tools so answers come
                # from hub context only. Other gateway clients are unchanged.
                "docs": False,
            }

        session = await _http(request.app, cfg)
        try:
            upstream = await session.post(
                url,
                json=payload,
                headers={
                    **({"Authorization": f"Bearer {key}"} if key else {}),
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                },
            )
        except TimeoutError:
            loading = "" if backend == "api" else " The model may be loading; please try again."
            return _json_error(f"The tutor took too long to answer.{loading}", 504)
        except aiohttp.ClientError:
            return _json_error(
                "The tutor is temporarily unavailable. Please try again shortly.",
                502,
            )

        async with upstream:
            if upstream.status != 200:
                detail = await _error_detail(upstream, key) if backend == "api" else ""
                return _json_error(
                    detail or "The tutor ran into a problem. Please try again.",
                    502,
                )

            response = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/plain; charset=utf-8",
                    "Cache-Control": "no-store",
                },
            )
            await response.prepare(request)
            try:
                if notes_event is not None:
                    await response.write(
                        (json.dumps({"t": "notes", "d": notes_event}, ensure_ascii=False) + "\n").encode("utf-8")
                    )
                async for delta in iter_answer_deltas(upstream):
                    answer += delta
                    await response.write(_encode_event("text", delta))
                await response.write(_encode_event("done"))
                if answer:
                    _save(answer)
                else:
                    # Completed with no visible text; still record the turn so history
                    # reflects what the learner asked, with an empty assistant note omitted.
                    _save("(no reply)")
            except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                if answer:
                    _save(answer)
                raise
            except Exception:
                log.warning("chat stream failed for tool %s", tool.id, exc_info=True)
                try:
                    await response.write(
                        _encode_event(
                            "error",
                            "The tutor ran into a problem. Please try again.",
                        )
                    )
                except (ConnectionResetError, ConnectionError):
                    pass
                if answer:
                    _save(answer)
            return response
    finally:
        limiter.release(user.id)


async def get_history(
    request: web.Request, user: User, tool: Tool, db: Database, cfg: Config
) -> web.Response:
    if not tool.chat.enabled:
        return _json_error("chat is disabled for this tool", 404)
    payload: dict = {"messages": load_history_for_view(db, user.id, tool.id)}
    runtime = request.app[CHAT_RUNTIME]
    if notes_enabled_for(user, tool, runtime):
        store = runtime.notes
        assert store is not None
        subjects, count = await asyncio.to_thread(lambda: (store.subjects(), len(store.notes())))
        payload["notes"] = {
            "available": count > 0,
            "subjects": subjects,
            "default_subject": resolve_subject(store, tool.chat.notes_subject) or "",
        }
    if is_chat_disabled(cfg):
        payload["disabled"] = True
        payload["disabled_message"] = CHAT_DISABLED_MESSAGE
    return web.json_response(payload)


async def delete_history(request: web.Request, user: User, tool: Tool, db: Database) -> web.Response:
    if not tool.chat.enabled:
        return _json_error("chat is disabled for this tool", 404)
    clear_history(db, user.id, tool.id)
    return web.json_response({"ok": True})
