# Study Hub

Always-on, multi-user site for Jak's practice tools. It runs on **homebox** as the `user` user and binds only the Tailscale address, so it is reachable from Jak's tailnet and not from the public internet.

People on the tailnet create a username and a 4-digit PIN, then open the tools from a home page. Each account has its own progress, chatbot, and history for every tool.

The architecture contract is [SPEC.md](SPEC.md). Step-by-step copy recipes for private exam tools are in [ADDING_TOOLS.md](ADDING_TOOLS.md). This README is the map; those two documents are the detail. If they ever disagree, prefer the code in `src/study_hub/`.

## URLs

The process listens on `100.64.0.10` ports **80** and **8080**. Type `http://` explicitly: HTTPS is not set up, and browsers may otherwise try a secure port that is already used for something else.

| URL | Notes |
|---|---|
| http://studyhub.example.com/ | Cloudflare **DNS-only** A record for `studyhub` → `100.64.0.10`. The name resolves publicly, but that address is only reachable inside the tailnet. |
| http://100.64.0.10/ | Same site, port 80 |
| http://100.64.0.10:8080/ | Same site, kept for old bookmarks |
| http://homebox.example.ts.net:8080/ | MagicDNS name; port 80 works on this host too |

Tailscale encrypts the trip. The hub itself is plain HTTP.

## Running

systemd user unit `study-hub.service`:

- Unit file in this repo: `systemd/study-hub.service`
- Installed copy: `~/.config/systemd/user/study-hub.service`
- Drop-in: `~/.config/systemd/user/study-hub.service.d/ports.conf`
  - `STUDY_HUB_PORT=80`
  - `STUDY_HUB_EXTRA_PORTS=8080`
- `WorkingDirectory=~/code/study_hub`
- `ExecStart=~/code/study_hub/.venv/bin/python -m study_hub`
- `Restart=always` (`RestartSec=10`)
- Logs: `~/.local/share/study_hub/logs/study-hub.log` (appended, no rotation)

Port 80 works for a non-root process because `/etc/sysctl.d/99-studyhub.conf` sets `net.ipv4.ip_unprivileged_port_start=80`.

```bash
cd ~/code/study_hub
uv sync --group dev
uv run pytest
uv run study-hub                 # foreground; honors env / defaults
systemctl --user status study-hub
systemctl --user restart study-hub
```

### Environment

`Config.from_env()` in `src/study_hub/config.py` reads these. `STUDY_HUB_EXTRA_PORTS` is read in `server.py` at startup, not on the `Config` object.

| variable | default | purpose |
|---|---|---|
| `STUDY_HUB_BIND` | `100.64.0.10` | listen address (never `0.0.0.0`) |
| `STUDY_HUB_PORT` | `8080` | main listen port (80 on homebox via the drop-in) |
| `STUDY_HUB_EXTRA_PORTS` | empty | comma-separated extra ports on the same host |
| `STUDY_HUB_TLS_CERT` / `STUDY_HUB_TLS_KEY` | unset | opt-in HTTPS certificate and key |
| `STUDY_HUB_TLS_PORT` | `443` | HTTPS listen port |
| `STUDY_HUB_TLS_BIND` | same as `STUDY_HUB_BIND` | HTTPS listen address; set to `127.0.0.1` when an SNI router owns `:443` |
| `STUDY_HUB_TLS_HOSTNAMES` | `studyhub.example.com` | hostnames whose HTTP `:80` requests redirect to HTTPS |
| `STUDY_HUB_TLS_PROXY_PROTOCOL` | unset | if `1`, the TLS listener accepts PROXY v1 from loopback so `request.remote` is the real client IP |
| `STUDY_HUB_ALLOWED_HOSTS` | `100.64.0.10,homebox.example.ts.net,homebox,studyhub.example.com` | `Host` allowlist (port stripped) |
| `STUDY_HUB_DATA_DIR` | `~/.local/share/study_hub` (or `$XDG_DATA_HOME/study_hub`) | SQLite, user dirs, logs, default `tool_content` |
| `STUDY_HUB_TOOLS_DIR` | `<repo>/tools` | in-git tool registry |
| `STUDY_HUB_TOOLS_EXTRA_DIR` | `<data>/tool_content` | extra tool dirs outside git; comma-separated |
| `STUDY_HUB_LLM_URL` | `http://100.64.0.10:8800/v1/chat/completions` | `homebox_llm_api` gateway |
| `STUDY_HUB_LLM_KEY_FILE` | `~/.config/homebox_llm_api/api_key` | bearer key (mode 0600; never commit) |
| `STUDY_HUB_LLM_MODEL` | `osgilai` | gateway name for the local Ollama model (`gpt-oss:20b`) |
| `STUDY_HUB_LLM_TIMEOUT_SEC` | `300` | upstream timeout; a cold GPU load can take ~45s |

### Admin CLI

```bash
uv run study-hub-admin list
uv run study-hub-admin reset-pin USERNAME          # prompted, or --pin
uv run study-hub-admin delete USERNAME             # user row + users/<id>/ directory
uv run study-hub-admin make-admin USERNAME
uv run study-hub-admin make-admin USERNAME --revoke
```

The first account created on a fresh database is admin. `delete` also removes that user's sessions, `tool_kv`, and `chat_messages` (foreign-key cascade).

## Auth

- Username: trimmed, lowercased, `^[a-z0-9_-]{3,32}$`.
- PIN: exactly four digits. Stored as a per-user 16-byte salt plus `hashlib.scrypt` (`n=2**14`, `r=8`, `p=1`, `dklen=64`), compared with `hmac.compare_digest`.
- Sign-up is open to anyone who can reach the site.
- Session cookie `study_hub_session`: 32-byte urlsafe token, `HttpOnly`, `SameSite=Strict`, `Path=/`, 14-day sliding TTL. No `Secure` flag (the site is HTTP).
- Lockout: after 5 consecutive bad tries on a username, backoff starts at 30s and doubles, capped at 15 minutes. More than 20 failures from one IP in a 10-minute window → 429 for that IP.
- Request guards: `Host` must be on the allowlist; any non-GET/HEAD/OPTIONS request, and any WebSocket upgrade, needs `Origin` exactly `{scheme}://{request.host}`.
- CSP (plus `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`) is applied to every response. Default `script-src 'self'`. If a static tool sets `allow_inline_scripts = true`, requests under `/t/<that-id>/` also get `'unsafe-inline'` and `'unsafe-eval'` — only on that tool's path.

## Architecture

```
study_hub/
  src/study_hub/
    server.py        aiohttp app, middleware, routes, extra-port listen
    auth.py          users, PINs, sessions, lockout
    db.py            SQLite schema and connection
    config.py        env-driven Config
    tools.py         tool.toml loader and adapter types
    static_tool.py   static file serving, store API helpers, shim/widget injection
    chat.py          per-(user, tool) chat against the LLM gateway
    retrieval.py     BM25 over retrieval_files (no GPU, no embeddings)
    admin_cli.py     study-hub-admin
  static/
    app.css / app.js / home.html / login.html / placeholder.html
    storage_shim.js  namespaces localStorage and syncs it to the server
    chat_widget.js / chat_widget.css   docking Ask panel for static tools
    vendor/marked.min.js               Markdown renderer for the widget
  tools/
    ml_practice/     kind=app: adapter.py + tool.toml
    study_app/       kind=static: tool.toml (files stay in ~/code/study_app)
  tests/             pytest; uses a temp data dir, does not touch the GPU
  scripts/llm-off    also llm-on, llm-status (symlinks); linked from ~/.local/bin
  systemd/study-hub.service
  ADDING_TOOLS.md    SPEC.md
```

Routes worth knowing: `/` (home), `/login`, `/health`, `/api/signup` `/api/login` `/api/logout`, `/api/me`, `/api/tools`, `/api/tools/{id}/store`, `/api/chat/{id}` plus `/history`, `/t/{id}/...`, `/static/...`. See SPEC.md for the full table.

## Data and per-user isolation

**Yes — each user's progress is stored separately, including SCI 101 Exam 3.** Nothing is kept only in the browser. A second account (for example someone Alex signs up as) cannot see or overwrite Jak's exam progress or chat.

All of it lives outside git, in `~/.local/share/study_hub/` (created mode `0700`):

```
~/.local/share/study_hub/
  hub.db                 # users, sessions, lockouts, tool_kv, chat_messages
  hub.db-wal / hub.db-shm
  logs/study-hub.log
  chat_disabled          # present when llm-off has turned chat off (runtime flag)
  tool_content/<id>/     # private exam tools (not in this repo)
  users/<user_id>/<tool_id>/   # app-tool files (ml_practice DRILL_HOME, etc.)
```

`hub.db` keys progress by **user id + tool id**:

| table | what it stores | isolation |
|---|---|---|
| `tool_kv` | static-tool `localStorage` (via `storage_shim.js`) | primary key `(user_id, tool_id, key)` |
| `chat_messages` | chat history | queried and indexed as `(user_id, tool_id, …)` |
| `users/<id>/<tool>/` | files for `kind=app` tools | directory per user id, then tool id |

For Exam 3 specifically: the trainer writes a `localStorage` key (`sci101_exam_3_v1`). The shim prefixes it in the browser as `sh:<user_id>:sci101-exam-3:` and `PUT`s the unprefixed map to `/api/tools/sci101-exam-3/store`. That becomes a `tool_kv` row for that user only. Chat transcripts for the same exam are separate `chat_messages` rows for `(user_id, 'sci101-exam-3')`. Jak is user id 1 today; the next account gets a new id and empty rows.

`ml_practice` does not use `tool_kv`. The adapter sets a per-request `DRILL_HOME` of `users/<id>/ml_practice/`, so workspaces, attempt logs, and drill state stay in that directory.

## Chat

- History is strictly per `(user_id, tool_id)`. Opening one tool never shows another tool's transcript, or another user's.
- The hub POSTs to the `homebox_llm_api` gateway at `http://100.64.0.10:8800/v1/chat/completions` with model `osgilai` (Ollama `gpt-oss:20b` on homebox's GPU). It never talks to `127.0.0.1:11434` itself.
- The GPU is touched only when someone sends a real chat message. Opening a tool or the Ask panel only GETs history. There is no warmup or preload. Requests include `"docs": false` so the gateway's docs-library tools stay off.
- Prompt context, in order: generic tutor rules, `tool.toml` `system_prompt`, `context_files` (read from the tool directory), BM25 hits from `retrieval_files` (budget `retrieval_budget_tokens`, default 9000), optional `context_hook` (app tools), and the client-sent `page` (title, URL, `page.text`).
- Static tools with `[chat] widget = true` get a full-height Ask panel on the right (420px). On wide windows the host page shrinks to sit beside it; on narrow windows the panel covers the page. Answers are Markdown (headings, lists, tables, code). `ml_practice` uses its own Ask UI (`widget = false`) pointed at the same hub endpoints.

## Turning the chatbot off (to free the GPU)

When you need the PC for training or anything else that needs the GPU, run these on homebox (they are on `PATH` as `~/.local/bin/llm-*`):

    llm-off      # disable Study Hub chat and the osgilai CLI; unload the model
    llm-on       # turn everything back on (the model loads on the next real request)
    llm-status   # hub chat flag, gateway flag, service state, and GPU memory

`llm-off` does not take the site down. Login, tools, and saved progress keep working. The Ask panel shows “Chat is turned off right now while Jak uses the PC.” instead of erroring. The `osgilai` CLI — and anything else talking to `homebox_llm_api` on port 8800 — gets a 503 with a similar message, so nothing will load the model while chat is off.

The hub checks `~/.local/share/study_hub/chat_disabled` on every chat request (no service restart). The gateway checks `~/.config/homebox_llm_api/disabled` the same way. Both commands are idempotent. The scripts live in `scripts/` in this repo and are symlinked into `~/.local/bin`.

## ML Practice

`ml_practice` is a `kind = app` tool. The checkout is `~/code/ml_practice` on branch `hub` — it is a separate repo and must not be pushed with this one.

`tools/ml_practice/adapter.py` mounts the studio under `/t/ml_practice`, sets per-request `DRILL_HOME` to that user's data dir, and (when available) wraps Run/Submit in the studio's **unshare** sandbox (`unshare -rmn --fork --pid`). The Terminal tab is **admin-only** in hub mode, because a raw shell would run as `user` and could read `hub.db`, other users' dirs, and the LLM API key.

## Private exam content

Exam HTML, question banks (`content.js`), course PDFs, and tutor README notes live **outside git** in `~/.local/share/study_hub/tool_content/<id>/`, loaded through `STUDY_HUB_TOOLS_EXTRA_DIR` (that path by default). Extra dirs are loaded after `<repo>/tools` and override the same id.

Serve the built page from a `www/` subdirectory (`root = "www"`) and keep `content.js` / `README.md` beside `tool.toml`, not inside `www/`, so the question bank is not a static URL. Never commit exam content or course PDFs.

## Adding a new tool

Tools are a directory that contains `tool.toml`. Put **non-private** tools under `<repo>/tools/<id>/`. Put **private exam content** under `~/.local/share/study_hub/tool_content/<id>/`. Then restart the service.

### `tool.toml` fields

```toml
id = "example-exam"          # optional; defaults to the directory name
name = "Example Exam"        # required; shown on the home-page card
description = "One or two sentences for the card."
kind = "static"              # "static" or "app"
root = "www"                 # static only: directory of files to serve
adapter = "adapter:mount"    # app only; default is adapter:mount
sort = 10                    # lower first (ml_practice=1, study_app=2, exam 3=3)
enabled = true
# Static pages that use inline <script>, onclick=, or eval() need this.
# It loosens CSP only for /t/<id>/ , not the rest of the site.
allow_inline_scripts = true

[chat]
enabled = true
system_prompt = """You are a tutor for this tool. Use retrieved material as ground truth."""
history_limit = 40
context_files = ["README.md"]          # small notes, relative to the tool dir
retrieval_files = ["content.js"]       # large banks: BM25, not dumped whole
retrieval_budget_tokens = 9000
reasoning_effort = "low"               # low | medium | high
widget = true                          # static tools: inject the Ask panel
# context_hook = "adapter:chat_context"  # app tools only
```

### Static (single-HTML) tools

1. Put the files in `tool_content/<id>/` (private) or `tools/<id>/` (ok to commit). For a `study_tool` exam, follow the copy recipe in [ADDING_TOOLS.md](ADDING_TOOLS.md): built `<id>.html` into `www/`, plus `content.js` and `README.md` beside `tool.toml`.
2. Write `tool.toml` as above. Set `allow_inline_scripts = true` if the page will not run under `script-src 'self'` (the SCI exam HTML needs this).
3. `systemctl --user restart study-hub`
4. Log in and confirm the card at `/`, the page at `/t/<id>/`, that progress survives a refresh (if the tool uses `localStorage`), and that Ask works if `widget = true`. `sessionStorage` and IndexedDB are not synced.

### App tools

1. `tools/<id>/tool.toml` with `kind = "app"` and `adapter = "adapter:mount"`.
2. Write `tools/<id>/adapter.py` implementing `mount(app, prefix, ctx_factory)` (and optionally `chat_context`). All per-user writes go in `ctx.data_dir`. Do not set process-global environment variables per request. Full contract: [SPEC.md](SPEC.md) (“App adapter interface”).
3. Restart. If mount fails, the home-page card still appears and `/t/<id>/` shows a placeholder; the reason is in the log.

## Known limits

- **4-digit PINs are weak** against an offline attack on `hub.db` (10,000 possibilities). scrypt and lockout are what the current scheme allows. Keep the data directory mode `0700`.
- **Sign-up is open** to anyone already on the tailnet.
- **No caps** on stored chat history, disk under `users/`, or the log file. (`history_limit` only caps how much is loaded into a prompt. Each `tool_kv` value is capped at 2 MB, but there is no total-quota.)
- **No HTTPS.** Type `http://studyhub.example.com` explicitly. The cookie correctly omits `Secure`.
- Every request runs as `user`. There is no OS-level isolation between users; that is why the ml_practice terminal is admin-only and why Run/Submit is sandboxed.
