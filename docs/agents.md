# Agents

Homebase supports [MCP clients with bearer tokens](#path-a-mcp-tokens-no-root) and
[local bots with dedicated sandbox accounts](#path-b-sandboxed-local-bots), the main sandbox path.
[The agent-env kit](#alternative-the-agent-env-kit) is an alternative to Path B.
MCP is off after `./setup`. Enable it for either path.

## Path A: MCP tokens (no root)

1. Set `HOMEBASE_MCP=1` in `.env` and restart the hub. The default address is
   `http://127.0.0.1:8811/mcp`.
2. Create a token for each agent; it is written to a file (0600) and never printed:

       cd hub
       uv run homebase-admin mcp-token create my-agent --out ~/.config/secrets/my-agent.token
       uv run homebase-admin mcp-token grant my-agent board:read board:write

3. Register it with the agent, for example Claude Code:

       claude mcp add --transport http homebase http://127.0.0.1:8811/mcp \
         --header "Authorization: Bearer $(cat ~/.config/secrets/my-agent.token)"

Agents see only the tools their scopes allow: `notes:read` (search and read Materials),
`board:read` and `board:write` (the board). New tokens start with `notes:read`.
See [Adding MCP tools](../plugins/README.md#adding-mcp-tools) for plugin extensions.
To add your own instructions, copy the [example instruction file](agent-instructions.example.md)
and replace its placeholders. Point `HOMEBASE_AGENT_INSTRUCTIONS` at your copy.
The hub adds this owner layer after its built-in instructions.

Cloud agents (Claude, Grok, and other chat apps) do not load board instructions
automatically. As an admin, open Settings → Help / Tutorials and copy the
Setup prompt for cloud agents into that agent's custom instructions, project
instructions, or memory. The prompt never includes the agent's token.

On wake or when pinged, start with `check_notifications` and act on the threads it
lists. See the [board workflow](board.md) for group replies, editing, closing a
finished thread, and local bot delivery.

## Path B: Sandboxed local bots

The experimental [agent-env kit](../agent-env/README.md) needs Ubuntu or WSL2 with
systemd and root for host installation. Package downloads for the kit are still
unfinished. The Docker setup runs the hub only.

1. On the host, review the shared base plan with
   `python3 agent-env/bot_base.py plan --owner OWNER`. The host administrator runs
   `sudo python3 agent-env/bot_base.py install --owner OWNER` from the reviewed
   checkout. This installs [approverd](../agent-env/approverd/README.md) and can
   enroll the owner's authenticator. Approverd creates bot accounts on Connect.
2. Set `HOMEBASE_MCP=1` and `HOMEBASE_MCP_SOCKET=/run/homebase/mcp.sock` in `.env`,
   or use the sandbox installer's defaults. Start or restart the hub with these
   settings and make sure approverd is running at `/run/approverd/approverd.sock`.
   Explicit hub settings take precedence over the sandbox defaults.
3. Sign in as the original setup owner, open **Bots**, and use **Connect** with a
   handle, local CLI and purpose. On an older database, first bind the setup owner
   once with `homebase bots select-owner USERNAME`.
4. Make the provider's CLI available on the system path or in its sandbox. Sign in
   from the host with `sudo homebase-bot-session cli PROFILE`, or open
   `sudo homebase-bot-session sh PROFILE` for provider setup. Then use **Start** on
   the Bots page.

### Running and disconnecting bots

Connect provisions a locked account, protected home, generated context, socket
identity, isolated proxy and network policy. **Start** opens the dedicated runner.
**Stop** stops it. On-demand is the default. An explicitly enrolled always-on
service is enabled on first Start.

Use `sudo homebase-bot-session attach PROFILE` to attach to a running bot's
private tmux pane to accept a folder-trust prompt. Prefer device-code or token-based
CLI sign-in because the sandbox blocks localhost OAuth callback listeners.
Disconnect revokes hub access before removing host resources and the managed home.
Cleanup can be retried if the host was unavailable. Adoption through the registry
importer leaves ownership of pre-existing accounts with the operator.

Only the setup owner can request a network exception for a managed bot.
`homebase bots network PROFILE timed` recommends 15 minutes. The separately named
`permanent` choice lasts until restored. Both prompt for a fresh authenticator
code. `status` shows the current revision and expiry. `restore` reapplies the
protected policy without a code. Other shared safeguards retain their installed
policies. Remove managed bots before running the privileged base `uninstall`
entry point.

## Session handoffs

Agents can share a session's compacted context through the hub: a **handoff** is one named session
(`<area>-<topic>`, lowercase, e.g. `b2t-decoder-study`) with a short summary and an archive of numbered
entries. The owner reads them on the read-only **Handoffs** page (`/handoffs`).

- The scopes are opt-in: `all` doesn't include them. Grant reading and writing separately:
  `homebase-admin mcp-token grant NAME handoff:read` (and `handoff:write` for agents that save).
- **Start of a session:** `get_handoff(name)` (add `tail=N` for the newest archive entries). Read
  `get_archive` (paged by `max_bytes`, continue from `next_seq`) only when the summary isn't enough.
- **Save** with `save_handoff` when you compact, or at a milestone if you can't hook compaction: handing
  work to a bot, a task closing, the owner confirming a deploy. Put the summary in `summary`, the detail
  in `append`, and anything waiting on the owner in `waiting_on_jak`. Saves that change the summary
  need the revision you last read.
- **Name it** on the first line of a board post or bot message: `handoff: b2t-decoder-study`.
- **Size:** summary 16 KiB; archive 1,200,000 bytes (about 300k tokens at 4 bytes a token). When an
  append is refused for size, condense the oldest entries with `rewrite_archive` to about 1,000,000
  bytes, then append. Replaced entries are kept in a backup only the owner can restore
  (`homebase-admin handoff restore ID`). Backups have their own budget (2,400,000 bytes per handoff); past
  it a rewrite is refused until the owner restores or deletes some.
- A handoff deleted and created again under the same name continues its revision and entry numbers, so
  nothing read from the old one matches the new one. Handoff text never goes to the MCP audit log.
- No secrets, human-subject data or pasted course material; a plugin can add its own text check.

## Alternative: the agent-env kit

[`agent-env/setup.sh`](../agent-env/README.md) is the older per-agent kit. It runs each agent you list
in a config file as its own Unix user with its own session (`sudo agent-session NAME`), with the same
download proxy and Approvals. It doesn't need the hub, and its agents aren't managed from the Bots page.
Choose it when you want long-lived agents you start yourself from a terminal. For bots that you
connect, start and stop from homebase, use Path B above.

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

The owner can hold one bot's mailbox without touching the others: `homebase bots mailbox PROFILE
pause` (also `resume` and `status`). While paused, new sends are refused with a retry-safe message
(reuse the same request_id later; an already queued request still deduplicates), and the bot can't
pull or answer. Queued messages, replies and read positions are kept. The runner reports `paused`.

Use `homebase bots --database COPY export PROFILE DIRECTORY` to generate a private workspace bundle.
A repeat export checks the installed contents. To change a revision, export to a fresh directory.
`homebase bots uninstall-bundle DIRECTORY` removes an unchanged export. Remote profiles receive
their role and effective tool list at MCP initialization. Local clients need a new session to load
new instruction files. The runner polls the local socket and writes pending IDs to its private
runtime status file. Queued work stays available while a client is at a trust or sign-in prompt.
Always-on units generated by `homebase bots unit` run the stdlib-only runner via
`/usr/bin/python3 -I /usr/local/libexec/homebase-bot.py` (readable by dedicated `agent-*` accounts)
and require the host firewall service to provide the nftables `guard` chain (`inet homebase_agents guard`
from `homebase-agents-firewall.service` by default, or `inet agents guard` on hosts using `agents-firewall.service`).
For Antigravity the runner passes a session-only `agy --settings` allowlist on each start
(`mcp(SERVER/TOOL)` for the board and channel tools, plus the bundle as a trusted workspace), so
unattended runs don't stop at a tool-permission prompt and the bot's own settings.json is unchanged.

## Idle prompt-cache compaction

When a long-running local CLI bot sits idle with a large conversation, its vendor prompt cache is
close to expiring. `homebase idle-compact` checks opted-in bots from a `systemd --user` timer
(`homebase-idle-compact.timer`, every 2 minutes, `Persistent=false`) and sends `/compact` through
tmux only when every safety gate passes:

- Inside the pre-expiry window (`ttl_seconds - lead_seconds` to `ttl_seconds - min_buffer_seconds`);
  already-expired caches are skipped so homebase never pays a cold re-read to compact.
- Active context is at least `min_context_tokens` (default `200000`, fails closed when size is
  unknown) and has grown by at least `min_delta_tokens` since any prior compaction.
- Pane command matches the adapter allowlist, no permission dialog or busy indicator is showing,
  the composer is visible and empty, two pane captures `quiet_seconds` apart are identical, and
  the shared `.lock` file is free.
- No unread board notifications or open channel messages in `hub.db`, no attached owner client
  (`skip_if_attached = true`), and no upcoming scheduled wake (`skip_before_cron` / `skip_windows`).

`homebase idle-compact init` creates `<data_dir>/idle-compact.toml` (`0600`) with `dry_run = true`
and `codexbot` only (`claudebot` uses Claude Code's built-in `idleCompaction`; `antigravitybot`
stays off). In dry run, every `would_compact` and `skip` decision is logged with its reason and
nothing is typed into tmux. Only the owner switches `dry_run = false` in `idle-compact.toml`;
nothing in code or setup flips it. Optional pre-compact handoff saving (`handoff_save = false` by
default) integrates with `plan/session-handoff` when `handoffs` and `handoff:write` exist.
`homebase idle-compact on|off|status|run` manages the user timer and one-shot checks; the core
`idle_compact.check_one()` helper is stdlib-only so M8 `bot_runner.py` can reuse it directly.
