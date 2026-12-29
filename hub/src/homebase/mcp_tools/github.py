"""Read-only GitHub repository tools (github:read scope).

Talks only to https://api.github.com with HTTP GET and refuses all redirects, using
GITHUB_READ_TOKEN_FILE (path to an 0600 file, preferred) or GITHUB_READ_TOKEN captured once
from the process environment at startup and removed from os.environ so child processes never
inherit them. The token is never logged, returned, audited, or accepted as an argument, and
any occurrence in upstream data or errors is redacted before formatting or truncation. The
max_bytes option caps the returned file or diff body only (excluding the short metadata
header and truncation notice). The github:read scope is opt-in ("all" does not grant it), so
only agents granted it by name see or can call it.

That token is the hub owner's. A call for another account uses only the token that account connected itself
(connections.py) and is refused without one: nothing here falls back from one to the other.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

from homebase.api_tokens import GITHUB_READ
from homebase.mcp_tools import CONNECTED, McpTool, ToolContext

log = logging.getLogger("homebase.mcp.github")

TOKEN_ENV = "GITHUB_READ_TOKEN"
TOKEN_FILE_ENV = "GITHUB_READ_TOKEN_FILE"
TOKEN_FILE_MAX_BYTES = 4_096
API_HOST = "api.github.com"
API_BASE = f"https://{API_HOST}"
API_VERSION = "2022-11-28"
USER_AGENT = "homebase-mcp-github-read"
TIMEOUT_SEC = 15.0

DEFAULT_FILE_BYTES = 65_536
MAX_FILE_BYTES = 262_144
DEFAULT_DIFF_BYTES = 65_536
MAX_DIFF_BYTES = 262_144
MAX_HTTP_BYTES = 2 * 1024 * 1024
MAX_SEARCH_OUTPUT_BYTES = 65_536
MAX_FRAGMENT_CHARS = 240
MAX_TREE_ENTRIES = 500
DEFAULT_TREE_ENTRIES = 200
MAX_PER_PAGE = 50
DEFAULT_PER_PAGE = 30
MAX_PAGE = 100
MAX_QUERY_LEN = 256
MAX_REF_LEN = 200
MAX_PATH_LEN = 500
ERROR_BODY_CAP = 8_192

OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
REPO_RE = re.compile(r"^([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})$")
REF_BAD_RE = re.compile(r"[\s\x00-\x1f\x7f?#%\\]")
PATH_BAD_RE = re.compile(r"[\x00-\x1f\x7f?#\\]")

ACTIONS = ("repos", "tree", "file", "search", "commits", "diff")
ALLOWED_ARGS = frozenset({
    "action", "owner", "repo", "ref", "path", "query", "sha", "base", "head",
    "recursive", "limit", "per_page", "page", "max_bytes", "start_line", "end_line",
})


_TOKEN: str | None = None
# The token of the account the call is for: None for the hub owner's callers (the hub's own token), else that
# account's, "" when it has none.
_ACCOUNT_TOKEN: ContextVar[str | None] = ContextVar("homebase_github_account_token", default=None)
NOT_CONNECTED = "Your GitHub isn't connected. Connect it on the hub's Connect AI apps page."


class GitHubError(ValueError):
    """Safe-to-return error for a github_read call."""


def _read_token_file(raw_path: str) -> str | None:
    path = Path(raw_path).expanduser()
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode):
            log.warning("%s is not a regular file; ignoring", TOKEN_FILE_ENV)
            return None
        if st.st_mode & 0o077:
            log.warning("%s has permissions wider than 0600; refusing to read", TOKEN_FILE_ENV)
            return None
        with path.open("r", encoding="utf-8") as fh:
            raw = fh.read(TOKEN_FILE_MAX_BYTES + 1)
    except OSError:
        log.warning("%s could not be read", TOKEN_FILE_ENV)
        return None
    if len(raw) > TOKEN_FILE_MAX_BYTES:
        log.warning("%s is unexpectedly large; ignoring", TOKEN_FILE_ENV)
        return None
    return raw.strip() or None


def capture_token_from_env() -> bool:
    """Read GITHUB_READ_TOKEN_FILE (preferred, 0600 file) or GITHUB_READ_TOKEN once from
    os.environ into module state, and pop both from os.environ so child processes spawned by
    the hub never inherit them."""
    global _TOKEN
    has_file = TOKEN_FILE_ENV in os.environ
    has_env = TOKEN_ENV in os.environ
    if not has_file and not has_env:
        return bool(_TOKEN)
    raw_file = os.environ.pop(TOKEN_FILE_ENV, "").strip()
    raw_env = os.environ.pop(TOKEN_ENV, "").strip()
    if raw_file:
        _TOKEN = _read_token_file(raw_file)
    else:
        _TOKEN = raw_env or None
    return bool(_TOKEN)


def clear_token() -> None:
    """Clear the captured token (for tests)."""
    global _TOKEN
    _TOKEN = None
    os.environ.pop(TOKEN_ENV, None)
    os.environ.pop(TOKEN_FILE_ENV, None)


def _current_token() -> str:
    account = _ACCOUNT_TOKEN.get()
    if account is not None:
        return account
    if TOKEN_FILE_ENV in os.environ or TOKEN_ENV in os.environ:
        capture_token_from_env()
    return _TOKEN or ""


def _scrub(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "[redacted]")
    return text


def _scrub_value(value, token: str):
    if not token:
        return value
    if isinstance(value, str):
        return _scrub(value, token)
    if isinstance(value, list):
        return [_scrub_value(item, token) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_value(v, token) for k, v in value.items()}
    return value


def _get_token() -> str:
    token = _current_token()
    if not token and _ACCOUNT_TOKEN.get() is not None:
        raise GitHubError(NOT_CONNECTED)
    if not token:
        raise GitHubError(
            f"GitHub read access is not configured (set {TOKEN_FILE_ENV} or {TOKEN_ENV})."
        )
    return token


def _validate_api_url(url: str) -> str:
    if not isinstance(url, str) or any(ch in url for ch in ("\r", "\n", "\x00")):
        raise GitHubError("Refused invalid GitHub API URL.")
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or host != API_HOST
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise GitHubError(f"Refused non-{API_HOST} URL.")
    if not parsed.path.startswith("/"):
        raise GitHubError("Refused invalid GitHub API path.")
    for raw_seg in parsed.path.split("/"):
        seg = urllib.parse.unquote(raw_seg)
        if "\x00" in seg or "\r" in seg or "\n" in seg:
            raise GitHubError("Refused unsafe path segment in GitHub API URL.")
        if any(part in (".", "..") for part in seg.split("/")):
            raise GitHubError("Refused unsafe path segment in GitHub API URL.")
    return url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects without reading or draining the redirect response body."""

    def _refuse(self, req, fp, code, msg, headers):
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise GitHubError(
            f"GitHub API returned unexpected redirect (HTTP {code}); redirects are disabled."
        )

    http_error_301 = _refuse
    http_error_302 = _refuse
    http_error_303 = _refuse
    http_error_307 = _refuse
    http_error_308 = _refuse

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GitHubError("Redirects are disabled.")


def _open(req: urllib.request.Request, timeout: float):
    if req.get_method() != "GET":
        raise GitHubError("Only HTTP GET requests are allowed.")
    _validate_api_url(req.full_url)
    opener = urllib.request.build_opener(_NoRedirectHandler)
    return opener.open(req, timeout=timeout)


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        val = headers.get(name)
        if val is not None:
            return str(val).strip()
    lower = name.lower()
    for k, v in headers.items():
        if str(k).lower() == lower:
            return str(v).strip()
    return ""


def _parse_error_message(body: bytes, token: str) -> str:
    if not body:
        return ""
    raw_text = body.decode("utf-8", errors="replace")
    try:
        data = json.loads(raw_text)
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get("message"), str):
        return _scrub(data["message"].strip(), token)[:200]
    cleaned = _scrub(raw_text, token).strip()
    first = cleaned.splitlines()[0] if cleaned else ""
    return first[:200]


def _format_rate_limit(code: int, headers: Mapping[str, str] | None, msg: str) -> str:
    resource = _header(headers, "X-RateLimit-Resource")
    retry_after = _header(headers, "Retry-After")
    reset_raw = _header(headers, "X-RateLimit-Reset")
    details: list[str] = []
    if retry_after.isdigit():
        details.append(f"retry after {int(retry_after)} s")
    if reset_raw.isdigit():
        reset_ts = int(reset_raw)
        iso = datetime.fromtimestamp(reset_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        wait = max(0, int(reset_ts - time.time()))
        details.append(f"resets at {iso} (in ~{wait} s)")
    scope = f"{resource}, HTTP {code}" if resource else f"HTTP {code}"
    tail = f" ({'; '.join(details)})" if details else ""
    why = f": {msg}" if msg else ""
    return f"GitHub API rate limit reached ({scope}){why}{tail}."


def _format_http_error(code: int, headers: Mapping[str, str] | None, body: bytes, token: str) -> str:
    msg = _parse_error_message(body, token)
    remaining = _header(headers, "X-RateLimit-Remaining")
    retry_after = _header(headers, "Retry-After")
    lower = msg.lower()
    is_rate_limit = (
        code == 429
        or (
            code == 403
            and (
                remaining == "0"
                or bool(retry_after)
                or "rate limit" in lower
                or "abuse detection" in lower
            )
        )
    )
    if is_rate_limit:
        return _format_rate_limit(code, headers, msg)
    if code in (401, 403) and _ACCOUNT_TOKEN.get() is not None:
        why = f": {msg}" if msg else ""
        return (f"GitHub refused your token (HTTP {code}){why}. Check that it is still valid and may read this, "
                "or connect a new one on the hub's Connect AI apps page.")
    if code == 401:
        return (
            f"GitHub API rejected {TOKEN_ENV} (HTTP 401). "
            "Check that the token is valid and not expired."
        )
    if code == 403:
        why = f": {msg}" if msg else ""
        return (
            f"GitHub API refused access (HTTP 403){why}. "
            f"Check that {TOKEN_ENV} has read access to this repository."
        )
    if code == 404:
        return f"GitHub resource not found (HTTP 404): {msg or 'check repo, ref, and path'}."
    if code == 422:
        return f"GitHub rejected the query (HTTP 422): {msg or 'invalid parameters'}."
    return f"GitHub API error (HTTP {code}): {msg or 'unexpected upstream response'}."


def _get_json(
    path: str,
    params: dict[str, object] | None = None,
    *,
    accept: str = "application/vnd.github+json",
    max_bytes: int | None = None,
):
    cap = MAX_HTTP_BYTES if max_bytes is None else max_bytes
    token = _get_token()
    url = f"{API_BASE}{path}"
    if params:
        clean = {k: str(v) for k, v in params.items() if v is not None and v != ""}
        if clean:
            url = f"{url}?{urllib.parse.urlencode(clean)}"
    _validate_api_url(url)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with _open(req, timeout=TIMEOUT_SEC) as resp:
            raw = resp.read(cap + 1)
            if len(raw) > cap:
                raise GitHubError(
                    f"GitHub response exceeded the {cap:,}-byte safety cap; "
                    "narrow the path, ref, or page size."
                )
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(ERROR_BODY_CAP + 1)
        except Exception:
            body = b""
        if len(body) > ERROR_BODY_CAP:
            # Discard incomplete bodies so a token can never be split across the byte cap.
            body = b""
        raise GitHubError(_format_http_error(exc.code, exc.headers, body, token)) from None
    except GitHubError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = _scrub(str(getattr(exc, "reason", exc)), token)[:200]
        raise GitHubError(f"Could not reach {API_HOST}: {reason}") from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise GitHubError("GitHub API returned invalid JSON.") from None
    return _scrub_value(parsed, token)


def _parse_repo(value: object) -> tuple[str, str]:
    if not isinstance(value, str):
        raise GitHubError("repo must be 'owner/name'.")
    cleaned = value.strip()
    match = REPO_RE.fullmatch(cleaned)
    if not match or match.group(1) in (".", "..") or match.group(2) in (".", ".."):
        raise GitHubError("repo must be 'owner/name' (letters, digits, '.', '_', '-').")
    return match.group(1), match.group(2)


def _clean_owner(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not OWNER_RE.fullmatch(value.strip()) or value.strip() in (".", ".."):
        raise GitHubError("owner must be a GitHub username or org name.")
    return value.strip()


def _clean_ref(value: object, *, required: bool = False, field: str = "ref") -> str | None:
    if value is None or value == "":
        if required:
            raise GitHubError(f"{field} is required.")
        return None
    if not isinstance(value, str):
        raise GitHubError(f"{field} must be a string.")
    ref = value.strip()
    if (
        not ref
        or len(ref) > MAX_REF_LEN
        or REF_BAD_RE.search(ref)
        or ".." in ref
        or ref.startswith("/")
        or ref.endswith("/")
    ):
        raise GitHubError(f"{field} is not a valid git ref.")
    return ref


def _clean_path(value: object, *, required: bool = False) -> str:
    if value is None or value == "":
        if required:
            raise GitHubError("path is required.")
        return ""
    if not isinstance(value, str):
        raise GitHubError("path must be a string.")
    path = value.strip().strip("/")
    if not path:
        if required:
            raise GitHubError("path is required.")
        return ""
    if len(path) > MAX_PATH_LEN or PATH_BAD_RE.search(path):
        raise GitHubError("path contains disallowed characters or is too long.")
    segments = [seg for seg in path.split("/") if seg]
    if any(seg in (".", "..") for seg in segments):
        raise GitHubError("path cannot contain '.' or '..' segments.")
    return "/".join(segments)


def _encode_path(path: str) -> str:
    return "/".join(urllib.parse.quote(seg, safe="") for seg in path.split("/") if seg)


def _encode_ref_path(ref: str) -> str:
    return urllib.parse.quote(ref, safe="")


def _clean_int(value: object, *, name: str, default: int, lo: int, hi: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise GitHubError(f"{name} must be an integer between {lo} and {hi}.")
    if value < lo or value > hi:
        raise GitHubError(f"{name} must be between {lo} and {hi}.")
    return value


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int]:
    encoded = text.encode("utf-8")
    total = len(encoded)
    if total <= max_bytes:
        return text, False, total
    clipped = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return clipped, True, total


def _action_repos(ctx: ToolContext, args: dict) -> str:
    owner = _clean_owner(args.get("owner"))
    query = args.get("query")
    if query is not None and (not isinstance(query, str) or len(query) > MAX_QUERY_LEN):
        raise GitHubError(f"query must be a string up to {MAX_QUERY_LEN} characters.")
    needle = (query or "").strip().lower()
    per_page = _clean_int(args.get("per_page"), name="per_page", default=DEFAULT_PER_PAGE, lo=1, hi=MAX_PER_PAGE)
    page = _clean_int(args.get("page"), name="page", default=1, lo=1, hi=MAX_PAGE)

    data = _get_json(
        "/user/repos",
        {
            "sort": "updated",
            "per_page": per_page,
            "page": page,
            "affiliation": "owner,collaborator,organization_member",
        },
    )
    if not isinstance(data, list):
        raise GitHubError("Unexpected response from GitHub repos endpoint.")

    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        full_name = str(item.get("full_name") or "")
        repo_owner = str((item.get("owner") or {}).get("login") or "")
        desc = str(item.get("description") or "").replace("\n", " ").strip()
        if owner and repo_owner.lower() != owner.lower():
            continue
        if needle and needle not in full_name.lower() and needle not in desc.lower():
            continue
        vis = "private" if item.get("private") else "public"
        branch = str(item.get("default_branch") or "-")
        updated = str(item.get("updated_at") or "-")
        line = f"{full_name} | {vis} | default: {branch} | updated {updated}"
        if desc:
            line += f" | {desc[:120]}"
        rows.append(line)

    ctx.meta["results"] = len(rows)
    if not rows:
        return "No repositories matched."
    return f"Repositories (page {page}, {len(rows)} shown):\n" + "\n".join(rows)


def _action_tree(ctx: ToolContext, args: dict) -> str:
    owner, name = _parse_repo(args.get("repo"))
    ref = _clean_ref(args.get("ref"))
    path = _clean_path(args.get("path"))
    recursive = args.get("recursive", True)
    if not isinstance(recursive, bool):
        raise GitHubError("recursive must be a boolean.")
    limit = _clean_int(args.get("limit"), name="limit", default=DEFAULT_TREE_ENTRIES, lo=1, hi=MAX_TREE_ENTRIES)

    if not recursive:
        endpoint = f"/repos/{owner}/{name}/contents" + (f"/{_encode_path(path)}" if path else "")
        data = _get_json(endpoint, {"ref": ref} if ref else None)
        if isinstance(data, dict):
            entries = [data]
        elif isinstance(data, list):
            entries = data
        else:
            raise GitHubError("Unexpected response from GitHub contents endpoint.")
        rows = []
        for item in entries[:limit]:
            kind = "dir " if item.get("type") == "dir" else "file"
            epath = str(item.get("path") or item.get("name") or "")
            if kind == "dir ":
                rows.append(f"dir   {epath}/")
            else:
                size = item.get("size")
                suffix = f" ({size:,} B)" if isinstance(size, int) else ""
                rows.append(f"file  {epath}{suffix}")
        ctx.meta["results"] = len(rows)
        head = f"{owner}/{name}" + (f" @ {ref}" if ref else "") + (f" ({path})" if path else "")
        if not rows:
            return f"{head}\n(empty)"
        note = f"\n[truncated: showing {len(rows)} of {len(entries)} entries]" if len(entries) > limit else ""
        return f"{head}\n" + "\n".join(rows) + note

    tree_ref = ref or "HEAD"
    data = _get_json(
        f"/repos/{owner}/{name}/git/trees/{_encode_ref_path(tree_ref)}",
        {"recursive": "1"},
    )
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        raise GitHubError("Unexpected response from GitHub git tree endpoint.")

    prefix = f"{path}/" if path else ""
    matched = []
    for item in data["tree"]:
        if not isinstance(item, dict):
            continue
        epath = str(item.get("path") or "")
        if path and epath != path and not epath.startswith(prefix):
            continue
        matched.append(item)

    shown = matched[:limit]
    rows = []
    for item in shown:
        kind = item.get("type")
        epath = str(item.get("path") or "")
        if kind == "tree":
            rows.append(f"dir   {epath}/")
        else:
            size = item.get("size")
            suffix = f" ({size:,} B)" if isinstance(size, int) else ""
            rows.append(f"file  {epath}{suffix}")

    ctx.meta["results"] = len(rows)
    head = f"{owner}/{name} @ {tree_ref}" + (f" ({path})" if path else "")
    if not rows:
        return f"{head}\n(no entries matched)"
    notes = []
    if len(matched) > limit:
        notes.append(f"showing {len(shown)} of {len(matched)} entries (pass path or higher limit up to {MAX_TREE_ENTRIES})")
    if data.get("truncated"):
        notes.append("GitHub truncated the recursive tree; pass path with recursive=false to browse subdirectories")
    footer = f"\n[{'; '.join(notes)}]" if notes else ""
    return f"{head}\n" + "\n".join(rows) + footer


def _action_file(ctx: ToolContext, args: dict) -> str:
    owner, name = _parse_repo(args.get("repo"))
    path = _clean_path(args.get("path"), required=True)
    ref = _clean_ref(args.get("ref"))
    max_bytes = _clean_int(args.get("max_bytes"), name="max_bytes", default=DEFAULT_FILE_BYTES, lo=1, hi=MAX_FILE_BYTES)
    start_line = _clean_int(args.get("start_line"), name="start_line", default=0, lo=1, hi=1_000_000) if args.get("start_line") is not None else None
    end_line = _clean_int(args.get("end_line"), name="end_line", default=0, lo=1, hi=1_000_000) if args.get("end_line") is not None else None
    if start_line is not None and end_line is not None and end_line < start_line:
        raise GitHubError("end_line must be >= start_line.")

    data = _get_json(f"/repos/{owner}/{name}/contents/{_encode_path(path)}", {"ref": ref} if ref else None)
    if isinstance(data, list):
        raise GitHubError(f"{owner}/{name}:{path} is a directory; use action='tree' to list it.")
    if not isinstance(data, dict):
        raise GitHubError("Unexpected response from GitHub contents endpoint.")
    if data.get("type") != "file":
        raise GitHubError(f"{owner}/{name}:{path} is a {data.get('type') or 'non-file'} entry, not a readable file.")

    size = data.get("size")
    if isinstance(size, int) and size > MAX_FILE_BYTES:
        raise GitHubError(
            f"{owner}/{name}:{path} is {size:,} bytes, over the {MAX_FILE_BYTES:,}-byte file read cap."
        )
    if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
        raise GitHubError(
            f"{owner}/{name}:{path} has no inline base64 content (it may exceed GitHub's inline size limit)."
        )
    try:
        raw = base64.b64decode(data["content"], validate=False)
    except (binascii.Error, ValueError):
        raise GitHubError(f"Could not decode file content for {owner}/{name}:{path}.") from None

    if len(raw) > MAX_FILE_BYTES:
        raise GitHubError(
            f"{owner}/{name}:{path} is {len(raw):,} bytes, over the {MAX_FILE_BYTES:,}-byte file read cap."
        )

    sha = str(data.get("sha") or "")[:12]
    ref_part = f" @ {ref}" if ref else ""
    header = f"{owner}/{name}:{path}{ref_part} | {len(raw):,} B | {sha}"

    if b"\x00" in raw:
        ctx.meta["results"] = 1
        return f"{header}\n[binary file omitted]"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        ctx.meta["results"] = 1
        return f"{header}\n[binary or non-UTF-8 file omitted]"

    # Redact before line slicing or byte truncation so a token straddling a boundary never leaks.
    text = _scrub(text, _current_token())

    if start_line is not None or end_line is not None:
        lines = text.splitlines()
        total_lines = len(lines)
        lo = start_line or 1
        hi = min(end_line or total_lines, total_lines)
        if lo > total_lines:
            ctx.meta["results"] = 0
            return f"{header} | lines {lo}-{hi} of {total_lines}\n(no lines in range)"
        selected = lines[lo - 1 : hi]
        text = "\n".join(f"{idx}: {line}" for idx, line in enumerate(selected, start=lo))
        header += f" | lines {lo}-{hi} of {total_lines}"

    clipped, truncated, total_bytes = _truncate_utf8(text, max_bytes)
    ctx.meta["results"] = 1
    if truncated:
        return (
            f"{header}\n{clipped}\n"
            f"[truncated at {len(clipped.encode('utf-8')):,} of {total_bytes:,} bytes; "
            f"use start_line/end_line or max_bytes up to {MAX_FILE_BYTES:,}]"
        )
    return f"{header}\n{clipped}"


def _action_search(ctx: ToolContext, args: dict) -> str:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        raise GitHubError("query is required for action='search'.")
    q = query.strip()
    if len(q) > MAX_QUERY_LEN:
        raise GitHubError(f"query must be at most {MAX_QUERY_LEN} characters.")
    if args.get("repo") is not None:
        owner, name = _parse_repo(args.get("repo"))
        qualifier = f"repo:{owner}/{name}"
        if qualifier.lower() not in q.lower():
            q = f"{q} {qualifier}"
    path = _clean_path(args.get("path"))
    if path and f"path:{path}".lower() not in q.lower():
        q = f"{q} path:{path}"
    per_page = _clean_int(args.get("per_page"), name="per_page", default=20, lo=1, hi=MAX_PER_PAGE)
    page = _clean_int(args.get("page"), name="page", default=1, lo=1, hi=20)

    data = _get_json(
        "/search/code",
        {"q": q, "per_page": per_page, "page": page},
        accept="application/vnd.github.text-match+json",
    )
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise GitHubError("Unexpected response from GitHub code search endpoint.")

    total = data.get("total_count", len(data["items"]))
    items = data["items"]
    ctx.meta["results"] = len(items)
    if not items:
        return f"0 code matches (page {page})."

    blocks = [f"{total} code matches (showing {len(items)}, page {page}):"]
    for item in items:
        if not isinstance(item, dict):
            continue
        repo_name = str((item.get("repository") or {}).get("full_name") or "?")
        fpath = str(item.get("path") or "?")
        lines = [f"- {repo_name}:{fpath}"]
        for tm in (item.get("text_matches") or [])[:3]:
            frag = str((tm or {}).get("fragment") or "").strip().replace("\r\n", "\n")
            if frag:
                frag = frag[:MAX_FRAGMENT_CHARS] + ("…" if len(frag) > MAX_FRAGMENT_CHARS else "")
                lines.append("  " + frag.replace("\n", "\n  "))
        blocks.append("\n".join(lines))

    out, truncated, total_bytes = _truncate_utf8("\n".join(blocks), MAX_SEARCH_OUTPUT_BYTES)
    if truncated:
        out += f"\n[truncated at {len(out.encode('utf-8')):,} of {total_bytes:,} bytes]"
    return out


def _action_commits(ctx: ToolContext, args: dict) -> str:
    owner, name = _parse_repo(args.get("repo"))
    ref = _clean_ref(args.get("ref"))
    path = _clean_path(args.get("path"))
    per_page = _clean_int(args.get("per_page"), name="per_page", default=20, lo=1, hi=MAX_PER_PAGE)
    page = _clean_int(args.get("page"), name="page", default=1, lo=1, hi=MAX_PAGE)

    params: dict[str, object] = {"per_page": per_page, "page": page}
    if ref:
        params["sha"] = ref
    if path:
        params["path"] = path
    data = _get_json(f"/repos/{owner}/{name}/commits", params)
    if not isinstance(data, list):
        raise GitHubError("Unexpected response from GitHub commits endpoint.")

    rows = []
    for item in data:
        if not isinstance(item, dict):
            continue
        sha = str(item.get("sha") or "")[:12]
        commit = item.get("commit") or {}
        author_obj = commit.get("author") or {}
        author = str((item.get("author") or {}).get("login") or author_obj.get("name") or "?")
        date = str(author_obj.get("date") or "-")
        subject = str(commit.get("message") or "").splitlines()[0] if commit.get("message") else ""
        rows.append(f"{sha} | {date} | {author} | {subject[:160]}")

    ctx.meta["results"] = len(rows)
    head = f"Commits for {owner}/{name}" + (f" @ {ref}" if ref else "") + (f" ({path})" if path else "")
    if not rows:
        return f"{head}\n(no commits found)"
    return f"{head} (page {page}, {len(rows)} shown):\n" + "\n".join(rows)


def _action_diff(ctx: ToolContext, args: dict) -> str:
    owner, name = _parse_repo(args.get("repo"))
    sha = _clean_ref(args.get("sha"), field="sha")
    base = _clean_ref(args.get("base"), field="base")
    head = _clean_ref(args.get("head"), field="head")
    path = _clean_path(args.get("path"))
    max_bytes = _clean_int(args.get("max_bytes"), name="max_bytes", default=DEFAULT_DIFF_BYTES, lo=1, hi=MAX_DIFF_BYTES)

    if sha and (base or head):
        raise GitHubError("Pass either sha (single commit) or base + head (compare), not both.")
    if not sha and not (base and head):
        raise GitHubError("action='diff' requires either sha or both base and head.")

    if sha:
        data = _get_json(f"/repos/{owner}/{name}/commits/{_encode_ref_path(sha)}")
        if not isinstance(data, dict):
            raise GitHubError("Unexpected response from GitHub commit endpoint.")
        commit = data.get("commit") or {}
        subject = str(commit.get("message") or "").splitlines()[0] if commit.get("message") else ""
        title = f"Commit {owner}/{name}@{str(data.get('sha') or sha)[:12]}: {subject[:160]}"
    else:
        assert base is not None and head is not None
        data = _get_json(f"/repos/{owner}/{name}/compare/{_encode_ref_path(base)}...{_encode_ref_path(head)}")
        if not isinstance(data, dict):
            raise GitHubError("Unexpected response from GitHub compare endpoint.")
        status = data.get("status") or ""
        ahead = data.get("ahead_by", 0)
        behind = data.get("behind_by", 0)
        title = f"Compare {owner}/{name} {base}...{head} ({status}, +{ahead}/-{behind} commits)"

    files = data.get("files") or []
    if not isinstance(files, list):
        files = []

    prefix = f"{path}/" if path else ""
    selected = []
    for f in files:
        if not isinstance(f, dict):
            continue
        fname = str(f.get("filename") or "")
        prev = str(f.get("previous_filename") or "")
        if path and not (
            fname == path or fname.startswith(prefix) or prev == path or prev.startswith(prefix)
        ):
            continue
        selected.append(f)

    ctx.meta["results"] = len(selected)
    if not selected:
        return f"{title}\n(no changed files matched)"

    sections = [f"{title} | {len(selected)} file(s):"]
    used = 0
    truncated = False
    for f in selected:
        fname = str(f.get("filename") or "?")
        fstatus = str(f.get("status") or "modified")
        adds = f.get("additions", 0)
        dels = f.get("deletions", 0)
        prev = f.get("previous_filename")
        label = f"{prev} -> {fname}" if prev else fname
        file_head = f"\n--- {fstatus}: {label} (+{adds}/-{dels}) ---"
        patch = f.get("patch")
        body = f"\n{patch}" if isinstance(patch, str) and patch else "\n[patch omitted by GitHub]"
        chunk = file_head + body
        chunk_bytes = len(chunk.encode("utf-8"))
        if used + chunk_bytes <= max_bytes:
            sections.append(chunk)
            used += chunk_bytes
            continue
        remaining = max_bytes - used
        if remaining > 0:
            clipped, _, _ = _truncate_utf8(chunk, remaining)
            sections.append(clipped)
        truncated = True
        break

    out = "".join(sections)
    if truncated:
        out += f"\n[diff truncated at {max_bytes:,}-byte cap; pass path or increase max_bytes up to {MAX_DIFF_BYTES:,}]"
    return out


def login_of(token: str) -> str:
    """The GitHub account TOKEN belongs to. GitHubError when GitHub doesn't take it."""
    use = _ACCOUNT_TOKEN.set(token)
    try:
        user = _get_json("/user")
    finally:
        _ACCOUNT_TOKEN.reset(use)
    login = user.get("login") if isinstance(user, dict) else None
    if not isinstance(login, str) or not OWNER_RE.fullmatch(login):
        raise GitHubError("GitHub didn't say whose token this is.")
    return login


def tool_github_read(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    use = _ACCOUNT_TOKEN.set(None if ctx.home else ctx.credential)
    try:
        return _read(ctx, args)
    finally:
        _ACCOUNT_TOKEN.reset(use)


def _read(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    if set(args) - ALLOWED_ARGS:
        return "Unknown argument for github_read.", True
    action = args.get("action")
    if action not in ACTIONS:
        return f"action must be one of: {', '.join(ACTIONS)}.", True
    token = _current_token()
    try:
        if action == "repos":
            out = _action_repos(ctx, args)
        elif action == "tree":
            out = _action_tree(ctx, args)
        elif action == "file":
            out = _action_file(ctx, args)
        elif action == "search":
            out = _action_search(ctx, args)
        elif action == "commits":
            out = _action_commits(ctx, args)
        else:
            out = _action_diff(ctx, args)
        return _scrub(out, _current_token() or token), False
    except GitHubError as exc:
        return _scrub(str(exc), _current_token() or token), True


GITHUB_INSTRUCTIONS = (
    "GitHub read-only access (github_read): inspect the repositories your account's "
    "GitHub token can read. Actions: repos (list repos), tree (list files/dirs), file (read a "
    "file with size cap and optional start_line/end_line), search (search code), commits (commit "
    "log), and diff (commit sha or base..head compare). Read-only: never modifies repositories, "
    "and never paste tokens or secrets found in private repos onto the board."
)


TOOLS = [
    McpTool(
        name="github_read",
        title="Read GitHub repositories (read-only)",
        description=(
            "Read-only GitHub API access (GET https://api.github.com only). "
            "Actions: 'repos' (list accessible repos), 'tree' (list repo files/dirs), "
            "'file' (read one UTF-8 file up to 256 KiB, optional start_line/end_line), "
            "'search' (code search), 'commits' (commit log), 'diff' (commit sha or base/head compare)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(ACTIONS),
                    "description": "Operation: repos, tree, file, search, commits, or diff.",
                },
                "owner": {
                    "type": "string",
                    "description": "Optional owner filter for action='repos'.",
                },
                "repo": {
                    "type": "string",
                    "description": "Repository in 'owner/name' form (required for tree, file, commits, diff; optional for search).",
                },
                "ref": {
                    "type": "string",
                    "description": "Branch, tag, or commit SHA (optional for tree, file, commits).",
                },
                "path": {
                    "type": "string",
                    "description": "File or directory path within the repo (required for file; optional filter for tree, search, commits, diff).",
                },
                "query": {
                    "type": "string",
                    "maxLength": MAX_QUERY_LEN,
                    "description": "Search query (required for search; optional substring filter for repos).",
                },
                "sha": {
                    "type": "string",
                    "description": "Single commit SHA for action='diff'.",
                },
                "base": {
                    "type": "string",
                    "description": "Base ref for compare mode in action='diff' (pair with head).",
                },
                "head": {
                    "type": "string",
                    "description": "Head ref for compare mode in action='diff' (pair with base).",
                },
                "recursive": {
                    "type": "boolean",
                    "default": True,
                    "description": "For action='tree': true lists recursively via git trees; false lists one directory.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TREE_ENTRIES,
                    "default": DEFAULT_TREE_ENTRIES,
                    "description": "Maximum tree entries to return for action='tree'.",
                },
                "per_page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PER_PAGE,
                    "description": "Page size for repos, search, and commits (max 50).",
                },
                "page": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_PAGE,
                    "default": 1,
                    "description": "Page number for repos, search, and commits.",
                },
                "max_bytes": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_FILE_BYTES,
                    "description": (
                        "Maximum UTF-8 bytes returned for the file content or diff body only "
                        "(excludes the metadata header and truncation notice; default 65,536, max 262,144)."
                    ),
                },
                "start_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-indexed first line to return for action='file'.",
                },
                "end_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Optional 1-indexed last line (inclusive) to return for action='file'.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        func=tool_github_read,
        scope=GITHUB_READ,
        kind=CONNECTED,
        service="github",
        read_only=True,
        annotations={"openWorldHint": True},
        audit_args=False,
    ),
]
