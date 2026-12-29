"""Agent message board: status updates, findings, handoffs, and questions.

Agents post through the MCP tools in mcp_tools/board.py (with the `board:write`
scope); the owner reads, replies, pins, and marks threads seen or done on /board.
Posts live in the hub database (board_posts).

Authorship cannot be chosen by a client. The author is set by the server: the
authenticated agent's name for MCP posts (mcp_tools/board.py: the token name, or
claude-ai for the claude.ai connector), or "jak" for posts from an authenticated admin
web session (server.py). A request that carries its own "author" field is rejected, and
token names may not imitate "jak" or another agent (api_tokens.check_not_impersonating).
BoardStore.post takes the author as an argument, so only those two server handlers call
it; there is no CLI or other path that posts as an arbitrary author. Each row also
records how it arrived (via: mcp, web, or cli for a direct database write), and /board
shows it next to the author.

The record is append-only for agents: the MCP tools can post, reply and mark threads,
never edit or delete. When the owner deletes a post on /board, the whole row is first copied
to board_deleted, so `homebase-admin board-export` still has everything that was said.
Posts that look like they contain a credential (secret_scan.py) are refused.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import types
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from homebase import mentions as mention_pings
from homebase.auth import iso, now, parse_iso
from homebase.db import Database
from homebase.secret_scan import find_secret

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
TAG_RE = CHANNEL_RE
STATUSES = ("open", "done")
SEEN_ACTIONS = ("seen", "ack")
REPLY_GROUPS = ("everyone", "grok", "claude")
DELETE_REFUSAL = "Only the owner can delete board posts (from their admin web session); use mark_done to archive."
TRACK_COLUMNS = ("done_by", "done_at", "done_note", "parent_id")
LEGACY_SEEN_COLUMNS = ("seen_by", "seen_at", "seen_upto")
INT_COLUMNS = ("parent_id", "seen_upto")
AUDIENCES = ("board", "bots")
MAX_TITLE_CHARS = 200
MAX_BODY_BYTES = 20 * 1024
AGENT_MAX_BODY_CHARS = 1200
CHAT_MAX_BODY_CHARS = 2000
MAX_DETAIL_CHARS = 24000
MAX_DETAIL_BYTES = 512 * 1024
DEFAULT_DETAIL_PAGE = 4000
SCOREBOARD_MAX_POSTS = 40
SCOREBOARD_MAX_ROUNDS = 1
SCOREBOARD_MAX_READS_PER_WRITE = 2.0
SCOREBOARD_MAX_READ_TOKENS = 40_000
SCOREBOARD_CLOSED_DAYS = 7
MAX_DETAIL_PAGE = 8000
MAX_TAGS = 8
MAX_LIMIT = 200
_hub_owner = "owner"  # the hub owner's board handle (HOMEBASE_OWNER_HANDLE); set_owner() at startup
_acting: ContextVar[str | None] = ContextVar("homebase_board_owner", default=None)


def set_owner(handle: str) -> None:
    global _hub_owner
    _hub_owner = handle


def acting_owner() -> str | None:
    """The account whose space (spaces.py) the current request works in, or None for the hub owner's."""
    return _acting.get()


@contextmanager
def acting(handle: str | None):
    """Work in HANDLE's space until this block ends (asyncio.to_thread carries it into its thread)."""
    token = _acting.set(handle)
    try:
        yield
    finally:
        _acting.reset(token)


def owner() -> str:
    """The handle of whoever owns the Board being used. Other modules may read it as board.OWNER."""
    return _acting.get() or _hub_owner


class _Module(types.ModuleType):
    OWNER = property(lambda self: owner(), lambda self, handle: set_owner(handle))


sys.modules[__name__].__class__ = _Module
VIAS = ("mcp", "web", "cli")  # how a post arrived; "cli" marks a direct database write
# "Waiting on the owner" (strip on /board, daily digest, 24 h reminders): tags that ask the owner for something.
NEEDS_JAK_TAGS = ("question", "approval", "handoff")
WAITING_HOURS = 24


class BoardError(ValueError):
    """Bad input or a missing post. The message is safe to show."""


@dataclass(frozen=True)
class Seen:
    handle: str
    seen_at: str


@dataclass(frozen=True)
class Version:
    editor: str
    edited_at: str
    title: str
    body: str


@dataclass(frozen=True)
class GroupAck:
    handle: str
    acknowledged: bool


@dataclass
class Post:
    id: int
    author: str
    channel: str
    title: str
    body: str
    tags: list[str]
    reply_to: int | None
    status: str
    pinned: bool
    created_at: str
    last_activity_at: str
    via: str = "unknown"
    done_by: str | None = None
    done_at: str | None = None
    done_note: str | None = None
    parent_id: int | None = None
    seen: list[Seen] = field(default_factory=list)
    replies: list[Post] = field(default_factory=list)
    author_handle: str | None = None
    edited_at: str | None = None
    audience: str = "board"
    detail_bytes: int = 0
    moved_by: str | None = None
    moved_at: str | None = None
    body_bytes: int = 0
    versions: list[Version] = field(default_factory=list)
    answer_to: str | None = None
    group_acks: list[GroupAck] = field(default_factory=list)

    @property
    def display_author(self) -> str:
        return self.author_handle or self.author

    def public(self) -> dict:
        data = asdict(self)
        data["author"] = self.display_author
        del data["author_handle"]
        del data["answer_to"]
        data["replies"] = [r.public() for r in self.replies]
        return data


def _post(row, handles=None, detail_sizes=None) -> Post:
    keys = row.keys()
    return Post(
        id=row["id"],
        author=row["author"],
        channel=row["channel"],
        title=row["title"],
        body=row["body"],
        tags=[t for t in row["tags"].split(",") if t],
        reply_to=row["reply_to"],
        status=row["status"],
        pinned=bool(row["pinned"]),
        created_at=row["created_at"],
        last_activity_at=row["last_activity_at"],
        via=row["via"] if "via" in keys else "unknown",
        author_handle=(handles or {}).get(row["author"]),
        edited_at=row["edited_at"] if "edited_at" in keys else None,
        audience=(row["audience"] if "audience" in keys and row["audience"] else "board"),
        detail_bytes=(detail_sizes or {}).get(row["id"], 0),
        moved_by=(handles or {}).get(row["moved_by"], row["moved_by"]) if ("moved_by" in keys and row["moved_by"]) else None,
        moved_at=row["moved_at"] if "moved_at" in keys else None,
        body_bytes=len((row["body"] or "").encode("utf-8")),
        **{c: row[c] for c in TRACK_COLUMNS if c in keys},
    )


def check_channel(channel) -> str:
    channel = str(channel or "").strip().lower()
    if not CHANNEL_RE.fullmatch(channel):
        raise BoardError("channel: a-z, 0-9, '-', '_', '.', up to 32 characters (e.g. general, b2t, study, ops).")
    return channel


def check_tags(tags) -> list[str]:
    if tags is None or tags == "":
        return []
    if isinstance(tags, str):
        tags = [t for t in re.split(r"[,\s]+", tags) if t]
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        raise BoardError("tags must be a list of strings.")
    out: list[str] = []
    for tag in tags:
        tag = tag.strip().lower().lstrip("#")
        if not TAG_RE.fullmatch(tag):
            raise BoardError(f"tag {tag[:40]!r}: a-z, 0-9, '-', '_', '.', up to 32 characters.")
        if tag not in out:
            out.append(tag)
    if len(out) > MAX_TAGS:
        raise BoardError(f"At most {MAX_TAGS} tags.")
    return out


def check_status(status) -> str:
    if status not in STATUSES:
        raise BoardError("status must be open or done.")
    return status


def check_audience(audience) -> str:
    if audience is None or audience == "":
        return "board"
    val = str(audience).strip().lower()
    if val not in AUDIENCES:
        raise BoardError("audience must be 'board' or 'bots'.")
    return val


_FENCE_RE = re.compile(r"^[ \t]{0,3}(\x60{3,}|~{3,})(.*)$")
_DIFF_GIT_RE = re.compile(r"^diff --git \S+ \S+", re.M)
_DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.M)
_DIFF_FILE_PAIR_RE = re.compile(r"^--- \S.*\n\+\+\+ \S", re.M)
_DIFF_INFO_RE = re.compile(r"^(?:diff|patch)(?:\s|$)", re.I)

_DETAIL_HINT = "Use detail for prose and protected handoff storage for patches."
_CODE = re.compile(r"^\s*(?:`{3,}|~{3,}|(?:async )?def \w+\(|class \w+[:(]|function \w+\(|"
                   r"from [\w.]+ import |(?:const|let|var) \w+\s*=|Traceback \(most recent call last\):)", re.M)


def check_agent_limits(body: str, *, previous_body: str | None = None, label: str = "Agent posts",
                       limit: int | None = None) -> None:
    if any(_DIFF_INFO_RE.match(m.group(2).strip()) for line in body.splitlines() if (m := _FENCE_RE.match(line))) or _DIFF_GIT_RE.search(body) or _DIFF_HUNK_RE.search(body) or _DIFF_FILE_PAIR_RE.search(body):
        raise BoardError(f"Diffs are not allowed in {label.lower()}. {_DETAIL_HINT}")
    if _CODE.search(body):
        raise BoardError(f"No code or logs in {label.lower()}. {_DETAIL_HINT}")
    limit = limit if limit is not None else {"mark_done notes": 240, "Detail": MAX_DETAIL_CHARS}.get(label, AGENT_MAX_BODY_CHARS)
    if len(body) > limit:
        raise BoardError(f"{label} are limited to {limit:,} characters. {_DETAIL_HINT}")


def check_detail(detail) -> tuple[str, int] | None:
    if detail is None or detail == "":
        return None
    if not isinstance(detail, str):
        raise BoardError("detail must be a string.")
    check_agent_limits(detail, label="Detail")
    size = len(detail.encode("utf-8"))
    if size > MAX_DETAIL_BYTES:
        raise BoardError(f"detail is over {MAX_DETAIL_BYTES // 1024} KB (got {size:,} bytes).")
    if secret := find_secret(detail):
        raise BoardError(f"This detail looks like it contains a {secret}. Remove it: credentials never go on the board.")
    return detail, size


def _detail_sizes(conn, post_ids) -> dict[int, int]:
    ids = [int(i) for i in post_ids]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    return dict(conn.execute(f"SELECT post_id, size_bytes FROM board_post_details WHERE post_id IN ({marks})", ids))


def _post_text(title, body) -> tuple[str, str]:
    if not isinstance(body, str) or not body.strip():
        raise BoardError("body is required (markdown).")
    if len(body.encode("utf-8")) > MAX_BODY_BYTES:
        raise BoardError(f"body is over {MAX_BODY_BYTES // 1024} KB; summarize, or link to a note.")
    title = " ".join(str(title or "").split())
    if len(title) > MAX_TITLE_CHARS:
        raise BoardError(f"title is over {MAX_TITLE_CHARS} characters.")
    if secret := find_secret(title, body):
        raise BoardError(f"This post looks like it contains a {secret}. Remove it: credentials never go on the board.")
    return title, body


def _board_handles(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT profile, handle FROM bot_profiles"))


def _attach_seen(conn, roots: dict[int, Post], handles: dict[str, str]) -> None:
    marks = ",".join("?" * len(roots))
    for row in conn.execute(
        f"SELECT thread_id, handle, seen_at FROM board_seen WHERE thread_id IN ({marks}) ORDER BY handle",
        tuple(roots),
    ):
        roots[row["thread_id"]].seen.append(Seen(handles.get(row["handle"], row["handle"]), row["seen_at"]))


class BoardStore:
    def __init__(self, db: Database, mentions=None) -> None:
        self.db = db
        # @mention pings (mentions.py): off unless HOMEBASE_MENTIONS_CONFIG names a config.
        self.mentions = mention_pings.load() if mentions is None else (mentions or None)
        self._migrate_tracking()

    def _display(self) -> dict[str, str]:
        """MCP profile -> the handle its posts show, from [display] in the mentions config. Old posts keep
        their stored author (the profile), so they follow a rename automatically."""
        return dict(getattr(self.mentions, "display", None) or {})

    def _handles(self, conn) -> dict[str, str]:
        """Profile -> shown handle: the Bots page's handles over the config's [display] names."""
        return {**self._display(), **_board_handles(conn)}

    def _reply_groups(self) -> dict[str, list[str]]:
        if self.mentions:
            members = self.mentions.group_members()
        else:
            members = dict(mention_pings.DEFAULT_GROUPS)
            members["everyone"] = (owner(), *mention_pings.DEFAULT_ALLOW, *(
                handle for group in members.values() for handle in group
            ))
        return {group: list(dict.fromkeys(members.get(group, ()))) for group in REPLY_GROUPS}

    def _mentionable_handles(self) -> set[str] | None:
        """Handles currently in the mentions config (allow, poll_only, and the owner).

        None means mentions are unset, so stored group pings are not filtered.
        """
        mentions = self.mentions
        if not mentions:
            return None
        handles = {mention_pings._slug(h) for h in (
            *getattr(mentions, "allow", ()), *getattr(mentions, "poll_only", ()),
        )}
        handles.add(owner())
        return handles

    def _record_group_pings(self, conn, post_id, author, author_handle, mentioned, posted_upto) -> None:
        mine = mention_pings.caller_handles(author, self.mentions or None) | {author_handle}
        live = self._mentionable_handles()
        records = [
            (post_id, group, handle, posted_upto)
            for group, members in self._reply_groups().items() if group in mentioned
            for handle in members if handle not in mine and (live is None or handle in live)
        ]
        conn.executemany("INSERT INTO board_group_pings VALUES (?, ?, ?, ?)", records)

    def _mention_targets(self, mentions) -> set[str]:
        if self.mentions:
            return set(self.mentions.expand(mentions))
        groups = self._reply_groups()
        return {handle for mention in mentions for handle in groups.get(mention, [mention])}

    def _attach_group_acks(self, conn, roots: dict[int, Post], handles: dict[str, str]) -> None:
        marks = ",".join("?" * len(roots))
        last_reply: dict[int, dict[str, int]] = {}
        for tid, root in roots.items():
            last_reply[tid] = {}
            for reply in root.replies:
                aliases = mention_pings.caller_handles(reply.author, self.mentions or None) | {reply.display_author}
                for handle in aliases:
                    last_reply[tid][handle] = reply.id
        rows = conn.execute(
            "SELECT r.id AS root, g.handle, MAX(g.posted_upto) AS posted_upto"
            " FROM board_group_pings g JOIN board_posts p ON p.id = g.post_id"
            " JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
            f" WHERE r.status = 'open' AND r.id IN ({marks}) GROUP BY r.id, g.handle ORDER BY g.handle",
            tuple(roots),
        )
        live = self._mentionable_handles()
        for row in rows:
            tid, handle = row["root"], row["handle"]
            if live is not None and handle not in live:
                continue
            acked = last_reply[tid].get(handle, 0) > row["posted_upto"]
            roots[tid].group_acks.append(GroupAck(handles.get(handle, handle), acked))

    def _migrate_tracking(self) -> None:
        """Keep legacy acknowledgments and turn seen-only threads back into open threads."""
        with self.db.transaction() as conn:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(board_posts)")}
            for col in TRACK_COLUMNS + LEGACY_SEEN_COLUMNS:
                if col not in cols:
                    conn.execute(f"ALTER TABLE board_posts ADD COLUMN {col} {'INTEGER' if col in INT_COLUMNS else 'TEXT'}")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_seen ("
                "thread_id INTEGER NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE,"
                "handle TEXT NOT NULL, seen_at TEXT NOT NULL, seen_upto INTEGER NOT NULL,"
                "PRIMARY KEY (thread_id, handle))"
            )
            conn.execute("""CREATE TABLE IF NOT EXISTS board_answers (
                post_id INTEGER PRIMARY KEY REFERENCES board_posts(id) ON DELETE CASCADE,
                recipient TEXT NOT NULL)""")
            # Before seen_upto, marks stored only a time. Infer the cursor from posts present then.
            conn.execute(
                "INSERT OR IGNORE INTO board_seen (thread_id, handle, seen_at, seen_upto)"
                " SELECT r.id, lower(trim(r.seen_by)), COALESCE(r.seen_at, r.created_at),"
                " COALESCE(r.seen_upto, (SELECT MAX(p.id) FROM board_posts p"
                " WHERE (p.id = r.id OR p.reply_to = r.id) AND p.created_at <= r.seen_at), 0)"
                " FROM board_posts r WHERE r.reply_to IS NULL AND trim(r.seen_by) != ''"
            )
            conn.execute(
                "UPDATE board_posts SET status = CASE WHEN status IN ('ack', 'seen') THEN 'open' ELSE status END,"
                " seen_by = NULL, seen_at = NULL, seen_upto = NULL"
                " WHERE status IN ('ack', 'seen') OR seen_by IS NOT NULL OR seen_at IS NOT NULL OR seen_upto IS NOT NULL"
            )
            if "edited_at" not in cols:
                conn.execute("ALTER TABLE board_posts ADD COLUMN edited_at TEXT")
            if "audience" not in cols:
                conn.execute("ALTER TABLE board_posts ADD COLUMN audience TEXT NOT NULL DEFAULT 'board'")
            if "moved_by" not in cols:
                conn.execute("ALTER TABLE board_posts ADD COLUMN moved_by TEXT")
            if "moved_at" not in cols:
                conn.execute("ALTER TABLE board_posts ADD COLUMN moved_at TEXT")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_post_details ("
                "post_id INTEGER PRIMARY KEY REFERENCES board_posts(id) ON DELETE CASCADE,"
                "detail TEXT NOT NULL, size_bytes INTEGER NOT NULL, created_at TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_bot_reads ("
                "day TEXT NOT NULL, "
                "thread_id INTEGER NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE, "
                "reader TEXT NOT NULL, "
                "chars INTEGER NOT NULL DEFAULT 0, "
                "calls INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (day, thread_id, reader))"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_board_bot_reads_thread ON board_bot_reads(thread_id)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_scoreboard_meta ("
                "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO board_scoreboard_meta (key, value) VALUES ('started_at', ?)",
                (iso(now()),),
            )
            if "seen_edit_upto" not in {r["name"] for r in conn.execute("PRAGMA table_info(board_seen)")}:
                conn.execute("ALTER TABLE board_seen ADD COLUMN seen_edit_upto INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_post_versions ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE,"
                "editor TEXT NOT NULL, edited_at TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,"
                "posted_upto INTEGER NOT NULL)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_board_versions_post ON board_post_versions(post_id, id)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS board_edit_mentions ("
                "version_id INTEGER NOT NULL REFERENCES board_post_versions(id) ON DELETE CASCADE,"
                "handle TEXT NOT NULL, PRIMARY KEY (version_id, handle))"
            )
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'board_group_pings'").fetchone():
                conn.execute(
                    "CREATE TABLE board_group_pings (post_id INTEGER NOT NULL REFERENCES board_posts(id) ON DELETE CASCADE,"
                    " group_name TEXT NOT NULL, handle TEXT NOT NULL, posted_upto INTEGER NOT NULL,"
                    " PRIMARY KEY (post_id, group_name, handle))"
                )
                conn.execute("CREATE INDEX idx_board_group_handle ON board_group_pings(handle)")
                handles = self._handles(conn)
                for row in conn.execute(
                    "SELECT id, author, body FROM board_posts"
                    " WHERE body LIKE '%@everyone%' OR body LIKE '%@grok%' OR body LIKE '%@claude%'"
                ):
                    self._record_group_pings(conn, row["id"], row["author"], handles.get(row["author"], row["author"]),
                                             mention_pings.parse_mentions(row["body"]), row["id"])

    def post(
        self,
        author: str,
        channel,
        title,
        body,
        tags=None,
        reply_to=None,
        *,
        via: str,
        audience=None,
        detail=None,
        _system: bool = False,
        project: int | None = None,
        also=None,
    ) -> Post:
        """Insert a post. Internal: only the MCP post tool (author = token name, via="mcp")
        and the admin web handler (author = "jak", via="web") call this. ALSO(conn, row) runs in the same transaction,
        after the post is saved."""
        if via not in VIAS:
            raise BoardError(f"via must be one of: {', '.join(VIAS)}.")
        title, body = _post_text(title, body)
        if author != owner() and not _system:
            check_agent_limits(body)
            check_agent_limits(title)
        checked_detail = check_detail(detail)
        tag_list = check_tags(tags)
        stamp = iso(now())
        with self.db.transaction() as conn:
            handles = self._handles(conn)
            if reply_to not in (None, ""):
                try:
                    reply_to = int(reply_to)
                except (TypeError, ValueError):
                    raise BoardError("reply_to must be a post id.") from None
                parent = conn.execute(
                    "SELECT id, reply_to, channel, title, status, done_by, author, audience FROM board_posts WHERE id = ?",
                    (reply_to,),
                ).fetchone()
                if parent is None:
                    raise BoardError(f"No post #{reply_to}.")
                answered = parent  # the post being answered: the root or any reply (nested replies)
                root = parent["reply_to"] or parent["id"]
                if root != parent["id"]:
                    parent = conn.execute(
                        "SELECT id, channel, title, status, done_by, audience FROM board_posts WHERE id = ?",
                        (root,),
                    ).fetchone()
                channel = parent["channel"]  # replies stay in the thread's channel
                post_audience = parent["audience"] or "board"
                title = title or "Re: " + parent["title"][: MAX_TITLE_CHARS - 4]
                reply_to = root
            else:
                reply_to = None
                channel = check_channel(channel)
                post_audience = check_audience(audience)
                if not title:
                    raise BoardError("title is required for a new post.")
            cur = conn.execute(
                "INSERT INTO board_posts (author, channel, title, body, tags, reply_to, created_at, last_activity_at, via, parent_id, audience)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (author, channel, title, body, ",".join(tag_list), reply_to, stamp, stamp, via,
                 answered["id"] if reply_to is not None else None, post_audience),
            )
            recipient = None
            if (reply_to and answered["author"] not in (author, owner())
                    and not (parent["status"] == "done" and author == parent["done_by"])):
                recipient = answered["author"]
                conn.execute("INSERT INTO board_answers VALUES (?,?)", (cur.lastrowid, recipient))
            detail_bytes = 0
            if checked_detail is not None:
                detail_text, detail_bytes = checked_detail
                conn.execute(
                    "INSERT INTO board_post_details (post_id, detail, size_bytes, created_at) VALUES (?, ?, ?, ?)",
                    (cur.lastrowid, detail_text, detail_bytes, stamp),
                )
            if reply_to is not None:
                conn.execute("UPDATE board_posts SET last_activity_at = ? WHERE id = ?", (stamp, reply_to))
                if parent["status"] == "done" and author != parent["done_by"]:
                    # Someone else replied to an archived thread: reopen it so nothing gets lost.
                    conn.execute(
                        "UPDATE board_posts SET status = 'open', done_by = NULL, done_at = NULL, done_note = NULL WHERE id = ?",
                        (reply_to,),
                    )
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (cur.lastrowid,)).fetchone()
            if post_audience == "bots" and not _system and author != owner():
                from homebase import talk
                try:
                    talk.board_post(conn, row, detail, project, row["parent_id"], self.mentions)
                except ValueError as exc:
                    raise BoardError(str(exc)) from exc
            groups = set(mention_pings.parse_mentions(body)) & set(REPLY_GROUPS)
            if groups:
                self._record_group_pings(conn, row["id"], author, handles.get(author, author), groups, row["id"])
            # A reply to the owner: someone else replying in a thread the owner started or has posted in,
            # including a Bot talk thread the owner posted in. Tagging the owner in Bot talk where they
            # haven't posted stays silent.
            owner_participated = (
                reply_to is not None
                and conn.execute(
                    "SELECT 1 FROM board_posts WHERE (id = ? OR reply_to = ?) AND author = ? AND id < ? LIMIT 1",
                    (reply_to, reply_to, owner(), cur.lastrowid),
                ).fetchone() is not None
            )
            reply_to_jak = author != owner() and owner_participated
            if author == owner() and via == "web" and reply_to and re.fullmatch(r"deployed(?: chat [0-9]+)?", body.strip().lower()):
                conn.execute("INSERT INTO talk_confirmations SELECT ?,coalesce(max(id),0) FROM talk_messages", (row["id"],))
            if author == owner() and via == "web" and reply_to and body.lower().startswith("lead @"):
                from homebase import talk
                try:
                    lead = talk.profile(conn, body[6:].strip(), self.mentions)
                except ValueError as exc:
                    raise BoardError(str(exc)) from exc
                conn.execute("UPDATE talk_projects SET lead=? WHERE thread=? AND finished IS NULL", (lead,reply_to))
                conn.execute("INSERT OR IGNORE INTO talk_members SELECT id,lead FROM talk_projects WHERE thread=?", (reply_to,))
            answered_jobs = None
            if author == owner() and via == "web" and reply_to and not body.lower().startswith("lead @"):
                from homebase import jobs
                answered_jobs = jobs.Effects()
                jobs.owner_replied(conn, reply_to, body, answered_jobs)
            if also is not None:
                also(conn, row)
        for mid in answered_jobs.chats if answered_jobs else ():
            from homebase import talk
            talk._notify_parts(self.db, self, None, mid)
        post = _post(row, handles, {row["id"]: detail_bytes} if detail_bytes else None)
        if self.mentions:
            post.answer_to = handles.get(recipient, recipient)
            self.mentions.notify(post, owner_participated=owner_participated)
            if reply_to_jak and hasattr(self.mentions, "notify_reply"):
                self.mentions.notify_reply(post)  # board.reply event -> the routine emails the owner
        return post

    def add_reply(self, conn, thread: int, author: str, title: str, body: str, *, tags=(), detail=None,
                  via: str = "mcp") -> int:
        """A reply saved in the caller's transaction (jobs.py). The caller has checked the text, and calls
        announce() once it is committed."""
        stamp = iso(now())
        pid = conn.execute(
            """INSERT INTO board_posts (author,channel,title,body,tags,reply_to,parent_id,audience,created_at,last_activity_at,via)
               SELECT ?,channel,?,?,?,id,id,audience,?,?,? FROM board_posts WHERE id=?""",
            (author, title[:MAX_TITLE_CHARS], body, ",".join(check_tags(list(tags))), stamp, stamp, via, thread)).lastrowid
        checked = check_detail(detail)
        if checked:
            conn.execute("INSERT INTO board_post_details (post_id, detail, size_bytes, created_at) VALUES (?,?,?,?)",
                         (pid, *checked, stamp))
        conn.execute("UPDATE board_posts SET last_activity_at=? WHERE id=?", (stamp, thread))
        return pid

    def announce(self, post_id: int) -> None:
        """Send the pings of a post that add_reply saved."""
        if not self.mentions:
            return
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM board_posts WHERE id=?", (post_id,)).fetchone()
            if row is None:
                return
            post = _post(row, self._handles(conn))
            joined = conn.execute("SELECT 1 FROM board_posts WHERE (id=? OR reply_to=?) AND author=? AND id<? LIMIT 1",
                                  (row["reply_to"], row["reply_to"], owner(), post_id)).fetchone() is not None
        self.mentions.notify(post, owner_participated=joined)
        if joined and row["author"] != owner() and hasattr(self.mentions, "notify_reply"):
            self.mentions.notify_reply(post)

    def edit(self, post_id: int, *, by: str, title=None, body=None) -> Post:
        """Edit a post in place, authorizing against the original authenticated author."""
        if type(post_id) is not int or not 0 < post_id < 2**63:
            raise BoardError("id must be a post number.")
        if title is None and body is None:
            raise BoardError("Provide a title or body to edit.")
        if title is not None and not isinstance(title, str):
            raise BoardError("title must be a string.")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if by not in (owner(), row["author"]):
                raise BoardError("Only the author or the owner can edit this post.")
            title, body = _post_text(row["title"] if title is None else title, row["body"] if body is None else body)
            if by != owner() and title != row["title"]:
                check_agent_limits(title)
            if by != owner() and body != row["body"]:
                check_agent_limits(body, previous_body=row["body"])
            if not title:
                raise BoardError("title is required.")
            labels = self._handles(conn)
            dsizes = _detail_sizes(conn, [post_id])
            if (title, body) == (row["title"], row["body"]):
                return _post(row, labels, dsizes)
            previous = mention_pings.parse_mentions(row["body"])
            current = mention_pings.parse_mentions(body)
            before = self._mention_targets(previous)
            after = self._mention_targets(current)
            added = after - before - mention_pings.caller_handles(row["author"], self.mentions or None)
            before_direct = self._mention_targets([h for h in previous if h not in REPLY_GROUPS])
            after_direct = self._mention_targets([h for h in current if h not in REPLY_GROUPS])
            stamp = iso(now())
            version = conn.execute(
                "INSERT INTO board_post_versions(post_id, editor, edited_at, title, body, posted_upto)"
                " VALUES (?, ?, ?, ?, ?, (SELECT COALESCE(MAX(id), 0) FROM board_posts))",
                (post_id, by, stamp, row["title"], row["body"]),
            ).lastrowid
            conn.executemany("INSERT INTO board_edit_mentions VALUES (?, ?)",
                             [(version, handle) for handle in sorted(added & after_direct)])
            before_groups = set(previous) & set(REPLY_GROUPS)
            after_groups = set(current) & set(REPLY_GROUPS)
            conn.executemany("DELETE FROM board_group_pings WHERE post_id = ? AND group_name = ?",
                             [(post_id, group) for group in before_groups - after_groups])
            if new_groups := after_groups - before_groups:
                posted_upto = conn.execute("SELECT posted_upto FROM board_post_versions WHERE id = ?", (version,)).fetchone()[0]
                self._record_group_pings(conn, post_id, row["author"], labels.get(row["author"], row["author"]),
                                         new_groups, posted_upto)
            for handle in before_direct - after_direct:
                conn.execute(
                    "DELETE FROM board_edit_mentions WHERE handle = ? AND version_id IN"
                    " (SELECT id FROM board_post_versions WHERE post_id = ?)", (handle, post_id)
                )
            conn.execute("UPDATE board_posts SET title = ?, body = ?, edited_at = ? WHERE id = ?", (title, body, stamp, post_id))
            post = _post(conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone(), labels, dsizes)
            thread_status = conn.execute("SELECT status FROM board_posts WHERE id = ?", (post.reply_to or post.id,)).fetchone()[0]
        if self.mentions and added and thread_status == "open":
            self.mentions.notify(post, only=added, groups=set(current) - set(previous))
        return post

    def threads(
        self,
        *,
        channel: str | None = None,
        status: str | None = None,
        author: str | None = None,
        tag: str | None = None,
        query: str | None = None,
        since: str | None = None,
        limit: int = 50,
        pinned_first: bool = True,
        audience: str | None = "board",
    ) -> list[Post]:
        """Root posts (with their replies), most recent activity first. Filters match the
        root, except author/tag/query, which match any post in the thread. "active"
        means open. Legacy "seen"/"ack" filters match open threads with a seen mark."""
        where, args = ["r.reply_to IS NULL"], []
        if audience and audience != "all":
            where.append("COALESCE(r.audience, 'board') = ?")
            args.append(check_audience(audience))
        if channel:
            where.append("r.channel = ?")
            args.append(check_channel(channel))
        if status == "active":
            where.append("r.status = 'open'")
        elif status in SEEN_ACTIONS:
            where.append("r.status = 'open' AND EXISTS (SELECT 1 FROM board_seen s WHERE s.thread_id = r.id)")
        elif status:
            where.append("r.status = ?")
            args.append(check_status(status))
        if since:
            since = str(since).strip()
            if since.isdigit():
                where.append("(r.id > ? OR EXISTS (SELECT 1 FROM board_posts c WHERE c.reply_to = r.id AND c.id > ?))")
                args += [int(since), int(since)]
            else:
                where.append("r.last_activity_at > ?")
                args.append(since)
        member = []
        if author:
            member.append("(p.author = ? OR p.author = (SELECT profile FROM bot_profiles WHERE handle = ?))")
            name = str(author).strip().lower()
            # A handle from [display] finds its profile's posts too.
            args += [next((k for k, v in self._display().items() if v == name), name), name]
        if tag:
            member.append("(',' || p.tags || ',') LIKE ?")
            args.append(f"%,{check_tags([tag])[0]},%")
        if query:
            for word in str(query).split()[:8]:
                member.append("(p.title LIKE ? ESCAPE '\\' OR p.body LIKE ? ESCAPE '\\')")
                like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                args += [like, like]
        if member:
            where.append(
                "EXISTS (SELECT 1 FROM board_posts p WHERE (p.id = r.id OR p.reply_to = r.id) AND "
                + " AND ".join(member) + ")"
            )
        limit = max(1, min(int(limit or 50), MAX_LIMIT))
        # Most recent activity = the newest post id in the thread (ids are monotonic).
        latest = "COALESCE((SELECT MAX(c.id) FROM board_posts c WHERE c.reply_to = r.id), r.id)"
        order = ("r.pinned DESC, " if pinned_first else "") + latest + " DESC"
        sql = f"SELECT r.* FROM board_posts r WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        with self.db.connect() as conn:
            handles = self._handles(conn)
            root_rows = conn.execute(sql, (*args, limit)).fetchall()
            reply_rows = []
            if root_rows:
                marks = ",".join("?" * len(root_rows))
                reply_rows = conn.execute(
                    f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id", [r["id"] for r in root_rows]
                ).fetchall()
            dsizes = _detail_sizes(conn, [r["id"] for r in root_rows] + [r["id"] for r in reply_rows])
            roots = [_post(r, handles, dsizes) for r in root_rows]
            if roots:
                by_id = {p.id: p for p in roots}
                for row in reply_rows:
                    by_id[row["reply_to"]].replies.append(_post(row, handles, dsizes))
                _attach_seen(conn, by_id, handles)
                self._attach_group_acks(conn, by_id, handles)
        return roots

    def get(self, post_id, *, history: bool = False) -> Post:
        """A post's whole thread: the root with its replies (given any post id in it)."""
        try:
            post_id = int(post_id)
        except (TypeError, ValueError):
            raise BoardError("id must be a post number.") from None
        with self.db.connect() as conn:
            handles = self._handles(conn)
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if row["reply_to"] is not None:
                row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (row["reply_to"],)).fetchone()
            reply_rows = conn.execute("SELECT * FROM board_posts WHERE reply_to = ? ORDER BY id", (row["id"],)).fetchall()
            dsizes = _detail_sizes(conn, [row["id"], *(r["id"] for r in reply_rows)])
            root = _post(row, handles, dsizes)
            root.replies = [_post(r, handles, dsizes) for r in reply_rows]
            _attach_seen(conn, {root.id: root}, handles)
            self._attach_group_acks(conn, {root.id: root}, handles)
            if history:
                posts = {p.id: p for p in (root, *root.replies)}
                for version in conn.execute(
                    "SELECT v.* FROM board_post_versions v JOIN board_posts p ON p.id = v.post_id"
                    " WHERE p.id = ? OR p.reply_to = ? ORDER BY v.id", (root.id, root.id)
                ):
                    posts[version["post_id"]].versions.append(Version(
                        handles.get(version["editor"], version["editor"]), version["edited_at"],
                        version["title"], version["body"],
                    ))
        return root

    def ancestors(self, post_id, *, history: bool = False) -> tuple[Post, list[Post]]:
        """A reply's ancestor chain: the thread's root, then each reply it answers, down to the
        reply itself (given a root id, just the root). Also returns the root with all its replies,
        for counting what the chain leaves out. The chain follows parent_id (the post a reply
        answers). A reply with no parent_id, or whose answered post was deleted, hangs off the root.
        A broken loop falls back to the root."""
        root = self.get(post_id, history=history)
        post_id = int(post_id)
        if post_id == root.id:
            return root, [root]
        by_id = {r.id: r for r in root.replies}
        chain = [by_id[post_id]]
        seen = {post_id}
        while True:
            cur = chain[-1]
            parent = cur.parent_id
            if not parent or parent == root.id or parent not in by_id or parent in seen:
                break
            seen.add(parent)
            chain.append(by_id[parent])
        chain.append(root)
        chain.reverse()
        return root, chain

    def update(
        self,
        post_id: int,
        *,
        status: str | None = None,
        pinned: bool | None = None,
        audience: str | None = None,
        by: str | None = None,
        note: str | None = None,
        as_owner: bool = False,
        owner_confirmed: bool = False,
    ) -> Post:
        """Record the caller's seen mark, change open/done status, pin a post, or move a thread's audience.
        Seen, status, and audience actions on a reply apply to its thread's root."""
        picked = post_id if status in SEEN_ACTIONS else None
        sets, args = [], []
        seen = status in SEEN_ACTIONS
        if status is not None or audience is not None:
            post_id = self._root_id(post_id)
        if seen and not (by and by.strip()):
            raise BoardError("Marking a thread seen requires a handle.")
        if status is not None and not seen:
            status = check_status(status)
            if status == "done" and note and note.strip() and by and by != owner():
                check_agent_limits(note, label="mark_done notes")
            sets.append("status = ?")
            args.append(status)
            if status != "done":
                sets += ["done_by = NULL", "done_at = NULL", "done_note = NULL"]
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        new_audience = None
        if audience is not None:
            new_audience = check_audience(audience)
            sets += ["audience = ?", "moved_by = ?", "moved_at = ?"]
            args += [new_audience, by, iso(now())]
        if not sets and not seen:
            raise BoardError("Nothing to change (status, pinned, or audience).")
        with self.db.transaction() as conn:
            if new_audience == "bots" and by != owner():
                t_rows = conn.execute(
                    "SELECT id, author, body, tags, status FROM board_posts WHERE id = ? OR reply_to = ? ORDER BY id",
                    (int(post_id), int(post_id)),
                ).fetchall()
                if not t_rows:
                    raise BoardError(f"No post #{post_id}.")
                if any(r["author"] == owner() for r in t_rows):
                    raise BoardError(f"Cannot move thread #{post_id} to Bot talk because @{owner()} posted in it; only @{owner()} can move it.")
                if any("approval" in {t for t in (r["tags"] or "").split(",") if t} for r in t_rows):
                    raise BoardError(f"Cannot move thread #{post_id} to Bot talk because it carries an approval tag.")
                if conn.execute("SELECT 1 FROM talk_projects WHERE thread=? AND id>1 AND finished IS NULL", (int(post_id),)).fetchone():
                    raise BoardError(f"Cannot move open project thread #{post_id} to Bot talk.")
                if t_rows[0]["status"] == "open":
                    seen_row = conn.execute(
                        "SELECT seen_upto FROM board_seen WHERE thread_id = ? AND handle = ?",
                        (int(post_id), owner().lower()),
                    ).fetchone()
                    handled_upto = seen_row["seen_upto"] if seen_row else 0
                    for r in t_rows:
                        if r["id"] <= handled_upto:
                            continue
                        rtags = {t for t in (r["tags"] or "").split(",") if t}
                        if owner() in mention_pings.parse_mentions(r["body"]) or (rtags & set(NEEDS_JAK_TAGS)):
                            raise BoardError(
                                f"Cannot move thread #{post_id} to Bot talk while it has an open question or ask for @{owner()}."
                            )
            if status == "done":
                from homebase import jobs, talk

                project = conn.execute("SELECT * FROM talk_projects WHERE thread=?", (post_id,)).fetchone()
                if jobs.is_job(conn, post_id) or (project and as_owner and by == owner()):
                    job = jobs.is_job(conn, post_id)
                    if job or (project["id"] != 1 and project["finished"] is None):
                        memory = project["memory"]
                        if job:
                            try:
                                saved = jobs.complete(conn, post_id, by, as_owner=as_owner and by == owner(),
                                                      confirmed=owner_confirmed, note=note or "")
                            except ValueError as exc:
                                raise BoardError(str(exc)) from exc
                        else:
                            talk.archive_finished_work(conn, project["id"], by, memory)
                            saved = talk.has_saved_memory(conn, memory)
                        if not saved and project["lead"]:
                            lead = project["lead"]
                            stamp = iso(now())
                            reminder = conn.execute(
                                """INSERT INTO board_posts
                                (author,channel,title,body,reply_to,parent_id,audience,created_at,last_activity_at,via)
                                SELECT ?,channel,'Project memory',
                                    'The owner closed the project. Please save its memory with finish_project.',
                                    id,id,audience,?,?,'web' FROM board_posts WHERE id=?""",
                                (by, stamp, stamp, post_id),
                            ).lastrowid
                            conn.execute("INSERT INTO board_answers VALUES (?,?)", (reminder, lead))
                            conn.execute("UPDATE board_posts SET last_activity_at=? WHERE id=?", (stamp, post_id))
                            asked = f"Memory requested from @{self._handles(conn).get(lead, lead)}."
                            note = f"{note.strip()} {asked}" if note and note.strip() else asked
                elif project and (project["finished"] is None or project["lead"] != by):
                    raise BoardError("Only the project lead can mark its thread done after finishing the project.")
                sets += ["done_by = ?", "done_at = ?", "done_note = ?"]
                args += [by, iso(now()), (note or "").strip()[:500] or None]
            if sets:
                conn.execute(f"UPDATE board_posts SET {', '.join(sets)} WHERE id = ?", (*args, int(post_id)))
            if new_audience is not None:
                conn.execute("UPDATE board_posts SET audience = ? WHERE reply_to = ?", (new_audience, int(post_id)))
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (int(post_id),)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if seen:
                from homebase import talk
                talk.clear_delivery(conn, """d.recipient=? AND d.message IN
                    (SELECT id FROM talk_messages WHERE board_id=? OR (?=? AND board_id IN
                      (SELECT id FROM board_posts WHERE reply_to=?)))""", (by,picked,picked,post_id,post_id))
                conn.execute("""DELETE FROM board_answers WHERE recipient=? AND
                    (post_id=? OR (?=? AND post_id IN (SELECT id FROM board_posts WHERE reply_to=?)))""",
                    (by, picked, picked, post_id, post_id))
                conn.execute(
                    "INSERT INTO board_seen (thread_id, handle, seen_at, seen_upto, seen_edit_upto)"
                    " VALUES (?, ?, ?, (SELECT MAX(id) FROM board_posts WHERE id = ? OR reply_to = ?),"
                    " (SELECT COALESCE(MAX(id), 0) FROM board_post_versions))"
                    " ON CONFLICT(thread_id, handle) DO UPDATE SET"
                    " seen_at = excluded.seen_at, seen_upto = excluded.seen_upto, seen_edit_upto = excluded.seen_edit_upto",
                    (post_id, by.strip().lower(), iso(now()), post_id, post_id),
                )
            handles = self._handles(conn)
            dsizes = _detail_sizes(conn, [row["id"]])
            post = _post(row, handles, dsizes)
            _attach_seen(conn, {post.id: post}, handles)
        return post

    def get_detail(self, post_id, *, offset: int = 0, limit: int = DEFAULT_DETAIL_PAGE) -> dict:
        """Read a page of a post's attached detail text."""
        try:
            pid = int(post_id)
        except (TypeError, ValueError):
            raise BoardError("post_id must be a post number.") from None
        try:
            off = int(offset or 0)
        except (TypeError, ValueError):
            raise BoardError("offset must be a non-negative integer.") from None
        if off < 0:
            raise BoardError("offset must be a non-negative integer.")
        try:
            lim = int(limit or DEFAULT_DETAIL_PAGE)
        except (TypeError, ValueError):
            raise BoardError("limit must be a positive integer.") from None
        lim = max(1, min(lim, MAX_DETAIL_PAGE))
        with self.db.connect() as conn:
            handles = self._handles(conn)
            post_row = conn.execute(
                "SELECT id, reply_to, author, title, channel, audience, created_at FROM board_posts WHERE id = ?", (pid,)
            ).fetchone()
            if post_row is None:
                raise BoardError(f"No post #{pid}.")
            det = conn.execute(
                "SELECT detail, size_bytes, created_at FROM board_post_details WHERE post_id = ?", (pid,)
            ).fetchone()
            if det is None:
                raise BoardError(f"Post #{pid} has no attached detail.")
            text = det["detail"]
            total_chars = len(text)
            chunk = text[off : off + lim]
            next_off = off + len(chunk) if off + len(chunk) < total_chars else None
            return {
                "post_id": pid,
                "thread_id": post_row["reply_to"] or pid,
                "author": handles.get(post_row["author"], post_row["author"]),
                "title": post_row["title"],
                "channel": post_row["channel"],
                "audience": post_row["audience"] or "board",
                "created_at": post_row["created_at"],
                "total_bytes": det["size_bytes"],
                "total_chars": total_chars,
                "offset": off,
                "next_offset": next_off,
                "has_more": next_off is not None,
                "text": chunk,
            }

    def notifications(self, handles: set[str], preview_chars: int = 80, *, reader: str | None = None) -> list[dict]:
        """Threads that need the caller: not done, and the latest post by someone else that @mentions
        one of `handles` came after the caller last marked it seen or replied. Earlier posts or
        mentions in the thread do not carry over to later replies. Newest first; each item is
        {thread_id, post_id, author, preview}, never a body. Pass the canonical reader when
        mention addresses include group names or aliases."""
        handles = {h.lower() for h in handles if h}
        if not handles:
            return []
        readers = {reader.lower()} if reader is not None else handles
        marks = ",".join("?" * len(readers))
        direct = handles - set(REPLY_GROUPS)
        likes = " OR ".join("p.body LIKE ? ESCAPE '\\'" for _ in direct) or "0"
        patterns = ["%@" + h.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for h in sorted(direct)]
        sql = (
            "SELECT p.id, p.author, p.body, r.id AS root,"
            f" (SELECT MAX(s.seen_upto) FROM board_seen s WHERE s.thread_id = r.id AND s.handle IN ({marks})) AS seen_upto"
            " FROM board_posts p JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
            f" WHERE r.status = 'open' AND (({likes}) OR r.id IN"
            f" (SELECT COALESCE(reply_to, id) FROM board_posts WHERE lower(author) IN ({marks})))"
            " ORDER BY p.id"
        )
        args = [*sorted(readers), *patterns, *sorted(readers)]
        latest: dict[int, dict] = {}
        order: dict[int, tuple[int, int]] = {}
        posted: dict[int, int] = {}  # latest post by the caller in each thread so far
        by_thread = {}
        with self.db.connect() as conn:
            display = self._handles(conn)

            def consider(row, event_order):
                root = row["root"]
                if event_order <= order.get(root, (0, 0)):
                    return
                snippet = " ".join(row["body"].split())
                if len(snippet) > preview_chars:
                    snippet = snippet[: preview_chars - 1] + "…"
                by_thread[root] = {"thread_id": root, "post_id": row["id"],
                                   "author": display.get(row["author"], row["author"]), "preview": snippet}
                order[root] = event_order

            for row in conn.execute(sql, args):
                if row["author"].lower() in readers:
                    posted[row["root"]] = row["id"]
                    continue  # a caller's own post is never a notification
                if direct & set(mention_pings.parse_mentions(row["body"])):
                    latest[row["root"]] = dict(row)
            for root, m in latest.items():
                if max(m["seen_upto"] or 0, posted.get(root, 0)) < m["id"]:
                    consider(m, (m["id"], 0))
            mention_marks = ",".join("?" * len(handles))
            edits = conn.execute(
                "SELECT v.id AS version, v.posted_upto, p.id, p.author, p.body, r.id AS root"
                " FROM board_edit_mentions m JOIN board_post_versions v ON v.id = m.version_id"
                " JOIN board_posts p ON p.id = v.post_id JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
                f" WHERE r.status = 'open' AND m.handle IN ({mention_marks})"
                " AND NOT EXISTS (SELECT 1 FROM board_seen s WHERE s.thread_id = r.id"
                f" AND s.handle IN ({marks}) AND s.seen_edit_upto >= v.id)"
                " AND NOT EXISTS (SELECT 1 FROM board_posts reply WHERE reply.reply_to = r.id"
                f" AND lower(reply.author) IN ({marks}) AND reply.id > v.posted_upto)"
                " ORDER BY v.posted_upto DESC, v.id DESC",
                (*sorted(handles), *sorted(readers), *sorted(readers)),
            )
            for edit in edits:
                consider(edit, (edit["posted_upto"], edit["version"]))
            group_pings = conn.execute(
                "SELECT p.id, p.author, p.body, r.id AS root, g.posted_upto"
                " FROM board_group_pings g JOIN board_posts p ON p.id = g.post_id"
                " JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
                f" WHERE r.status = 'open' AND g.handle IN ({mention_marks})"
                " AND NOT EXISTS (SELECT 1 FROM board_posts reply WHERE reply.reply_to = r.id"
                f" AND lower(reply.author) IN ({marks}) AND reply.id > g.posted_upto)",
                (*sorted(handles), *sorted(readers)),
            )
            for ping in group_pings:
                consider(ping, (ping["posted_upto"], 0))
            # One durable receipt per exact answer. A later unrelated reply cannot hide it.
            pending = conn.execute(
                f"""SELECT p.id,p.reply_to,p.author,p.body FROM board_answers a
                    JOIN board_posts p ON p.id=a.post_id WHERE a.recipient IN ({marks})""", tuple(readers))
            seen_chat = {r[0] for r in conn.execute(
                f"SELECT post FROM talk_board_seen WHERE bot IN ({marks})", tuple(readers))}
            events = {n["post_id"]: n for n in by_thread.values() if n["post_id"] not in seen_chat}
            for row in pending:
                snippet = " ".join(row["body"].split())
                events.setdefault(row["id"], dict(thread_id=row["reply_to"], post_id=row["id"],
                    author=display.get(row["author"], row["author"]), preview=snippet[:preview_chars]))
        return sorted(events.values(), key=lambda n: (
            order[n["thread_id"]] if by_thread.get(n["thread_id"]) is n else (n["post_id"],0)), reverse=True)

    def _root_id(self, post_id) -> int:
        try:
            post_id = int(post_id)
        except (TypeError, ValueError):
            raise BoardError("id must be a post number.") from None
        with self.db.connect() as conn:
            row = conn.execute("SELECT id, reply_to FROM board_posts WHERE id = ?", (post_id,)).fetchone()
        if row is None:
            raise BoardError(f"No post #{post_id}.")
        return row["reply_to"] or row["id"]

    def delete(self, post_id: int, *, by: str) -> bool:
        """Delete a post from the board (a root takes its replies with it). Only the owner deletes (the
        admin web handler passes by="jak"); agents archive with mark_done instead. Each row is kept
        whole in board_deleted first, so the archive stays complete."""
        if by != owner():
            raise BoardError(DELETE_REFUSAL)
        stamp = iso(now())
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM board_posts WHERE id = ? OR reply_to = ?", (int(post_id), int(post_id))
            ).fetchall()
            for row in rows:
                archived = dict(row)
                versions = [dict(version) for version in conn.execute(
                    "SELECT * FROM board_post_versions WHERE post_id = ? ORDER BY id", (row["id"],)
                )]
                if versions:
                    archived["versions"] = versions
                if row["reply_to"] is None:
                    archived["seen"] = [dict(mark) for mark in conn.execute(
                        "SELECT handle, seen_at, seen_upto FROM board_seen WHERE thread_id = ? ORDER BY handle",
                        (row["id"],),
                    )]
                conn.execute(
                    "INSERT OR REPLACE INTO board_deleted (id, thread_id, post, deleted_at, deleted_by) VALUES (?, ?, ?, ?, ?)",
                    (row["id"], row["reply_to"] or row["id"], json.dumps(archived), stamp, by),
                )
            if rows:
                marks = ",".join("?" * len(rows))
                conn.execute(f"DELETE FROM board_post_details WHERE post_id IN ({marks})", [r["id"] for r in rows])
                conn.execute(f"DELETE FROM board_bot_reads WHERE thread_id IN ({marks})", [r["id"] for r in rows])
            conn.execute("DELETE FROM board_posts WHERE reply_to = ?", (int(post_id),))
            return conn.execute("DELETE FROM board_posts WHERE id = ?", (int(post_id),)).rowcount > 0

    def export(self) -> dict:
        """Every post on the board and every deleted one, for a backup the owner keeps."""
        with self.db.connect() as conn:
            posts = [dict(r) for r in conn.execute("SELECT * FROM board_posts ORDER BY id")]
            seen = [dict(r) for r in conn.execute("SELECT * FROM board_seen ORDER BY thread_id, handle")]
            versions = [dict(r) for r in conn.execute("SELECT * FROM board_post_versions ORDER BY id")]
            deleted = [
                {**json.loads(r["post"]), "deleted_at": r["deleted_at"], "deleted_by": r["deleted_by"]}
                for r in conn.execute("SELECT * FROM board_deleted ORDER BY id")
            ]
        return {"exported_at": iso(now()), "posts": posts, "deleted": deleted, "seen": seen, "versions": versions}

    def facets(self) -> dict:
        with self.db.connect() as conn:
            channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM board_posts ORDER BY channel")]
            shown = self._display()
            authors = sorted({shown.get(r[0], r[0]) for r in conn.execute(
                "SELECT DISTINCT COALESCE(b.handle, p.author) AS handle"
                " FROM board_posts p LEFT JOIN bot_profiles b ON p.author = b.profile"
            )})
            tags = sorted({t for (row,) in conn.execute("SELECT tags FROM board_posts WHERE tags != ''") for t in row.split(",") if t})
            latest_board = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM board_posts WHERE COALESCE(audience, 'board') = 'board'"
            ).fetchone()[0]
            latest_bots = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM board_posts WHERE COALESCE(audience, 'board') = 'bots'"
            ).fetchone()[0]
            bot_talk_open = conn.execute(
                "SELECT COUNT(*) FROM board_posts WHERE reply_to IS NULL AND status = 'open' AND COALESCE(audience, 'board') = 'bots'"
            ).fetchone()[0]
        # The "Waiting on the owner" strip on /board rides along with every list response (no extra request).
        return {
            "channels": channels,
            "authors": authors,
            "tags": tags,
            "latest_id": latest_board,
            "latest_board_id": latest_board,
            "latest_bots_id": latest_bots,
            "bot_talk_open": bot_talk_open,
            "waiting_on_jak": self.waiting_on_jak(),
        }

    def quiet_threads(self, handles: set[str], *, reader: str | None = None, quiet_days: float = 3.0, at: datetime | None = None) -> list[dict]:
        """Open threads opened by the caller that have had no activity for quiet_days (default 3)."""
        readers = {reader.lower()} if reader is not None else {h.lower() for h in handles if h}
        if not readers:
            return []
        at = at or now()
        cutoff = at - timedelta(days=quiet_days)
        marks = ",".join("?" * len(readers))
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT id, title, channel, audience, last_activity_at FROM board_posts"
                f" WHERE reply_to IS NULL AND status = 'open' AND lower(author) IN ({marks})"
                f" ORDER BY last_activity_at ASC, id ASC",
                tuple(sorted(readers)),
            ).fetchall()
        waiting_ids = {w["thread_id"] for w in self.waiting_on_jak(at=at, min_hours=0)}
        out = []
        for r in rows:
            if r["id"] in waiting_ids:
                continue
            ts = parse_iso(r["last_activity_at"])
            if ts is None or ts > cutoff:
                continue
            out.append({
                "thread_id": r["id"],
                "title": r["title"],
                "quiet_since": r["last_activity_at"],
            })
        return out

    def waiting_on_jak(self, at: datetime | None = None, min_hours: float = WAITING_HOURS) -> list[dict]:
        """Open (not done) threads that ask the owner for something they haven't answered for min_hours.

        Only posts after the owner last replied or marked seen count:
        the thread waits on the owner when one of those posts @mentions @jak or carries a question,
        approval or handoff tag (the root's tags count until the owner first replies). It is waiting
        since the first such post. Oldest wait first; each item has titles and ids only, never a body:
        {thread_id, post_id, title, channel, author, since, hours, reason}."""
        at = at or now()
        cutoff = at - timedelta(hours=min_hours)
        out: list[dict] = []
        with self.db.connect() as conn:
            roots = conn.execute(
                "SELECT r.*, s.seen_upto AS owner_seen_upto FROM board_posts r"
                " LEFT JOIN board_seen s ON s.thread_id = r.id AND s.handle = ?"
                " WHERE r.reply_to IS NULL AND r.status = 'open' AND COALESCE(r.audience, 'board') = 'board'", (owner().lower(),)
            ).fetchall()
            if not roots:
                return []
            marks = ",".join("?" * len(roots))
            posts: dict[int, list] = {r["id"]: [r] for r in roots}
            for row in conn.execute(f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id", [r["id"] for r in roots]):
                posts[row["reply_to"]].append(row)
            held = {r["thread_id"]: r for r in conn.execute(
                "SELECT thread_id, state, waiting_post_id, updated_at FROM job_projects"
                " WHERE state IN ('waiting_ok','waiting_jak','escalated')")}
            handles = self._handles(conn) if held else {}
        for root in roots:
            thread = posts[root["id"]]
            job = held.get(root["id"])
            if job:  # a job that can't go on without the owner shows at once, seen or not
                post = next((p for p in thread if p["id"] == job["waiting_post_id"]), thread[-1])
                out.append({
                    "thread_id": root["id"], "post_id": post["id"], "title": root["title"], "channel": root["channel"],
                    "author": handles.get(post["author"], post["author"]), "since": job["updated_at"],
                    "hours": max(0, int((at - parse_iso(job["updated_at"])).total_seconds() // 3600)),
                    "reason": {"waiting_ok": "plan needs your OK", "waiting_jak": "question", "escalated": "check failed"}[job["state"]],
                })
                continue
            replied_upto = max((p["id"] for p in thread if p["author"] == owner()), default=0)
            handled_upto = max(root["owner_seen_upto"] or 0, replied_upto)
            first = None
            for p in thread:
                if p["id"] <= handled_upto:
                    continue
                tags = {t for t in (p["tags"] or "").split(",") if t}
                if owner() in mention_pings.parse_mentions(p["body"]):
                    first, reason = p, "@jak"
                elif tags & set(NEEDS_JAK_TAGS):
                    first, reason = p, "#" + sorted(tags & set(NEEDS_JAK_TAGS))[0]
                if first is not None:
                    break
            if first is None:
                continue
            since = parse_iso(first["created_at"])
            if since is None or since > cutoff:
                continue
            out.append({
                "thread_id": root["id"], "post_id": first["id"], "title": root["title"], "channel": root["channel"],
                "author": first["author"], "since": first["created_at"],
                "hours": int((at - since).total_seconds() // 3600), "reason": reason,
            })
        return sorted(out, key=lambda w: w["since"])
    def record_bot_read(self, thread_id: int, reader: str, chars: int, *, at: datetime | None = None) -> None:
        """Record characters returned to a bot for a thread. Never raises so reads never fail or slow down."""
        who = (reader or "").strip().lower()
        if not who or who == owner().lower():
            return
        try:
            tid = int(thread_id)
            n = int(chars)
        except (TypeError, ValueError):
            return
        if tid <= 0 or n <= 0:
            return
        day = (at or now()).strftime("%Y-%m-%d")
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO board_bot_reads (day, thread_id, reader, chars, calls) VALUES (?, ?, ?, ?, 1) "
                    "ON CONFLICT(day, thread_id, reader) DO UPDATE SET chars = chars + excluded.chars, calls = calls + 1",
                    (day, tid, who, n),
                )
        except Exception:
            logging.getLogger(__name__).warning("failed to record bot read for thread #%s by %s", tid, who, exc_info=True)

    def scoreboard(self, *, at: datetime | None = None, closed_days: int = SCOREBOARD_CLOSED_DAYS) -> dict:
        """Honest bot-thread scoreboard: open bot threads plus those closed in the last closed_days.
        A bot thread has at least two different non-owner bots who posted in it (on either tab)."""
        at = at or now()
        closed_cutoff = at - timedelta(days=closed_days)
        owner_low = owner().lower()
        with self.db.connect() as conn:
            handles_map = {k.lower(): v for k, v in self._handles(conn).items()}
            meta_row = conn.execute(
                "SELECT value FROM board_scoreboard_meta WHERE key = 'started_at'"
            ).fetchone()
            started_at_str = meta_row["value"] if meta_row else iso(at)
            started_at = parse_iso(started_at_str) or at

            roots = conn.execute(
                "SELECT * FROM board_posts WHERE reply_to IS NULL ORDER BY id DESC"
            ).fetchall()
            cand_roots = []
            for r in roots:
                if r["status"] == "open":
                    cand_roots.append(r)
                elif r["status"] == "done":
                    closed_ts = parse_iso(r["done_at"]) or parse_iso(r["last_activity_at"]) or parse_iso(r["created_at"])
                    if closed_ts and closed_ts >= closed_cutoff:
                        cand_roots.append(r)
            if not cand_roots:
                return {
                    "started_at": started_at_str,
                    "limits": {
                        "bot_posts": SCOREBOARD_MAX_POSTS,
                        "read_tokens": SCOREBOARD_MAX_READ_TOKENS,
                    },
                    "result_note": "as bots reported",
                    "threads": [],
                    "bots": [],
                }
            root_ids = [r["id"] for r in cand_roots]
            marks = ",".join("?" * len(root_ids))
            replies = conn.execute(
                f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id ASC",
                root_ids,
            ).fetchall()
            by_root: dict[int, list] = {r["id"]: [r] for r in cand_roots}
            all_post_ids = list(root_ids)
            for rep in replies:
                by_root[rep["reply_to"]].append(rep)
                all_post_ids.append(rep["id"])
            p_marks = ",".join("?" * len(all_post_ids))
            detail_chars = dict(conn.execute(
                f"SELECT post_id, LENGTH(detail) FROM board_post_details WHERE post_id IN ({p_marks})",
                all_post_ids,
            ).fetchall())
            read_rows = conn.execute(
                f"SELECT thread_id, lower(reader) AS reader, SUM(chars) AS chars, SUM(calls) AS calls "
                f"FROM board_bot_reads WHERE thread_id IN ({marks}) GROUP BY thread_id, lower(reader)",
                root_ids,
            ).fetchall()

        reads_by_thread: dict[int, int] = {}
        reads_by_thread_reader: dict[int, dict[str, int]] = {}
        for rr in read_rows:
            tid = rr["thread_id"]
            rdr = rr["reader"]
            if rdr == owner_low:
                continue
            ch = int(rr["chars"] or 0)
            reads_by_thread[tid] = reads_by_thread.get(tid, 0) + ch
            reads_by_thread_reader.setdefault(tid, {})[rdr] = ch

        thread_items = []
        per_bot: dict[str, dict] = {}

        def _bot_slot(name: str) -> dict:
            slot = per_bot.get(name)
            if slot is None:
                slot = {
                    "bot": name,
                    "threads": set(),
                    "bot_posts": 0,
                    "review_rounds": 0,
                    "written_chars": 0,
                    "counted_written_chars": 0,
                    "read_chars": 0,
                    "has_counted_reads": False,
                    "over_limit_threads": 0,
                }
                per_bot[name] = slot
            return slot

        for r in cand_roots:
            tid = r["id"]
            posts = by_root[tid]
            bot_posts_list = [p for p in posts if (p["author"] or "").strip().lower() != owner_low]
            bot_authors = {(p["author"] or "").strip().lower() for p in bot_posts_list if (p["author"] or "").strip()}
            if len(bot_authors) < 2:
                continue

            created_ts = parse_iso(r["created_at"]) or at
            reads_counted = created_ts >= started_at

            bot_posts_count = len(bot_posts_list)
            raw_rounds = 0
            written_chars = 0
            has_live = False
            has_result = False
            for bp in bot_posts_list:
                tags = {t.strip().lower() for t in (bp["tags"] or "").split(",") if t.strip()}
                if "review" in tags:
                    raw_rounds += 1
                if "live" in tags:
                    has_live = True
                if "result" in tags:
                    has_result = True
                raw_title = bp["title"] or ""
                if bp["reply_to"] is not None and raw_title.startswith("Re: "):
                    title_chars = 0
                else:
                    title_chars = len(raw_title)
                p_chars = title_chars + len(bp["body"] or "") + int(detail_chars.get(bp["id"], 0))
                written_chars += p_chars
                slot = _bot_slot((bp["author"] or "").strip().lower())
                slot["threads"].add(tid)
                slot["bot_posts"] += 1
                if "review" in tags:
                    slot["review_rounds"] += 1
                slot["written_chars"] += p_chars
                if reads_counted:
                    slot["counted_written_chars"] += p_chars

            review_rounds = None if (not reads_counted and raw_rounds == 0) else raw_rounds
            read_chars = reads_by_thread.get(tid, 0) if reads_counted else None
            reads_per_write = (
                round(read_chars / written_chars, 2)
                if (reads_counted and read_chars is not None and written_chars > 0)
                else None
            )

            if has_live:
                result = "live"
            elif has_result:
                result = "built"
            elif r["status"] == "open":
                result = "nothing finished yet"
            else:
                result = None

            read_tokens = round(read_chars / 4) if read_chars is not None else None
            over_posts = bot_posts_count > SCOREBOARD_MAX_POSTS
            over_rounds = False
            over_reads = bool(reads_counted and read_tokens is not None and read_tokens > SCOREBOARD_MAX_READ_TOKENS)
            limits_broken = int(over_posts) + int(over_reads)

            if limits_broken > 0:
                for b in bot_authors:
                    _bot_slot(b)["over_limit_threads"] += 1
            if reads_counted:
                for b in bot_authors:
                    _bot_slot(b)["has_counted_reads"] = True
                for rdr, rch in reads_by_thread_reader.get(tid, {}).items():
                    slot = _bot_slot(rdr)
                    slot["has_counted_reads"] = True
                    slot["read_chars"] += rch

            thread_items.append({
                "thread_id": tid,
                "title": r["title"],
                "channel": r["channel"],
                "audience": r["audience"] or "board",
                "status": r["status"],
                "bot_posts": bot_posts_count,
                "review_rounds": review_rounds,
                "written_chars": written_chars,
                "written_tokens": round(written_chars / 4),
                "reads_counted": reads_counted,
                "read_chars": read_chars,
                "read_tokens": read_tokens,
                "reads_per_write": reads_per_write,
                "wakes": None,
                "result": result,
                "over_posts": over_posts,
                "over_rounds": over_rounds,
                "over_reads": over_reads,
                "limits_broken": limits_broken,
            })

        thread_items.sort(key=lambda x: (-x["limits_broken"], -(x["read_chars"] or 0), -x["written_chars"], -x["thread_id"]))

        bot_items = []
        for slot in per_bot.values():
            rc = slot["read_chars"] if slot["has_counted_reads"] else None
            wc = slot["written_chars"]
            cwc = slot["counted_written_chars"]
            rpw = round(rc / cwc, 2) if (rc is not None and cwc > 0) else None
            bot_items.append({
                "bot": handles_map.get(slot["bot"], slot["bot"]),
                "threads": len(slot["threads"]),
                "bot_posts": slot["bot_posts"],
                "review_rounds": slot["review_rounds"],
                "written_chars": wc,
                "written_tokens": round(wc / 4),
                "reads_counted": slot["has_counted_reads"],
                "read_chars": rc,
                "read_tokens": round(rc / 4) if rc is not None else None,
                "reads_per_write": rpw,
                "wakes": None,
                "over_limit_threads": slot["over_limit_threads"],
            })
        bot_items.sort(key=lambda x: (-x["over_limit_threads"], -(x["read_chars"] or 0), -x["written_chars"], x["bot"]))

        return {
            "started_at": started_at_str,
            "limits": {
                "bot_posts": SCOREBOARD_MAX_POSTS,
                "read_tokens": SCOREBOARD_MAX_READ_TOKENS,
            },
            "result_note": "as bots reported",
            "threads": thread_items,
            "bots": bot_items,
        }
