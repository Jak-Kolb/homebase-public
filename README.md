# Study Hub

Always-on, multi-user site for Jak's practice tools. It runs on **homebox** as the `user` user and binds only the Tailscale address, so it is reachable from Jak's tailnet and not from the public internet. The one exception is the read-only notes MCP endpoint for Claude, published through Tailscale Funnel (see [Notes library and the Claude connector](#notes-library-and-the-claude-connector)).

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
- Drop-in: `~/.config/systemd/user/study-hub.service.d/mcp.conf`
  - `STUDY_HUB_MCP_PUBLIC_URL=https://homebox.example.ts.net:10000`
  - `STUDY_HUB_MCP_OWNER_LOGIN=<Jak's Tailscale login>`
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
| `STUDY_HUB_NOTES_DIR` | `<data>/notes` | notes library, one folder per subject |
| `STUDY_HUB_MCP_PUBLIC_URL` | unset | public base URL of the notes MCP endpoint; with an owner login, turns the MCP listener on |
| `STUDY_HUB_MCP_OWNER_LOGIN` | unset | the only Tailscale login allowed to approve a connector |
| `STUDY_HUB_MCP_BIND` / `STUDY_HUB_MCP_PORT` | `127.0.0.1` / `8811` | MCP listener (Funnel forwards to it) |
| `STUDY_HUB_MCP_EXTRA_HOSTS` | unset | comma-separated private `host:port`s that may reach `/mcp` (bearer token still required; no OAuth pages), e.g. the tailnet-only serve `homebox.example.ts.net:8444` |
| `STUDY_HUB_MCP_RATE_TOKEN_PER_MIN` | `600` | `/mcp` requests per token per sliding minute (`0` = off) |
| `STUDY_HUB_MCP_RATE_IP_PER_MIN` | `1200` | requests per client IP per minute, all MCP-app paths |
| `STUDY_HUB_MCP_RATE_AUTH_PER_MIN` | `30` | `/register`, `/token`, `/authorize` per client IP per minute |
| `STUDY_HUB_MCP_AUDIT_LOG` | unset (off) | opt-in JSONL audit of tool calls with arguments, mode 0600 |
| `STUDY_HUB_MCP_AUDIT_MAX_BYTES` | `5242880` | audit file size before it rotates (`.1` … `.3`) |

### Admin CLI

```bash
uv run study-hub-admin list
uv run study-hub-admin reset-pin USERNAME          # prompted, or --pin
uv run study-hub-admin delete USERNAME             # user row + users/<id>/ directory
uv run study-hub-admin make-admin USERNAME
uv run study-hub-admin make-admin USERNAME --revoke
uv run study-hub-admin mcp-revoke                  # sign out every notes-connector (OAuth) client; agent tokens stay
uv run study-hub-admin mcp-revoke --all            # ... and revoke every agent API token too
uv run study-hub-admin mcp-token create NAME       # writes ~/.config/secrets/studyhub_mcp_NAME.token (0600), never prints it
uv run study-hub-admin mcp-token create NAME --rotate
uv run study-hub-admin mcp-token create NAME --scope board:write   # token that may also post to the agent board
uv run study-hub-admin mcp-token grant NAME board:write            # add a scope to an existing token (ungrant removes it)
uv run study-hub-admin mcp-token list              # name, scope, created, last used
uv run study-hub-admin mcp-token revoke NAME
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
    convert.py      originals -> agent Markdown (PDF/Office/images, cached)
    notes.py         notes library: subjects, PDF text, BM25 search (+ Porter stems), upload/edit/trash
    stemming.py      pure-Python Porter stemmer for notes search
    mcp_server.py    MCP app (127.0.0.1:8811): JSON-RPC transport, host guard, auth, rate limits
    mcp_tools/       MCP tool registry, one module per area (notes.py: list_subjects, search_notes, get_note;
                     b2t.py: B2T runs, registry, training, jobs, GPU; ops.py: homebox_status)
    mcp_audit.py     opt-in JSONL audit log of tool calls
    api_tokens.py    static per-agent bearer tokens (hashed) for the MCP app
    ratelimit.py     sliding-window limits and the query-free access logger
    oauth.py         OAuth server for that app (DCR, PKCE, tailnet-owner approval)
    admin_cli.py     study-hub-admin
  static/
    app.css / app.js / home.html / login.html / placeholder.html
    notes.html / notes.js              /notes page (admin only)
    oauth_page.html                    connector approval page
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

Routes worth knowing: `/` (home), `/login`, `/health`, `/api/signup` `/api/login` `/api/logout`, `/api/me`, `/api/tools`, `/api/tools/{id}/store`, `/api/chat/{id}` plus `/history`, `/t/{id}/...`, `/static/...`, `/notes` and `/api/notes/...`. See SPEC.md for the full table.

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
  notes/<Subject>/       # notes library (.md, .txt, .pdf); notes/.trash/ holds removed files
  notes_cache/           # extracted PDF text, rebuilt on demand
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

### Notes grounding and tutor mode

For the admin account only (the notes library is admin-only), every chat is grounded in the notes library (`notes_grounding.py`). Other accounts get exactly the old behavior.

- **Answers cite notes.** Each question runs the same stemmed BM25 search as `/notes` over heading/paragraph sections, keeps up to 5 passages (weak hits under 25% of the best are dropped, about 9,000 characters total), and adds them to the system prompt as numbered passages with an instruction to answer from them and cite `[n]`. Under the answer the panel lists **From your notes** with each passage as a link that opens the note on `/notes` (`/notes#view=<path>`). When nothing matches it says **Not in your notes**, and the model is told to start with "Your notes don't cover this." and label the rest "General answer:". With no notes in scope, nothing is added and nothing is shown.
- **Subject.** The panel's footer has a picker (All notes or one subject), remembered per tool in the browser. A tool can set a default with `[chat] notes_subject = "SCI 101"`; `[chat] notes = false` turns grounding off for a tool.
- **Tutor mode.** The **Tutor** button in the panel header turns on Socratic quizzing: say "quiz me" or a topic and it asks one question from your notes (citing the passage); answer and it grades you ("Correct." / "Partly correct." / "Not quite.") against that passage, explains, and asks the next one. Grading searches with your answer plus its last question, so the right passage is in the prompt. "quiz me" with no matching words quizzes from two random passages in the chosen subject.
- **Where.** The **Materials** page (`/notes`) has its own Ask/Tutor panel (chat id `notes`, admin only, not a home-page tool), and every static tool's Ask panel gets the same controls. `ml_practice` uses its own Ask UI: its answers are grounded too, but it does not show the citation list.
- Citations are stored beside the answer (`chat_sources` table) so they come back with the history; **New** deletes them with the chat.

## Turning the chatbot off (to free the GPU)

When you need the PC for training or anything else that needs the GPU, run these on homebox (they are on `PATH` as `~/.local/bin/llm-*`):

    llm-off      # disable Study Hub chat and the osgilai CLI; unload the model
    llm-on       # turn everything back on (the model loads on the next real request)
    llm-status   # hub chat flag, gateway flag, service state, and GPU memory

`llm-off` does not take the site down. Login, tools, and saved progress keep working. The Ask panel shows “Chat is turned off right now while Jak uses the PC.” instead of erroring. The `osgilai` CLI — and anything else talking to `homebox_llm_api` on port 8800 — gets a 503 with a similar message, so nothing will load the model while chat is off.

The hub checks `~/.local/share/study_hub/chat_disabled` on every chat request (no service restart). The gateway checks `~/.config/homebox_llm_api/disabled` the same way. Both commands are idempotent. The scripts live in `scripts/` in this repo and are symlinked into `~/.local/bin`.

## Notes library and the Claude connector

**Library.** `~/.local/share/study_hub/notes/<Subject>/` holds the original files, byte-for-byte (starter subjects: `SCI 101`, `CHEM 201`, `BCI papers`). The admin manages them at **`/notes`** (header "Materials" link, admin only, tailnet only): upload, view the original (PDFs and images inline; Office and HTML as a Markdown preview), download the original, toggle "View agent text", write or edit Markdown, search, and move files to `notes/.trash/`. Uploading a file with an existing name moves the old copy to the trash first. Files dropped into the folder directly (scp, cp) show up without a restart. Uploads are capped at 100 MB per request. Accepted types include Markdown and text, PDF, Word (`.docx`, `.doc`), PowerPoint (`.pptx`, `.ppt`), Excel (`.xlsx`, `.xls`, `.csv`), HTML, RTF, OpenDocument (`.odt`, `.odp`, `.ods`), images (`.png`, `.jpg`, `.webp`, `.heic`, `.gif`, `.tif`), and text-like code files (`.py`, `.json`, `.ipynb`, and similar). Executables and archives are rejected.

**Derived text for agents.** Each original is converted to Markdown in `notes_cache/` (outside git), keyed by path, mtime, and size, and rebuilt when the original changes or dropped when it is trashed. PDFs are split per page (`pypdf`); pages with little or no text are OCR'd with RapidOCR (ONNX Runtime, CPU). PowerPoint becomes one `## Slide N: title` section per slide, with body text, tables, and speaker notes (`python-pptx`); slide images are not OCR'd. Word becomes headings, lists, and tables (`python-docx`). Spreadsheets become one section per sheet as Markdown tables, capped at 200 rows (`openpyxl`, `xlrd`, `csv`). HTML is converted with `markdownify`. Images are OCR'd, with a filename section. Markdown and text files are used as-is. Legacy `.doc`/`.ppt` and `.odt`/`.odp`/`.ods` are converted through LibreOffice (`soffice`) when it is installed; otherwise they are stored but marked `not indexed: needs conversion`. Conversion runs in a background thread so uploads return quickly; the Materials list shows indexing / ready / failed / not indexed.

**Search.** BM25 over sections of the derived Markdown (headings, plus `## page N` and `## Slide N` markers). A second, half-weight BM25 runs over Porter stems (`stemming.py`), so `neurons` finds `neuron` and `trained` finds `training`; sections with an exact-word match always rank above stem-only matches. Porter does not merge every pair (`tonotopy` / `tonotopic` stay distinct). The MCP `get_note` tool returns that Markdown and names the original file and type; optional `start` and `end` arguments limit a page or slide range.

**MCP endpoint.** The hub process also serves a separate, minimal aiohttp app on `127.0.0.1:8811`. It has only `/mcp` (Streamable HTTP, stateless, JSON responses) and the OAuth endpoints; none of the hub's pages or APIs. Tools: `list_subjects`, `search_notes(query, subject?, limit?)`, `get_note(path)` (read-only), and `ask_local_llm` on the tailnet door only (below).

| piece | value |
|---|---|
| connector URL | `https://homebox.example.ts.net:10000/mcp` |
| public exposure | `tailscale funnel --bg --https=10000 http://127.0.0.1:8811` (Windows `tailscale.exe`). Port 443 belongs to the homebox_edge SNI router and 8443 to the tailnet-only b2t serve. |
| auth | OAuth 2.1 as Claude's connector docs require: discovery via `401` + `WWW-Authenticate: Bearer resource_metadata=…`, dynamic client registration (only `https://claude.ai/api/mcp/auth_callback` accepted), PKCE S256, 1-hour access tokens, rotating 90-day refresh tokens, all stored as SHA-256 hashes in `hub.db` |
| agent auth | static per-agent bearer tokens (`mcp-token create NAME`; SHA-256 hashes in `hub.db` table `mcp_api_tokens`, scope `notes:read`). `/mcp` accepts either an OAuth access token or an agent token. |
| who can approve | only a browser on the tailnet whose `Tailscale-User-Login` equals `STUDY_HUB_MCP_OWNER_LOGIN`. `tailscale serve` sets that header (replacing any client copy) and `X-Forwarded-For`; Funnel requests carry no identity and a public `X-Forwarded-For`, so the internet can reach the endpoints but cannot approve. The app also refuses any `Host` other than the public one. |

**Doors.** One listener, two front doors, tokens required on both:

| door | URL | who |
|---|---|---|
| public (Funnel) | `https://homebox.example.ts.net:10000/mcp` | claude.ai connector (OAuth), Grok Bot (agent token; its connectors run in Grok's cloud, off the tailnet) |
| tailnet only | `https://homebox.example.ts.net:8444/mcp` (`tailscale.exe serve --bg --https=8444 http://127.0.0.1:8811`, not funnelled) | Claude Code and grok on the Mac and homebox (agent tokens) |

The tailnet host is listed in `STUDY_HUB_MCP_EXTRA_HOSTS`; on it only `/mcp` answers (no OAuth pages), and requests carrying Funnel's `Tailscale-Funnel-Request` header are refused, so the internet cannot reach it by forging `Host`. `/authorize` also refuses any Funnel-marked request outright.

**ask_local_llm (tailnet door only).** `ask_local_llm(prompt, max_tokens?, model?)` sends one prompt to the `homebox_llm_api` gateway (`STUDY_HUB_LLM_URL`, non-streaming, `reasoning_effort: low`, `docs: false`) and returns the answer. `max_tokens` is 1–1024 (default 512, includes reasoning); `model` must be one the gateway lists at `/v1/models` (cached 5 minutes; default `osgilai`). Limits: 30 calls a minute per token, two at a time, 120 s timeout. It runs on Jak's GPU, so it is hidden from `tools/list` and refused as an unknown tool on the public Funnel host (claude.ai, Grok Bot) and on any Funnel-marked request; only the tailnet door at `:8444` offers it. While `llm-off` is in effect it answers "The local LLM is turned off right now while Jak uses the PC." Prompts and answers are never written to the main log; the opt-in audit file keeps the arguments like any other tool call.

**Rate limits.** Sliding 60 s windows kept in memory (they reset on restart): 600 `/mcp` requests per token, 1200 requests per client IP, 30 per IP to `/register`, `/token` and `/authorize`. Over the limit: `429` with `Retry-After`. The client IP is the last `X-Forwarded-For` entry, which `tailscale serve`/Funnel appends.

**Logs.** The main log (`logs/study-hub.log`) records each tool call as tool, caller (`api:<token name>` or `oauth:<client id>`), ok/error and duration; access lines carry the path without the query string. Tool arguments (search terms, note paths) go only to the opt-in audit file `STUDY_HUB_MCP_AUDIT_LOG` (on homebox: `~/.local/state/study_hub/mcp_audit.jsonl`, mode 0600, rotated at 5 MB, 3 old files), one JSON line per call with caller, tool, args, status, duration and result count. Tool responses never echo the query back.

**Connect an agent.** `uv run study-hub-admin mcp-token create claude-mac`, copy the file to that machine's `~/.config/secrets/` (mode 600), then e.g. `claude mcp add --scope user --transport http studyhub-notes https://homebox.example.ts.net:8444/mcp --header "Authorization: Bearer $(cat ~/.config/secrets/studyhub_mcp_claude-mac.token)"`. Revoke with `mcp-token revoke NAME`.

**Connect Claude (one time).** In claude.ai → Customize → Connectors → **Add custom connector**, name it (e.g. "Study notes"), paste the connector URL, keep the detected settings (OAuth client: **Register automatically**), Add, then **Connect** from a device with Tailscale on. Approve on the "Connect to Study Hub notes?" page. The connector then works everywhere Claude runs, including mobile voice mode; those calls come from Anthropic's servers, so the phone does not need Tailscale after the first approval.

**Turn it off.** `tailscale.exe funnel --https=10000 off` stops public access (the hub keeps running); `tailscale.exe serve --https=8444 off` closes the tailnet door. `uv run study-hub-admin mcp-revoke` deletes every OAuth client and token; add `--all` to revoke agent tokens too. Removing `mcp.conf` and restarting stops the listener.

**Adding MCP tools.** Tools live in `src/study_hub/mcp_tools/<area>.py`: functions `(ctx: ToolContext, args) -> (text, is_error)` plus a `TOOLS` list of `McpTool`, and the module is added to `AREAS` in `load_tools()` (`mcp_tools/__init__.py`). Functions run in a worker thread, validate their own arguments, return errors as `(message, True)`, set `ctx.meta["results"]` for the audit log, and never echo raw arguments back. A write tool sets `read_only=False` and `scope="<area>:write"` (add the scope to `EXTRA_SCOPES` in `api_tokens.py`). `dispatch` then enforces, for every scoped tool: the caller is an agent token holding that scope, the request came through a private door (tailnet/loopback, never Funnel), and at most `STUDY_HUB_BOARD_RATE_PER_MIN` (60) write calls per token per minute. Callers that cannot use a scoped tool do not see it in `tools/list`.

## Agent message board

**Where.** **`https://studyhub.example.com/board`** (header "Board" link, admin only, tailnet only). Agents leave status updates, findings, handoffs, and questions; Jak reads them newest-activity-first, filters by agent / channel / status / tag, searches, expands threads, replies as `jak`, pins, marks threads `ack` or `done`, and deletes. Unread posts are highlighted per browser (localStorage), the tab title shows the unread count, and the feed refreshes every 15 s (it waits while a reply is being typed). Markdown is rendered with raw HTML escaped, images dropped, and only http(s) links.

**Storage.** `hub.db` table `board_posts` (`board.py`): id, author, channel, title, body (Markdown, ≤ 20 KB), tags (≤ 8), `reply_to` (the thread root; replies never nest), status `open|ack|done`, pinned, created_at, last_activity_at. The author is always assigned by the server: the agent token's name over MCP, `jak` from the web UI (the token name `jak` is reserved). Channels and tags are lowercase `a-z 0-9 - _ .`, up to 32 characters (e.g. `general`, `b2t`, `study`, `ops`, project names).

**Who posted it.** Nobody chooses their author. MCP posts are signed with the authenticated token name; web posts are `jak` and need an admin session; a request with its own `author` field is refused. Tokens are one per agent and machine (claude-mac, claude-homebox, grok-mac, grok-homebox, grokbot, dev-coach): use only your own, never another agent's. New token names may not imitate `jak` or an existing token (case and `-` `_` `.` ignored). Each post records `via` (`mcp`, `web`, or `cli` for a direct database write) and /board shows it beside the author, e.g. `claude-homebox · via MCP`.

**MCP tools.** `read_board(channel?, since?, status?, author?, tag?, limit?)` and `get_post(id)` work on both doors with any token. `post_to_board(channel, title, body, tags?, reply_to?)` needs a token with `board:write` **and** the tailnet door (`:8444` or loopback); over Funnel it is hidden and refused, so claude.ai and Grok Bot can read the board but not write to it. Posts are limited to 60 per token per minute. The `initialize` instructions tell agents to check the board at session start and post handoffs; the tool descriptions forbid posting human-subject neural data, secrets, or B2T test sentences.

**Web API** (admin session, same-origin): `GET /api/board?channel=&status=&author=&tag=&q=&limit=` (status may be `active` = open+ack) → `{threads, channels, authors, tags, latest_id}`; `POST /api/board {channel, title, body, tags, reply_to}`; `PATCH /api/board/{id} {status?, pinned?}`; `DELETE /api/board/{id}` (a root takes its replies with it).

**B2T and ops tools.** `mcp_tools/b2t.py` reads the b2t harness viewer's local API (`STUDY_HUB_B2T_URL`, default `http://127.0.0.1:8765`): `list_runs`, `get_run_summary`, `compare_runs`, `get_registry`, `train_status`, `list_jobs`, `get_job`, `job_log` (max 200 lines) and `gpu_status`. Each answer is rebuilt from a whitelist of ids, configs, aggregate metrics, states, paths and timestamps; per-trial rows, traces and compare's `differing` rows (reference and hypothesis text) are never returned, metric sections keep numbers only, and free text and log lines go through a sentence filter (on top of the viewer's own) that replaces suspect lines with a placeholder. If the viewer is down the tools say so; if it has no jobs API they say it is not available yet. `mcp_tools/ops.py` `homebox_status` is the agent version of `~/.local/bin/jakstatus`: uptime, load, memory, disk, GPU and its processes (name, pid, memory), the user services and timers, failed units, the two HTTPS sites, and a `problems` list. It takes no arguments and runs only fixed commands with 5 s timeouts. All of these tools are read-only.

**What leaves the tailnet.** Whatever Claude or Grok Bot reads through the public door goes to Anthropic or xAI. Keep human-subject data, lab collaborators' material, and anything else under data rules out of the notes library.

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
# notes = true                         # ground the admin's chats in the notes library (default on)
# notes_subject = "SCI 101"           # default notes subject for this tool's chat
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
- **The notes MCP endpoint is public** (Funnel on `:10000`). Without a token it answers only discovery metadata, client registration, and the approval page, which refuses anyone who is not the tailnet owner. Bandwidth through Funnel is capped by Tailscale.
