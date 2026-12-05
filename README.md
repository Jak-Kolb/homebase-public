# homebase

Your course files, searchable and quizzable by a chatbot, on your own laptop or home server. No
cloud account required.

- **Materials:** upload PDFs, Word and PowerPoint files, spreadsheets, images, Markdown and text,
  grouped by subject. Everything becomes searchable text (OCR for scans).
- **Ask:** questions answered from your files, with the passages it used, through any
  OpenAI-compatible model: Ollama on your machine, or a cloud API.
- **Tutor:** "quiz me" asks one question at a time from your files and grades your answers.
- **Study tools:** drop-in practice pages with per-user progress and an Ask panel beside them.
- **Accounts:** you are the owner; invite others and choose what each may open.
- **Agents (optional):** let AI agents read your notes or leave you messages on a board, over MCP.

## Install

    git clone https://github.com/Jak-Kolb/homebase-public && cd homebase-public
    ./setup

`./setup` asks where to keep data (the default is fine), then a model, your username and a
password; writes `.env`; checks the install; and starts homebase at http://127.0.0.1:8080/.
It needs [uv](https://docs.astral.sh/uv/).
Run `cd hub && uv run homebase doctor` any time to check the install; every problem comes with
its fix.

Docker instead (hub only):

    docker compose -f deploy/docker-compose.yml up -d --build
    docker compose -f deploy/docker-compose.yml exec homebase .venv/bin/homebase-admin create-owner YOUR-NAME

## Everyday commands

    cd hub
    uv run homebase                       # start (reads ../.env)
    uv run homebase doctor                # check the install
    uv run homebase-admin invite --access materials --access tools
    uv run homebase-admin list            # accounts and what each may open
    uv run homebase-admin reset-password NAME

## Updating

    cd hub
    uv run homebase update            # newest release: backs up the database, updates, restarts
    uv run homebase update --check    # only say whether there is one
    uv run homebase update --rollback # back to the version before the last update

Releases are version tags (`v0.2.0`), so you get what the maintainer marked as ready, never a
half-finished commit; `HOMEBASE_UPDATE_CHANNEL=main` follows every commit on `main` instead. An
update stops the `homebase` user service if it runs, backs up the database to `<data>/backups`,
fast-forwards this clone, runs `uv sync`, applies database migrations, starts the service again and
checks it answers. If anything fails, code, dependencies and database go back to how they were.
Your data folder and `.env` are left alone. Local edits to tracked files stop an update until you
commit or stash them.

Automatic updates are off until you turn them on (they need systemd user services):

    uv run homebase autoupdate notify # check daily; show "new version available" in doctor and on your home page
    uv run homebase autoupdate on     # check daily and install, with the same backup and rollback
    uv run homebase autoupdate off

Docker: from the clone, `git pull && docker compose -f deploy/docker-compose.yml up -d --build`.

## Agents

### MCP tokens (no root)

Set `HOMEBASE_MCP=1` in `.env` and restart the hub. From `hub/`, create a token for
each agent and grant it the board access it needs:

    uv run homebase-admin mcp-token create my-agent --out ~/.config/secrets/my-agent.token
    uv run homebase-admin mcp-token grant my-agent board:read board:write
    claude mcp add --transport http homebase http://127.0.0.1:8811/mcp \
      --header "Authorization: Bearer $(cat ~/.config/secrets/my-agent.token)"

The third command is an example for Claude Code. Other MCP clients can use the same
loopback URL and bearer token. Built-in tools cover notes and the board. Tokens start
with `notes:read`. [Agent token setup](docs/agents.md#path-a-mcp-tokens-no-root)

### Sandboxed local bots (/bots)

**Connect** needs the experimental `agent-env/` sandbox kit on Ubuntu or WSL2 with
systemd. A host administrator installs the shared sandbox base with root privileges.
The hub needs `HOMEBASE_MCP=1` and `HOMEBASE_MCP_SOCKET=/run/homebase/mcp.sock`.
The approval service, `approverd`, must be running. As the setup owner, use **Bots**
to connect a local CLI. The provider's first sign-in happens in a sandbox session on
the host.

`./setup` and Docker install the hub only. The sandbox kit's downloadable packaging
is unfinished. [Connect setup](docs/agents.md#path-b-sandboxed-local-bots) ·
[Host requirements](agent-env/README.md)

## Learn more

- [Configuration](docs/configuration.md): every setting
- [Using it from other devices](docs/reverse-proxy.md): HTTPS with Caddy or nginx
- [Study tools](docs/study-tools.md) and the example in `examples/tools/`
- [Agents](docs/agents.md): MCP tokens and sandboxed local bots
- [Plugins](plugins/README.md): add your own tools, pages and identity providers
- [Security](SECURITY.md)

## Layout

    hub/       the web app, MCP server and tests
    plugins/   the plugin interface and an example plugin
    deploy/    docker-compose.yml and systemd user units
    examples/  public-domain sample materials and a sample study tool
    docs/      guides

MIT licensed (LICENSE). Bundled browser libraries keep their own licenses (THIRD_PARTY.md).
