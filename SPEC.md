# Study Hub — architecture spec

This is the contract for the multi-user study hub hosted on homebox's tailnet.
Phase 1 implemented the hub core: always-on serving, username + 4-digit-PIN
auth, a home page, the `static` tool kind, chat route stubs, and this document.

Phase 2a (another worker, branch `mlp-adapter`) mounts `ml_practice` as an
`app` tool.
Phase 2b (branch `chat`) implements the shared chat service described below.

The canonical remote is a private GitHub repository (`Jak-Kolb/study_hub`).
User data, exam content, course PDFs, and secrets must never enter git.

---

## Goals

1. Always hosted on Jak's tailnet from homebox (systemd user service).
2. Visitors must log in or create an account: username + 4-digit PIN only.
3. After login, a home page lists every registered practice tool. `ml_practice`
   is first; other tools (study_app now; sci_exam_3 later) appear as cards.
4. Each user has their own progress, chatbot, and history for each tool.
   Chat context is scoped per `(user_id, tool_id)`.
5. The LLM must not load onto the GPU until someone actually sends a chat
   message. The hub never sends warmup or preload requests.
6. Adding a new tool is a `tools/<id>/tool.toml` (plus files or an adapter)
   and a service restart.

The outer security boundary is the tailnet. The process runs as `user`.
There is no OS-level isolation between users; see [Security notes](#security-notes).

---

## Topology

```
browser on the tailnet
    │  http://studyhub.example.com/          (type http:// ; port 80)
    │  http://100.64.0.10/  and  :8080/
    │  http://homebox.example.ts.net:8080/
    ▼
study-hub (aiohttp)  binds ONLY 100.64.0.10, ports 80 and 8080
    │
    ├─ SQLite  ~/.local/share/study_hub/hub.db
    ├─ per-user dirs  ~/.local/share/study_hub/users/<user_id>/<tool_id>/
    ├─ static files of a tool (read-only reference, e.g. ~/code/study_app)
    └─ (phase 2b) POST http://100.64.0.10:8800/v1/chat/completions
                    Authorization: Bearer <homebox_llm_api key>
                    model: osgilai
                    ──► gateway ──► Ollama 127.0.0.1:11434 ──► GPU
```

- Code default port: **8080** (`STUDY_HUB_PORT`). On homebox the systemd drop-in sets `STUDY_HUB_PORT=80` and `STUDY_HUB_EXTRA_PORTS=8080`, so both ports are served. Port 80 is allowed because `/etc/sysctl.d/99-studyhub.conf` sets `net.ipv4.ip_unprivileged_port_start=80`.
- Allowed `Host` values (port stripped): `100.64.0.10`,
  `homebox.example.ts.net`, `homebox`, `studyhub.example.com`. Override with `STUDY_HUB_ALLOWED_HOSTS`
  (comma-separated). Anything else → 403.
- Bind address: `STUDY_HUB_BIND` (default `100.64.0.10`). Never bind
  `0.0.0.0` or the LAN address.
- systemd user unit: `~/.config/systemd/user/study-hub.service`
  plus drop-in `study-hub.service.d/ports.conf`.
  (`Restart=always`, `RestartSec=10`, logs appended to
  `~/.local/share/study_hub/logs/study-hub.log`). The restart loop covers
  boot-before-Tailscale, same pattern as `homebox-llm-api.service`.
- Ollama listens only on localhost. The hub (phase 2b) must talk to the
  **gateway on port 8800**, never to `127.0.0.1:11434` directly.
- Notes MCP: when `STUDY_HUB_MCP_PUBLIC_URL` and `STUDY_HUB_MCP_OWNER_LOGIN`
  are set (drop-in `mcp.conf`), the same process also runs a second, minimal
  aiohttp app (`mcp_server.make_mcp_app`) on `127.0.0.1:8811`. Tailscale
  Funnel publishes it as `https://homebox.example.ts.net:10000`. It is the
  only thing on homebox reachable from the public internet. A tailnet-only
  `tailscale serve` on `:8444` is a second door for CLI agents
  (`STUDY_HUB_MCP_EXTRA_HOSTS`; `/mcp` only).

```
Claude (Anthropic servers) ──► Funnel relay ──► tailscaled :10000 ──► 127.0.0.1:8811
                                                                       /mcp + OAuth only
browser on tailnet ──► tailscaled :10000 (adds Tailscale-User-Login) ──► /authorize approval
```

Environment:

| variable | default | purpose |
|---|---|---|
| `STUDY_HUB_BIND` | `100.64.0.10` | listen address |
| `STUDY_HUB_PORT` | `8080` | listen port (80 on homebox via the drop-in) |
| `STUDY_HUB_EXTRA_PORTS` | empty | comma-separated extra listen ports (8080 on homebox) |
| `STUDY_HUB_ALLOWED_HOSTS` | `100.64.0.10,homebox.example.ts.net,homebox,studyhub.example.com` | Host allowlist |
| `STUDY_HUB_DATA_DIR` | `~/.local/share/study_hub` | SQLite + user dirs + logs |
| `STUDY_HUB_TOOLS_DIR` | `<repo>/tools` | tool registry (in git) |
| `STUDY_HUB_TOOLS_EXTRA_DIR` | `<data>/tool_content` | extra tool dirs outside git, comma-separated |
| `STUDY_HUB_LLM_URL` | `http://100.64.0.10:8800/v1/chat/completions` | chat gateway (phase 2b) |
| `STUDY_HUB_LLM_KEY_FILE` | `~/.config/homebox_llm_api/api_key` | bearer key for the gateway |
| `STUDY_HUB_LLM_MODEL` | `osgilai` | model name sent to the gateway |
| `STUDY_HUB_LLM_TIMEOUT_SEC` | `300` | upstream timeout; cold load can take ~45s |
| `STUDY_HUB_NOTES_DIR` | `<data>/notes` | notes library (one folder per subject) |
| `STUDY_HUB_MCP_PUBLIC_URL` | unset | public base URL of the MCP app; MCP is off unless set together with the owner login |
| `STUDY_HUB_MCP_OWNER_LOGIN` | unset | only Tailscale login that may approve a connector |
| `STUDY_HUB_MCP_BIND` / `STUDY_HUB_MCP_PORT` | `127.0.0.1` / `8811` | MCP app listener |
| `STUDY_HUB_B2T_URL` | `http://127.0.0.1:8765` | b2t harness viewer API used by the B2T MCP tools |

---

## Data layout

```
~/.local/share/study_hub/          # outside every git repo
  hub.db                           # users, sessions, lockouts, tool_kv, chat_messages
  hub.db-wal / hub.db-shm
  logs/study-hub.log
  tool_content/<id>/               # private exam tools (loaded via STUDY_HUB_TOOLS_EXTRA_DIR)
  users/
    <user_id>/                     # integer primary key, not the username
      <tool_id>/                   # adapter-owned files (workspace, logs, …)
```

SQLite schema (already created by phase 1):

```sql
users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,     -- normalized: lowercase [a-z0-9_-]{3,32}
    pin_salt BLOB NOT NULL,
    pin_hash BLOB NOT NULL,            -- hashlib.scrypt, n=2**14, r=8, p=1, dklen=64
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL           -- UTC ISO-8601
);

sessions (
    token TEXT PRIMARY KEY,            -- secrets.token_urlsafe(32)
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL           -- sliding 14-day TTL
);

auth_failures (
    id INTEGER PRIMARY KEY,
    username TEXT,
    client_ip TEXT NOT NULL,
    at TEXT NOT NULL
);

lockouts (
    username TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    updated_at TEXT NOT NULL
);

tool_kv (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,               -- string (typically JSON text)
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, tool_id, key)
);

chat_messages (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    role TEXT NOT NULL,                -- 'user' | 'assistant' | 'system'
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);
```

Indexes already exist on `(user_id, tool_id, id)` for chat, on session expiry,
and on auth-failure `(username, at)` / `(client_ip, at)`.

Phase 2b should reuse `chat_messages` as-is. Do not invent a parallel store.
If you need extra columns (token counts, model name), ADD COLUMN in a clearly
named migration function in `db.py` and keep it backward compatible.

---

## Auth and security

### Accounts

- Username: trimmed, lowercased, must match `^[a-z0-9_-]{3,32}$`.
- PIN: exactly four digits `^\d{4}$`.
- PIN storage: per-user random 16-byte salt + `hashlib.scrypt` with
  `n=2**14, r=8, p=1, dklen=64`. Compare with `hmac.compare_digest`.
- Sign-up is open to anyone who can reach the tailnet address.
- The first account created (`COUNT(users) == 0` inside an immediate
  transaction) is admin. Later accounts are not. Promote with
  `study-hub-admin make-admin <user>`.
- Admin today is only a flag (shown as a pill on the home page) plus the CLI.
  There is no separate admin UI in phase 1.

### Lockout

PINs have 10,000 possibilities, so guessing must be slow and rate-limited.

- Per-username: after **5** consecutive bad tries, lock that username.
  Backoff starts at 30 s and doubles each extra failure, capped at 15 minutes.
  While locked, even the correct PIN is rejected (same 429 message) so a
  lockout does not become an oracle.
- Per-client-IP: more than **20** failures from one IP in a 10-minute window
  → 429 for that IP. `request.remote` is the client address; there is no
  reverse proxy, so do not trust `X-Forwarded-For`.
- A successful login clears that username's lockout row.
- Failed attempts are stored in `auth_failures` (username, IP, timestamp)
  without the PIN.

### Sessions

- Cookie name: `study_hub_session`.
- Value: 32-byte urlsafe token stored server-side in `sessions`.
- Flags: `HttpOnly`, `SameSite=Strict`, `Path=/`, `Max-Age` = 14 days.
  No `Secure` flag: the site is HTTP; Tailscale encrypts the transport.
- Sliding expiry: each authenticated request refreshes `last_seen_at` and
  `expires_at`.
- Logout deletes the server row and clears the cookie.
- Resetting a PIN (CLI) ends that user's sessions.

### Request guards (middleware, already implemented)

1. Host header (port stripped) must be in the allowlist → otherwise 403.
2. Any non-GET/HEAD request, and any WebSocket upgrade, must have
   `Origin` exactly equal to `{scheme}://{request.host}` → otherwise 403.
3. Session cookie resolved to `request["user"]` (`User | None`).

Authenticated routes: `/`, `/t/*`, `/api/me`, `/api/tools`,
`/api/tools/{id}/store`, `/api/chat/{id}` and its history.
Unauthenticated `/t/*` **redirects** to `/login?next=...`.
Unauthenticated `/api/*` (except signup/login/logout) returns **401 JSON**.
`/login`, `/health`, `/static/*`, `POST /api/login`, `POST /api/signup`
are reachable without a session (still host-checked; writes still origin-checked).

`next` must be a same-origin relative path starting with `/` but not `//`.

Do not log PINs, session tokens, chat content, or API keys.

---

## Tool registry

Each tool is a directory `tools/<tool_id>/` containing `tool.toml`.

```toml
id = "study_app"                         # optional; defaults to the directory name
name = "Before the Encoder — defense prep"
description = "One or two sentences for the home-page card."
kind = "static"                          # "static" or "app"
root = "/home/user/code/study_app"  # static only; absolute or relative to this dir
adapter = "adapter:mount"                # app only; see below
sort = 2                                 # lower first; ml_practice is 1
enabled = true
allow_inline_scripts = false         # static only; if true, CSP on /t/<id>/ allows inline scripts and eval

[chat]
enabled = true
system_prompt = """..."""                 # tool-specific tutor instructions
history_limit = 40                        # max stored turns loaded per request
context_files = ["NOTES.md"]              # optional; files relative to this tool dir
context_hook = "adapter:chat_context"     # optional; app tools only
retrieval_files = ["content.js"]          # optional; BM25 over parsed chunks, no GPU
retrieval_budget_tokens = 9000            # how much retrieved text to add each turn
reasoning_effort = "low"                  # "low" | "medium" | "high"; sent to the gateway
widget = true                             # static tools: inject the docking Ask panel
```

`kind = "static"`: the hub serves `root` read-only under `/t/<id>/`.
Phase 1 does this end-to-end, including a localStorage shim (next section).

`kind = "app"`: the hub imports `adapter` at startup and calls `mount(...)`.
If the import or mount fails, the hub logs a warning and serves a placeholder
page so the home-page card still exists.

`adapter` and `context_hook` are `module:attribute`:

- `adapter:mount` means `tools/<tool_id>/adapter.py` exposing `mount`.
- Anything else (`study_hub.adapters.ml_practice:mount`) is a normal import.

Python types live in `src/study_hub/tools.py`: `Tool`, `ToolContext`,
`ChatConfig`, `load_tools`, `resolve_callable`.

---

## Static tools

Used for `study_app`, `study_guides`, and future HTML/JS study tools such as
an uploaded `sci_exam_3`.

### Serving

- URL prefix: `/t/<tool_id>/` (and `/t/<tool_id>/<rel path>`).
- Files are resolved under `root` with a path-escape check.
- Directory → `index.html`.
- Rejected: any path component starting with `.`, plus `__pycache__`,
  `.venv`, `node_modules`, `.git`, and `*.py` / `*.pyc` / `*.toml`.
- HTML responses are rewritten: immediately after `<head>` the hub injects

  ```html
  <script type="application/json" id="study-hub-store">{"originalKey":"value",...}</script>
  <script src="/static/storage_shim.js"
          data-tool-id="study_app" data-user-id="1"></script>
  ```

  The seed is that user's `tool_kv` rows for this tool. Injection is
  synchronous so the tool's ES modules see the right data on first paint.

### localStorage shim (`/static/storage_shim.js`)

Runs as a classic (non-module) script before the tool's modules:

1. Prefixes every `localStorage` key with `sh:<user_id>:<tool_id>:`.
   Two accounts in one browser therefore cannot read each other's keys.
2. Seeds those prefixed keys from `window.__STUDY_HUB_STORE__`.
3. On `setItem` / `removeItem` / `clear`, debounces a
   `PUT /api/tools/<tool_id>/store` with the **unprefixed** key map, so
   progress follows the user across browsers.
4. Flushes on `pagehide` and when the tab becomes hidden.
5. Adds a small "← Study Hub" link so the user can leave the tool.

The tool itself is not modified. `study_app` keeps writing `bte-study-v1`;
the shim transparently namespaces and syncs it.

### Store API (implemented)

```
GET  /api/tools/{tool_id}/store
     → { "keys": { "<original key>": "<string value>", ... } }

PUT  /api/tools/{tool_id}/store
     body: { "keys": { ... } }     # replaces the user's map for this tool
     → { "ok": true }
```

Auth + origin required. Values are strings (typically `JSON.stringify`'d
objects). Size cap: key ≤ 256 chars, value ≤ 2 MB.

This API is also the right place for a future "export/import my progress"
feature; do not have adapters invent a second KV store.

---

## App adapter interface

Phase 2a implements this for `ml_practice` by adding
`tools/ml_practice/adapter.py` (the `tool.toml` already points at
`adapter:mount` and `adapter:chat_context`). Do not change the hub's
auth, host checks, or URL layout unless this spec is updated.

### `mount`

```python
from aiohttp import web
from study_hub.tools import ToolContext

def mount(app: web.Application, prefix: str, ctx_factory) -> None:
    """Register this tool's routes on the hub app.

    app:          the hub's aiohttp Application (already has middleware).
    prefix:       '/t/<tool_id>' with no trailing slash, e.g. '/t/ml_practice'.
    ctx_factory:  (request) -> ToolContext
                  Safe to call only after the hub middleware has run.
                  request["user"] is set; ctx_factory raises 401 if missing.
    """
```

`ToolContext` (frozen dataclass in `study_hub.tools`):

| field | type | meaning |
|---|---|---|
| `tool` | `Tool` | parsed `tool.toml` |
| `user` | `User` | `id`, `username`, `is_admin`, `created_at` |
| `data_dir` | `Path` | `~/.local/share/study_hub/users/<user_id>/<tool_id>/` (created) |
| `request` | `web.Request` | the current request |

`User` lives in `study_hub.auth`.

### Rules for adapters

1. Register routes under `prefix` and `prefix + '/...'` only.
   Do not bind a socket. Do not start a second aiohttp site.
2. All per-user writable state goes in `ctx.data_dir`. Never write into
   `~/code/ml_practice`, another user's directory, or any git repo.
3. **Do not set process-global `os.environ` per request** (for example
   `DRILL_HOME` or `ML_PRACTICE_ROOT`). Concurrent requests would clobber
   each other. Use a `contextvars.ContextVar` and monkeypatch the tool's
   `drill_home()` / `home()` (or equivalent) at mount time to read that var.
   `ML_PRACTICE_ROOT` can stay pointed at the shared read-only checkout.
4. Trust the hub session. Disable the studio's own token cookie and its
   `127.0.0.1`-only host check; the hub already enforces Host + Origin + login.
5. Do not talk to Ollama or `homebox_llm_api` from the adapter. Chat goes
   through `POST /api/chat/<tool_id>` (phase 2b).
6. Do not log other users' code, PINs, or chat.

### Recommended `ml_practice` URL prefix

The current studio frontend talks to absolute paths: `/api/course`,
`/api/problems/{id}`, `/ws/terminal`, `/static/...`, `/api/chat`.
Mounted under `/t/ml_practice` those would hit the hub by mistake
(and `/static` / `/api/chat` already belong to the hub).

The clean fix is a small change **in the ml_practice repo** (phase 2a may
do this; phase 1 must not): honor something like
`ML_PRACTICE_URL_PREFIX=/t/ml_practice` so every `fetch`, WebSocket, and
static link is prefixed. Then:

| studio today | under the hub |
|---|---|
| `GET /` | `GET /t/ml_practice/` |
| `/api/course`, `/api/problems/...` | `/t/ml_practice/api/...` |
| `/static/...` | `/t/ml_practice/static/...` |
| `/ws/terminal` | `/t/ml_practice/ws/terminal` |
| `POST /api/chat` | **`POST /api/chat/ml_practice`** (hub chat, not prefixed) |
| `/api/chat/settings` | drop provider-key UI; the hub owns the model |

The Ask panel should load history from `GET /api/chat/ml_practice/history`
and post new messages to `POST /api/chat/ml_practice`. It should not ask
the user for an API key.

`DRILL_HOME` for a request = `ctx.data_dir`. That relocates
`workspace/`, `logs/attempts.csv`, `logs/lessons.csv`, and
`.drill_state.json` per user, which is exactly "their version" of the
course. The exercise catalog, lessons, and solutions stay in the shared
`~/code/ml_practice` checkout (read-only from the adapter's point of view).

### Terminal tab (important)

The studio Terminal is a **real shell as user `user`**. In a multi-user
hub that means any logged-in person could read:

- `~/.local/share/study_hub/hub.db` (PIN hashes, chat, everyone else's KV)
- other users' `data_dir`s
- `~/.config/homebox_llm_api/api_key`

There is no docker, no bubblewrap, and no sudo to create extra uids.
In hub mode the Terminal tab is **admin-only**, and Run/Submit for everyone
else goes through the unshare sandbox in `~/code/ml_practice` (branch `hub`).
Do not ship an unrestricted shell to tailnet users.

### Optional chat context hook

```python
async def chat_context(ctx: ToolContext, body: dict) -> str:
    """Extra system-prompt material for this turn.

    `body` is the JSON the client posted to POST /api/chat/<tool_id>
    (message, optional page context: problem id, code, last result, …).
    Return plain text that will be appended to tool.toml's system_prompt.
    Do not include secrets. Keep it reasonably short.
    """
```

If `tool.toml` has `[chat] context_hook = "adapter:chat_context"`, phase 2b
calls this on every chat POST. Phase 2a should implement it for
`ml_practice` so the model sees the current prompt, editor buffer, and last
run/test output (the standalone studio already gathers that).

If the hook is missing, chat still works with only `system_prompt` + history.

---

## Chat interface

Implemented in `src/study_hub/chat.py` (wired from `server.py`) without
changing the URLs or request shapes below. History is stored in
`chat_messages` and is strictly keyed by `(user_id, tool_id)`.

### HTTP

All three require a session and a known `tool_id`. Writes need a valid Origin.

```
POST /api/chat/{tool_id}
Content-Type: application/json

{
  "message": "string",          # required, the new user utterance
  "reset": false,               # optional; if true, start a fresh thread
                                # (keep old rows or mark them; see below)
  "page": { ... }               # optional, tool-specific, passed to context_hook
}

Response: 200 text/plain (JSON lines), streamed:

{"t":"text","d":"..."}          # one or more chunks
{"t":"done"}
{"t":"error","d":"user-visible message"}

A disabled `[chat] enabled = false` tool returns 404
`{"error":"chat is disabled for this tool"}`.

If the runtime flag file `<data_dir>/chat_disabled` exists (default
`~/.local/share/study_hub/chat_disabled`), POST returns 503
`{"error":"Chat is turned off right now while Jak uses the PC.","disabled":true}`
and does not contact the LLM gateway. GET history still returns this user's
messages and adds `"disabled": true` plus `"disabled_message"`. DELETE history
is unchanged. The rest of the site is unaffected. No service restart is
needed; `llm-off` / `llm-on` on PATH write or remove this file (and the
gateway's matching flag) and unload the GPU.


GET /api/chat/{tool_id}/history
→ { "messages": [
      {"role":"user"|"assistant","content":"...","created_at":"..."},
      ...
    ] }

Reads `chat_messages` for `(request.user.id, tool_id)` in id order,
excluding role `system` (system text is rebuilt each turn from the generic
tutor rules, `tool.toml`, optional `context_files`, optional `context_hook`,
and any `page` the client sent).


DELETE /api/chat/{tool_id}/history
→ { "ok": true }   # delete this user's rows for this tool
```

`reset: true` on POST should behave like DELETE + then send the new message
(so the UI can have a "new conversation" control without a second round trip).

### How to call the model

1. Look up the tool; 404 if unknown. 400 if `message` is missing/empty.
2. If `tool.chat.enabled` is false → 404 or 403 with a clear JSON error.
3. Build the system prompt from, in order:
   generic tutor rules, `tool.chat.system_prompt`, any `context_files`
   (resolved inside the tool directory), BM25 hits from `retrieval_files`
   (if set) using the new message plus any visible page text,
   `await context_hook(ctx, body)` if the tool declares a hook that can be
   imported, and any `page` title/URL/visible text the client sent. Missing
   hooks are skipped; chat still works. Large exam banks in `content.js`
   are parsed into cards, questions, and studies — never dumped whole
   into the 32k window.
4. Load the last `tool.chat.history_limit` messages for `(user_id, tool_id)`
   from `chat_messages`, then drop oldest turns so the prompt fits in about
   28k of the 32k-token context window. This is trimming only — the hub
   never calls the model just to summarize, because that would load the GPU.
5. Append the new user message to the DB **before or after** the model call;
   append the assistant reply after a successful completion. Use a transaction
   so a crash does not store a user message with no way to tell.
6. Call the gateway:

   ```
   POST http://100.64.0.10:8800/v1/chat/completions
   Authorization: Bearer <contents of ~/.config/homebox_llm_api/api_key>
   Content-Type: application/json

   {
     "model": "osgilai",
     "stream": true,
     "reasoning_effort": "<tool.chat.reasoning_effort>",
     "messages": [
       {"role": "system", "content": "<built prompt>"},
       ...history...,
       {"role": "user", "content": "<this message>"}
     ],
     "docs": false
   }
   ```

   The key file is mode 0600; never send it to the browser or write it into
   logs, HTML, or this git repo. `"docs": false` turns off the gateway's
   docs-library tools so answers come from hub context only.

7. Stream only the visible answer text (`delta.content`) out as
   `{"t":"text","d":"..."}` lines, then `{"t":"done"}`. Reasoning /
   thinking deltas are discarded and never stored. On failure after the
   stream has started, `{"t":"error","d":"..."}`; if nothing was written
   yet, return 502 JSON. Closing the client aborts the upstream request.
   At most two completions run at once (one GPU) and a user may only have
   one in flight; extras get a short "busy" or "slow down" JSON error.

### GPU / no-warmup rule

- Do **not** call `GET /v1/models` just to warm anything (listing models is
  probably fine — confirm it does not load weights — but you do not need it
  on every request; the model name is `osgilai`).
- Do **not** send an empty or dummy completion at startup, on login, on
  opening a tool, or on opening the chat panel.
- Do **not** import ollama or talk to `127.0.0.1:11434`.
- The first request that may hit the GPU is a real user `POST /api/chat/...`
  with a real `message`.
- Ollama is already configured with `OLLAMA_KEEP_ALIVE=30m` and loads lazily.
  After 30 idle minutes the weights drop; the next real message loads them
  again (~45 s). Surface that delay as streaming starting late, not as a
  preload.

### Client UI

There is no chat widget on the home page. Each tool owns its own UI:

- `ml_practice` (`kind = "app"`): reuse the existing Ask panel, pointed at
  these endpoints (phase 2a). The hub does **not** inject a widget into app
  tools.
- `static` tools: the hub injects `/static/chat_widget.css` and
  `/static/chat_widget.js` (a full-height Ask panel on the right; the host
  page shrinks to sit beside it on wide windows) into HTML responses, the
  same way it injects `storage_shim.js`. Set `[chat] widget = false` to opt
  out. The widget is CSP-friendly (no inline scripts) and renders Markdown
  safely with no raw HTML. Opening the panel only GETs history — that does
  not touch the GPU. The first GPU contact is sending a real message. The
  widget also sends the currently visible page text (`page.text`, trimmed)
  so the tutor can see the question or card on screen.

History is per `(user, tool)`. Opening `study_app` must not show
`ml_practice` transcripts and vice versa.

### Notes grounding and tutor mode (`notes_grounding.py`)

Admin account only, and only when the notes library has notes in scope;
otherwise requests and responses are unchanged.

- Request: `POST /api/chat/{tool_id}` also accepts `mode` (`"ask"` |
  `"tutor"`) and `notes_subject` (a subject name, `""` for all subjects).
  Without `notes_subject` the tool's `[chat] notes_subject` applies.
- Retrieval: `NotesStore.search` (BM25 + half-weight Porter stems) over
  sections, top 5 above 25% of the best score, ~9,000 characters. Tutor
  mode searches with the message plus the last assistant message, and falls
  back to two random sections of the subject when nothing matches.
- Prompt: the numbered passages and the answer (or tutor) rules are appended
  to the system prompt. With no hits, a short "notes don't cover this" rule
  is appended instead.
- Stream: before the first `text` event the hub sends
  `{"t": "notes", "d": {"subject", "tutor", "covered", "sources": [{"n",
  "path", "subject", "title", "where", "url"}]}}`. `url` is
  `/notes#view=<quoted path>`. Clients that don't know the event ignore it.
- Storage: `chat_sources(message_id, sources)` holds that object for the
  saved assistant message; `GET .../history` returns it as `notes` on the
  message, plus a top-level `notes: {available, subjects, default_subject}`
  so the panel can show the Tutor button and subject picker.
- `tool_id = "notes"` is a built-in chat for the Materials page (admin only,
  404 for everyone else, not in the tool registry or on the home page).

---

## HTTP routes (phase 1)

| method | path | auth | notes |
|---|---|---|---|
| GET | `/` | redirect if anonymous | home page, tool cards |
| GET | `/login` | no | login / create-account form |
| GET | `/health` | no | `{"ok": true, "service": "study-hub"}` |
| POST | `/api/signup` `/signup` | no | JSON `{username, pin}` or form |
| POST | `/api/login` `/login` | no | same |
| POST | `/api/logout` `/logout` | cookie optional | ends session |
| GET | `/api/me` | yes | `{id, username, is_admin}` |
| GET | `/api/tools` | yes | `{tools: [{id, name, description, kind, chat_enabled}]}` |
| GET/PUT | `/api/tools/{id}/store` | yes | per-user KV for static tools |
| POST | `/api/chat/{id}` | yes | streamed JSON lines; see Chat |
| GET | `/api/chat/{id}/history` | yes | `{messages: [...]}` for this user+tool; adds `disabled` when the runtime flag is set |
| DELETE | `/api/chat/{id}/history` | yes | `{ok: true}` |
| GET | `/t/{id}/...` | redirect if anonymous | static files or app/placeholder |
| GET | `/static/...` | no | hub CSS/JS/shim |
| GET | `/notes` | admin | notes library page |
| GET | `/api/notes` | admin | `{subjects: [{name, notes: [{path, subject, title, kind, size, modified}]}]}` |
| POST | `/api/notes/subjects` | admin | create an empty subject folder `{name}` → `{ok, name}` |
| GET | `/api/notes/search?q=&subject=` | admin | `{hits: [{path, subject, title, where, text, score}]}` (top 20) |
| GET/PUT/DELETE | `/api/notes/file?path=` | admin | read (derived Markdown + `index_status`, `preview`), save Markdown/text `{text}`, move to `notes/.trash/` |
| GET | `/api/notes/raw?path=` | admin | original file (`Content-Type` of the type, `nosniff`). PDFs/images/text inline; `?download=1` forces attachment |
| POST | `/api/notes/upload` | admin | multipart: `subject` + one or more files (see README for types; 100 MB total). Executables and archives rejected |
| GET | `/board` | admin | agent message board page |
| GET | `/api/board?channel=&status=&author=&tag=&q=&limit=` | admin | `{threads: [post + replies], channels, authors, tags, latest_id}`; status `active` = open+ack |
| POST | `/api/board` | admin | `{channel, title, body, tags?, reply_to?}`, author `jak` |
| PATCH/DELETE | `/api/board/{id}` | admin | `{status?, pinned?}` / delete (a root deletes its replies) |

MCP app (`127.0.0.1:8811`, public through Funnel; `Host` must be the public host, or a host in `STUDY_HUB_MCP_EXTRA_HOSTS`, which serves `/mcp` only). Bearer = OAuth access token (the `claude-ai` agent profile) or agent API token. Every `/mcp` request is checked against its agent's binding (door: `funnel`, `tailnet` or `loopback`, plus optional client IPs) before dispatch: outside it, `403 {"error": "outside_binding"}`, unless the agent is on honor (allowed, logged as a warning and in the audit file). Rate limits: 600/min per token on `/mcp`, 1200/min per IP, 30/min per IP on `/register` `/token` `/authorize`; over the limit is `429` + `Retry-After`.

| method | path | auth | notes |
|---|---|---|---|
| POST | `/mcp` | bearer | JSON-RPC: `initialize`, `ping`, `tools/list`, `tools/call`; notifications get 202. Each tool needs one scope (`notes:read`, `board:read`, `board:write`, `b2t:read`, `ops:read`, `llm:ask`): `tools/list` and the `initialize` instructions cover only the caller's scopes, and `tools/call` without the scope returns an error naming it and the grant command. 60 writes/min per token. |
| GET/DELETE | `/mcp` | bearer | 405 (stateless: no SSE stream, no sessions); binding checked first |
| GET | `/.well-known/oauth-protected-resource[/mcp]` | no | RFC 9728 metadata |
| GET | `/.well-known/oauth-authorization-server` | no | RFC 8414 metadata |
| POST | `/register` | no | RFC 7591 DCR; redirect URI must be Claude's callback |
| GET/POST | `/authorize` | tailnet owner | approval page; issues a 5-minute single-use code |
| POST | `/token` | PKCE / refresh token | `authorization_code` and `refresh_token` (rotating) grants |

---

## Adding a tool

Private exam content (question banks, built HTML, README notes) should live
outside git, typically `~/.local/share/study_hub/tool_content/<id>/` with a
`tool.toml` in that same directory. The hub loads every `tool.toml` under
`STUDY_HUB_TOOLS_EXTRA_DIR` (default: that `tool_content` folder) in addition
to `<repo>/tools`. See `ADDING_TOOLS.md` for the copy recipe. Never commit
exam banks or course PDFs.

### A static HTML/JS study tool (e.g. sci_exam_3)

1. Put the files somewhere outside this repo, or under
   `tools/sci_exam_3/www/`. Do not commit large private data if you can
   avoid it; a path reference is enough.
2. Create `tools/sci_exam_3/tool.toml`:

   ```toml
   id = "sci_exam_3"
   name = "SCI Exam 3"
   description = "Study tool for exam 3."
   kind = "static"
   root = "/home/user/code/sci_exam_3"   # or "www"
   sort = 3

   [chat]
   enabled = true
   system_prompt = """You are a tutor for this exam. ..."""
   history_limit = 40
   # context_files = ["outline.md"]     # small notes; not a 300 KB question bank
   # retrieval_files = ["content.js"]   # BM25 over parsed cards/questions
   reasoning_effort = "low"
   widget = true                     # docking Ask panel; set false to hide it
   ```

3. `systemctl --user restart study-hub`
4. The card appears on `/`. Progress is isolated automatically if the tool
   uses `localStorage` (the shim namespaces and syncs it). If it uses
   `sessionStorage` or IndexedDB only, say so — those are not synced yet.

### An app tool (like ml_practice)

1. `tools/<id>/tool.toml` with `kind = "app"` and `adapter = "adapter:mount"`.
2. Write `tools/<id>/adapter.py` implementing `mount` (and optionally
   `chat_context`) as specified above.
3. Restart the service. If mount fails, the placeholder page is shown and
   the reason is in the log.

---

## Admin CLI

```
uv run study-hub-admin list
uv run study-hub-admin reset-pin USERNAME [--pin 1234]
uv run study-hub-admin delete USERNAME
uv run study-hub-admin make-admin USERNAME
uv run study-hub-admin make-admin USERNAME --revoke
uv run study-hub-admin mcp-revoke [--all]
uv run study-hub-admin mcp-token create|revoke NAME
uv run study-hub-admin mcp-token list
uv run study-hub-admin mcp-token grant|ungrant NAME SCOPE [SCOPE ...]   # or: all
uv run study-hub-admin mcp-token bind NAME DOOR [DOOR ...] [--ip IP ...]
uv run study-hub-admin mcp-token honor NAME on|off
```

`mcp-revoke` deletes every OAuth client and token of the notes MCP endpoint;
`--all` also deletes every agent API token and its profile. `mcp-token create
NAME` stores a hashed token and writes the plaintext only to
`~/.config/secrets/studyhub_mcp_NAME.token` (0600); it is never printed. A new
agent gets `notes:read` and the `tailnet` door from any address; `--rotate`
keeps its profile. Each agent's profile (table `mcp_agents`) holds its scopes,
its binding (doors and optional client IPs; IPs do not apply to loopback) and
its honor flag (on: the binding is not enforced, uses outside it are logged).
The claude.ai connector uses the profile `claude-ai`, managed with the same
`grant`/`bind`/`honor` commands. `list` shows every agent's scopes, doors, IPs,
honor, last use and last client IP. The name `jak` is reserved for the owner's
board posts.
`delete` removes the user row (sessions, KV, chat cascade) and the directory
`~/.local/share/study_hub/users/<id>/`.

---

## Current status

Implemented and running on homebox:

- Auth, lockout, sessions, host/origin checks, CSP (with per-tool
  `allow_inline_scripts`).
- Home + login UI, `study-hub-admin`, systemd user unit (ports 80 and 8080).
- `static` kind + shim + store, including `study_app` and extra-dir exam tools.
- `ml_practice` mounted via `tools/ml_practice/adapter.py` (per-user
  `DRILL_HOME`, unshare sandbox, admin-only terminal). Studio changes live in
  `~/code/ml_practice` on branch `hub`.
- Real chat (`chat.py`): streaming against `homebox_llm_api` (`osgilai` /
  `gpt-oss:20b`), docking Ask widget for static tools, BM25 retrieval,
  `"docs": false`. No preload. Tests stub the gateway so pytest cannot load
  the GPU.
- Notes library (`notes.py`, `/notes`, admin only) and the public read-only
  notes MCP endpoint for Claude custom connectors (`mcp_server.py`,
  `oauth.py`), published with Tailscale Funnel on `:10000`.
- MCP B2T and ops tools (`mcp_tools/b2t.py`, `mcp_tools/ops.py`): read-only views of
  the b2t viewer (runs, registry, training, jobs, GPU) and a `homebox_status` health
  check. Whitelisted fields only; no sentence text, transcripts or per-trial output.
- Per-agent MCP access (`api_tokens.py`, `mcp_agents`): one scope per tool, a
  binding (door and client IPs) checked on every `/mcp` request, and an honor flag.

Historical labels: phase 1 was the hub core, phase 2a the ml_practice adapter,
phase 2b chat. Local branch names `mlp-adapter` and `chat` still point at
those ancestor commits.

---

## Security notes

- Tailnet bind is the outer guard. The hub is HTTP, not HTTPS; type
  `http://` explicitly. The session cookie correctly omits `Secure`.
- 4-digit PINs are weak against an offline attack on `hub.db`. scrypt +
  lockout are what we can do without changing Jak's requested PIN scheme.
  File permissions on `~/.local/share/study_hub` should stay `0700`.
- Sign-up is open to anyone who can reach the tailnet address.
- There is no cap on stored chat history, disk under `users/`, or the log
  file. (`history_limit` only caps what is loaded into a prompt.)
- Everyone runs as `user`. Adapters that expose a shell or arbitrary
  file read are a cross-user data leak. See the Terminal warning above.
- `study_app` / other static roots are served read-only; `.git` and `*.py`
  are blocked, but do not point `root` at a directory that contains secrets.
- The notes MCP app is public. Approval requires the tailnet owner's
  identity headers from `tailscale serve`, which Funnel traffic never has;
  the `Host` check stops a DNS-rebound local browser from forging them.
  `/authorize` also refuses any request marked `Tailscale-Funnel-Request`
  (tested from the public internet with forged `Tailscale-User-Login` and
  `X-Forwarded-For`: 403). Tokens (OAuth and agent) are random 256-bit
  values stored hashed. Each agent can use only the tools its scopes allow,
  and only from its binding (refused with 403 otherwise, or logged when on
  honor). In-memory rate limits cap abuse. The main log keeps tool names and
  timing only; arguments, doors and client IPs go to the opt-in 0600 audit file.
  Anything Claude or Grok Bot reads through the public door goes to
  Anthropic or xAI, so keep data-rule material out of the notes library.

---

### Agents on homebox (socket door, approvals)

- Socket door (`STUDY_HUB_MCP_SOCKET`): identity is the caller's Unix uid from `SO_PEERCRED`, mapped in `mcp_uids`; bearer headers are ignored there. Only `/mcp` and `/egress/check` are served on it.
- OAuth sign-in needs Jak's approval in the approvals inbox (`approvals.py`); tailnet identity headers alone only file a request.
- `POST /egress/check` answers the agents' download proxy (`STUDY_HUB_EGRESS_UID` only): allow, pending (request filed for Jak) or denied.
- Board: agents can't edit or delete; Jak's deletes are archived in `board_deleted`; posts with credential-shaped text are refused (`secret_scan.py`).
- Proposals: `/approvals` relays to approverd (root); the hub never sees the code's secret and can't run a proposal itself.

## Running and testing

```bash
cd ~/code/study_hub
uv sync --group dev
uv run pytest
uv run study-hub          # foreground; systemd uses `python -m study_hub`
```

Tests use a temp data dir and a tiny static fixture tool; they do not
need Tailscale, GPU, or the real `study_app` files.
