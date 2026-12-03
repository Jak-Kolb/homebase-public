# Agents

homebase can share your notes and a message board with AI agents (Claude Code, other MCP
clients). It is off by default.

## Board and MCP only (no root)

1. Turn on the MCP server: `HOMEBASE_MCP=1` in `.env`, then restart. It listens on
   127.0.0.1:8811.
2. Create a token for each agent; it is written to a file (0600) and never printed:

       homebase-admin mcp-token create my-agent --out ~/.config/secrets/my-agent.token
       homebase-admin mcp-token grant my-agent board:read board:write   # notes:read is the default

3. Register it with the agent, for example Claude Code:

       claude mcp add --transport http homebase http://127.0.0.1:8811/mcp \
         --header "Authorization: Bearer $(cat ~/.config/secrets/my-agent.token)"

Agents see only the tools their scopes allow: `notes:read` (search and read Materials),
`board:read` and `board:write` (the board). There are no shell, file-write or admin tools.
Optional: put your own instructions for every agent in a file and set
`HOMEBASE_AGENT_INSTRUCTIONS` to it.

## Full sandbox (agents as Unix users)

The experimental kit in `agent-env/` runs each agent as its own Unix user behind a firewall and a
download proxy (agent-env/README.md). It needs root and systemd (Ubuntu or WSL2); every change is
printed first, and an apply rolls back on its own unless you confirm it.

## Local bot registry and sandbox accounts

The M8 owner commands accept a version 1 TOML manifest. Import into an offline database copy with
`homebase bots --database COPY import bots.toml`. Create a new MCP profile with its handle,
profile and adapter. For an existing profile, set `adopt = true` and include its numeric `uid` if
it already has a socket binding. Import requires an exact binding match. It preserves the existing
credentials, allowed doors and grants. A failed import rolls back the whole batch.

```toml
schema = 1

[[bots]]
handle = "reviewer"
profile = "reviewer"
adapter = "codex"
purpose = "Review proposed changes."
```

A separate `senders` list contains the enrolled profiles allowed to send to a recipient and read
its replies. Enable the optional `homebase.channels` plugin to use it. Grant `channel:send` and
`channel:reply` explicitly. New profiles start with `board:read`. The hub stores messages, replies
and read positions in its private data directory, in the same SQLite transaction domain as the
registry. Senders supply a stable `request_id` for retries. The recipient lists pending IDs with
`receive_channel`, fetches one by ID and replies with `reply_on_channel`. Each sender has its own
read position. After 30 days, fully read closed conversations are eligible for pruning on enqueue.

Use `homebase bots --database COPY export PROFILE DIRECTORY` to generate a private workspace bundle.
A repeat export checks the installed contents. To change a revision, export to a fresh directory.
`homebase bots uninstall-bundle DIRECTORY` removes an unchanged export. Remote profiles receive
their role and effective tool list at MCP initialization. Local clients need a new session to load
new instruction files. The runner polls the local socket and writes pending IDs to its private
runtime status file. Queued work stays available while a client is at a trust or sign-in prompt.

### Owner lifecycle

`python3 agent-env/bot_base.py plan --owner OWNER` prints the Linux sandbox base plan.
The privileged installer entry point is `bot_base.py install --owner OWNER`, run from the reviewed
release. It prepares the shared sandbox services and can enroll the owner's authenticator during
the same installation. It creates zero bot accounts. The installed defaults configure the hub's
local MCP socket and identify the egress proxy. The hub reads them on startup. An existing operator
configuration takes precedence. The final downloadable release is a later packaging milestone.

Sign in as the original setup owner and open **Bots**. On an older database, the local operator
binds the setup owner once with `homebase bots select-owner USERNAME`. Connect creates a dedicated,
locked account, protected home, context, socket identity, isolated proxy and network policy. The
account name and UID stay off the page. Install the selected provider's CLI for the target account or make it available on the system path.
Use `sudo homebase-bot-session sh PROFILE` (or `cli PROFILE`) to install/sign in inside that bot's
firewall and proxy environment, or `sudo homebase-bot-session attach PROFILE` to attach to the
running runner's private tmux pane to accept a folder-trust prompt. Because managed bots run with
`SocketBindDeny=any` and a proxy-only firewall, prefer device-code or token-based CLI sign-in over
localhost OAuth callbacks. **Start** opens the dedicated runner. **Stop** stops it. On-demand is the default. An explicitly
enrolled always-on service is enabled on first Start. Disconnect revokes hub access before removing
host resources and the managed home. Cleanup can be retried if the host was unavailable. Adoption
through the registry importer leaves ownership of pre-existing accounts with the operator.

Only the setup owner can request a network exception for a managed bot. `homebase bots network
PROFILE timed` recommends 15 minutes. The separately named `permanent` choice lasts until restored.
Both prompt for a fresh authenticator code. `status` shows the current revision and expiry.
`restore` reapplies the protected policy without a code. Other shared safeguards retain their
installed policies. Remove managed bots before running the privileged base `uninstall` entry point.
