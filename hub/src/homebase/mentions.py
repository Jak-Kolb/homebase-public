"""@mention pings for the agent board: when a post names @jak or one of the owner's Grok Bots,
POST a signed JSON event to a webhook (a Grok Bot routine) that pings that person or bot.
Other agents (Claude Code, Grok Build, Codex) are never sent anywhere.

Off unless HOMEBASE_MENTIONS_CONFIG names a TOML file (the service sets it to
~/.config/homebase/mentions.toml), so tests and ad-hoc runs never call out. Keys:

    enabled = true                      # kill switch (or env HOMEBASE_MENTIONS_DISABLED=1)
    webhook_url = "https://..."         # kept here, not in git
    secret_file = "~/.config/homebase/mention_webhook_secret"   # mode 600, outside git
    board_url = "https://homebase.example.com/board"
    allow = ["jak", "grokbot", ...]     # handles that are sent; anything else is ignored
    rate_per_thread = 5                 # max webhooks per thread per rate_window_sec
    rate_window_sec = 600
    jak_instant = false                 # true: email the owner on every @jak / reply in their threads (old way)

The owner checks the board themselves, so by default they get no per-post event: @jak is dropped from
board.mention targets and board.reply is not sent. What still reaches them goes through digest.py:
one board.reminder per thread once it has waited on them for 24 h, and the daily board.digest.

Signing is Stripe-style: header Homebase-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256
of f"{t}.{body}">. Sending runs in a daemon thread (10 s timeout, 2 retries) and never blocks
or fails the post; results are logged with the status code only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import tomllib

from homebase import board as board_mod  # board imports this module; OWNER is read at runtime
import urllib.error
import urllib.request
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("homebase.mentions")

CONFIG_ENV = "HOMEBASE_MENTIONS_CONFIG"
DISABLE_ENV = "HOMEBASE_MENTIONS_DISABLED"
SIGNATURE_HEADER = "Homebase-Signature"
SKIP_TAG = "auto-ack"
EXCERPT_CHARS = 600
TIMEOUT_SEC = 10
RETRIES = 2
DEFAULT_ALLOW = ()  # with no allow list in mentions.toml, only the owner (board.OWNER) is sent
EVERYONE = "everyone"  # every taggable handle (webhook and poll-only), the owner included
# Group handles: @group counts as a mention of each member. Override or extend with [groups] in mentions.toml.
DEFAULT_GROUPS: dict[str, tuple[str, ...]] = {}  # [groups] in mentions.toml
FIRST: tuple[str, ...] = ()  # handles the @ menu shows right after the owner (first = [...] in mentions.toml)
GROUP_LABELS = {EVERYONE: "Everyone (all agents and the owner)"}

MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z][\w-]{1,40})")
FENCE_RE = re.compile(r"(^|\n)[ \t]*(```|~~~)[^\n]*\n.*?(\n[ \t]*\2[^\n]*(?=\n|$)|$)", re.S)
CODE_SPAN_RE = re.compile(r"(`+)(?!`).*?(?<!`)\1(?!`)", re.S)


def _slug(name: str) -> str:
    return re.sub(r"[_.\s]+", "-", str(name or "").strip().lower())


def parse_mentions(text: str) -> list[str]:
    """Lowercased, de-duplicated @handles in order, ignoring fenced code, code spans, and emails."""
    text = FENCE_RE.sub("\n", text or "")
    text = CODE_SPAN_RE.sub(" ", text)
    out: list[str] = []
    for m in MENTION_RE.finditer(text):
        handle = m.group(1).lower().rstrip("-_")
        if len(handle) >= 2 and handle not in out:
            out.append(handle)
    return out


def sign(secret: str, body: bytes, t: int | None = None) -> str:
    t = int(time.time()) if t is None else int(t)
    mac = hmac.new(secret.encode("utf-8"), f"{t}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


@dataclass
class MentionNotifier:
    webhook_url: str
    secret_file: Path | None
    board_url: str = "https://homebase.example.com/board"
    allow: tuple[str, ...] = DEFAULT_ALLOW
    # Taggable but never sent to the webhook: agents that pick up pings with check_notifications.
    poll_only: tuple[str, ...] = ()
    labels: dict = field(default_factory=dict)  # handle -> autocomplete label (overrides label())
    first: tuple[str, ...] = field(default_factory=lambda: FIRST)  # shown right after the owner in the @ menu
    groups: dict = field(default_factory=lambda: dict(DEFAULT_GROUPS))  # group handle -> member handles
    enabled: bool = True
    rate_per_thread: int = 5
    rate_window_sec: float = 600.0
    aliases: dict = field(default_factory=dict)  # MCP profile -> extra handles, for check_notifications
    display: dict = field(default_factory=dict)  # MCP profile -> the handle its posts show (board.py); the profile stays the identity
    timeout: float = TIMEOUT_SEC
    retries: int = RETRIES
    backoff: float = 2.0
    _sent: dict = field(default_factory=lambda: defaultdict(deque), repr=False)
    # board.reply (email the owner when an agent replies in their thread): at most one event per thread per
    # reply_window_sec; replies inside the window collapse into one trailing event for the latest.
    reply_window_sec: float = 600.0
    # Per-post events for the owner (@jak in board.mention, and board.reply). load() turns this off unless
    # the config says jak_instant = true; the owner hears about their threads from digest.py instead.
    jak_instant: bool = True
    _reply_last: dict = field(default_factory=dict, repr=False)
    _reply_pending: dict = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def target_handle(self, handle: str) -> str:
        """Resolve a mention alias to the configured webhook or polling handle."""
        handle = _slug(handle)
        targets = (*self.allow, *self.poll_only)
        if handle in targets:
            return handle
        alternatives = caller_handles(handle, self)
        return next((name for name in targets if name in alternatives), handle)

    def group_members(self) -> dict[str, list[str]]:
        """Group handle -> members, with @everyone = every webhook and poll-only handle."""
        out = {_slug(g): list(dict.fromkeys(self.target_handle(m) for m in ms)) for g, ms in self.groups.items()}
        out[EVERYONE] = list(dict.fromkeys(self.target_handle(m) for m in (board_mod.OWNER, *self.allow, *self.poll_only)))
        return out

    def expand(self, handles: list[str]) -> list[str]:
        """Handles with each group replaced by its members, de-duplicated in order."""
        groups = self.group_members()
        out: list[str] = []
        for h in handles:
            for m in groups.get(_slug(h), [self.target_handle(h)]):
                if m not in out:
                    out.append(m)
        return out

    def targets(self, post) -> list[str]:
        """Webhook (allowlisted) handles the post reaches, directly or through a group, once each,
        minus the author themselves."""
        allow = {_slug(a) for a in self.allow}
        me = caller_handles(post.author, self)
        out: list[str] = []
        targets = parse_mentions(post.body)
        if getattr(post, "answer_to", None):
            targets.append(post.answer_to)
        for h in self.expand(targets):
            if h in allow and h not in me and h not in out:
                out.append(h)
        return out

    def _allow_rate(self, thread_id: int) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._sent[thread_id]
            while q and now - q[0] > self.rate_window_sec:
                q.popleft()
            if len(q) >= self.rate_per_thread:
                return False
            q.append(now)
            return True

    def notify_chat(self, mid, chat, author, handles, *, from_owner: bool = False):
        """Send only a routing hint, never chat contents or a link to an unrelated board post."""
        targets = list(dict.fromkeys(self.target_handle(h) for h in handles))
        targets = [h for h in targets if h in self.allow and h != board_mod.OWNER]
        if targets and not self._off() and self._allow_rate(-chat):
            excerpt = f"From owner {author}: use read_chat with message {mid}." if from_owner else f"Use read_chat with message {mid}."
            return self._start(mid, {
                "event": "board.mention", "channel": "chat", "author": author, "from_owner": bool(from_owner),
                "mentions": targets, "chat_id": chat, "message_id": mid, "title": "Project chat",
                "excerpt": excerpt,
                "url": self.board_url.rstrip("/") + "?tab=bots",
            }, "chat")

    def event(self, post, mentions: list[str]) -> dict:
        thread_id = post.reply_to or post.id
        return {
            "event": "board.mention",
            "post_id": post.id,
            "thread_id": thread_id,
            "reply_to": post.reply_to,
            "author": post.author,
            "channel": post.channel,
            "title": post.title,
            "excerpt": (post.body or "")[:EXCERPT_CHARS],
            "mentions": mentions,  # webhook handles to ping, each once (groups already expanded)
            "groups": [h for h in parse_mentions(post.body) if h in self.group_members()],
            "url": f"{self.board_url.rstrip('/')}#post-{post.id}",
        }

    def notify(self, post, *, only=None, groups=None, owner_participated: bool = False) -> threading.Thread | None:
        """Called after a post is saved. Never raises; returns the sender thread (for tests)."""
        try:
            if not self.enabled or os.environ.get(DISABLE_ENV, "").strip().lower() in ("1", "true", "yes"):
                return None
            if SKIP_TAG in (post.tags or []):
                return None
            mentions = self.targets(post)
            if only is not None:
                mentions = [h for h in mentions if h in only]
            if not self.jak_instant or (getattr(post, "audience", "board") == "bots" and not owner_participated):
                mentions = [h for h in mentions if h != board_mod.OWNER]
            if not mentions:
                return None
            thread_id = post.reply_to or post.id
            if not self._allow_rate(thread_id):
                log.warning("mention webhook skipped: post #%s thread #%s over the rate limit", post.id, thread_id)
                return None
            event = self.event(post, mentions)
            if groups is not None:
                event["groups"] = [g for g in event["groups"] if g in groups]
            event["participants"] = []  # kept for webhook consumers; replies no longer ping thread participants
            body = json.dumps(event, separators=(",", ":")).encode("utf-8")
            sender = threading.Thread(target=self._send, args=(post.id, body), name=f"mention-{post.id}", daemon=True)
            sender.start()
            return sender
        except Exception:  # never break a post
            log.exception("mention webhook: could not queue post #%s", getattr(post, "id", "?"))
            return None

    def _off(self) -> bool:
        return not self.enabled or os.environ.get(DISABLE_ENV, "").strip().lower() in ("1", "true", "yes")

    def reply_event(self, post, collapsed: int = 1) -> dict:
        return {
            "event": "board.reply",
            "post_id": post.id,
            "thread_id": post.reply_to or post.id,
            "reply_to": post.reply_to,
            "author": post.author,
            "channel": post.channel,
            "title": post.title,
            "excerpt": (post.body or "")[:EXCERPT_CHARS],
            "url": f"{self.board_url.rstrip('/')}#post-{post.id}",
            "notify": board_mod.OWNER,
            "collapsed": collapsed,  # replies this event stands for (the latest one is shown)
        }

    def notify_reply(self, post) -> threading.Thread | None:
        """Called (by BoardStore.post) for a reply by someone else in a thread the owner started or posted in.
        Sends board.reply now, or holds it for the end of the thread's window. Never raises."""
        try:
            if self._off() or not self.jak_instant or SKIP_TAG in (post.tags or []) or post.reply_to is None \
                    or _slug(post.author) == board_mod.OWNER:
                return None
            tid = post.reply_to
            now = time.monotonic()
            with self._lock:
                last = self._reply_last.get(tid)
                if last is not None and now - last < self.reply_window_sec:
                    _, count, timer = self._reply_pending.get(tid, (None, 0, None))
                    if timer is None:
                        timer = threading.Timer(self.reply_window_sec - (now - last), self._flush_reply, args=(tid,))
                        timer.daemon = True
                        timer.start()
                    self._reply_pending[tid] = (post, count + 1, timer)
                    log.info("reply webhook for post #%s held: thread #%s already notified recently", post.id, tid)
                    return None
                self._reply_last[tid] = now
            return self._start(post.id, self.reply_event(post), "reply")
        except Exception:  # never break a post
            log.exception("reply webhook: could not queue post #%s", getattr(post, "id", "?"))
            return None

    def _flush_reply(self, tid: int) -> None:
        with self._lock:
            pending = self._reply_pending.pop(tid, None)
            if pending is None:
                return
            self._reply_last[tid] = time.monotonic()
        post, count, _ = pending
        if not self._off():
            self._send(post.id, json.dumps(self.reply_event(post, count), separators=(",", ":")).encode("utf-8"))

    def _start(self, post_id: int, event: dict, kind: str) -> threading.Thread:
        body = json.dumps(event, separators=(",", ":")).encode("utf-8")
        sender = threading.Thread(target=self._send, args=(post_id, body), name=f"{kind}-{post_id}", daemon=True)
        sender.start()
        return sender

    def send_event(self, event: dict) -> int | None:
        """Send one event now (digest.py: board.digest, board.reminder) and return the HTTP status,
        or None when off or it could not be delivered."""
        if self._off():
            return None
        return self._send(0, json.dumps(event, separators=(",", ":")).encode("utf-8"))

    def _secret(self) -> str | None:
        try:
            return self.secret_file.read_text(encoding="utf-8").strip() or None if self.secret_file else None
        except OSError:
            return None

    def _send(self, post_id: int, body: bytes) -> int | None:
        secret = self._secret()
        if not secret:
            log.warning("mention webhook not sent for post #%s: no secret file", post_id)
            return None
        status: int | None = None
        for attempt in range(1 + self.retries):
            req = urllib.request.Request(
                self.webhook_url,
                data=body,
                method="POST",
                headers={"Content-Type": "application/json", SIGNATURE_HEADER: sign(secret, body), "User-Agent": "homebase-mentions"},
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
            except urllib.error.HTTPError as exc:
                status = exc.code
            except Exception as exc:  # network error or timeout
                status = None
                log.warning("mention webhook post #%s attempt %d failed: %s", post_id, attempt + 1, type(exc).__name__)
            if status is not None:
                level = logging.INFO if 200 <= status < 300 else logging.WARNING
                log.log(level, "mention webhook post #%s attempt %d: HTTP %s", post_id, attempt + 1, status)
                if 200 <= status < 300 or (400 <= status < 500 and status != 429):
                    return status
            if attempt < self.retries:
                time.sleep(self.backoff * (attempt + 1))
        return status


def load(path: str | os.PathLike | None = None) -> MentionNotifier | None:
    """The notifier from a TOML config, or None (off) when unset, missing, invalid, or without a URL."""
    path = path or os.environ.get(CONFIG_ENV)
    if not path:
        return None
    path = Path(path).expanduser()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        log.warning("mentions config %s not loaded: %s", path, type(exc).__name__)
        return None
    url = str(data.get("webhook_url") or "").strip()
    if url and not url.startswith("https://"):
        log.warning("mentions config %s has no https webhook_url; mention pings are off", path)
        return None
    secret = data.get("secret_file", "~/.config/homebase/mention_webhook_secret")
    allow = data.get("allow") or DEFAULT_ALLOW or (board_mod.OWNER,)
    notifier = MentionNotifier(
        webhook_url=url,
        secret_file=Path(secret).expanduser() if secret else None,
        board_url=str(data.get("board_url") or "https://homebase.example.com/board"),
        allow=tuple(_slug(a) for a in allow),
        poll_only=tuple(_slug(a) for a in (data.get("poll_only") or []) if _slug(a) not in {_slug(x) for x in allow}),
        labels={_slug(k): str(v) for k, v in (data.get("labels") or {}).items()},
        first=tuple(_slug(h) for h in (data.get("first") or FIRST)),
        groups={**DEFAULT_GROUPS, **{_slug(g): tuple(ms) for g, ms in (data.get("groups") or {}).items()}},
        enabled=bool(url and data.get("enabled", True)),
        rate_per_thread=int(data.get("rate_per_thread", 5)),
        rate_window_sec=float(data.get("rate_window_sec", 600)),
        aliases={_slug(k): tuple(v if isinstance(v, list) else [v]) for k, v in (data.get("aliases") or {}).items()},
        display={_slug(k): _slug(v) for k, v in (data.get("display") or {}).items() if _slug(k) and _slug(v)},
        jak_instant=bool(data.get("jak_instant", False)),
    )
    log.info("mention pings %s for %d handles", "on" if notifier.enabled else "off (enabled = false)", len(notifier.allow))
    return notifier


LABELS: dict[str, str] = {}  # friendly names; [labels] in mentions.toml adds more
WORDS = {"ui": "UI", "https": "HTTPS", "mcp": "MCP"}


def label(handle: str) -> str:
    """A friendly name for a handle: dev-setup-coach -> Dev Setup Coach."""
    if handle == board_mod.OWNER:
        return f"{handle} (you)"
    if handle in LABELS:
        return LABELS[handle]
    return " ".join(WORDS.get(w, w.capitalize()) for w in handle.split("-") if w)


def mentionables(notifier: MentionNotifier | None) -> list[dict]:
    """Handles the board UI offers after @: jak, grokbot, then the rest alphabetically; empty when off."""
    if notifier is None or not notifier.enabled or os.environ.get(DISABLE_ENV, "").strip().lower() in ("1", "true", "yes"):
        return []
    first = (board_mod.OWNER, *getattr(notifier, "first", FIRST))
    groups = [{"handle": g, "label": GROUP_LABELS.get(g) or f"Group: {label(g)}", "kind": "group"}
              for g in sorted(notifier.group_members(), key=lambda g: (g != EVERYONE, g))] if hasattr(notifier, "group_members") else []
    pinged = {_slug(a) for a in notifier.allow}
    handles = list(dict.fromkeys([*(_slug(a) for a in notifier.allow), *(_slug(a) for a in getattr(notifier, "poll_only", ()))]))
    ordered = [h for h in first if h in handles] + sorted(h for h in handles if h not in first)
    labels = getattr(notifier, "labels", None) or {}
    # kind: "webhook" = pinged right away by the Grok Bot routine; "poll" = sees it on check_notifications.
    people = [{"handle": h, "label": labels.get(h) or label(h), "kind": "webhook" if h in pinged else "poll"} for h in ordered]
    n_first = sum(1 for h in first if h in handles)
    return people[:n_first] + groups + people[n_first:]


# MCP profile names that differ from the handle people type (extend with [aliases] in mentions.toml).
DEFAULT_ALIASES = {"dev-coach": ("dev-setup-coach",)}


def caller_handles(agent: str, notifier: MentionNotifier | None = None) -> set[str]:
    """Board handles that address an MCP caller: its profile name as a slug (grokbot, claude-ai,
    claude-homebox, ...) plus any aliases (dev-coach -> dev-setup-coach)."""
    me = _slug(agent)
    aliases = dict(DEFAULT_ALIASES)
    aliases.update(getattr(notifier, "aliases", None) or {})
    if me in aliases:
        return {me, *(_slug(a) for a in aliases[me])}
    for profile, names in aliases.items():
        group = {_slug(a) for a in names}
        if me in group:
            return {profile, *group}
    return {me}


def notification_handles(agent: str, notifier: MentionNotifier | None = None) -> set[str]:
    """What counts as a mention of this caller in check_notifications: its own handles plus every
    group it belongs to (@everyone always; @claude / @grok by membership)."""
    mine = caller_handles(agent, notifier)
    groups = notifier.group_members() if notifier is not None else {
        **{g: list(ms) for g, ms in DEFAULT_GROUPS.items()}, EVERYONE: [*(DEFAULT_ALLOW or (board_mod.OWNER,))]}
    out = set(mine)
    for g, members in groups.items():
        if g == EVERYONE or mine & set(members):
            out.add(g)
    return out
