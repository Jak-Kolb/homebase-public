"""SQLite access for the hub. One Database per process, serialized with a lock."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

def hub_lock(lock_path: Path, *, wait: bool, shared: bool = False) -> int | None:
    """Take the hub lock (Config.hub_lock_path: in the Materials folder, so everything that writes
    that folder contends on one lock whatever its data folder) and return its descriptor (keep it
    open to hold it), or None if it is held the other way and not WAIT. SHARED: the running hub
    (waiting if needed) and admin commands that write account tokens, which may run beside it.
    Exclusive: admin commands that change what the hub also changes (Materials copy/move), taken
    before they open the database, and the deploy script's rollback check (flock), so neither
    runs beside the hub or beside a token write."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError:
        os.close(fd)
        return None
    return fd

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    pin_salt BLOB NOT NULL,
    pin_hash BLOB NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    materials INTEGER NOT NULL DEFAULT 0,  -- legacy flag, folded into access
    access TEXT NOT NULL DEFAULT ''        -- areas this user may use (tabs.all_areas); the admin has all
);

-- Local setup owner for host operations. Existing installations bind this once from the CLI.
CREATE TABLE IF NOT EXISTS setup_owner (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT
);

-- Invite links: the only way to create an account after the owner (auth.Auth.create_invite).
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    access TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    used_by INTEGER REFERENCES users(id) ON DELETE SET NULL
);

-- Notes citations shown under an assistant answer (chat.py / notes_grounding.py).
CREATE TABLE IF NOT EXISTS chat_sources (
    message_id INTEGER PRIMARY KEY REFERENCES chat_messages(id) ON DELETE CASCADE,
    sources TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_failures (
    id INTEGER PRIMARY KEY,
    username TEXT,
    client_ip TEXT NOT NULL,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lockouts (
    username TEXT PRIMARY KEY,
    fail_count INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tool_kv (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (user_id, tool_id, key)
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    own INTEGER NOT NULL DEFAULT 0  -- 1: written since each account reads only its own library
);

-- Old chat turns that may quote a library their account can't read (Materials.set_aside_old_chats).
-- Kept, but nothing in the hub reads them.
CREATE TABLE IF NOT EXISTS chat_set_aside (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    tool_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sources TEXT,
    set_aside_at TEXT NOT NULL
);

-- OAuth clients and tokens for the public notes MCP endpoint (oauth.py).
-- Tokens are stored as SHA-256 hashes, never in the clear.
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- The bot name an account gave a connector of its own when it connected it (mcp_access.name_app): unique among that
-- account's connected apps, not across the hub. A connector without a row is claude-ai.
CREATE TABLE IF NOT EXISTS account_apps (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, client_id)
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- oauth_tokens.user_id, account_uid and auth_class (added in Database._migrate): the hub account that
-- approved the connection, that account's permanent uid, and 'admin' or 'account' as it was when the
-- token was issued (never upgraded). NULL user_id: connections from before accounts were recorded,
-- which belong to the admin.

-- One-time authorization codes (the connector plugin's OAuth flow), hashed, for a few minutes. In the
-- database so the hub's sign-in page and the MCP listener share them and revoking an account ends them.
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    scope TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    account_uid TEXT,
    auth_class TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    app_name TEXT
);

-- Static per-agent API tokens for the notes MCP endpoint (api_tokens.py), hashed.
-- scope and last_used_at are superseded by mcp_agents and no longer read.
CREATE TABLE IF NOT EXISTS mcp_api_tokens (
    name TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);

-- What each MCP agent may do and where it may connect from (api_tokens.py): one row per
-- agent API token, plus the claude-ai profile that every OAuth client uses. scope, doors
-- and ips are space-separated (empty ips = any address); honor = 1 logs uses outside the
-- binding instead of refusing them.
CREATE TABLE IF NOT EXISTS mcp_agents (
    name TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    doors TEXT NOT NULL,
    ips TEXT NOT NULL DEFAULT '',
    honor INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    last_ip TEXT
);
-- mcp_agents.user_id, account_uid and auth_class (added in Database._migrate): the hub account an agent
-- token belongs to, its permanent uid and its class at creation; NULL user_id = the admin's own agents
-- (the bots, the socket users and the claude-ai profile).

-- One row per scope an account's MCP connections could use before the one switch "Connect AI apps". Read once, by
-- Database._one_switch, and kept for a rollback.
CREATE TABLE IF NOT EXISTS mcp_grants (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (user_id, scope)
);

-- Enrollment metadata. Authentication and effective grants remain in mcp_agents.
CREATE TABLE IF NOT EXISTS bot_profiles (
    profile TEXT PRIMARY KEY REFERENCES mcp_agents(name) ON DELETE CASCADE,
    handle TEXT NOT NULL UNIQUE,
    adapter TEXT NOT NULL,
    purpose TEXT NOT NULL,
    mode TEXT NOT NULL,
    uid INTEGER UNIQUE,
    adopted INTEGER NOT NULL
);
-- Each bot's photo (bot_photos.py): its own animal, and the owner's upload if there is one.
CREATE TABLE IF NOT EXISTS bot_photos (
    profile TEXT PRIMARY KEY,
    portrait TEXT NOT NULL,                   -- a name in portraits.CREW
    data BLOB,                                -- a re-encoded square WebP, or NULL for the portrait
    changed_at TEXT
);
CREATE TABLE IF NOT EXISTS bot_senders (
    target TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE,
    sender TEXT NOT NULL REFERENCES bot_profiles(profile) ON DELETE CASCADE,
    PRIMARY KEY (target, sender)
);

-- Which Unix user is which agent on the local socket door (api_tokens.py, mcp_server.py):
-- the kernel names the caller, so there is no token to copy.
CREATE TABLE IF NOT EXISTS mcp_uids (
    uid INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE REFERENCES mcp_agents(name) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

-- the owner's approvals inbox (approvals.py). key dedupes a request: one row per key.
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                       -- oauth | egress | request
    key TEXT NOT NULL UNIQUE,
    subject TEXT NOT NULL,                    -- a connector's name or a host
    requester TEXT NOT NULL,                  -- an agent name, or claude.ai
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | denied | used
    created_at TEXT NOT NULL,
    last_asked_at TEXT NOT NULL,
    asks INTEGER NOT NULL DEFAULT 1,
    decided_at TEXT,
    decided_by TEXT,
    note TEXT,
    detail TEXT                               -- a request's reason and command, shown only on the Approvals page
);

-- Sites the agents' download proxy may reach beyond its built-in allowlist (approvals.py).
CREATE TABLE IF NOT EXISTS egress_rules (
    host TEXT NOT NULL,
    agent TEXT NOT NULL,                      -- an agent name, or * for every agent
    until TEXT,                               -- NULL = always
    approval_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (host, agent)
);

-- Code work agents have claimed (work.py), so they see each other's branches and files. A list, never a lock.
CREATE TABLE IF NOT EXISTS active_work (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    goal TEXT NOT NULL,
    paths TEXT NOT NULL,                      -- JSON list; empty means the whole repo
    worktree TEXT NOT NULL,
    base TEXT NOT NULL,
    thread TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (bot, repo, branch)
);

-- Board posts the owner deleted, kept whole (board.py), so the record of what agents said stays complete.
CREATE TABLE IF NOT EXISTS board_deleted (
    id INTEGER PRIMARY KEY,                   -- the post's original id
    thread_id INTEGER NOT NULL,
    post TEXT NOT NULL,                       -- the full row as JSON
    deleted_at TEXT NOT NULL,
    deleted_by TEXT NOT NULL
);

-- Images pasted into board posts (board_images.py), re-encoded, never deleted.
CREATE TABLE IF NOT EXISTS board_images (
    id TEXT PRIMARY KEY,                      -- sha256 of data, first 32 hex characters
    content_type TEXT NOT NULL,               -- image/png or image/jpeg
    data BLOB NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    uploaded_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- Agent message board (board.py). reply_to points at the thread's root post; replies
-- never nest deeper. last_activity_at on a root is bumped by each reply.
CREATE TABLE IF NOT EXISTS board_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    author TEXT NOT NULL,
    channel TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    reply_to INTEGER REFERENCES board_posts(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'open',
    pinned INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    via TEXT NOT NULL DEFAULT 'unknown'  -- mcp | web | cli (direct database write)
);

-- Additive project index. Original board and mailbox records remain readable by older releases.
CREATE TABLE IF NOT EXISTS talk_projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, lead TEXT NOT NULL,
    thread INTEGER UNIQUE NOT NULL, memory TEXT, memory_created INTEGER NOT NULL DEFAULT 0, finished TEXT, finished_by TEXT
);
CREATE TABLE IF NOT EXISTS talk_members (
    project INTEGER NOT NULL REFERENCES talk_projects(id), bot TEXT NOT NULL, PRIMARY KEY(project,bot)
);
CREATE TABLE IF NOT EXISTS talk_chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project INTEGER NOT NULL REFERENCES talk_projects(id),
    title TEXT NOT NULL, lead TEXT NOT NULL, archived TEXT, memory TEXT, memory_created INTEGER NOT NULL DEFAULT 0, summary TEXT, through_id INTEGER DEFAULT 0,
    closing TEXT, origin_project INTEGER
);
CREATE TABLE IF NOT EXISTS talk_people (
    chat INTEGER NOT NULL REFERENCES talk_chats(id), bot TEXT NOT NULL, PRIMARY KEY(chat,bot)
);
CREATE TABLE IF NOT EXISTS talk_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL REFERENCES talk_chats(id),
    author TEXT NOT NULL, body TEXT NOT NULL, created TEXT NOT NULL,
    parent INTEGER REFERENCES talk_messages(id), detail TEXT, request TEXT,
    board_id INTEGER UNIQUE, target TEXT, mail_id INTEGER, seq INTEGER,
    from_owner INTEGER NOT NULL DEFAULT 0,
    withdrawn_at TEXT, withdrawn_by TEXT,
    UNIQUE(author,request), UNIQUE(target,mail_id,seq)
);
CREATE INDEX IF NOT EXISTS talk_history ON talk_messages(chat,id);
CREATE TABLE IF NOT EXISTS talk_delivery (
    recipient TEXT NOT NULL, message INTEGER NOT NULL REFERENCES talk_messages(id),
    PRIMARY KEY(recipient,message)
);
-- Deliveries whose lookup line was typed. A separate table keeps talk_delivery writable by older releases.
CREATE TABLE IF NOT EXISTS talk_woken (
    recipient TEXT NOT NULL, message INTEGER NOT NULL REFERENCES talk_messages(id),
    PRIMARY KEY(recipient,message)
);
CREATE TABLE IF NOT EXISTS talk_delivery_claims (
    recipient TEXT NOT NULL, message INTEGER NOT NULL REFERENCES talk_messages(id),
    token TEXT NOT NULL DEFAULT '', exposed INTEGER NOT NULL DEFAULT 0, claimed_at REAL NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(recipient,message)
);
CREATE TABLE IF NOT EXISTS talk_reply_offsets (
    reader TEXT NOT NULL, message INTEGER NOT NULL, shown INTEGER NOT NULL DEFAULT 0,
    replay INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(reader,message)
);
CREATE TABLE IF NOT EXISTS talk_reply_replay (
    reader TEXT NOT NULL, bot TEXT NOT NULL, message INTEGER NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(reader,bot,message)
);
CREATE TABLE IF NOT EXISTS talk_detail_reads (
    message INTEGER NOT NULL REFERENCES talk_messages(id), reader TEXT NOT NULL,
    PRIMARY KEY(message,reader)
);
-- Who really picked a message up: a bot's delivery was cleared or read_chat gave it the message, or
-- the owner's page showed it. A typed alert is not a read.
CREATE TABLE IF NOT EXISTS talk_reads (
    message INTEGER NOT NULL REFERENCES talk_messages(id) ON DELETE CASCADE,
    reader TEXT NOT NULL,
    PRIMARY KEY(message,reader)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS talk_owner_targets (
    message INTEGER NOT NULL REFERENCES talk_messages(id),
    recipient TEXT NOT NULL,
    PRIMARY KEY(message,recipient)
);
CREATE TABLE IF NOT EXISTS talk_check_patches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project INTEGER NOT NULL REFERENCES talk_projects(id),
    sender TEXT NOT NULL, reviewer TEXT NOT NULL, patch_text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS talk_confirmations (
    post INTEGER PRIMARY KEY, through_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS talk_board_seen (
    bot TEXT NOT NULL, post INTEGER NOT NULL, PRIMARY KEY(bot,post)
);
CREATE TABLE IF NOT EXISTS talk_overlap (
    work INTEGER NOT NULL REFERENCES active_work(id) ON DELETE CASCADE,
    bot TEXT NOT NULL, branch TEXT NOT NULL, PRIMARY KEY(work,bot,branch)
);
CREATE TABLE IF NOT EXISTS talk_work (
    work INTEGER PRIMARY KEY REFERENCES active_work(id) ON DELETE CASCADE,
    project INTEGER NOT NULL REFERENCES talk_projects(id), chat INTEGER REFERENCES talk_chats(id)
);

-- Highlights and text notes on Materials originals (annotations.py). path is the
-- notes-library path; rects is JSON [[x, y, w, h], ...] normalized to the page.
CREATE TABLE IF NOT EXISTS material_annotations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    page INTEGER NOT NULL,
    kind TEXT NOT NULL,          -- highlight | note
    color TEXT NOT NULL DEFAULT 'yellow',
    rects TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE   -- whose highlight this is
);

-- Per-user Materials (materials.py). A material with no owner row belongs to nobody: hidden from everyone.
CREATE TABLE IF NOT EXISTS material_owners (
    path TEXT PRIMARY KEY,                                            -- notes-library path
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

-- The account whose library is the notes root, recorded once (materials.Materials.adopt).
CREATE TABLE IF NOT EXISTS material_home (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    account_uid TEXT NOT NULL,
    adopted_at TEXT NOT NULL
);

-- The one account the Board, Bot talk, projects, work list and memory in this database belong to (spaces.py).
CREATE TABLE IF NOT EXISTS space_home (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    account_uid TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

-- Per-item sharing of Materials folders or files (materials.py): 'view' (View only) or 'edit' (Collaborative).
CREATE TABLE IF NOT EXISTS material_shares (
    path TEXT NOT NULL,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    access TEXT NOT NULL CHECK(access IN ('view', 'edit')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (path, recipient_id)
);

-- Session handoffs (handoffs.py): a summary plus numbered archive entries per named session.
-- seq numbers are never reused (last_seq); a rewrite keeps the entries it replaced in handoff_backups.
CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    revision INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',      -- open | closed
    waiting_on_jak TEXT NOT NULL DEFAULT '[]',  -- JSON list of short items
    last_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL,                      -- archive | summary | condensed
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (handoff_id, seq)
);

-- Names of deleted handoffs with their last revision and entry number, so a handoff created again under
-- the same name continues the numbering and nothing read from the old one can match it.
CREATE TABLE IF NOT EXISTS handoff_retired (
    name TEXT PRIMARY KEY,
    revision INTEGER NOT NULL,
    last_seq INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS handoff_backups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES handoffs(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL,
    author TEXT NOT NULL,
    entries TEXT NOT NULL,                   -- JSON list of the replaced entries, whole
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_material_annotations_path ON material_annotations(path, page);
CREATE INDEX IF NOT EXISTS idx_material_owners_user ON material_owners(user_id);
CREATE INDEX IF NOT EXISTS idx_material_shares_recipient ON material_shares(recipient_id);
CREATE INDEX IF NOT EXISTS idx_material_shares_owner ON material_shares(owner_id, path);
CREATE INDEX IF NOT EXISTS idx_board_reply ON board_posts(reply_to, id);
CREATE INDEX IF NOT EXISTS idx_board_activity ON board_posts(last_activity_at);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client ON oauth_tokens(client_id);
CREATE INDEX IF NOT EXISTS idx_oauth_codes_user ON oauth_codes(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_auth_failures_user ON auth_failures(username, at);
CREATE INDEX IF NOT EXISTS idx_auth_failures_ip ON auth_failures(client_ip, at);
CREATE INDEX IF NOT EXISTS idx_chat_user_tool ON chat_messages(user_id, tool_id, id);
CREATE INDEX IF NOT EXISTS idx_tool_kv_user ON tool_kv(user_id, tool_id);

CREATE TABLE IF NOT EXISTS bot_handoff_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_holds (
    bot_handle TEXT PRIMARY KEY,
    held INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_usage_pools (
    pool TEXT PRIMARY KEY,
    bot_handle TEXT NOT NULL,
    cli TEXT NOT NULL,
    model_group TEXT NOT NULL DEFAULT '',
    pct_5h REAL,
    reset_5h TEXT NOT NULL DEFAULT '',
    pct_weekly REAL,
    reset_weekly TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'unknown',
    status_note TEXT NOT NULL DEFAULT '',
    baseline_established INTEGER NOT NULL DEFAULT 0,
    pending_second_check INTEGER NOT NULL DEFAULT 0,
    window_id TEXT NOT NULL DEFAULT '',
    window_reset_ts REAL,
    window_precision_sec REAL NOT NULL DEFAULT 0,
    is_idle INTEGER NOT NULL DEFAULT 1,
    artifact_dir TEXT NOT NULL DEFAULT '',
    last_raw_sig TEXT NOT NULL DEFAULT '',
    reset_5h_ts REAL,
    reset_weekly_ts REAL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_usage_fired (
    pool TEXT NOT NULL,
    window_id TEXT NOT NULL,
    bot_handle TEXT NOT NULL DEFAULT '',
    fired_at TEXT NOT NULL,
    PRIMARY KEY (pool, window_id, bot_handle)
);
CREATE TABLE IF NOT EXISTS bot_wrapup_sent (
    pool TEXT NOT NULL,
    window_id TEXT NOT NULL,
    bot_handle TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (pool, window_id, bot_handle)
);
CREATE TABLE IF NOT EXISTS bot_handoff_drafts (
    bot_handle TEXT NOT NULL,
    work_id INTEGER NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    state_text TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '',
    limits_text TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT '',
    worktree TEXT NOT NULL DEFAULT '',
    worked_in_window INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (bot_handle, work_id)
);
CREATE TABLE IF NOT EXISTS bot_handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain_id TEXT NOT NULL DEFAULT '',
    work_id INTEGER NOT NULL,
    from_bot TEXT NOT NULL,
    to_bot TEXT NOT NULL DEFAULT '',
    pool TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    base_commit TEXT NOT NULL DEFAULT '',
    head_commit TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL,
    state_text TEXT NOT NULL DEFAULT '',
    next_step TEXT NOT NULL DEFAULT '',
    limits_text TEXT NOT NULL DEFAULT '',
    provenance TEXT NOT NULL DEFAULT '',
    patch_text TEXT NOT NULL DEFAULT '',
    bundle_b64 TEXT NOT NULL DEFAULT '',
    withheld_reason TEXT NOT NULL DEFAULT '',
    move_count INTEGER NOT NULL DEFAULT 1,
    is_drill INTEGER NOT NULL DEFAULT 0,
    owner_notified INTEGER NOT NULL DEFAULT 0,
    wake_held INTEGER NOT NULL DEFAULT 1,
    window_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    offer_idle_since TEXT NOT NULL DEFAULT '',
    artifact_dir TEXT NOT NULL DEFAULT '',
    mailbox_msg_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_handoff_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES bot_handoffs(id) ON DELETE CASCADE,
    actor TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_runner_state (
    bot_handle TEXT PRIMARY KEY,
    is_idle INTEGER NOT NULL DEFAULT 1,
    artifact_dir TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bot_handoff_drills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_bot TEXT NOT NULL,
    to_bot TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    handoff_id INTEGER,
    created_at TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_handoffs_status ON bot_handoffs(status, id);
CREATE INDEX IF NOT EXISTS idx_bot_handoffs_chain ON bot_handoffs(chain_id, status);
CREATE TABLE IF NOT EXISTS bot_cli_models (
    adapter TEXT PRIMARY KEY,
    cli_version TEXT NOT NULL,
    payload TEXT NOT NULL,
    read_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_runner_models (
    profile TEXT PRIMARY KEY,
    cli_version TEXT NOT NULL,
    payload TEXT NOT NULL,
    read_at TEXT NOT NULL
);

-- Board posts that run as a job (jobs.py): one row per project, its ordered steps, the commands its last step
-- hands to the owner, and what a bot's terminal must do between steps.
CREATE TABLE IF NOT EXISTS job_projects (
    project_id INTEGER PRIMARY KEY REFERENCES talk_projects(id) ON DELETE CASCADE,
    thread_id INTEGER UNIQUE NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE,
    chat_id INTEGER REFERENCES talk_chats(id) ON DELETE SET NULL,
    -- running | waiting_ok | waiting_jak | waiting_bot | waiting_done | ready_to_deploy | escalated | done
    state TEXT NOT NULL DEFAULT 'running',
    wait_for_ok INTEGER NOT NULL DEFAULT 0,
    ok_by TEXT,
    ok_at TEXT,
    two_checks INTEGER NOT NULL DEFAULT 0,
    quick INTEGER NOT NULL DEFAULT 0,         -- a quick edit: the quick builder and quick checker do it
    check_fail_rounds INTEGER NOT NULL DEFAULT 0,
    waiting_reason TEXT NOT NULL DEFAULT '',
    waiting_post_id INTEGER,                  -- the board reply holding a bot's question or the failed check
    memory_draft_name TEXT,
    memory_draft_json TEXT,                   -- saved to handoffs only when the owner marks the post Done
    archive_pending INTEGER NOT NULL DEFAULT 0,
    archive_closing TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_projects_state ON job_projects(state);
CREATE TABLE IF NOT EXISTS job_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES job_projects(project_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,                     -- jobs.SEQ: one fixed place per kind
    kind TEXT NOT NULL,                       -- brainstorm | plan | build | check
    check_index INTEGER NOT NULL DEFAULT 0,   -- 1 or 2 for a check, else 0
    -- MCP profile; '' = nobody of its role was free. While a hand_over op is pending it is the bot that gets the step
    -- next: the claims stay with the op's bot until both move at once
    bot TEXT NOT NULL DEFAULT '',
    bot_auto INTEGER NOT NULL DEFAULT 0,      -- 1 when it came from the owner's ranking
    model TEXT NOT NULL DEFAULT '',           -- '' = whatever the bot runs now
    effort TEXT NOT NULL DEFAULT '',
    -- waiting | switching | working | waiting_jak | done | failed
    status TEXT NOT NULL DEFAULT 'waiting',
    wait_reason TEXT NOT NULL DEFAULT '',     -- a key of jobs.REASONS, or a plain sentence
    past_bots TEXT NOT NULL DEFAULT '',       -- profiles that had this step before, comma separated
    note TEXT NOT NULL DEFAULT '',            -- what the bot is told besides the usual when it starts
    artifact_path TEXT NOT NULL DEFAULT '',
    remark_post_id INTEGER,
    handoff_id INTEGER,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(project_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_job_steps_active ON job_steps(status, bot);
CREATE TABLE IF NOT EXISTS bot_roles (            -- roles.py: the owner's order of bots for each kind of step
    role TEXT NOT NULL,
    bot TEXT NOT NULL,                        -- MCP profile
    rank INTEGER NOT NULL,                    -- 1 is picked first
    PRIMARY KEY(role, bot)
);
CREATE TABLE IF NOT EXISTS job_release_scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES job_projects(project_id) ON DELETE CASCADE,
    post_id INTEGER NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    deploy_script TEXT NOT NULL DEFAULT '',
    push_script TEXT NOT NULL DEFAULT '',
    restart_steps TEXT NOT NULL DEFAULT '',
    base_commits TEXT NOT NULL DEFAULT '{}',  -- JSON {repo: full commit the work was built on}
    superseded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_release_scripts_proj ON job_release_scripts(project_id, id DESC);
CREATE TABLE IF NOT EXISTS bot_pending_ops (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bot_handle TEXT NOT NULL,
    profile TEXT NOT NULL,
    op TEXT NOT NULL,                         -- compact | compact_and_switch | hand_over
    project_id INTEGER,
    step_id INTEGER,
    target_model TEXT NOT NULL DEFAULT '',
    target_effort TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',   -- pending | compacting | switching | done | failed | cancelled
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bot_pending_ops_bot ON bot_pending_ops(bot_handle, status);
"""


def owner_account(conn) -> tuple[int, str] | None:
    """(id, permanent uid) of the hub's owner: the bound setup owner, or on an older hub that never bound
    one, its only admin. None when that is ambiguous."""
    row = conn.execute(
        "SELECT u.id, u.account_uid FROM setup_owner s JOIN users u ON u.id = s.user_id").fetchone()
    if row is None:
        admins = conn.execute("SELECT id, account_uid FROM users WHERE is_admin = 1").fetchall()
        row = admins[0] if len(admins) == 1 else None
    return (row["id"], row["account_uid"]) if row is not None and row["account_uid"] else None


def bind_agents(conn) -> None:
    """Let the agents that belong to no account yet read the hub owner's Materials. Runs once when the
    column is added, and when a hub gets its owner."""
    owner = owner_account(conn)
    if owner is not None:
        conn.execute("UPDATE mcp_agents SET data_uid = ? WHERE data_uid IS NULL AND user_id IS NULL", (owner[1],))


class Database:
    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        """READONLY: open an existing database for reading only: never created, changed or
        migrated (a dry run while the hub may be running)."""
        self.path = path
        self._lock = threading.Lock()
        if readonly:
            if not path.is_file():
                raise FileNotFoundError(path)
            self._conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False,
                                         isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        self._migrate()
        from homebase import talk
        with self.transaction() as conn:
            talk.reserve_ids(conn)
            talk.restore_receipts(conn)
            talk.drop_owner_deliveries(conn)

    def _migrate(self) -> None:
        """Bring an existing database up to date: add columns that CREATE TABLE IF NOT EXISTS cannot
        add to an existing table, and give older rows what newer tables expect."""
        # Materials readers: a per-user flag, and highlights that belong to one user. Rows from
        # before this belonged to the admin (the only account that could make them).
        if "own" not in {r["name"] for r in self._conn.execute("PRAGMA table_info(chat_messages)")}:
            self._conn.execute("ALTER TABLE chat_messages ADD COLUMN own INTEGER NOT NULL DEFAULT 0")
        user_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(users)")}
        if "materials" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN materials INTEGER NOT NULL DEFAULT 0")
        if "access" not in user_cols:
            # Before the Access page every account could open the study tools and their Ask panel;
            # Materials was a separate grant. Keep exactly that.
            self._conn.execute("ALTER TABLE users ADD COLUMN access TEXT NOT NULL DEFAULT ''")
            self._conn.execute(
                "UPDATE users SET access = CASE WHEN materials = 1 THEN 'materials tools ask' ELSE 'tools ask' END "
                "WHERE is_admin = 0"
            )
        ann_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(material_annotations)")}
        if "user_id" not in ann_cols:
            self._conn.execute(
                "ALTER TABLE material_annotations ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE"
            )
        self._conn.execute(
            "UPDATE material_annotations SET user_id = (SELECT MIN(id) FROM users WHERE is_admin = 1) "
            "WHERE user_id IS NULL"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_material_annotations_user ON material_annotations(user_id, path, page)"
        )
        tm_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(talk_messages)")}
        if "withdrawn_at" not in tm_cols:
            self._conn.execute("ALTER TABLE talk_messages ADD COLUMN withdrawn_at TEXT")
        if "withdrawn_by" not in tm_cols:
            self._conn.execute("ALTER TABLE talk_messages ADD COLUMN withdrawn_by TEXT")
        claim_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(talk_delivery_claims)")}
        for col, decl in (("token", "TEXT NOT NULL DEFAULT ''"), ("exposed", "INTEGER NOT NULL DEFAULT 0"),
                          ("claimed_at", "REAL NOT NULL DEFAULT 0"),
                          ("active", "INTEGER NOT NULL DEFAULT 1")):
            if col not in claim_cols:
                self._conn.execute(f"ALTER TABLE talk_delivery_claims ADD COLUMN {col} {decl}")
        approval_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(approvals)")}
        if "detail" not in approval_cols:
            self._conn.execute("ALTER TABLE approvals ADD COLUMN detail TEXT")
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(board_posts)")}
        if "via" not in cols:
            self._conn.execute("ALTER TABLE board_posts ADD COLUMN via TEXT NOT NULL DEFAULT 'unknown'")
        # Ensure older databases that created setup_owner with ON DELETE CASCADE migrate to RESTRICT
        # atomically in a single transaction, and recover if an earlier migration was interrupted.
        so_old = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'setup_owner_old'"
        ).fetchone()
        so_sql = self._conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'setup_owner'"
        ).fetchone()
        if so_old or (so_sql and "ON DELETE CASCADE" in (so_sql["sql"] or "").upper()):
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if not so_old:
                    self._conn.execute("ALTER TABLE setup_owner RENAME TO setup_owner_old")
                    self._conn.execute(
                        "CREATE TABLE setup_owner ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT)"
                    )
                elif so_sql and "ON DELETE CASCADE" in (so_sql["sql"] or "").upper():
                    self._conn.execute("DROP TABLE setup_owner")
                    self._conn.execute(
                        "CREATE TABLE setup_owner ("
                        "singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                        "user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE RESTRICT)"
                    )
                if self._conn.execute("SELECT 1 FROM setup_owner LIMIT 1").fetchone() is None:
                    self._conn.execute(
                        "INSERT INTO setup_owner(singleton, user_id) SELECT singleton, user_id FROM setup_owner_old"
                    )
                self._conn.execute("DROP TABLE setup_owner_old")
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
        # Every account has a permanent random uid: tokens and codes name it, so an account made later
        # with a reused users.id never inherits them. A trigger fills it for any insert, old code's too.
        if "account_uid" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN account_uid TEXT")
        self._conn.execute(
            "UPDATE users SET account_uid = lower(hex(randomblob(16))) WHERE account_uid IS NULL OR account_uid = ''"
        )
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_account_uid ON users(account_uid)")
        self._conn.execute(
            "CREATE TRIGGER IF NOT EXISTS users_account_uid AFTER INSERT ON users "
            "WHEN NEW.account_uid IS NULL OR NEW.account_uid = '' BEGIN "
            "UPDATE users SET account_uid = lower(hex(randomblob(16))) WHERE id = NEW.id; END"
        )
        # Bumped whenever an account's MCP connections are signed out or revoked: a consent form
        # shown before that names the old value and no longer works (mcp_access.consent_epoch).
        if "mcp_epoch" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN mcp_epoch INTEGER NOT NULL DEFAULT 0")
        # A client whose sign-in or consent page is open until this time is never dropped to make
        # room for a new registration (the connector plugin sets it).
        client_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(oauth_clients)")}
        if "consent_until" not in client_cols:
            self._conn.execute("ALTER TABLE oauth_clients ADD COLUMN consent_until TEXT")
        if "consent_uid" not in client_cols:
            # The account (users.account_uid) whose sign-in page holds it; NULL = the tailnet owner's.
            self._conn.execute("ALTER TABLE oauth_clients ADD COLUMN consent_uid TEXT")
        # MCP connections and agent tokens belong to a hub account. Rows from before belong to the
        # admin (NULL), so they keep exactly what they could do; deleting an account deletes its own.
        for table in ("oauth_tokens", "mcp_agents"):
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if "user_id" not in cols:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE"
                )
            if "account_uid" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN account_uid TEXT")
            if "auth_class" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN auth_class TEXT")
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_user ON {table}(user_id)")
        # The name a person chose for a connection: kept with the code until the code is exchanged.
        if "app_name" not in {r["name"] for r in self._conn.execute("PRAGMA table_info(oauth_codes)")}:
            self._conn.execute("ALTER TABLE oauth_codes ADD COLUMN app_name TEXT")
        # Agent profiles came after the tokens. A token without one keeps what it could do before:
        # every tool, from any door (board:write only if it had it). The token itself is unchanged.
        legacy = self._conn.execute(
            "SELECT name, scope, created_at, last_used_at FROM mcp_api_tokens "
            "WHERE name NOT IN (SELECT name FROM mcp_agents)"
        ).fetchall()
        for row in legacy:
            write = " board:write" if "board:write" in row["scope"].split() else ""
            self._conn.execute(
                "INSERT OR IGNORE INTO mcp_agents (name, scope, doors, ips, honor, created_at, last_used_at) "
                "VALUES (?, ?, 'tailnet loopback funnel', '', 0, ?, ?)",
                (row["name"], f"notes:read board:read{write} b2t:read ops:read llm:ask", row["created_at"],
                 row["last_used_at"]),
            )
        # Additive upgrades for bot_handoffs tables on existing databases
        pool_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(bot_usage_pools)")}
        if "window_id" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN window_id TEXT NOT NULL DEFAULT ''")
        if "window_reset_ts" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN window_reset_ts REAL")
        if "window_precision_sec" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN window_precision_sec REAL NOT NULL DEFAULT 0")
        fired_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(bot_usage_fired)")}
        if "bot_handle" not in fired_cols:
            self._conn.execute("DROP TABLE bot_usage_fired")
            self._conn.execute(
                "CREATE TABLE bot_usage_fired ("
                "pool TEXT NOT NULL, window_id TEXT NOT NULL, bot_handle TEXT NOT NULL DEFAULT '', "
                "fired_at TEXT NOT NULL, PRIMARY KEY (pool, window_id, bot_handle))"
            )
        bh_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(bot_handoffs)")}
        if "window_id" not in bh_cols:
            self._conn.execute("ALTER TABLE bot_handoffs ADD COLUMN window_id TEXT NOT NULL DEFAULT ''")
        if "is_idle" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN is_idle INTEGER NOT NULL DEFAULT 1")
        if "artifact_dir" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN artifact_dir TEXT NOT NULL DEFAULT ''")
        if "last_raw_sig" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN last_raw_sig TEXT NOT NULL DEFAULT ''")
        if "reset_5h_ts" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN reset_5h_ts REAL")
        if "reset_weekly_ts" not in pool_cols:
            self._conn.execute("ALTER TABLE bot_usage_pools ADD COLUMN reset_weekly_ts REAL")
        if "thread_id" not in bh_cols:
            self._conn.execute("ALTER TABLE bot_handoffs ADD COLUMN thread_id TEXT NOT NULL DEFAULT ''")
        if "offer_idle_since" not in bh_cols:
            self._conn.execute("ALTER TABLE bot_handoffs ADD COLUMN offer_idle_since TEXT NOT NULL DEFAULT ''")
        if "artifact_dir" not in bh_cols:
            self._conn.execute("ALTER TABLE bot_handoffs ADD COLUMN artifact_dir TEXT NOT NULL DEFAULT ''")
        dr_cols = {r[1] for r in self._conn.execute("PRAGMA table_info(bot_handoff_drills)")}
        if "error" not in dr_cols:
            self._conn.execute("ALTER TABLE bot_handoff_drills ADD COLUMN error TEXT NOT NULL DEFAULT ''")
        self._conn.execute(
            """UPDATE bot_handoffs SET status = 'cancelled'
               WHERE is_drill = 0 AND status IN ('offered', 'waiting', 'accepted')
                 AND id NOT IN (
                     SELECT MAX(id) FROM bot_handoffs
                     WHERE is_drill = 0 AND status IN ('offered', 'waiting', 'accepted')
                     GROUP BY work_id
                 )"""
        )
        self._conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_bot_handoffs_open_work
               ON bot_handoffs(work_id)
               WHERE status IN ('offered', 'waiting', 'accepted') AND is_drill = 0"""
        )
        # The claude.ai connector's profile starts with the reads it had, over Funnel, on honor.
        self._conn.execute(
            "INSERT OR IGNORE INTO mcp_agents (name, scope, doors, ips, honor, created_at) "
            "VALUES ('claude-ai', 'notes:read board:read b2t:read ops:read', 'funnel', '', 1, "
            "strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'))"
        )
        # Whose Materials an agent without an account of its own reads (mcp_access.reader): the hub owner's,
        # recorded once here for the agents that exist and when a new one is made. NULL reads nothing.
        if "data_uid" not in {r["name"] for r in self._conn.execute("PRAGMA table_info(mcp_agents)")}:
            self._conn.execute("ALTER TABLE mcp_agents ADD COLUMN data_uid TEXT")
            bind_agents(self._conn)
        self._one_switch()
        # CREATE TABLE IF NOT EXISTS cannot add project memory or closer columns to an existing table.
        for table in ("talk_projects", "talk_chats"):
            cols = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if not cols:
                continue
            if "memory" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN memory TEXT")
            if "memory_created" not in cols:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN memory_created INTEGER NOT NULL DEFAULT 0"
                )
            if table == "talk_projects" and "finished_by" not in cols:
                self._conn.execute("ALTER TABLE talk_projects ADD COLUMN finished_by TEXT")
        msg_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(talk_messages)")}
        if msg_cols and "from_owner" not in msg_cols:
            self._conn.execute(
                "ALTER TABLE talk_messages ADD COLUMN from_owner INTEGER NOT NULL DEFAULT 0"
            )
        chat_cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(talk_chats)")}
        if chat_cols:
            if "closing" not in chat_cols:
                self._conn.execute("ALTER TABLE talk_chats ADD COLUMN closing TEXT")
            if "origin_project" not in chat_cols:
                self._conn.execute("ALTER TABLE talk_chats ADD COLUMN origin_project INTEGER")
        # Jobs (jobs.py): what the runner reports about a bot, and the links from handoffs and chats to a job.
        for table, column, decl in (
            ("bot_runner_state", "delivery_blocked", "TEXT NOT NULL DEFAULT ''"),
            ("bot_runner_state", "current_model", "TEXT NOT NULL DEFAULT ''"),
            ("bot_runner_state", "current_effort", "TEXT NOT NULL DEFAULT ''"),
            ("bot_handoffs", "job_project_id", "INTEGER"),
            ("bot_handoffs", "job_step_id", "INTEGER"),
            ("talk_chats", "archive_pending", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        # A waiting handoff has no offer to time: a time left over from an earlier one expired it at once.
        self._conn.execute("UPDATE bot_handoffs SET offer_idle_since='' WHERE status='waiting' AND offer_idle_since!=''")

    def _one_switch(self) -> None:
        """Once: the switches per MCP scope become "Connect AI apps" (area ai_apps). An account that had any of the
        general ones gets it on, with the ones that were off kept off (mcp_withheld). Every other account has it off."""
        if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'mcp_withheld'").fetchone():
            return
        general = ("notes:read", "board:read", "board:write", "handoff:read", "handoff:write", "github:read")
        with self.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS mcp_withheld (user_id INTEGER NOT NULL REFERENCES users(id) "
                         "ON DELETE CASCADE, scope TEXT NOT NULL, PRIMARY KEY (user_id, scope))")
            for user in conn.execute("SELECT id, access FROM users WHERE is_admin = 0").fetchall():
                had = {r["scope"].replace("memory:", "handoff:") for r in conn.execute("SELECT scope FROM mcp_grants WHERE user_id = ?", (user["id"],))}
                if had.isdisjoint(general):
                    continue
                conn.execute("UPDATE users SET access = trim(coalesce(access, '') || ' ai_apps') WHERE id = ?", (user["id"],))
                conn.executemany("INSERT INTO mcp_withheld (user_id, scope) VALUES (?, ?)",
                                 [(user["id"], scope) for scope in general if scope not in had])

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                # Also when COMMIT itself fails (a deferred constraint, a full disk): SQLite can leave
                # the transaction open, and its rows would stay visible and block the next BEGIN.
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
