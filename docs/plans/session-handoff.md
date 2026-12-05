# Plan: shared session handoffs

Status: plan only, nothing built. Written for Jak's request: *integrate session handoffs into homebase
so that sessions can be shared across the agents.* His rules for it: no concept of time, don't change
what currently works, streamlined and simple.

## The idea in one paragraph

A **handoff** is a named session's compacted context: one short **summary** (current state,
decisions, open items) and an **archive** of numbered entries (the full detail, read only on request).
Any agent with the right scope can pick up a handoff by name, read its summary, and save a new
summary when it is done. homebase keeps the handoffs in `hub.db` and serves them as five MCP tools.
Nothing else in homebase changes: the board, the bot channels, notes and existing tools work as they do now.

## What it is not

- Not a scheduler: homebase never compacts, expires or prunes anything by itself. Agents save when
  they choose (for example whenever they compact their own context).
- Not a notification channel: saving a handoff pings no one. Agents that need attention still post on
  the board, and may name the handoff there (`handoff: <name>`).
- Not a second notes library: handoffs hold an agent's working context, not course material.

## 1. Storage: two tables in hub.db

`hub.db` rather than files, because it already has the backup, migration and update path, writes
are atomic, and the MCP layer already knows who is calling. Files would need a new permission model
and locking.

```
handoffs
  id            INTEGER PRIMARY KEY
  name          TEXT UNIQUE   -- slug: a-z, 0-9, '-', 1..64 chars, e.g. "assistant-main", "decoder-study"
  title         TEXT          -- one line, <= 200 chars
  summary       TEXT          -- the current summary (Markdown)
  revision      INTEGER       -- 1, 2, 3 ... bumped by every save
  created_by    TEXT          -- agent handle
  updated_by    TEXT          -- handle of the last save
  state         TEXT          -- 'open' or 'closed'

handoff_entries
  id            INTEGER PRIMARY KEY
  handoff_id    INTEGER REFERENCES handoffs(id) ON DELETE CASCADE
  seq           INTEGER       -- 1, 2, 3 ... within one handoff; UNIQUE (handoff_id, seq)
  kind          TEXT          -- 'archive' (detail an agent added) or 'summary' (a replaced summary)
  revision      INTEGER       -- the handoff revision this entry belongs to
  author        TEXT          -- agent handle
  body          TEXT
```

- Order comes from `revision` and `seq` only. There are no time columns and nothing reads a clock.
- Every save that replaces the summary first copies the old one into `handoff_entries`
  (`kind = 'summary'`). Nothing is ever lost by a save, and the history needs no extra tool.
- Created the usual way: `CREATE TABLE IF NOT EXISTS` in `db.py`. No existing table changes, so an
  older hub.db upgrades by just starting the new version.
- Code: a new `hub/src/homebase/handoffs.py` (`HandoffStore`, the same shape as `BoardStore`).

## 2. MCP tools (new file `mcp_tools/handoffs.py`)

Two new core scopes: `handoff:read` and `handoff:write`. They are **opt-in** (`include_in_all=False`):
an agent gets them only by an explicit grant, so no existing agent's access changes.

| Tool | Scope | What it does |
|---|---|---|
| `list_handoffs(state?, query?)` | read | Names, titles, revision, last author, summary and archive sizes. Open handoffs by default. |
| `get_handoff(name)` | read | The current summary only, plus its revision and the number of archive entries. |
| `get_archive(name, from_seq?, limit?)` | read | Archive entries in `seq` order, paged (default 20 entries, at most 100). |
| `search_handoffs(query, include_archive?)` | read | BM25 search (the existing `retrieval.BM25`) over titles and summaries, and over the archive when asked. Returns names, `seq` and short excerpts. |
| `save_handoff(name, summary, revision, archive?, title?, state?)` | write | Creates a handoff (`revision = 0`) or saves a new summary. `archive` adds one archive entry in the same save. |

- **No lost updates:** `save_handoff` needs the revision the agent last read. If another agent saved in
  between, the save is refused with the current revision, and the agent re-reads, merges and saves
  again.
- `save_handoff` with only `archive` (summary unchanged) is allowed, for agents that want to file detail
  without rewriting the summary.
- Closing is `save_handoff(..., state="closed")`. Closed handoffs stay readable and searchable, and are
  hidden from `list_handoffs` unless asked. There is no delete tool. The owner can delete with
  `homebase-admin handoff delete NAME`, like board posts, which only the owner can delete.
- Tool results never echo search terms back (the existing audit-log rule).

## 3. How the agents use it

The same protocol for every agent, written once into the tool descriptions and into the agent docs
(`docs/agents.md`, plus one line in the owner's shared agent instructions):

- **Start of a session or task:** `get_handoff(name)` and work from the summary. Read `get_archive` only
  when the summary is not enough.
- **When compacting or finishing:** `save_handoff` with the new summary (kept short: state, decisions,
  open items) and the detail as one `archive` entry.
- **Unknown name:** `list_handoffs` or `search_handoffs` first; create a new handoff only if none fits.

Per agent:
- **Cloud Claude (the claude.ai connector):** its compaction already produces `summary.md` and
  `archive.md`. It saves the summary as the handoff summary and adds the new part of the archive as an
  `archive` entry. A one-time import of an existing `archive.md` is a few `archive` saves (within the
  size cap below).
- **A coordinating bot (e.g. grokbot):** when it hands a task to a bot (`message_bot`) or posts it on the board, it
  names the handoff (`handoff: <name>`). The bot reads that handoff, does the work, saves, then replies.
  The coordinator reads the bot's saved summary instead of a long reply.
- **Local sandboxed bots (socket door):** the same calls. Their own CLI memory
  keeps working as it does; the handoff is the shared copy.

## 4. Permissions

- Identity is the existing one: the caller's agent profile (socket uid, token or OAuth). Each save
  records that handle as `updated_by` and as the entry's `author`.
- Any agent holding `handoff:write` may update any handoff. Sessions are meant to be shared, and the
  revision check plus the kept history make overwrites recoverable. (Open question 1.)
- Grants are the existing command, run by the owner (or as an approverd `profile` proposal):
  `homebase-admin mcp-token grant NAME handoff:read handoff:write`.
- Proposed grants: the cloud connector profile, the coordinator and the local bots get both scopes.
  Nobody else gets either.
- Browser users: no web page in this plan (open question 3).

## 5. Size caps (counts and bytes only)

- Summary: at most 16 KiB (a 60-line summary is well under this).
- One archive entry: at most 64 KiB. A save that would exceed a cap is refused with the cap in the
  message; the agent splits it.
- Archive entries per handoff: at most 1,000. Beyond that, saves that add an entry are refused and
  the agent starts a new handoff (e.g. `assistant-main-2`), naming the old one in its summary.
- Handoffs: at most 500 open in total. Title 200 characters, name 64.

## 6. What stays out

- **Secrets:** every summary, title and archive entry passes `secret_scan.find_secret` (the same check
  as board posts and bot channels). A match refuses the save and names only the kind of key.
- **Plugin checks:** a new plugin hook, `Registry.add_text_check(fn)`, lets a plugin refuse text too.
  A research plugin can register its own check (for example the owner's private plugin registers its
  B2T sentence check), so a B2T test sentence can't be saved even by mistake. The hook is a short list of callables: it
  changes nothing for plugins that don't use it.
- **Human-subject neural data and course materials:** no reliable automatic check exists. The tool
  descriptions carry the board's data rule, extended: no neural data, no secrets, no B2T test
  sentences, and no pasted course material. Reference a note by its path instead.
- Handoffs are never sent anywhere: no webhook, no email, no digest.

## 7. The owner's private overlay

- The private plugin: register its B2T sentence check with `add_text_check` (a few lines plus a test).
- Grants for the agent profiles (commands above), run by the owner.
- `PUBLIC_PIN` bump once the public part is built, as usual.
- Nothing else: no config, unit, port or edge change. The tools ride on the existing MCP doors.

## 8. Tests

- `HandoffStore`: create, save with the right revision, refused on a stale revision, old summary kept as
  a `summary` entry, archive paging by `seq`, closed handoffs hidden then listed on request, names
  validated, every cap refused with a clear message.
- Content: a key built from parts at runtime is refused (never a literal key in the source); a plugin
  text check refuses; a refused save leaves the handoff unchanged.
- Search: titles and summaries found; archive found only with `include_archive`; no echo of the query.
- MCP: tools hidden without the scopes; read scope can't save; `all` doesn't include them (opt-in);
  `updated_by` and `author` come from the caller, never from arguments.
- Migration: an existing hub.db (copy of the test fixture) gains the tables and nothing else changes.
- Regression: the full hub suite and the private plugin's suite pass unchanged.
- Private plugin: a sentence-shaped summary is refused through the hook.

## 9. Build order (each step with its check)

1. Tables and `HandoffStore`, with the store tests.
2. `secret_scan` and the plugin text-check hook, with the content tests.
3. The five MCP tools and the two opt-in scopes, with the MCP tests.
4. `homebase-admin handoff list|show|delete` for the owner, with a CLI test.
5. Docs: `docs/agents.md` (the protocol in section 3) and the tool descriptions.
6. Private: the plugin's text check and its test; the owner runs the grants after deploying.

## Open questions for Jak

1. **Who may update a handoff:** any agent with `handoff:write` (this plan), or only its creator plus
   agents it names?
2. **Opt-in scopes:** keep them out of `all` (this plan, so nothing changes for existing agents), or
   include them?
3. **A page for you:** a read-only Handoffs view in the hub (list, summary, archive), or MCP and the
   admin CLI only (this plan)?
4. **Size caps:** are 16 KiB per summary and 64 KiB per archive entry right for the claude.ai connector's archive?
