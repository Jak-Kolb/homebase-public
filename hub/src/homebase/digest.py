"""the owner's board email: a daily digest and one 24 h reminder per thread, instead of a ping per post.

The owner checks /board themselves, so agents' posts no longer email them one by one (mentions.py:
jak_instant = false). Two scheduled jobs (systemd user timers, see systemd/) cover the rest:

    python -m homebase.digest digest     daily ~7:30 America/New_York: one board.digest event
    python -m homebase.digest remind     hourly 9:00-21:00: one board.reminder event listing threads
                                          that have just passed 24 h waiting on the owner, each thread once
    python -m homebase.digest preview    print the digest, send nothing

Both go out as signed events on the @mention webhook (mentions.toml), so the Grok Bot routine that
already emails the owner from user@example.com can send them. The webhook payload is kept tiny (type,
digest_id, subject, a short summary — well under 1 KB) because the routine's webhook input is size-
truncated. The full subject, text and html are stored under that digest_id (last 30, in the hub DB)
and the routine fetches them with the homebase-notes MCP tool get_digest.

Bodies in the email are cleaned of markdown, HTML-escaped, secret-scanned, and truncated to a short
explanation and a latest-progress excerpt — never raw post HTML, credentials, or long quoted text.

A thread counts as reminded once per waiting stretch (board_reminders: thread id + the post it has been
waiting since); the digest marks what it lists, so a thread is never both in the digest and reminded.
"""

from __future__ import annotations

import argparse
import html
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from homebase import approverd_client
from homebase import mentions as mention_pings
from homebase.approvals import ApprovalStore
from homebase.auth import iso, now, parse_iso
from homebase import board as board_mod
from homebase.board import BoardError, BoardStore
from homebase.config import Config
from homebase.db import Database
from homebase.secret_scan import find_secret

log = logging.getLogger("homebase.digest")

TO = "user@example.com"
try:
    TZ = ZoneInfo("America/New_York")  # the owner's time (Eastern)
except ZoneInfoNotFoundError:  # no tz database on the box
    TZ = timezone(timedelta(hours=-5))
RESULT_TAGS = ("result", "results", "finding", "findings", "handoff")
BLOCK_TAGS = ("blocked", "blocker")
NOW_TAGS = ("approval", "blocked", "blocker")
TITLE_CHARS = 90
ABOUT_CHARS = 260
EXCERPT_CHARS = 220
ASK_CHARS = 180
MAX_ITEMS = 15  # per section; the rest are counted ("and N more on the board")
STALL_HOURS = 72  # a thread waiting this long is treated as holding work up
DIGEST_KEEP = 30  # stored rendered digests/reminders (get_digest); oldest are dropped
SUMMARY_MAX = 400  # webhook summary budget; the whole payload must stay well under 1 KB

# An install / deploy / run-this ask: these wait in "Needs you now".
INSTALL_RE = re.compile(
    r"\b(install\.sh|homebase-deploy|needs one install|install command|run this command|deploy this)\b"
    r"|bash\s+\S*install\S*",
    re.I,
)
SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")
# Signals that a sentence is actually asking the owner to do something, not just mentioning them.
REQUEST_RE = re.compile(
    r"\b(please|can you|could you|would you|ok to|okay to|need you|do you want|should we|shall I|"
    r"your call|run bash|approve or|gpu idle)\b",
    re.I,
)
# @jak as running text, or a bot reporting status, is not an ask.
INCIDENTAL_JAK_RE = re.compile(
    r"(tagged @jak|@jak mention|that @jak you|or are tagged|@jak you or|threads that @jak)",
    re.I,
)
STATUS_ASK_RE = re.compile(
    r"^(thanks|thank you|done|shipped|agreed|agree on|confirmed|noted|update|fyi|approved via)\b",
    re.I,
)


# --------------------------------------------------------------------------- text cleaning (board text is untrusted)


def _title(text: str) -> str:
    text = " ".join(str(text or "").split()) or "(untitled)"
    if find_secret(text):
        return "(title hidden: it looks like it contains a credential)"
    return text if len(text) <= TITLE_CHARS else text[: TITLE_CHARS - 1] + "…"


def _age(hours: float) -> str:
    hours = max(0, int(hours))
    return f"{hours}h" if hours < 48 else f"{hours // 24}d"


def _strip_md(text: str) -> str:
    """Plain prose from a board post: drop fences, images, and markdown punctuation, keep words."""
    text = mention_pings.FENCE_RE.sub("\n", text or "")
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = mention_pings.CODE_SPAN_RE.sub(lambda m: m.group(0).strip("`"), text)
    text = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"^>\s?", "", text, flags=re.M)
    text = re.sub(r"^[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"^\d+\.\s+", "", text, flags=re.M)
    text = re.sub(r"[*_~]{1,3}", "", text)
    text = text.replace("`", "")
    return " ".join(text.split())


def _safe_text(text: str, limit: int, sentences: int = 2) -> str:
    """A short plain excerpt: secret-scanned, markdown stripped, truncated. Empty if nothing safe remains."""
    if find_secret(text or ""):
        return "(hidden: it looks like it contains a credential)"
    plain = _strip_md(text or "")
    if find_secret(plain):
        return "(hidden: it looks like it contains a credential)"
    # Long quoted runs are the usual shape of a pasted held-out sentence; drop them.
    plain = re.sub(r"[\"“][^\"”]{40,}[\"”]", " ", plain)
    plain = " ".join(plain.split())
    if not plain:
        return ""
    parts = [p.strip() for p in SENT_SPLIT.split(plain) if p.strip()]
    out = " ".join(parts[: max(1, sentences)])
    if len(out) > limit:
        cut = out[: limit - 1]
        out = (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"
    return out


def _hours_since(stamp: str | None, at: datetime) -> float:
    dt = parse_iso(stamp)
    if dt is None:
        return 0
    return max(0.0, (at - dt).total_seconds() / 3600)


def _when(stamp: str | None, at: datetime) -> str:
    """'5h ago (Mon 3:11 PM ET)' — times in America/New_York."""
    dt = parse_iso(stamp)
    if dt is None:
        return "at an unknown time"
    ago = _age(_hours_since(stamp, at)) + " ago"
    local = dt.astimezone(TZ)
    return f"{ago} ({local.strftime('%a %-I:%M %p')} ET)"


def _board_url(notifier) -> str:
    return (getattr(notifier, "board_url", None) or "https://homebase.example.com/board").rstrip("/")


def _tags_of(post) -> set[str]:
    tags = getattr(post, "tags", None)
    if tags is None and isinstance(post, dict):
        tags = [t for t in (post.get("tags") or "").split(",") if t]
    return {t for t in (tags or []) if t}


def _body_of(post) -> str:
    return getattr(post, "body", None) or (post.get("body") if isinstance(post, dict) else "") or ""


# --------------------------------------------------------------------------- priority
#
# Deterministic rules (no LLM). Each item is placed in exactly one tier:
#
#   (a) Needs you now — blockers, approvals, and decisions holding up work.
#       True if ANY of: it is an Approvals-inbox request or an approverd proposal;
#       any post in the thread is tagged approval, blocked, or blocker (or the
#       waiting reason is #approval); the title or unanswered ask looks like an
#       install/deploy/run-this command; or the thread has been waiting on the owner
#       for 72 hours or more (stalled).
#       Sort: blocked, then approvals/proposals, then install commands, then
#       stalled threads, then the rest; oldest wait first inside each group.
#
#   (b) Needs you soon — everything else waiting on the owner (the /board strip rule:
#       @jak, or a question / approval / handoff tag, unanswered for 24h+),
#       oldest wait first.
#
#   (c) FYI and progress — recent results, findings, and handoffs that are not
#       already in (a) or (b), newest activity first.
#
# A thread appears in at most one of (a)/(b)/(c). Recent results for a waiting
# thread are folded into that thread's "latest progress" line. "Bot progress,
# last 24h" lists the same results again, grouped by bot (one line per thread
# per bot).


def _is_install(title: str, ask: str, bodies: list[str]) -> bool:
    """True only if the title, the extracted ask, or a sentence that is actually asking the owner
    looks like an install/deploy command — not if some later status post merely mentions install.sh."""
    if any(INSTALL_RE.search(s or "") for s in (title, ask)):
        return True
    for body in bodies:
        for sentence in (x.strip() for x in SENT_SPLIT.split(body or "") if x.strip()):
            if _ask_score(sentence) >= 2 and INSTALL_RE.search(sentence) and board_mod.OWNER in mention_pings.parse_mentions(sentence):
                return True
    return False


def _tier(item: dict) -> str:
    tags = set(item.get("tags") or [])
    if item.get("kind") in ("egress", "oauth", "proposal"):
        return "now"
    if item.get("blocked") or tags & set(NOW_TAGS) or item.get("reason") == "#approval":
        return "now"
    if item.get("install"):
        return "now"
    if item.get("waiting") and item.get("hours", 0) >= STALL_HOURS:
        return "now"
    if item.get("waiting"):
        return "soon"
    return "fyi"


def _now_rank(item: dict) -> tuple:
    if item.get("blocked"):
        group = 0
    elif item.get("kind") in ("egress", "oauth", "proposal") or item.get("reason") == "#approval" or "approval" in (item.get("tags") or []):
        group = 1
    elif item.get("install"):
        group = 2
    elif item.get("waiting") and item.get("hours", 0) >= STALL_HOURS:
        group = 3
    else:
        group = 4
    return (group, -int(item.get("hours") or 0), item.get("thread_id") or item.get("approval_id") or 0)


# --------------------------------------------------------------------------- "what you need to do"


def _ask_score(sentence: str) -> int:
    """How much a sentence looks like a real request to the owner. 0 = ignore."""
    s = sentence.strip()
    if not s:
        return 0
    mentions = mention_pings.parse_mentions(s)
    if mentions and board_mod.OWNER not in mentions:
        return 0  # a question or note for another agent, not the owner
    if re.search(r"\beach of you\b", s, re.I) and board_mod.OWNER not in mentions:
        return 0
    if INCIDENTAL_JAK_RE.search(s) and "?" not in s and not REQUEST_RE.search(s):
        return 0
    cleaned = re.sub(r"(?<![\w@])@jak\b[:,]?\s*", "", s, flags=re.I).strip()
    if STATUS_ASK_RE.search(cleaned):
        return 0
    addressed = board_mod.OWNER in mentions
    if "?" in s:
        return 5 if addressed else 3
    if REQUEST_RE.search(s):
        return 4 if addressed else 2
    if addressed and INSTALL_RE.search(s):
        return 4
    if addressed and len(cleaned) >= 80:
        return 1  # a substantial note to the owner, not a short ping
    return 0


def _jak_ask(posts, since_id: int | None = None) -> str:
    """A short ask pulled from text addressed to @jak, a question, or an install command."""
    posts = list(posts or [])
    if since_id is not None:
        head = [p for p in posts if getattr(p, "id", None) == since_id]
        later = list(reversed([p for p in posts if (getattr(p, "id", 0) or 0) > since_id]))
        earlier = [p for p in posts if (getattr(p, "id", 0) or 0) < since_id]
        posts = head + later + earlier
    best, best_sc = "", 0
    for p in posts:
        for sentence in (x.strip() for x in SENT_SPLIT.split(_body_of(p)) if x.strip()):
            sc = _ask_score(sentence)
            if sc > best_sc:
                best, best_sc = sentence, sc
        if best_sc >= 4:
            break
    if best_sc < 2 or not best:
        return ""
    text = _safe_text(best, ASK_CHARS, sentences=2)
    text = re.sub(r"(?<![\w@])@jak\b[:,]?\s*", "", text, flags=re.I).strip(" -–:")
    return text


def _default_ask(item: dict) -> str:
    kind, subject = item.get("kind"), item.get("subject") or item.get("title") or "this"
    if kind == "egress":
        return f"Approve or deny egress to {subject}."
    if kind == "oauth":
        return f"Approve or deny the {subject} sign-in."
    if kind == "proposal":
        return "Approve or deny this proposal."
    if item.get("reason") == "#approval" or "approval" in (item.get("tags") or []):
        return "Approve or deny this request."
    if item.get("install"):
        return "Run the install command, or say no."
    if item.get("reason") == "#handoff" or "handoff" in (item.get("tags") or []):
        return "Review this handoff and reply or mark it done."
    if item.get("waiting"):
        return "Reply, mark it seen for yourself, or mark it done to archive it."
    return ""


def _ask_line(item: dict, posts, since_id: int | None = None) -> str:
    pulled = _jak_ask(posts, since_id) if item.get("waiting") or item.get("kind") == "thread" else ""
    if pulled and item.get("waiting"):
        if len(re.sub(r"[^\w]+", "", pulled)) < 4:
            pulled = ""
        else:
            return pulled if pulled.endswith((".", "?", "!")) else pulled + "."
    return _default_ask(item)


# --------------------------------------------------------------------------- items


def _thread_item(board: BoardStore, waiting: dict | None, thread_id: int, at: datetime, recent: list[dict] | None = None) -> dict | None:
    try:
        root = board.get(thread_id)
    except BoardError:
        return None
    posts = [root, *root.replies]
    last = posts[-1]
    tags = set()
    for p in posts:
        tags |= _tags_of(p)
    since = waiting or {}
    jak_idx = max((i for i, p in enumerate(posts) if p.author == board_mod.OWNER), default=-1)
    tail = posts[jak_idx + 1 :]
    unanswered = tail or posts
    if waiting:
        unanswered = [p for p in unanswered if p.id >= waiting["post_id"]]
    about = _safe_text(_body_of(root), ABOUT_CHARS, sentences=2)
    excerpt = _safe_text(_body_of(last), EXCERPT_CHARS, sentences=2) if last.id != root.id else ""
    hours = since.get("hours")
    if hours is None:
        hours = int(_hours_since(last.created_at, at))
    thread_recent = [r for r in (recent or []) if r["thread_id"] == root.id]
    item = {
        "kind": "thread",
        "key": f"thread:{root.id}",
        "thread_id": root.id,
        "post_id": since.get("post_id") or root.id,  # waiting-since, for reminder de-dupe
        "latest_id": last.id,
        "title": root.title,
        "channel": root.channel,
        "tags": sorted(tags),
        "reason": since.get("reason") or "",
        "waiting": bool(waiting),
        "hours": hours,
        "about": about,
        "last_author": last.author,
        "last_when": _when(last.created_at, at),
        "reply_count": len(root.replies),
        "excerpt": excerpt if last.author != board_mod.OWNER else "",
        "recent_count": len(thread_recent),
        "blocked": bool(tags & set(BLOCK_TAGS)),
        "status": root.status,
    }
    # Only the title and posts the owner has not answered count as an install ask — an older
    # root that mentions someone else's install.sh must not bump this thread to "now".
    item["install"] = _is_install(root.title, "", [_body_of(p) for p in unanswered])
    item["ask"] = _ask_line(item, unanswered, since.get("post_id"))
    item["tier"] = _tier(item)
    return item


def _approval_item(a, at: datetime, approvals_url: str) -> dict:
    hours = int(_hours_since(a.last_asked_at or a.created_at, at))
    item = {
        "kind": a.kind,  # egress | oauth
        "key": f"approval:{a.id}",
        "approval_id": a.id,
        "thread_id": None,
        "post_id": None,
        "latest_id": None,
        "title": f"{a.kind}: {a.subject}",
        "subject": a.subject,
        "channel": "approvals",
        "tags": ["approval"],
        "reason": "#approval",
        "waiting": True,
        "hours": hours,
        "about": f"Asked by {a.requester} ({a.asks}×). Open in the Approvals inbox.",
        "last_author": a.requester,
        "last_when": _when(a.last_asked_at or a.created_at, at),
        "reply_count": 0,
        "excerpt": "",
        "ask": "",
        "install": False,
        "blocked": False,
        "href": approvals_url,
        "recent_count": 0,
    }
    item["ask"] = _default_ask(item)
    item["tier"] = _tier(item)
    return item


def _proposal_item(p: dict, at: datetime, approvals_url: str) -> dict:
    title = p.get("title") or p.get("summary") or p.get("kind") or "proposal"
    agent = p.get("agent") or p.get("requester") or "?"
    hours = int(_hours_since(p.get("created_at") or p.get("updated_at"), at))
    item = {
        "kind": "proposal",
        "key": f"proposal:{p.get('id', title)}",
        "approval_id": p.get("id"),
        "thread_id": None,
        "post_id": None,
        "latest_id": None,
        "title": f"Proposal: {title}",
        "subject": title,
        "channel": "approvals",
        "tags": ["approval"],
        "reason": "#approval",
        "waiting": True,
        "hours": hours,
        "about": f"From {agent}. Open in the Approvals inbox.",
        "last_author": agent,
        "last_when": _when(p.get("created_at") or p.get("updated_at"), at),
        "reply_count": 0,
        "excerpt": "",
        "ask": "Approve or deny this proposal.",
        "install": False,
        "blocked": False,
        "href": approvals_url,
        "recent_count": 0,
    }
    item["tier"] = _tier(item)
    return item


def _progress_line(item: dict) -> str:
    n = item.get("reply_count") or 0
    replies = f"{n} repl" + ("y" if n == 1 else "ies")
    if n == 0 and item.get("kind") != "thread":
        who = item.get("last_author") or "someone"
        return f"Last activity: {who}, {item.get('last_when') or ''}."
    who = item.get("last_author") or "someone"
    line = f"Latest: {who}, {item.get('last_when') or ''} ({replies})"
    if item.get("recent_count"):
        line += f"; {item['recent_count']} result" + ("s" if item["recent_count"] != 1 else "") + " in the last 24h"
    line += "."
    if item.get("excerpt"):
        line += " " + item["excerpt"]
    return line


# --------------------------------------------------------------------------- render


def _esc(value) -> str:
    return html.escape(str(value or ""), quote=True)


def _summary(items: list[dict], bot_n: int, at: datetime, kind: str) -> str:
    now_n = sum(1 for i in items if i["tier"] == "now")
    soon_n = sum(1 for i in items if i["tier"] == "soon")
    n_install = sum(1 for i in items if i.get("install") and i["tier"] == "now")
    n_appr = sum(1 for i in items if i.get("kind") in ("egress", "oauth", "proposal") or i.get("reason") == "#approval")
    n_dec = now_n - n_install - n_appr
    if n_dec < 0:
        n_dec = 0
    bits = []
    if n_install:
        bits.append(f"{n_install} install command" + ("s" if n_install != 1 else ""))
    if n_appr:
        bits.append(f"{n_appr} approval" + ("s" if n_appr != 1 else ""))
    if n_dec:
        bits.append(f"{n_dec} decision" + ("s" if n_dec != 1 else ""))
    if not bits and (now_n + soon_n):
        bits.append(f"{now_n + soon_n} item" + ("s" if now_n + soon_n != 1 else "") + " waiting")
    waiting = "You have " + " and ".join(bits) + " waiting" if bits else "Nothing is waiting on you"
    if soon_n and now_n and bits:
        waiting += f", plus {soon_n} more to look at soon"
    bots = f"the bots posted {bot_n} result" + ("s" if bot_n != 1 else "") + " in the last 24 hours" if bot_n else "no new bot results in the last 24 hours"
    if kind == "reminder":
        n = len(items)
        waiting = f"{n} thread" + ("s have" if n != 1 else " has") + " waited on you for 24 hours or more"
    return waiting[0].upper() + waiting[1:] + "; " + bots + "."


def _subject(items: list[dict], bot_n: int, kind: str) -> str:
    now_n = sum(1 for i in items if i["tier"] == "now")
    soon_n = sum(1 for i in items if i["tier"] == "soon")
    if kind == "reminder":
        if len(items) == 1:
            return "homebase: waiting on you 24h+: " + _title(items[0]["title"])
        return f"homebase: {len(items)} threads waiting on you 24h+"
    bits = []
    if now_n:
        bits.append(f"{now_n} need you now")
    if soon_n:
        bits.append(f"{soon_n} soon")
    if bot_n:
        bits.append(f"{bot_n} new results")
    if not bits:
        return "homebase digest: nothing waiting"
    return "homebase: " + ", ".join(bits)


def _item_text(item: dict, url: str) -> list[str]:
    title = _title(item["title"])
    ident = f"#{item['thread_id']} {title}" if item.get("thread_id") else title
    chan = f"[{item['channel']}]" if item.get("channel") else ""
    age = _age(item.get("hours") or 0)
    lines = [f"- {ident} {chan} · {age}".replace("  ", " ")]
    if item.get("about"):
        lines.append(f"  What it is: {item['about']}")
    lines.append(f"  Progress: {_progress_line(item)}")
    if item.get("ask"):
        lines.append(f"  What you need to do: {item['ask']}")
    if item.get("href"):
        lines.append(f"  Open approvals: {item['href']}")
    else:
        tid, lid = item.get("thread_id"), item.get("latest_id")
        if tid:
            lines.append(f"  Thread: {url}#post-{tid}")
            if lid and lid != tid:
                lines.append(f"  Latest reply: {url}#post-{lid}")
    return lines


def _render_text(header: str, summary: str, sections: list[tuple[str, list[dict]]], bot_groups: list[tuple[str, list[dict]]], url: str, note: str = "") -> str:
    lines = [header, "", summary, ""]
    for name, items in sections:
        if not items:
            continue
        lines.append(f"{name} ({len(items)})")
        for it in items[:MAX_ITEMS]:
            lines.extend(_item_text(it, url))
        if len(items) > MAX_ITEMS:
            lines.append(f"  …and {len(items) - MAX_ITEMS} more on the board.")
        lines.append("")
    if bot_groups:
        total = sum(len(g) for _, g in bot_groups)
        lines.append(f"Bot progress, last 24h ({total})")
        for author, items in bot_groups:
            lines.append(f"  {author}:")
            for it in items[:MAX_ITEMS]:
                ident = f"#{it['thread_id']} {_title(it['title'])}" if it.get("thread_id") else _title(it["title"])
                extra = f" ({it['n']} updates)" if it.get("n", 1) > 1 else ""
                excerpt = f" — {it['excerpt']}" if it.get("excerpt") else ""
                lines.append(f"    - {ident}{extra}{excerpt}")
                if it.get("thread_id"):
                    lines.append(f"      {url}#post-{it.get('latest_id') or it['thread_id']}")
            lines.append("")
    if note:
        lines.append(note)
        lines.append("")
    lines.append(f"Board: {url}")
    return "\n".join(lines).rstrip() + "\n"


def _badge(tier: str) -> str:
    # Solid, high-contrast pills so "NOW" / "SOON" stay readable on Gmail and mobile.
    colors = {
        "now": ("#9f1239", "#fff"),
        "soon": ("#9a3412", "#fff"),
        "fyi": ("#166534", "#fff"),
    }
    bg, fg = colors.get(tier, ("#334155", "#fff"))
    label = {"now": "NOW", "soon": "SOON", "fyi": "FYI"}.get(tier, tier.upper())
    return (
        f'<span style="display:inline-block;padding:2px 8px;border-radius:4px;background:{bg};'
        f'color:{fg};font-size:11px;font-weight:700;letter-spacing:0.04em;line-height:16px;">{label}</span>'
    )


def _card_html(item: dict, url: str) -> str:
    border = {"now": "#e11d48", "soon": "#ea580c", "fyi": "#16a34a"}.get(item["tier"], "#cbd5e1")
    title = _title(item["title"])
    ident = f"#{item['thread_id']} {title}" if item.get("thread_id") else title
    meta = []
    if item.get("channel"):
        meta.append(_esc(item["channel"]))
    meta.append(_esc(_age(item.get("hours") or 0)))
    if item.get("reason"):
        meta.append(_esc(item["reason"]))
    meta_html = " · ".join(f'<span style="color:#475569;font-size:12px;">{m}</span>' for m in meta)
    rows = []
    if item.get("about"):
        rows.append(("What it is", item["about"]))
    rows.append(("Progress", _progress_line(item)))
    if item.get("ask"):
        rows.append(("What you need to do", item["ask"]))
    body = ""
    for label, value in rows:
        weight = "700" if label == "What you need to do" else "600"
        color = "#9f1239" if label == "What you need to do" else "#334155"
        body += (
            f'<tr><td style="padding:8px 0 0 0;font-family:Arial,Helvetica,sans-serif;font-size:14px;line-height:1.5;color:#1e293b;">'
            f'<span style="display:block;font-size:11px;font-weight:{weight};letter-spacing:0.04em;text-transform:uppercase;color:{color};margin-bottom:2px;">{_esc(label)}</span>'
            f"{_esc(value)}</td></tr>"
        )
    if item.get("href"):
        links = f'<a href="{_esc(item["href"])}" style="color:#1d4ed8;font-weight:600;text-decoration:none;">Open approvals</a>'
    else:
        tid, lid = item.get("thread_id"), item.get("latest_id")
        parts = []
        if tid:
            parts.append(f'<a href="{_esc(url)}#post-{int(tid)}" style="color:#1d4ed8;font-weight:600;text-decoration:none;">Open thread</a>')
        if lid and lid != tid:
            parts.append(f'<a href="{_esc(url)}#post-{int(lid)}" style="color:#1d4ed8;font-weight:600;text-decoration:none;">Latest reply</a>')
        links = " · ".join(parts)
    return f"""
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 12px 0;border:1px solid #e2e8f0;border-left:4px solid {border};border-radius:8px;background:#ffffff;">
  <tr><td style="padding:14px 16px 16px 16px;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
      <tr>
        <td style="font-family:Arial,Helvetica,sans-serif;">{_badge(item['tier'])}</td>
        <td align="right" style="font-family:Arial,Helvetica,sans-serif;">{meta_html}</td>
      </tr>
    </table>
    <p style="margin:8px 0 0 0;font-family:Arial,Helvetica,sans-serif;font-size:17px;line-height:1.3;font-weight:700;color:#0f172a;">{_esc(ident)}</p>
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{body}</table>
    <p style="margin:10px 0 0 0;font-family:Arial,Helvetica,sans-serif;font-size:13px;">{links}</p>
  </td></tr>
</table>"""


def _section_html(name: str, items: list[dict], url: str) -> str:
    if not items:
        return ""
    extra = ""
    shown = items[:MAX_ITEMS]
    if len(items) > MAX_ITEMS:
        extra = f'<p style="margin:0 0 16px 0;font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#475569;">…and {len(items) - MAX_ITEMS} more on the board.</p>'
    cards = "".join(_card_html(it, url) for it in shown)
    return f"""
<tr><td style="padding:8px 24px 0 24px;font-family:Arial,Helvetica,sans-serif;">
  <p style="margin:16px 0 10px 0;font-size:13px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:#334155;">{_esc(name)} ({len(items)})</p>
  {cards}{extra}
</td></tr>"""


def _bot_html(groups: list[tuple[str, list[dict]]], url: str) -> str:
    if not groups:
        return ""
    total = sum(len(g) for _, g in groups)
    blocks = ""
    for author, items in groups:
        rows = ""
        for it in items[:MAX_ITEMS]:
            ident = f"#{it['thread_id']} {_title(it['title'])}" if it.get("thread_id") else _title(it["title"])
            extra = f" ({it['n']} updates)" if it.get("n", 1) > 1 else ""
            excerpt = f'<div style="margin:4px 0 0 0;color:#334155;font-size:13px;line-height:1.45;">{_esc(it["excerpt"])}</div>' if it.get("excerpt") else ""
            href = f"{url}#post-{int(it.get('latest_id') or it.get('thread_id') or 0)}" if it.get("thread_id") else url
            rows += (
                f'<tr><td style="padding:8px 0;border-top:1px solid #e2e8f0;font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#0f172a;">'
                f'<a href="{_esc(href)}" style="color:#1d4ed8;font-weight:600;text-decoration:none;">{_esc(ident)}</a>{_esc(extra)}{excerpt}</td></tr>'
            )
        blocks += f"""
        <p style="margin:12px 0 0 0;font-family:Arial,Helvetica,sans-serif;font-size:14px;font-weight:700;color:#0f172a;">{_esc(author)}</p>
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0">{rows}</table>"""
    return f"""
<tr><td style="padding:8px 24px 8px 24px;font-family:Arial,Helvetica,sans-serif;">
  <p style="margin:16px 0 6px 0;font-size:13px;font-weight:700;letter-spacing:0.06em;text-transform:uppercase;color:#334155;">Bot progress, last 24h ({total})</p>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:8px;background:#f8fafc;">
    <tr><td style="padding:4px 16px 12px 16px;">{blocks}</td></tr>
  </table>
</td></tr>"""


def _render_html(header: str, summary: str, sections: list[tuple[str, list[dict]]], bot_groups: list[tuple[str, list[dict]]], url: str, note: str = "") -> str:
    sections_html = "".join(_section_html(name, items, url) for name, items in sections)
    note_html = ""
    if note:
        note_html = f'<tr><td style="padding:8px 24px;font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#475569;">{_esc(note)}</td></tr>'
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(header)}</title>
</head>
<body style="margin:0;padding:0;background:#f1f5f9;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f9;">
    <tr><td align="center" style="padding:16px 8px;">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="width:100%;max-width:600px;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
        <tr><td style="padding:18px 24px 14px 24px;background:#0f172a;">
          <p style="margin:0;font-family:Arial,Helvetica,sans-serif;font-size:12px;letter-spacing:0.08em;text-transform:uppercase;color:#94a3b8;">homebase board</p>
          <p style="margin:4px 0 0 0;font-family:Arial,Helvetica,sans-serif;font-size:22px;line-height:1.3;font-weight:700;color:#ffffff;">{_esc(header)}</p>
        </td></tr>
        <tr><td style="padding:16px 24px 8px 24px;font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.55;color:#0f172a;background:#f8fafc;border-bottom:1px solid #e2e8f0;">
          {_esc(summary)}
        </td></tr>
        {sections_html}
        {_bot_html(bot_groups, url)}
        {note_html}
        <tr><td style="padding:16px 24px 24px 24px;font-family:Arial,Helvetica,sans-serif;font-size:13px;color:#475569;">
          <a href="{_esc(url)}" style="color:#1d4ed8;font-weight:600;text-decoration:none;">Open the board</a>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body>
</html>
"""


# --------------------------------------------------------------------------- build / send


def _ensure_table(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS board_reminders (thread_id INTEGER NOT NULL, since_post_id INTEGER NOT NULL,"
            " sent_at TEXT NOT NULL, via TEXT NOT NULL, PRIMARY KEY (thread_id, since_post_id))"
        )


def _clip_summary(summary: str) -> str:
    summary = " ".join((summary or "").split())
    if len(summary) > SUMMARY_MAX:
        cut = summary[: SUMMARY_MAX - 1]
        summary = (cut.rsplit(" ", 1)[0] if " " in cut else cut) + "…"
    return summary


def _ensure_digest_store(db: Database) -> None:
    with db.transaction() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS board_digests ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "kind TEXT NOT NULL,"
            "subject TEXT NOT NULL,"
            "summary TEXT NOT NULL,"
            "text TEXT NOT NULL,"
            "html TEXT NOT NULL,"
            "created_at TEXT NOT NULL)"
        )


def save_digest(db: Database, kind: str, subject: str, summary: str, text: str, html: str) -> int:
    """Store a rendered digest or reminder and return its digest_id. Keeps only the newest DIGEST_KEEP."""
    _ensure_digest_store(db)
    summary = _clip_summary(summary)
    stamp = iso(now())
    with db.transaction() as conn:
        cur = conn.execute(
            "INSERT INTO board_digests (kind, subject, summary, text, html, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (kind, subject, summary, text or "", html or "", stamp),
        )
        digest_id = int(cur.lastrowid)
        old = [r[0] for r in conn.execute(
            "SELECT id FROM board_digests ORDER BY id DESC LIMIT -1 OFFSET ?", (DIGEST_KEEP,)
        )]
        if old:
            conn.execute(f"DELETE FROM board_digests WHERE id IN ({','.join('?' * len(old))})", old)
    return digest_id


def load_digest(db: Database, digest_id) -> dict | None:
    """{kind, subject, summary, text, html, created_at} for one stored digest, or None if missing or expired."""
    try:
        digest_id = int(digest_id)
    except (TypeError, ValueError):
        return None
    _ensure_digest_store(db)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT kind, subject, summary, text, html, created_at FROM board_digests WHERE id = ?",
            (digest_id,),
        ).fetchone()
    if row is None:
        return None
    return {k: row[k] for k in row.keys()}


def mail_event(kind: str, digest_id: int, subject: str, summary: str) -> dict:
    """The tiny webhook payload: type, digest_id, subject, summary. No text or html."""
    return {"type": kind, "digest_id": int(digest_id), "subject": subject, "summary": _clip_summary(summary)}


def _reminded(db: Database) -> set[tuple[int, int]]:
    with db.connect() as conn:
        return {(r[0], r[1]) for r in conn.execute("SELECT thread_id, since_post_id FROM board_reminders")}


def _mark(db: Database, items: list[dict], via: str) -> None:
    stamp = iso(now())
    with db.transaction() as conn:
        for w in items:
            if w.get("thread_id") is None or w.get("post_id") is None:
                continue
            conn.execute("INSERT OR IGNORE INTO board_reminders VALUES (?, ?, ?, ?)", (w["thread_id"], w["post_id"], stamp, via))


def _recent_results(db: Database, since: datetime) -> list[dict]:
    """Result / finding / handoff posts since `since`, agents only, in id order (may repeat a thread)."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT p.id, p.author, p.tags, p.body, p.created_at, COALESCE(p.reply_to, p.id) AS root, r.title AS root_title,"
            " r.channel AS channel FROM board_posts p JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
            " WHERE p.created_at >= ? AND p.author != ? AND COALESCE(r.audience, 'board') = 'board' ORDER BY p.id",
            (iso(since), board_mod.OWNER),
        ).fetchall()
    out = []
    for r in rows:
        tags = [t for t in (r["tags"] or "").split(",") if t in RESULT_TAGS]
        if tags:
            out.append({"post_id": r["id"], "thread_id": r["root"], "title": r["root_title"], "channel": r["channel"],
                        "author": r["author"], "kind": tags[0], "body": r["body"], "created_at": r["created_at"]})
    return out


def _approval_thread_ids(db: Database) -> list[int]:
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT r.id FROM board_posts p JOIN board_posts r ON r.id = COALESCE(p.reply_to, p.id)"
            " WHERE r.status != 'done' AND (',' || p.tags || ',') LIKE '%,approval,%' ORDER BY r.id"
        ).fetchall()
    return [r[0] for r in rows]


def _proposals(cfg: Config) -> tuple[list[dict], str | None]:
    try:
        reply = approverd_client.call(cfg.approverd_socket, {"op": "list", "status": "pending"}, timeout=5)
    except approverd_client.ApproverdError as exc:
        return [], str(exc)
    except OSError as exc:
        return [], type(exc).__name__
    return [p for p in reply.get("proposals") or [] if str(p.get("status", "pending")) == "pending"], None


def _bot_groups(recent: list[dict], at: datetime) -> list[tuple[str, list[dict]]]:
    """Results and handoffs in the last 24h, grouped by bot, one entry per thread (progress combined)."""
    by_bot: dict[str, dict[int, dict]] = {}
    for r in recent:
        bucket = by_bot.setdefault(r["author"], {})
        rec = bucket.get(r["thread_id"])
        excerpt = _safe_text(r.get("body") or "", EXCERPT_CHARS, sentences=2)
        if rec is None:
            bucket[r["thread_id"]] = {
                "thread_id": r["thread_id"], "title": r["title"], "channel": r["channel"],
                "latest_id": r["post_id"], "excerpt": excerpt, "n": 1, "kind": r["kind"],
            }
        else:
            rec["n"] += 1
            rec["latest_id"] = r["post_id"]
            if excerpt:
                rec["excerpt"] = excerpt
    groups = []
    for author, threads in sorted(by_bot.items(), key=lambda kv: (-sum(t["n"] for t in kv[1].values()), kv[0])):
        items = sorted(threads.values(), key=lambda t: t["latest_id"], reverse=True)
        groups.append((mention_pings.label(author), items))
    return groups


def _collect(db: Database, cfg: Config | None, notifier, at: datetime, proposals=None, waiting_only: list[dict] | None = None) -> tuple[list[dict], list[dict], list[tuple[str, list[dict]]], str | None, list[dict]]:
    board = BoardStore(db, mentions=notifier or False)
    url = _board_url(notifier)
    base = url.rsplit("/board", 1)[0]
    approvals_url = base + "/approvals"
    waiting = waiting_only if waiting_only is not None else board.waiting_on_jak(at)
    recent = [] if waiting_only is not None else _recent_results(db, at - timedelta(hours=24))
    items_by_key: dict[str, dict] = {}

    def add(item: dict | None) -> None:
        if not item:
            return
        prev = items_by_key.get(item["key"])
        if prev is None or (item.get("waiting") and not prev.get("waiting")) or (item["tier"] == "now" and prev["tier"] != "now"):
            items_by_key[item["key"]] = item
        elif prev is not None and item.get("recent_count"):
            prev["recent_count"] = max(prev.get("recent_count") or 0, item["recent_count"])

    for w in waiting:
        add(_thread_item(board, w, w["thread_id"], at, recent))
    if waiting_only is None:
        inbox = ApprovalStore(db).list("pending", 50)
        if proposals is None:
            proposals = _proposals(cfg) if cfg is not None else ([], None)
        props, props_err = proposals
        for a in inbox:
            add(_approval_item(a, at, approvals_url))
        for p in props:
            add(_proposal_item(p, at, approvals_url))
        for tid in _approval_thread_ids(db):
            add(_thread_item(board, next((w for w in waiting if w["thread_id"] == tid), None), tid, at, recent))
        # Result threads that are not already in the digest as waiting/approval items.
        for tid in dict.fromkeys(r["thread_id"] for r in recent):
            if f"thread:{tid}" not in items_by_key:
                add(_thread_item(board, None, tid, at, recent))
    else:
        props_err = None
    items = list(items_by_key.values())
    bot_groups = _bot_groups(recent, at)
    return items, waiting, bot_groups, props_err, recent


def _sections(items: list[dict]) -> list[tuple[str, list[dict]]]:
    now_items = sorted((i for i in items if i["tier"] == "now"), key=_now_rank)
    soon_items = sorted((i for i in items if i["tier"] == "soon"), key=lambda i: (-int(i.get("hours") or 0), i.get("thread_id") or 0))
    fyi_items = sorted((i for i in items if i["tier"] == "fyi"), key=lambda i: (-int(i.get("latest_id") or 0), i.get("thread_id") or 0))
    return [
        ("Needs you now", now_items),
        ("Needs you soon", soon_items),
        ("FYI and progress", fyi_items),
    ]


def build(db: Database, cfg: Config | None, notifier, at: datetime | None = None, proposals=None) -> dict:
    """The digest as {subject, text, html, waiting, results, approvals, ...}. proposals: (list, error) to skip approverd."""
    at = at or now()
    url = _board_url(notifier)
    items, waiting, bot_groups, props_err, recent = _collect(db, cfg, notifier, at, proposals=proposals)
    sections = _sections(items)
    header = f"Digest for {at.astimezone(TZ).strftime('%A, %b %-d')}"
    summary = _summary(items, len(recent), at, "digest")
    note = f"(Proposals could not be read: {props_err[:120]})" if props_err else ""
    text = _render_text(header, summary, sections, bot_groups, url, note)
    html_body = _render_html(header, summary, sections, bot_groups, url, note)
    n_appr = sum(1 for i in items if i.get("kind") in ("egress", "oauth", "proposal") or i.get("reason") == "#approval")
    return {
        "subject": _subject(items, len(recent), "digest"),
        "text": text,
        "html": html_body,
        "waiting": waiting,
        "results": recent,
        "items": items,
        "approvals": n_appr,
        "board_url": url,
        "summary": summary,
    }


def _subject_for_send(subject: str, test: bool) -> str:
    if test and not str(subject).startswith("[Test]"):
        return "[Test] " + subject
    return subject


def digest_event(d: dict, test: bool = False, *, db: Database | None = None) -> dict:
    """Slim board.digest webhook payload. Stores the full text/html when db is given."""
    subject = _subject_for_send(d["subject"], test)
    summary = d.get("summary") or ""
    digest_id = d.get("digest_id")
    if digest_id is None:
        if db is None:
            raise ValueError("digest_event needs a db (to store the body) or a digest_id")
        digest_id = save_digest(db, "digest", subject, summary, d.get("text") or "", d.get("html") or "")
    return mail_event("board.digest", digest_id, subject, summary)


def reminder(db: Database, notifier, at: datetime | None = None) -> dict | None:
    """The board.reminder event for threads that waited on the owner 24 h+ and were never reminded or digested."""
    at = at or now()
    _ensure_table(db)
    done = _reminded(db)
    due = [w for w in BoardStore(db, mentions=notifier or False).waiting_on_jak(at) if (w["thread_id"], w["post_id"]) not in done]
    if not due:
        return None
    url = _board_url(notifier)
    items, _, bot_groups, _, recent = _collect(db, None, notifier, at, proposals=([], None), waiting_only=due)
    # Reminders are always "needs you" of some kind; keep the computed tier so installs still show as NOW.
    sections = _sections(items) if any(i["tier"] == "now" for i in items) else [("Needs you soon", items)]
    # If every due item was classified FYI (shouldn't happen for waiting threads), still show them.
    if not any(s[1] for s in sections):
        sections = [("Needs you soon", items)]
    header = "Waiting on you for 24 hours+"
    summary = _summary(items, len(recent), at, "reminder")
    note = "One reminder per thread; they stay in the daily digest until answered."
    text = _render_text(header, summary, sections, bot_groups, url, note)
    html_body = _render_html(header, summary, sections, bot_groups, url, note)
    subject = _subject(items, 0, "reminder")
    return {"subject": subject, "summary": summary, "text": text, "html": html_body,
            "threads": [w["thread_id"] for w in due], "url": url, "_due": due}


def _open() -> tuple[Config, Database, object]:
    cfg = Config.from_env()
    return cfg, Database(cfg.db_path), mention_pings.load()


def _print_event(subject: str, text: str, html_body: str | None, html_out: str | None) -> None:
    print("Subject: " + subject + "\n\n" + text)
    if html_out and html_body is not None:
        from pathlib import Path
        path = Path(html_out).expanduser()
        path.write_text(html_body, encoding="utf-8")
        print(f"(wrote HTML to {path})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="python -m homebase.digest", description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("digest", "remind", "preview", "seed"),
                    help="digest: send the daily digest; remind: send due 24 h reminders; preview: print only;"
                         " seed: mark every thread waiting now as reminded (no email)")
    ap.add_argument("--dry-run", action="store_true", help="print the event instead of sending it")
    ap.add_argument("--test", action="store_true", help="prefix the subject with [Test] (for a one-off send)")
    ap.add_argument("--html-out", help="write the HTML body to this file (preview and dry-run)")
    args = ap.parse_args(argv)
    cfg, db, notifier = _open()
    try:
        _ensure_table(db)
        if args.cmd in ("digest", "preview"):
            d = build(db, cfg, notifier)
            subject = _subject_for_send(d["subject"], args.test)
            if args.cmd == "preview" or args.dry_run:
                _print_event(subject, d["text"], d["html"], args.html_out)
                return 0
            if notifier is None:
                print("mentions webhook is not configured (HOMEBASE_MENTIONS_CONFIG); not sent", file=sys.stderr)
                return 1
            digest_id = save_digest(db, "digest", subject, d["summary"], d["text"], d["html"])
            ev = mail_event("board.digest", digest_id, subject, d["summary"])
            status = notifier.send_event(ev)
            if status is None or not 200 <= status < 300:
                print(f"digest not delivered (HTTP {status})", file=sys.stderr)
                return 1
            _mark(db, d["waiting"], "digest")
            print(f"digest sent (HTTP {status}): {subject} (digest_id={digest_id})")
            return 0
        if args.cmd == "seed":
            waiting = BoardStore(db, mentions=False).waiting_on_jak()
            _mark(db, waiting, "seed")
            print(f"marked {len(waiting)} waiting threads as reminded: {[w['thread_id'] for w in waiting]}")
            return 0
        built = reminder(db, notifier)
        if built is None:
            print("no reminders due")
            return 0
        due = built.pop("_due")
        subject = _subject_for_send(built["subject"], args.test)
        if args.dry_run:
            _print_event(subject, built["text"], built.get("html"), args.html_out)
            return 0
        if notifier is None:
            print("mentions webhook is not configured; not sent", file=sys.stderr)
            return 1
        digest_id = save_digest(db, "reminder", subject, built["summary"], built["text"], built["html"])
        ev = mail_event("board.reminder", digest_id, subject, built["summary"])
        status = notifier.send_event(ev)
        if status is None or not 200 <= status < 300:
            print(f"reminder not delivered (HTTP {status})", file=sys.stderr)
            return 1
        _mark(db, due, "reminder")
        print(f"reminder sent (HTTP {status}) for threads {built['threads']} (digest_id={digest_id})")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
