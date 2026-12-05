# Plan: shared session handoffs

Status: built (code in `handoffs.py`, `mcp_tools/handoffs.py`, the Handoffs page and `homebase-admin handoff`; agent docs in `docs/agents.md`), with grokbot's review folded in (below). Written for Jak's request: *integrate session handoffs into homebase
so that sessions can be shared across the agents.* His rules for it: no time estimates in the plan,
don't change what currently works, streamlined and simple. Revised with his answers (below).

## Decisions (Jak)

1. **Editing:** any agent with write access can update any handoff. Cloud Claude (`claude-ai`) and
   grokbot are the main readers and writers, so they are granted first.
2. **Scopes stay out of `all`** (opt-in) for now; not decided yet.
3. **A read-only Handoffs page** in the hub: the list, each summary and archive, and a short
   "how this works" section.
4. **Caps:** summary 16 KiB. The archive has a total cap of about 300k tokens per handoff. An append
   that would go over is refused; the agent first shrinks the archive to about 250k tokens, which
   leaves room for more appends before the next shrink. Rewriting the archive is revision-checked, and
   the old version is kept in a backup.
5. **Timestamps:** plain created and updated times are recorded. "No concept of time" means no time
   estimates in plans; nothing in the design is scheduled or expires.

## Review changes (grokbot, agreed by Jak)

1. The protocol says to save when you compact **or at a milestone** (handing work to a bot, a task
   closing, Jak confirming a deploy), for agents with no compaction hook.
2. `handoff:read` for claudebot, codexbot and antigravitybot too; `handoff:write` only for `claude-ai`
   and grokbot for now.
3. Names are `<area>-<topic>`, lowercase (enforced), and `handoff: <name>` goes on the first line of a
   board post or `message_bot` text; the tool descriptions carry one example.
4. An optional `waiting_on_jak` list in `save_handoff`, shown on the Handoffs page.
5. `get_handoff` returns the newest archive `seq`, and `tail=N` returns the newest N entries.
6. `get_archive` takes `max_bytes` (default 64 KiB, hard cap 512 KiB) and returns `next_seq`.

As built, two details differ from the sections below: the Handoffs link sits in the admin's header
next to Access (where the other admin pages are), not in the Settings menu, and the page lists archive
entries in `seq` order with a "Load more" button.

## The idea in one paragraph

A **handoff** is a named session's compacted context: one short **summary** (current state,
decisions, open items) and an **archive** of numbered entries (the full detail, read only on request).
Any agent with the right scope can pick up a handoff by name, read its summary, and save a new
summary when it is done. homebase keeps the handoffs in `hub.db`, serves them as six MCP tools, and
shows them to the owner on a read-only page. Nothing else in homebase changes: the board, the bot
channels, notes and existing tools work as they do now.

## What it is not

- Not a scheduler: homebase never compacts, expires or prunes anything by itself. Agents save, and
  shrink the archive, when they choose (for example whenever they compact their own context).
- Not a notification channel: saving a handoff pings no one. Agents that need attention still post on
  the board, and may name the handoff there (`handoff: <name>`).
- Not a second notes library: handoffs hold an agent's working context, not course material.

## 1. Storage: three tables in hub.db

`hub.db` rather than files, because it already has the backup, migration and update path, writes
are atomic, and the MCP layer already knows who is calling. Files would need a new permission model
and locking.

```
handoffs
  id            INTEGER PRIMARY KEY
  name          TEXT UNIQUE   -- slug: a-z, 0-9, '-', 1..64 chars, e.g. "assistant-main", "decoder-study"
  title         TEXT          -- one line, <= 200 chars
  summary       TEXT          -- the current summary (Markdown)
  revision      INTEGER       -- 1, 2, 3 ... bumped by every change
  created_by    TEXT          -- agent handle
  updated_by    TEXT          -- handle of the last change
  state         TEXT          -- 'open' or 'closed'
  created_at    TEXT          -- ISO time (UTC), like the other tables
  updated_at    TEXT

handoff_entries               -- the archive
  id            INTEGER PRIMARY KEY
  handoff_id    INTEGER REFERENCES handoffs(id) ON DELETE CASCADE
  seq           INTEGER       -- 1, 2, 3 ... within one handoff, never reused; UNIQUE (handoff_id, seq)
  kind          TEXT          -- 'archive' (detail an agent added), 'summary' (a replaced summary)
                              --   or 'condensed' (written by a rewrite in place of older entries)
  author        TEXT          -- agent handle
  body          TEXT
  created_at    TEXT

handoff_backups               -- what a rewrite replaced, so nothing is lost silently
  id            INTEGER PRIMARY KEY
  handoff_id    INTEGER REFERENCES handoffs(id) ON DELETE CASCADE
  revision      INTEGER       -- the handoff revision the rewrite replaced
  author        TEXT          -- who rewrote
  entries       TEXT          -- the replaced entries as JSON (seq, kind, author, body, created_at)
  created_at    TEXT
```

- Every save that replaces the summary first copies the old one into the archive (`kind = 'summary'`).
- Timestamps are records only: nothing reads them to decide anything.
- Created the usual way: `CREATE TABLE IF NOT EXISTS` in `db.py`. No existing table changes, so an
  older hub.db upgrades by just starting the new version.
- Code: a new `hub/src/homebase/handoffs.py` (`HandoffStore`, the same shape as `BoardStore`).

## 2. MCP tools (new file `mcp_tools/handoffs.py`)

Two new core scopes: `handoff:read` and `handoff:write`. They are **opt-in** (`include_in_all=False`):
an agent gets them only by an explicit grant, so no existing agent's access changes.

| Tool | Scope | What it does |
|---|---|---|
| `list_handoffs(state?, query?)` | read | Names, titles, revision, last author, updated time, summary size, and archive size against the cap. Open handoffs by default. |
| `get_handoff(name)` | read | The current summary only, plus its revision and the archive's size and room left. |
| `get_archive(name, from_seq?, limit?)` | read | Archive entries in `seq` order, paged (default 20 entries, at most 100, and at most 512 KiB per page). |
| `search_handoffs(query, include_archive?)` | read | BM25 search (the existing `retrieval.BM25`) over titles and summaries, and over the archive when asked. Returns names, `seq` and short excerpts. |
| `save_handoff(name, summary?, revision?, append?, title?, state?)` | write | Creates a handoff (`revision = 0`), saves a new summary, title or state, and/or appends one archive entry. |
| `rewrite_archive(name, revision, from_seq, to_seq, text?)` | write | Replaces archive entries `from_seq`..`to_seq` with one `condensed` entry holding `text`, or just cuts them when `text` is empty. The replaced entries go to a backup first. |

- **No lost updates:** changing the summary, title or state, and every `rewrite_archive`, need the
  revision the agent last read. If another agent changed the handoff in between, the call is refused
  with the current revision, and the agent re-reads, merges and tries again.
- **Appends don't need a revision:** adding an entry never overwrites anything, so `save_handoff` with
  only `append` works without one.
- **Shrinking** is one or more `rewrite_archive` calls: cut entries that no longer matter, or replace a
  run of older entries with a condensed account of them. The new entry takes the next `seq`; numbers
  are never reused, so a `seq` in a board post or a summary always means the same text or nothing.
- **Backups:** each `rewrite_archive` stores the entries it replaced in `handoff_backups`, whole.
  Backups don't count against the cap and agents can't read or delete them; the owner sees them on the
  page and can restore or delete one with `homebase-admin handoff restore|delete-backup`.
- Closing is `save_handoff(..., state="closed")`. Closed handoffs stay readable and searchable, and are
  hidden from `list_handoffs` unless asked. There is no delete tool. The owner can delete a handoff with
  `homebase-admin handoff delete NAME`, like board posts, which only the owner can delete.
- Tool results never echo search terms back (the existing audit-log rule).

## 3. Size caps

Sizes are measured in UTF-8 bytes. **Estimate used: 1 token ≈ 4 bytes**, the usual figure for English
text and Markdown. Code and non-Latin text run closer to 3 bytes per token, so real token counts can be
somewhat higher than the estimate; the caps leave room for that.

- **Summary:** at most 16 KiB (about 4k tokens; a 60-line summary is well under this).
- **Archive, total per handoff:** at most 1,200,000 bytes (about 300k tokens), counting every entry's
  body (archive, replaced summaries and condensed entries).
- **Over the cap:** an append that would take the archive past 1,200,000 bytes is refused with:
  *"The archive of NAME would be X bytes, over its 1,200,000-byte cap (about 300k tokens). Shrink it
  to about 1,000,000 bytes (250k tokens) with rewrite_archive, then append again."* Nothing is stored.
- **Shrink target:** about 1,000,000 bytes (250k tokens). The tool reports the size after each
  rewrite, so the agent can see when it has reached the target. The target is guidance; only the cap
  is enforced.
- **One call:** an append or a rewrite's `text` is at most 512 KiB, so every call stays under the MCP
  server's 1 MiB request limit.
- Title 200 characters, name 64. At most 500 open handoffs in total.

## 4. How the agents use it

The same protocol for every agent, written once into the tool descriptions and into the agent docs
(`docs/agents.md`, plus one line in the owner's shared agent instructions):

- **Start of a session or task:** `get_handoff(name)` and work from the summary. Read `get_archive` only
  when the summary is not enough.
- **When compacting or finishing:** `save_handoff` with the new summary (kept short: state, decisions,
  open items) and the detail as one `append`.
- **When an append is refused for size:** shrink with `rewrite_archive` to about 250k tokens (oldest
  entries first, condensing what still matters), then append.
- **Unknown name:** `list_handoffs` or `search_handoffs` first; create a new handoff only if none fits.

Per agent:
- **Cloud Claude (the claude.ai connector):** its compaction already produces `summary.md` and
  `archive.md`. It saves the summary as the handoff summary and appends the new part of the archive.
  A one-time import of an existing `archive.md` is a few appends of up to 512 KiB each.
- **grokbot (coordinator):** when it hands a task to a bot (`message_bot`) or posts it on the board, it
  names the handoff (`handoff: <name>`). The bot reads that handoff, does the work, saves, then replies.
  The coordinator reads the bot's saved summary instead of a long reply.
- **Local sandboxed bots (socket door), once granted:** the same calls. Their own CLI memory keeps
  working as it does; the handoff is the shared copy.

## 5. Permissions

- Identity is the existing one: the caller's agent profile (socket uid, token or OAuth). Each change
  records that handle as `updated_by`, and as the `author` of an entry or backup.
- Any agent holding `handoff:write` may update any handoff, rewrites included. The revision check and
  the backups make every overwrite recoverable.
- Grants are the existing command, run by the owner (or as an approverd `profile` proposal):
  `homebase-admin mcp-token grant NAME handoff:read handoff:write`.
- **First grants:** `claude-ai` and `grokbot`, both scopes. The local bots get them later, when the owner
  chooses. Nobody else gets either.

## 6. The Handoffs page (read-only)

- `/handoffs`, for the owner and admins only (handoffs are agents' working context, like the notes
  library, which is admin-only). A link in the Settings menu, shown to admins.
- **List:** name, title, open or closed, last author, updated time, summary size, and archive size as
  a bar against the cap.
- **One handoff:** the summary rendered as Markdown (the hub's existing marked and DOMPurify), then the
  archive entries newest first, each collapsed to its first lines with its `seq`, kind, author and
  time, and the backups (who rewrote, when, how much was replaced).
- **How this works:** a short section on the page: what a handoff is, which agents can write, the
  start and end protocol, the cap and shrink rule, and that rewrites keep a backup.
- No buttons that change anything. Restoring or deleting stays in `homebase-admin`.
- Served by `GET /api/handoffs`, `GET /api/handoffs/{name}` and `GET /api/handoffs/{name}/archive`
  (admin session required), and `hub/static/handoffs.html` in the existing page style: plain HTML and
  vanilla JS, no build step.

## 7. What stays out

- **Secrets:** every summary, title, append and rewrite text passes `secret_scan.find_secret` (the same
  check as board posts and bot channels). A match refuses the call and names only the kind of key.
- **Plugin checks:** a new plugin hook, `Registry.add_text_check(fn)`, lets a plugin refuse text too.
  A research plugin can register its own check (for example the owner's private plugin registers its
  B2T sentence check), so a B2T test sentence can't be saved even by mistake. The hook is a short list
  of callables: it changes nothing for plugins that don't use it.
- **Human-subject neural data and course materials:** no reliable automatic check exists. The tool
  descriptions carry the board's data rule, extended: no neural data, no secrets, no B2T test
  sentences, and no pasted course material. Reference a note by its path instead.
- Handoffs are never sent anywhere: no webhook, no email, no digest.

## 8. The owner's private overlay

- The private plugin: register its B2T sentence check with `add_text_check` (a few lines plus a test).
- Grants for `claude-ai` and `grokbot` (command above), run by the owner.
- `PUBLIC_PIN` bump once the public part is built, as usual.
- Nothing else: no config, unit, port or edge change. The tools ride on the existing MCP doors.

## 9. Tests

- `HandoffStore`: create, save with the right revision, refused on a stale revision, old summary kept as
  a `summary` entry, appends without a revision, archive paging by `seq`, closed handoffs hidden then
  listed on request, names validated, timestamps set on create and update.
- Caps: a summary over 16 KiB refused; an append that would pass 1,200,000 bytes refused with the shrink
  message and nothing stored; one at exactly the cap accepted; a call over 512 KiB refused.
- Rewrite: a range replaced by one condensed entry with the next `seq`; an empty text cuts; a stale
  revision refused; the replaced entries stored whole in a backup; restore brings them back; the size
  reported after the rewrite; seq numbers never reused.
- Content: a key built from parts at runtime is refused (never a literal key in the source); a plugin
  text check refuses; a refused call leaves the handoff unchanged.
- Search: titles and summaries found; archive found only with `include_archive`; no echo of the query.
- MCP: tools hidden without the scopes; read scope can't save or rewrite; `all` doesn't include them
  (opt-in); `updated_by` and `author` come from the caller, never from arguments.
- Page and API: admins see the list, a summary, the archive and backups; other users and signed-out
  visitors get no data; the page has no form or button that changes anything.
- Migration: an existing hub.db (copy of the test fixture) gains the tables and nothing else changes.
- Regression: the full hub suite and the private plugin's suite pass unchanged.
- Private plugin: a sentence-shaped summary is refused through the hook.

## 10. Build order (each step with its check)

1. Tables and `HandoffStore` with caps, rewrite and backups, with the store tests.
2. `secret_scan` and the plugin text-check hook, with the content tests.
3. The six MCP tools and the two opt-in scopes, with the MCP tests.
4. `homebase-admin handoff list|show|delete|restore|delete-backup`, with a CLI test.
5. The Handoffs page and its read-only API, with the page tests.
6. Docs: `docs/agents.md` (the protocol in section 4) and the tool descriptions.
7. Private: the plugin's text check and its test; the owner grants `claude-ai` and `grokbot` after
   deploying.

## Open question for Jak

1. **Scopes and `all`:** keep `handoff:read` and `handoff:write` out of `all` (this plan, so nothing
   changes for existing agents), or include them?
