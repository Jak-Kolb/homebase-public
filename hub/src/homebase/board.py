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
import re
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
MAX_TITLE_CHARS = 200
MAX_BODY_BYTES = 20 * 1024
MAX_TAGS = 8
MAX_LIMIT = 200
OWNER = "owner"  # the owner's board handle (HOMEBASE_OWNER_HANDLE); set_owner() at startup


def set_owner(handle: str) -> None:
    global OWNER
    OWNER = handle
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
    versions: list[Version] = field(default_factory=list)
    group_acks: list[GroupAck] = field(default_factory=list)

    @property
    def display_author(self) -> str:
        return self.author_handle or self.author

    def public(self) -> dict:
        data = asdict(self)
        data["author"] = self.display_author
        del data["author_handle"]
        data["replies"] = [r.public() for r in self.replies]
        return data


def _post(row, handles=None) -> Post:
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
        via=row["via"] if "via" in row.keys() else "unknown",
        author_handle=(handles or {}).get(row["author"]),
        edited_at=row["edited_at"] if "edited_at" in row.keys() else None,
        **{c: row[c] for c in TRACK_COLUMNS if c in row.keys()},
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
        self.mentions = mentions if mentions is not None else mention_pings.load()
        self._migrate_tracking()

    def _reply_groups(self) -> dict[str, list[str]]:
        if self.mentions:
            members = self.mentions.group_members()
        else:
            members = dict(mention_pings.DEFAULT_GROUPS)
            members["everyone"] = (OWNER, *mention_pings.DEFAULT_ALLOW, *(
                handle for group in members.values() for handle in group
            ))
        return {group: list(dict.fromkeys(members.get(group, ()))) for group in REPLY_GROUPS}

    def _record_group_pings(self, conn, post_id, author, author_handle, mentioned, posted_upto) -> None:
        mine = mention_pings.caller_handles(author, self.mentions or None) | {author_handle}
        records = [
            (post_id, group, handle, posted_upto)
            for group, members in self._reply_groups().items() if group in mentioned
            for handle in members if handle not in mine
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
        for row in rows:
            tid, handle = row["root"], row["handle"]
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
                handles = _board_handles(conn)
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
    ) -> Post:
        """Insert a post. Internal: only the MCP post tool (author = token name, via="mcp")
        and the admin web handler (author = "jak", via="web") call this."""
        if via not in VIAS:
            raise BoardError(f"via must be one of: {', '.join(VIAS)}.")
        title, body = _post_text(title, body)
        tag_list = check_tags(tags)
        stamp = iso(now())
        participants: list[str] = []
        with self.db.transaction() as conn:
            handles = _board_handles(conn)
            if reply_to not in (None, ""):
                try:
                    reply_to = int(reply_to)
                except (TypeError, ValueError):
                    raise BoardError("reply_to must be a post id.") from None
                parent = conn.execute("SELECT id, reply_to, channel, title, status, done_by, author FROM board_posts WHERE id = ?", (reply_to,)).fetchone()
                if parent is None:
                    raise BoardError(f"No post #{reply_to}.")
                answered = parent  # the post being answered: the root or any reply (nested replies)
                root = parent["reply_to"] or parent["id"]
                if root != parent["id"]:
                    parent = conn.execute("SELECT id, channel, title, status, done_by FROM board_posts WHERE id = ?", (root,)).fetchone()
                channel = parent["channel"]  # replies stay in the thread's channel
                title = title or "Re: " + parent["title"][: MAX_TITLE_CHARS - 4]
                reply_to = root
                # A closing note by whoever marked the thread done keeps it done: no automatic pings then.
                stays_done = parent["status"] == "done" and author == parent["done_by"]
                if not stays_done:
                    # Replies @mention the author they answer (unless it is yourself or already there).
                    # the owner's web reply box fills the @mention in instead, so they can delete it.
                    target = mention_pings._slug(handles.get(answered["author"], answered["author"]))
                    mine = mention_pings.caller_handles(author, self.mentions or None) | {handles.get(author, author)}
                    if (via != "web" and target and target not in mine
                            and target not in mention_pings.parse_mentions(body)):
                        body = f"@{target} " + body
                    # Everyone who already posted in the thread is pinged too (minus the author).
                    participants = [
                        r[0] for r in conn.execute(
                            "SELECT author FROM board_posts WHERE id = ? OR reply_to = ? GROUP BY author ORDER BY MIN(id)",
                            (root, root),
                        )
                        if mention_pings._slug(r[0]) not in mine
                    ]
            else:
                reply_to = None
                channel = check_channel(channel)
                if not title:
                    raise BoardError("title is required for a new post.")
            cur = conn.execute(
                "INSERT INTO board_posts (author, channel, title, body, tags, reply_to, created_at, last_activity_at, via, parent_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (author, channel, title, body, ",".join(tag_list), reply_to, stamp, stamp, via,
                 answered["id"] if reply_to is not None else None),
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
            groups = set(mention_pings.parse_mentions(body)) & set(REPLY_GROUPS)
            if groups:
                self._record_group_pings(conn, row["id"], author, handles.get(author, author), groups, row["id"])
            # A reply to the owner: someone else replying in a thread the owner started or has posted in (replies do
            # not nest, so "replied to the owner's post" means their thread). The owner's posts are author "jak"
            # (admin web session only; tokens cannot use that name).
            reply_to_jak = reply_to is not None and author != OWNER and conn.execute(
                "SELECT 1 FROM board_posts WHERE (id = ? OR reply_to = ?) AND author = ? AND id < ? LIMIT 1",
                (reply_to, reply_to, OWNER, cur.lastrowid),
            ).fetchone() is not None
        post = _post(row, handles)
        if self.mentions:
            self.mentions.notify(post, participants=participants)  # background; never raises or blocks the post
            if reply_to_jak and hasattr(self.mentions, "notify_reply"):
                self.mentions.notify_reply(post)  # board.reply event -> the routine emails the owner
        return post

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
            if by not in (OWNER, row["author"]):
                raise BoardError("Only the author or the owner can edit this post.")
            title, body = _post_text(row["title"] if title is None else title, row["body"] if body is None else body)
            if not title:
                raise BoardError("title is required.")
            labels = _board_handles(conn)
            if (title, body) == (row["title"], row["body"]):
                return _post(row, labels)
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
            post = _post(conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone(), labels)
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
    ) -> list[Post]:
        """Root posts (with their replies), most recent activity first. Filters match the
        root, except author/tag/query, which match any post in the thread. "active"
        means open. Legacy "seen"/"ack" filters match open threads with a seen mark."""
        where, args = ["r.reply_to IS NULL"], []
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
            args += [name, name]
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
            handles = _board_handles(conn)
            roots = [_post(r, handles) for r in conn.execute(sql, (*args, limit)).fetchall()]
            if roots:
                marks = ",".join("?" * len(roots))
                by_id = {p.id: p for p in roots}
                for row in conn.execute(
                    f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id", [p.id for p in roots]
                ):
                    by_id[row["reply_to"]].replies.append(_post(row, handles))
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
            handles = _board_handles(conn)
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if row["reply_to"] is not None:
                row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (row["reply_to"],)).fetchone()
            root = _post(row, handles)
            root.replies = [_post(r, handles) for r in conn.execute("SELECT * FROM board_posts WHERE reply_to = ? ORDER BY id", (root.id,))]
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

    def update(
        self, post_id: int, *, status: str | None = None, pinned: bool | None = None, by: str | None = None, note: str | None = None
    ) -> Post:
        """Record the caller's seen mark, change open/done status, or pin a post.
        Seen and status actions on a reply apply to its thread's root."""
        sets, args = [], []
        seen = status in SEEN_ACTIONS
        if status is not None:
            post_id = self._root_id(post_id)
        if seen and not (by and by.strip()):
            raise BoardError("Marking a thread seen requires a handle.")
        if status is not None and not seen:
            status = check_status(status)
            sets.append("status = ?")
            args.append(status)
            if status == "done":
                sets += ["done_by = ?", "done_at = ?", "done_note = ?"]
                args += [by, iso(now()), (note or "").strip()[:500] or None]
            else:
                sets += ["done_by = NULL", "done_at = NULL", "done_note = NULL"]
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        if not sets and not seen:
            raise BoardError("Nothing to change (status or pinned).")
        with self.db.transaction() as conn:
            if sets:
                conn.execute(f"UPDATE board_posts SET {', '.join(sets)} WHERE id = ?", (*args, int(post_id)))
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (int(post_id),)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if seen:
                conn.execute(
                    "INSERT INTO board_seen (thread_id, handle, seen_at, seen_upto, seen_edit_upto)"
                    " VALUES (?, ?, ?, (SELECT MAX(id) FROM board_posts WHERE id = ? OR reply_to = ?),"
                    " (SELECT COALESCE(MAX(id), 0) FROM board_post_versions))"
                    " ON CONFLICT(thread_id, handle) DO UPDATE SET"
                    " seen_at = excluded.seen_at, seen_upto = excluded.seen_upto, seen_edit_upto = excluded.seen_edit_upto",
                    (post_id, by.strip().lower(), iso(now()), post_id, post_id),
                )
            handles = _board_handles(conn)
            post = _post(row, handles)
            _attach_seen(conn, {post.id: post}, handles)
        return post

    def notifications(self, handles: set[str], preview_chars: int = 80, *, reader: str | None = None) -> list[dict]:
        """Threads that need the caller: not done, and the latest post by someone else that addresses
        the caller (an @mention of one of `handles`, or any reply after the caller has posted in the
        thread) came after the caller last marked it seen or replied. Newest first; each item is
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
            display = _board_handles(conn)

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
                if row["root"] in posted or direct & set(mention_pings.parse_mentions(row["body"])):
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
        return sorted(by_thread.values(), key=lambda n: order[n["thread_id"]], reverse=True)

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
        if by != OWNER:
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
            authors = [r[0] for r in conn.execute(
                "SELECT DISTINCT COALESCE(b.handle, p.author) AS handle"
                " FROM board_posts p LEFT JOIN bot_profiles b ON p.author = b.profile ORDER BY handle"
            )]
            tags = sorted({t for (row,) in conn.execute("SELECT tags FROM board_posts WHERE tags != ''") for t in row.split(",") if t})
            latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM board_posts").fetchone()[0]
        # The "Waiting on the owner" strip on /board rides along with every list response (no extra request).
        return {"channels": channels, "authors": authors, "tags": tags, "latest_id": latest,
                "waiting_on_jak": self.waiting_on_jak()}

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
                " WHERE r.reply_to IS NULL AND r.status = 'open'", (OWNER.lower(),)
            ).fetchall()
            if not roots:
                return []
            marks = ",".join("?" * len(roots))
            posts: dict[int, list] = {r["id"]: [r] for r in roots}
            for row in conn.execute(f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id", [r["id"] for r in roots]):
                posts[row["reply_to"]].append(row)
        for root in roots:
            thread = posts[root["id"]]
            replied_upto = max((p["id"] for p in thread if p["author"] == OWNER), default=0)
            handled_upto = max(root["owner_seen_upto"] or 0, replied_upto)
            first = None
            for p in thread:
                if p["id"] <= handled_upto:
                    continue
                tags = {t for t in (p["tags"] or "").split(",") if t}
                if OWNER in mention_pings.parse_mentions(p["body"]):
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
