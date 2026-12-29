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
| `HOMEBASE_INSTANCE` | `adhoc` | Names this hub's paths file (`~/.local/state/homebase/<instance>/paths.json`); a deployment sets its own |
| `HOMEBASE_TOOLS_DIR` | `hub/tools` | Study tools shipped with the clone |
| `HOMEBASE_TOOLS_EXTRA_DIR` | `<data>/tool_content` | More tool folders, comma-separated (yours, outside git) |
| `HOMEBASE_CONVERT_IN_PROCESS` | off | `1` parses uploads inside the hub instead of a separate, limited process |
| `HOMEBASE_MATERIALS_QUOTA_MB` | `1024` | Storage each account may use in its own library, its files in `.trash` included (an upload that replaces a file is charged in full, since the old copy goes to the trash; `0` = no limit; the hub's owner is exempt) |

## Private spaces

Every account has its own Board, Bot talk, projects, work list and bot memory. The hub owner's are in the hub database;
every other account's are in a database file of its own, `<data>/spaces/<account id>.db`, so nothing of one account can
turn up in another's search, counts, mentions or tools, and an id from someone else's Board is simply not found.
An account needs the Board and Memory tabs (Access page) to open its own.

- The first start with this version records the hub database as its owner's, once, after copying it to
  `<data>/backups/`. A hub that never had one clear owner shows those rows to nobody until
  `homebase bots select-owner NAME` names one.
- Approvals, the bots on this computer, their automatic handoffs and usage, digests and webhooks belong to the hub's
  owner alone. Another admin doesn't have them either.
- An AI app connected to an account works in that account's space, as one of its bots. It has the name the person gave it when
  connecting it, or its token's name. Names are unique per person: two people may use the same one.
- `homebase-admin delete` moves an account's file to `<data>/spaces-removed/`.
- Back up the whole data folder, not only `hub.db`.

Private means private in the hub. Whoever runs the hub's computer can still open the files there.

## Materials libraries

Every account with Materials access has its own library: what it uploads or writes goes into
`@<username>/` under the Materials folder (the hub marks it with a `.library` file; an `@` folder
without one is an ordinary subject of the hub owner's, as before, and if such a folder already holds files under
an account's name, that account can't add materials until you rename the folder), and it sees only
that. Search, the viewer, downloads, highlights, Ask and the notes MCP tools all follow the same rule.
**Admins are no exception:** the role shows nobody else's materials, and neither do an admin's agents. An
agent reads as the account it belongs to, the hub's own agents as the hub's owner; one that belongs to no
account reads nothing. Whoever runs the hub's computer can still open the files there.

The top level of the folder is the library of the hub's owner (the account the hub was set up with; on
an older hub that never recorded one, its only admin). The first time the hub starts with this version it
records the files already there as that account's, once. After that, a file without a recorded owner
belongs to nobody, and nobody sees it in the hub: one you copy in by hand, or one a deleted account left.
`homebase-admin materials claim` lists the files you copied in at the top level, and with `--apply` (hub
stopped) makes them the hub owner's; or upload them on the page instead. `homebase-admin delete`
moves an account's files to `.deleted/<time>/@<username>/` there, which the hub never lists, indexes or serves; a new
account with the same name starts empty.

Ownership lives in the hub database, not in the files or folder names. A material an account can't
see answers exactly like a missing one. Symlinks and other special files anywhere in the Materials
folder are ignored and never followed.

To give an account a material, an admin copies one of their own there: **Copy or move to an account** on a
file's page, or **Copy or move…** on a subject heading for every file in it. The account gets its
own file at `@<username>/<subject>/<file>`, to edit or remove; it counts against its storage limit,
and changes to the copy or the original never reach the other. Highlights aren't copied. Move does
the same, then puts the originals in the trash and drops the highlights on them. Neither ever replaces a
file: if the account already has one of that name, the new one is called "name (2)", and the admin isn't
told. Both refuse, changing nothing, if the copy would go over the account's storage limit; the page shows
the list of files first. From the command line, for the hub owner's own subjects:

    homebase-admin list                                                      # usernames
    homebase-admin materials copy --subject "Example 101" --to alex          # dry run: lists each file
    homebase-admin materials copy --subject "Example 101" --to alex --apply  # with the hub stopped
    homebase-admin materials move --subject "Example 101" --file notes.pdf --to alex --apply

`--file` is the file's path inside the subject. Names match exactly, or ignoring case when only one does
(several matches are refused and listed). If anything fails partway, the copies are removed and moved
originals put back (a library folder made for it included). Without `--apply` nothing changes, and the database is only read (never
migrated); `--apply` takes the hub's lock (`.hub.lock` in the Materials folder) before it opens the
database, so it refuses while the hub is running. Only one hub runs per Materials folder: each holds
`.hub.instance.lock` there exclusively, and a second one refuses to start. The running hub holds the
writer lock (`.hub.lock`) shared, as does
`homebase-admin mcp-token create` while it writes a token (so tokens can be made beside the hub);
Materials copy/move/claim and a deployment's rollback check hold it exclusively.

Once it has started (every listener up), the hub writes the paths it uses (data folder, database,
Materials folder, lock file), with its process id, the boot it runs in and its start time (so a later
process with the same id isn't taken for it), to `~/.local/state/homebase/<instance>/paths.json`
(always under `$HOME`, not `$XDG_STATE_HOME`, so every tool finds the same file; durable, so a reboot
doesn't lose it; and one per instance: `HOMEBASE_INSTANCE`, which a deployment sets for its own hub
and `homebase-admin`, and which is `adhoc` when unset, so a hub run by hand or on another store never
writes the deployed one's file): mode 0600, through an exclusively created temporary file, renamed into place and
the folder synced, in a folder that must be
yours and not group- or world-writable, as must `~/.local/state/homebase` and `~/.local/state` (else
it writes nothing and logs why). The file names its instance, and is only read for that instance. The file stays when the hub stops, so it always describes the last good start; a start that
fails doesn't touch it. Deployment tools use it to check the data the hub really uses.

User-scoped data (account libraries, account MCP tokens) is only made with those paths checked: the
hub makes a new account library or connects an account's Claude only once this process has written
its own record (remembered in memory, never read back from the file), and `homebase-admin materials copy|move --apply` and `mcp-token create --user` (for a
non-admin account) refuse unless the file exists and names exactly their own paths (a Materials dry
run only needs them not to differ). So if no such file exists, no user-scoped data should; a
deployment's rollback check still refuses without the file unless you confirm it yourself.

Trust boundary: only `~/.local/state/homebase/<instance>` and the two folders above it are checked; `$HOME` and its
ancestors are trusted, as is every process running as your user (which could rewrite the file).
Guarding against those is out of scope.

Known limits, which hold because only the hub and you write the Materials folder: a file you replace
by hand at an existing path keeps that path's owner; changes you make by hand can race the hub's
checks; search scores use word statistics from every library, so ranking can shift slightly with
what other libraries hold (no text or paths are exposed); a subject folder left by a deleted account
keeps its spelling when a new account with that name takes it over. At startup the hub drops owner
rows for files that are gone, but not when the Materials folder is missing or empty or when that
would drop more than 25 rows or a fifth of them (it logs a warning instead).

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
| `HOMEBASE_WORK_ROOT` | off | Folder with the repos your agents work in. The [work list](board.md#work-list) then sees when a claimed branch or worktree is gone. The hub reads git's files there and never runs git |
| `HOMEBASE_HEALTH_UNITS` | `homebase.service` | Units and timers on the owner's health strip (Bots page), comma-separated; prefix system units with `system:` |
| `HOMEBASE_HEALTH_STALE_HOURS` | `24` | An agent with no MCP activity for longer shows as a warning on the strip |

## Plugins

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_PLUGINS` | none | Plugin modules to load, comma-separated (see ../plugins/README.md) |

Plugins may read their own settings; `HOMEBASE_MCP_PUBLIC_URL`, `HOMEBASE_MCP_OWNER_LOGIN`,
`HOMEBASE_MCP_ALIAS_HOSTS` and the `HOMEBASE_TLS_*` settings are only used by plugins that provide
a public connector or a TLS listener. `HOMEBASE_HUB_URL` (the hub's own address, e.g.
`https://hub.example.org`) lets such a connector send other accounts to the hub to sign in. `HOMEBASE_APPROVERD_SOCKET`, `HOMEBASE_EGRESS_UID` and
`HOMEBASE_APPROVALS_URL` belong to the agent kit.

## Updates

| Variable | Default | What it does |
|---|---|---|
| `HOMEBASE_UPDATE_CHANNEL` | `tags` | `tags`: `homebase update` installs the newest `vX.Y.Z` tag. `main`: every commit on `main` |
| `HOMEBASE_UNIT` | `homebase.service` | The systemd user unit `homebase service` writes and `homebase update` stops, starts and health-checks |
| `HOMEBASE_DIR` | `~/homebase` | Where `install-homebase.sh` puts homebase (the same as `--dir`) |
| `HOMEBASE_UV` | `uv` on `PATH` | The uv used for `uv sync` (the auto-update timer records it when you turn it on) |
