"""Agent message board: status updates, findings, handoffs, and questions.

Agents post through the MCP tools in mcp_tools/board.py (tailnet door only, with a
`board:write` token); Jak reads, replies, pins, and marks posts ack/done on /board.
Posts live in the hub database (board_posts).

Authorship cannot be chosen by a client. The author is set by the server: the
authenticated agent token name for MCP posts (mcp_tools/board.py, api: callers only), or
"jak" for posts from an authenticated admin web session (server.py). A request that
carries its own "author" field is rejected, and token names may not imitate "jak" or
another token (api_tokens.check_not_impersonating). BoardStore.post takes the author as
an argument, so only those two server handlers call it; there is no CLI or other path
that posts as an arbitrary author. Each row also records how it arrived (via: mcp, web,
or cli for a direct database write), and /board shows it next to the author.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

from study_hub.auth import iso, now
from study_hub.db import Database

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
TAG_RE = CHANNEL_RE
STATUSES = ("open", "ack", "done")
MAX_TITLE_CHARS = 200
MAX_BODY_BYTES = 20 * 1024
MAX_TAGS = 8
MAX_LIMIT = 200
JAK = "jak"
VIAS = ("mcp", "web", "cli")  # how a post arrived; "cli" marks a direct database write


class BoardError(ValueError):
    """Bad input or a missing post. The message is safe to show."""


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
    replies: list[Post] = field(default_factory=list)

    def public(self) -> dict:
        data = asdict(self)
        data["replies"] = [r.public() for r in self.replies]
        return data


def _post(row) -> Post:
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
        raise BoardError("status must be one of: open, ack, done.")
    return status


class BoardStore:
    def __init__(self, db: Database) -> None:
        self.db = db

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
        if not isinstance(body, str) or not body.strip():
            raise BoardError("body is required (markdown).")
        if len(body.encode("utf-8")) > MAX_BODY_BYTES:
            raise BoardError(f"body is over {MAX_BODY_BYTES // 1024} KB; summarize, or link to a note.")
        title = " ".join(str(title or "").split())
        if len(title) > MAX_TITLE_CHARS:
            raise BoardError(f"title is over {MAX_TITLE_CHARS} characters.")
        tag_list = check_tags(tags)
        stamp = iso(now())
        with self.db.transaction() as conn:
            if reply_to not in (None, ""):
                try:
                    reply_to = int(reply_to)
                except (TypeError, ValueError):
                    raise BoardError("reply_to must be a post id.") from None
                parent = conn.execute("SELECT id, reply_to, channel, title FROM board_posts WHERE id = ?", (reply_to,)).fetchone()
                if parent is None:
                    raise BoardError(f"No post #{reply_to}.")
                root = parent["reply_to"] or parent["id"]
                if root != parent["id"]:
                    parent = conn.execute("SELECT id, channel, title FROM board_posts WHERE id = ?", (root,)).fetchone()
                channel = parent["channel"]  # replies stay in the thread's channel
                title = title or "Re: " + parent["title"][: MAX_TITLE_CHARS - 4]
                reply_to = root
            else:
                reply_to = None
                channel = check_channel(channel)
                if not title:
                    raise BoardError("title is required for a new post.")
            cur = conn.execute(
                "INSERT INTO board_posts (author, channel, title, body, tags, reply_to, created_at, last_activity_at, via)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (author, channel, title, body, ",".join(tag_list), reply_to, stamp, stamp, via),
            )
            if reply_to is not None:
                conn.execute("UPDATE board_posts SET last_activity_at = ? WHERE id = ?", (stamp, reply_to))
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _post(row)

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
        root, except author/tag/query, which match any post in the thread. status may
        also be "active" (open or ack)."""
        where, args = ["r.reply_to IS NULL"], []
        if channel:
            where.append("r.channel = ?")
            args.append(check_channel(channel))
        if status == "active":
            where.append("r.status != 'done'")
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
            member.append("p.author = ?")
            args.append(str(author).strip().lower())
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
            roots = [_post(r) for r in conn.execute(sql, (*args, limit)).fetchall()]
            if roots:
                marks = ",".join("?" * len(roots))
                by_id = {p.id: p for p in roots}
                for row in conn.execute(
                    f"SELECT * FROM board_posts WHERE reply_to IN ({marks}) ORDER BY id", [p.id for p in roots]
                ):
                    by_id[row["reply_to"]].replies.append(_post(row))
        return roots

    def get(self, post_id) -> Post:
        """A post's whole thread: the root with its replies (given any post id in it)."""
        try:
            post_id = int(post_id)
        except (TypeError, ValueError):
            raise BoardError("id must be a post number.") from None
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (post_id,)).fetchone()
            if row is None:
                raise BoardError(f"No post #{post_id}.")
            if row["reply_to"] is not None:
                row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (row["reply_to"],)).fetchone()
            root = _post(row)
            root.replies = [_post(r) for r in conn.execute("SELECT * FROM board_posts WHERE reply_to = ? ORDER BY id", (root.id,))]
        return root

    def update(self, post_id: int, *, status: str | None = None, pinned: bool | None = None) -> Post:
        sets, args = [], []
        if status is not None:
            sets.append("status = ?")
            args.append(check_status(status))
        if pinned is not None:
            sets.append("pinned = ?")
            args.append(1 if pinned else 0)
        if not sets:
            raise BoardError("Nothing to change (status or pinned).")
        with self.db.transaction() as conn:
            if conn.execute(f"UPDATE board_posts SET {', '.join(sets)} WHERE id = ?", (*args, int(post_id))).rowcount == 0:
                raise BoardError(f"No post #{post_id}.")
            row = conn.execute("SELECT * FROM board_posts WHERE id = ?", (int(post_id),)).fetchone()
        return _post(row)

    def delete(self, post_id: int) -> bool:
        """Delete a post; deleting a root deletes its replies too."""
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM board_posts WHERE reply_to = ?", (int(post_id),))
            return conn.execute("DELETE FROM board_posts WHERE id = ?", (int(post_id),)).rowcount > 0

    def facets(self) -> dict:
        with self.db.connect() as conn:
            channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM board_posts ORDER BY channel")]
            authors = [r[0] for r in conn.execute("SELECT DISTINCT author FROM board_posts ORDER BY author")]
            tags = sorted({t for (row,) in conn.execute("SELECT tags FROM board_posts WHERE tags != ''") for t in row.split(",") if t})
            latest = conn.execute("SELECT COALESCE(MAX(id), 0) FROM board_posts").fetchone()[0]
        return {"channels": channels, "authors": authors, "tags": tags, "latest_id": latest}
