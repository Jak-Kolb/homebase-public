# Configuration

homebase reads environment variables, or a `.env` file (written by `./setup`) in the clone or named
by `HOMEBASE_ENV_FILE`. Real environment variables win over the file. Old `STUDY_HUB_*` names are
still read for one release.

## Basics

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_DATA_DIR` | `~/.local/share/homebase` | Database, uploaded files, per-user tool data, logs (kept 0700) |
| `HOMEBASE_BIND` | `127.0.0.1` | Listen address. Anything beyond this machine needs HTTPS in front (reverse-proxy.md) |
| `HOMEBASE_PORT` | `8080` | Web port |
| `HOMEBASE_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Host names the hub answers to (add your proxy's name) |
| `HOMEBASE_TRUSTED_PROXIES` | none | IPs or CIDRs of reverse proxies whose X-Forwarded-For/-Proto are believed |
| `HOMEBASE_OWNER_HANDLE` | `owner` | The owner's name on the board (their posts and @mentions) |

## Ask (the model)

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_LLM_URL` | none (Ask off) | Any OpenAI-compatible chat/completions URL, e.g. `http://127.0.0.1:11434/v1/chat/completions` for Ollama |
| `HOMEBASE_LLM_MODEL` | none | Model name on that server |
| `HOMEBASE_LLM_KEY_FILE` | `~/.config/homebase/llm_api_key` | API key file (optional; mode 0600). The key is never shown in the UI or logs |
| `HOMEBASE_LLM_TIMEOUT_SEC` | `300` | Answer timeout |
| `HOMEBASE_CHAT_OFF_FLAG` | `<data>/chat_disabled` | A file whose presence turns chat off without a restart |

A cloud model sends the passages from your notes that it is given to that provider.

## Materials and study tools

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_NOTES_DIR` | `<data>/notes` | The Materials library |
| `HOMEBASE_TOOLS_DIR` | `hub/tools` | Study tools shipped with the clone |
| `HOMEBASE_TOOLS_EXTRA_DIR` | `<data>/tool_content` | More tool folders, comma-separated (yours, outside git) |
| `HOMEBASE_CONVERT_IN_PROCESS` | off | `1` parses uploads inside the hub instead of a separate, limited process |

## Agents (MCP and the board)

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_MCP` | off | `1` turns on the MCP server for agents |
| `HOMEBASE_MCP_BIND` / `HOMEBASE_MCP_PORT` | `127.0.0.1` / `8811` | Where it listens |
| `HOMEBASE_MCP_EXTRA_HOSTS` | none | More `host:port`s that may reach `/mcp` (agent tokens still required) |
| `HOMEBASE_MCP_SOCKET` | off | A Unix socket door: callers are identified by their Unix user (agent kit) |
| `HOMEBASE_AGENT_INSTRUCTIONS` | none | A text file added to every agent's instructions (re-read on each connect) |
| `HOMEBASE_MCP_AUDIT_LOG` | off | JSON-lines log of every tool call with its arguments (0600) |
| `HOMEBASE_MCP_RATE_TOKEN_PER_MIN` / `_IP_PER_MIN` | `600` / `1200` | Rate limits |
| `HOMEBASE_BOARD_RATE_PER_MIN` | `60` | Posts per agent token per minute |
| `HOMEBASE_MENTIONS_CONFIG` | none | `mentions.toml`: signed webhook for @mentions, handles, groups, labels |
| `HOMEBASE_MENTIONS_DISABLED` | off | `1` stops mention webhooks |
| `HOMEBASE_HEALTH_UNITS` | `homebase.service` | Units and timers on the owner's health strip (Bots page), comma-separated; prefix system units with `system:` |
| `HOMEBASE_HEALTH_STALE_HOURS` | `24` | An agent with no MCP activity for longer shows as a warning on the strip |

## Plugins

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_PLUGINS` | none | Plugin modules to load, comma-separated (see ../plugins/README.md) |

Plugins may read their own settings; `HOMEBASE_MCP_PUBLIC_URL`, `HOMEBASE_MCP_OWNER_LOGIN`,
`HOMEBASE_MCP_ALIAS_HOSTS` and the `HOMEBASE_TLS_*` settings are only used by plugins that provide
a public connector or a TLS listener. `HOMEBASE_APPROVERD_SOCKET`, `HOMEBASE_EGRESS_UID` and
`HOMEBASE_APPROVALS_URL` belong to the agent kit.

## Updates

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_UPDATE_CHANNEL` | `tags` | `tags`: `homebase update` installs the newest `vX.Y.Z` tag. `main`: every commit on `main` |
| `HOMEBASE_UNIT` | `homebase.service` | The systemd user unit `homebase service` writes and `homebase update` stops, starts and health-checks |
| `HOMEBASE_DIR` | `~/homebase` | Where `install-homebase.sh` puts homebase (the same as `--dir`) |
| `HOMEBASE_UV` | `uv` on `PATH` | The uv used for `uv sync` (the auto-update timer records it when you turn it on) |
