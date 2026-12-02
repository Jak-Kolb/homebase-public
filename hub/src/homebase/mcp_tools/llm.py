"""ask_local_llm: one prompt to homebox's local LLM gateway (homebox_llm_api, port 8800).

Needs the `llm:ask` scope. The gateway runs on Jak's GPU, so the tool is not read-only in
the sense of being free: each call can load a model, so calls are rate-limited per token
(30/min), capped at two at a time, and time out. The prompt and the answer are never
written to the service log; the opt-in MCP audit file keeps the arguments.

Callers that also hold `notes:read` get the Ask tab's notes grounding (notes_grounding.py):
the same material pick ("chapter 8"), BM25 passages and answer rules, sent as the system
prompt after the hub's generic tutor prompt, with the passages it used listed after the
answer. notes=false skips it; callers without notes:read never see notes text this way.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request

from homebase.api_tokens import NOTES_READ

LLM_ASK = "llm:ask"
from homebase.chat import GENERIC_TUTOR
from homebase.mcp_tools import McpTool, ToolContext
from homebase.notes_grounding import Grounding, build_grounding, pick_focus, resolve_subject, wants_summary
from homebase.ratelimit import SlidingWindowLimiter

log = logging.getLogger("homebase.mcp_tools.llm")

MAX_PROMPT_CHARS = 32_000
MAX_TOKENS_CAP = 1024
DEFAULT_MAX_TOKENS = 512
TIMEOUT_SEC = 120.0
MODELS_TIMEOUT_SEC = 10.0
MODELS_TTL_SEC = 300.0
RATE_PER_MIN = 30
CONCURRENT = 2

LIMITER = SlidingWindowLimiter(RATE_PER_MIN)
_SLOTS = threading.BoundedSemaphore(CONCURRENT)
_models_cache: tuple[float, list[str]] | None = None
_models_lock = threading.Lock()

OFF_MESSAGE = "The local LLM is turned off right now while Jak uses the PC. Try again later."


def _read_key(ctx: ToolContext) -> str | None:
    try:
        key = ctx.cfg.llm_key_file.read_text(encoding="utf-8").strip()
    except (AttributeError, OSError):
        return None
    return key or None


def _base_url(ctx: ToolContext) -> str:
    url = ctx.cfg.llm_url
    marker = "/v1/"
    return url.split(marker, 1)[0] + "/v1" if marker in url else url.rstrip("/")


def _request(url: str, key: str, body: dict | None, timeout: float) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method="POST" if body is not None else "GET",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (fixed gateway URL)
        return json.loads(resp.read().decode("utf-8"))


def _gateway_error(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8"))
        err = payload.get("error") or {}
    except (ValueError, AttributeError, OSError):
        err = {}
    if isinstance(err, dict) and err.get("code") == "llm_disabled":
        return OFF_MESSAGE
    return f"The LLM gateway refused the request (HTTP {exc.code})."


def available_models(ctx: ToolContext, key: str) -> list[str]:
    """The gateway's allowed models (GET /v1/models), cached for five minutes. Falls back to
    the hub's configured model when the gateway can't list them (for example while it's off)."""
    global _models_cache
    with _models_lock:
        if _models_cache and time.monotonic() - _models_cache[0] < MODELS_TTL_SEC:
            return list(_models_cache[1])
    try:
        data = _request(_base_url(ctx) + "/models", key, None, MODELS_TIMEOUT_SEC)
        models = [str(m["id"]) for m in data.get("data") or [] if isinstance(m, dict) and m.get("id")]
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        models = []
    if not models:
        return [ctx.cfg.llm_model]
    with _models_lock:
        _models_cache = (time.monotonic(), models)
    return models


def _grounding(ctx: ToolContext, prompt: str, subject: str | None) -> Grounding:
    """The Ask tab's notes grounding for one prompt (chat.grounding_for, minus tutor mode and the
    viewer's open material), or an inactive Grounding if it fails."""
    try:
        focus = pick_focus(ctx.notes, prompt, None)
        return build_grounding(ctx.notes, prompt, subject, False, None, focus, wants_summary(prompt))
    except Exception as exc:  # grounding must never break the call; never log the prompt
        log.warning("ask_local_llm notes grounding failed: %s", type(exc).__name__)
        return Grounding()


def _sources_note(grounding: Grounding) -> str:
    if not grounding.active:
        return ""
    if not grounding.sources:
        scope = f" in {grounding.subject}" if grounding.subject else ""
        return f"\n\n[No notes{scope} matched this prompt.]"
    lines = [f"[{s.n}] {s.path}" + (f" > {s.where}" if s.where else "") for s in grounding.sources]
    return "\n\nNotes passages used:\n" + "\n".join(lines)


def tool_ask_local_llm(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    if ctx.cfg is None:
        return "The local LLM isn't configured on this server.", True
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "prompt is required.", True
    if len(prompt) > MAX_PROMPT_CHARS:
        return f"prompt is too long (max {MAX_PROMPT_CHARS:,} characters).", True
    raw_max = args.get("max_tokens", DEFAULT_MAX_TOKENS)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or not 1 <= raw_max <= MAX_TOKENS_CAP:
        return f"max_tokens must be an integer from 1 to {MAX_TOKENS_CAP}.", True
    retry = LIMITER.hit(ctx.caller)
    if retry is not None:
        return f"Rate limit: at most {RATE_PER_MIN} ask_local_llm calls a minute per token. Retry in {retry:.0f} s.", True
    key = _read_key(ctx)
    if not key:
        return "The local LLM isn't configured on this server.", True
    models = available_models(ctx, key)
    model = args.get("model") or ctx.cfg.llm_model
    if not isinstance(model, str) or model not in models:
        return f"Unknown model. Available: {', '.join(models)}.", True
    use_notes = args.get("notes", True)
    if not isinstance(use_notes, bool):
        return "notes must be true or false.", True
    grounding = Grounding()
    if use_notes and NOTES_READ in ctx.scopes:
        raw_subject = args.get("subject")
        subject = None
        if raw_subject not in (None, ""):
            subject = resolve_subject(ctx.notes, raw_subject)
            if subject is None:
                return f"Unknown subject. Subjects: {', '.join(ctx.notes.subjects()) or 'none'}.", True
        grounding = _grounding(ctx, prompt, subject)
    messages = [{"role": "user", "content": prompt}]
    if grounding.active:
        messages.insert(0, {"role": "system", "content": f"{GENERIC_TUTOR}\n\n{grounding.prompt}"})
    if not _SLOTS.acquire(blocking=False):
        return "The local LLM is busy with other calls. Try again in a moment.", True
    try:
        body = {
            "model": model,
            "stream": False,
            "max_tokens": raw_max,
            "reasoning_effort": "low",
            "docs": False,
            "messages": messages,
        }
        try:
            data = _request(_base_url(ctx) + "/chat/completions", key, body, TIMEOUT_SEC)
        except urllib.error.HTTPError as exc:
            return _gateway_error(exc), True
        except TimeoutError:
            return f"The local LLM didn't answer within {TIMEOUT_SEC:.0f} s (the model may be loading).", True
        except (urllib.error.URLError, OSError, ValueError):
            return "Couldn't reach the local LLM gateway.", True
    finally:
        _SLOTS.release()
    try:
        message = data["choices"][0]["message"]
        text = (message.get("content") or "").strip()
        finish = data["choices"][0].get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return "The local LLM returned an unexpected response.", True
    ctx.meta["results"] = 1
    if not text:
        return (
            "The model returned no visible text"
            + (" (it hit max_tokens while reasoning; raise max_tokens)" if finish == "length" else "")
            + ".",
            True,
        )
    suffix = "\n\n[Stopped at max_tokens.]" if finish == "length" else ""
    return f"{text}{suffix}{_sources_note(grounding)}\n\n(model: {model})", False


TOOLS = [
    McpTool(
        name="ask_local_llm",
        title="Ask the local LLM",
        description=(
            "Send one prompt to the LLM running on Jak's PC (homebox_llm_api) and get its answer. "
            "Single turn, no tools, up to 1024 output tokens. If you also hold notes:read, the prompt is "
            "grounded in Jak's notes library the way the hub's Ask tab does it (a material named in the "
            "prompt, like 'chapter 8', or the best-matching passages), and the passages used are listed "
            "after the answer; set notes=false for a plain prompt. Use it for a cheap second opinion or "
            "bulk text work; it may take a while if the model has to load, and it is refused while "
            "Jak has the LLM turned off."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "The full prompt (max 32,000 characters)."},
                "max_tokens": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TOKENS_CAP,
                    "default": DEFAULT_MAX_TOKENS,
                    "description": "Output token cap, including any reasoning.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model from the gateway's list (default: osgilai).",
                },
                "subject": {
                    "type": "string",
                    "description": "Optional notes subject to ground in (see list_subjects); default all subjects.",
                },
                "notes": {
                    "type": "boolean",
                    "default": True,
                    "description": "Ground the prompt in Jak's notes (needs notes:read). false sends it as is.",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
        func=tool_ask_local_llm,
        scope=LLM_ASK,
        read_only=True,
        annotations={"idempotentHint": False, "openWorldHint": False},
    ),
]
