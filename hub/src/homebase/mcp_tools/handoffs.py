"""Session-handoff tools (handoffs.py): read and save a named session's summary and archive.

Both scopes are opt-in: "all" doesn't include them, so an agent has them only when granted by name.
"""

from __future__ import annotations

from homebase import handoffs as store
from homebase.api_tokens import HANDOFF_READ, HANDOFF_WRITE, agent_name
from homebase.handoffs import HandoffError, HandoffStore
from homebase.mcp_tools import McpTool, ToolContext

DATA_RULE = ("Never save human-subject neural data, credentials, tokens or other secrets, B2T test sentences, or "
             "pasted course material; refer to a note by its path instead.")
PROTOCOL = ("Read the summary when you pick a session up (get_handoff); save a new summary when you compact, or "
            "at a milestone if you can't hook compaction (handing work to a bot, a task closing, Jak confirming "
            "a deploy). Name the handoff on the first line of a board post or message_bot text, e.g. "
            "'handoff: b2t-decoder-study'.")
NAME = {"type": "string", "maxLength": store.MAX_NAME,
        "description": "<area>-<topic>, lowercase, e.g. b2t-decoder-study."}


def _store(ctx: ToolContext) -> HandoffStore:
    return HandoffStore(ctx.board.db)


def _room(nbytes: int) -> str:
    return (f"{nbytes:,} of {store.ARCHIVE_CAP:,} bytes ({store.tokens(nbytes)} of {store.tokens(store.ARCHIVE_CAP)}; "
            f"1 token taken as {store.BYTES_PER_TOKEN} bytes)")


def _entries(entries) -> str:
    return "\n\n".join(f"--- #{e.seq} {e.kind} by {e.author} at {e.created_at} ---\n{e.body}" for e in entries)


def _head(h) -> str:
    lines = [f"handoff: {h.name}: {h.title}",
             (f"revision {h.revision} · {h.state} · created by {h.created_by} at {h.created_at} · "
              f"updated by {h.updated_by} at {h.updated_at}"),
             (f"archive: {h.entries} entries, newest seq {h.newest_seq if h.newest_seq is not None else '-'}, "
              + _room(h.archive_bytes))]
    if h.waiting_on_jak:
        lines.append("waiting on Jak:\n" + "\n".join(f"- {item}" for item in h.waiting_on_jak))
    return "\n".join(lines)


def tool_list_handoffs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        found = _store(ctx).list(args.get("state", "open"), args.get("query"))
    except HandoffError as exc:
        return str(exc), True
    ctx.meta["results"] = len(found)
    if not found:
        return "No handoffs match.", False
    return "\n".join(
        f"{h.name} | {h.title} | {h.state} | revision {h.revision} | updated by {h.updated_by} at {h.updated_at} | "
        f"summary {store.size(h.summary):,} B | archive {h.archive_bytes:,} B ({store.tokens(h.archive_bytes)})"
        + (f" | waiting on Jak: {len(h.waiting_on_jak)}" if h.waiting_on_jak else "")
        for h in found), False


def tool_get_handoff(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        handoff, tail = _store(ctx).get(args.get("name"), args.get("tail", 0))
    except HandoffError as exc:
        return str(exc), True
    out = f"{_head(handoff)}\n\n--- summary ---\n{handoff.summary}"
    if tail:
        out += f"\n\n--- newest {len(tail)} archive entries ---\n{_entries(tail)}"
    return out, False


def tool_get_archive(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        entries, next_seq = _store(ctx).archive(args.get("name"), args.get("from_seq", 1),
                                                args.get("limit", store.PAGE_DEFAULT),
                                                args.get("max_bytes", store.READ_DEFAULT))
    except HandoffError as exc:
        return str(exc), True
    ctx.meta["results"] = len(entries)
    if not entries:
        return "No archive entries from that seq on. next_seq: none", False
    return f"{_entries(entries)}\n\nnext_seq: {next_seq if next_seq is not None else 'none (end of archive)'}", False


def tool_search_handoffs(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        hits, complete = _store(ctx).search(args.get("query"), bool(args.get("include_archive")))
    except HandoffError as exc:
        return str(exc), True
    ctx.meta["results"] = len(hits)
    note = "" if complete else (f"\n(Searched the newest {store.SEARCH_SCAN_CAP // (1024 * 1024)} MiB of archive "
                                "entries only; read older ones with get_archive.)")
    if not hits:
        return "Nothing found. Try other distinctive words, or list_handoffs." + note, False
    return "\n".join(f"{h['name']}" + (f" #{h['seq']}" if h["seq"] is not None else " (summary)") + f": {h['excerpt']}"
                     for h in hits) + note, False


def tool_save_handoff(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        done = _store(ctx).save(args.get("name"), agent_name(ctx.caller), revision=args.get("revision"),
                                summary=args.get("summary"), append=args.get("append"), title=args.get("title"),
                                state=args.get("state"), waiting_on_jak=args.get("waiting_on_jak"))
    except HandoffError as exc:
        return str(exc), True
    what = "Created" if done["created"] else "Saved"
    seq = f"; appended as #{done['appended_seq']}" if done["appended_seq"] else ""
    return f"{what} {done['name']} at revision {done['revision']}{seq}. Archive: {_room(done['archive_bytes'])}.", False


def tool_rewrite_archive(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    try:
        done = _store(ctx).rewrite(args.get("name"), agent_name(ctx.caller), revision=args.get("revision"),
                                   from_seq=args.get("from_seq"), to_seq=args.get("to_seq"), text=args.get("text"))
    except HandoffError as exc:
        return str(exc), True
    replaced = done["replaced"]
    into = f"condensed into #{done['condensed_seq']}" if done["condensed_seq"] else "cut"
    target = "at or under" if done["archive_bytes"] <= store.SHRINK_TARGET else "still over"
    return (f"Replaced {len(replaced)} entries (#{replaced[0]}..#{replaced[-1]}), {into}; they are kept in a backup "
            f"only the owner can restore. {done['name']} is at revision {done['revision']}. Archive: "
            f"{_room(done['archive_bytes'])}, {target} the {store.SHRINK_TARGET:,}-byte shrink target."), False


TOOLS = [
    McpTool(
        name="list_handoffs",
        title="List session handoffs",
        description="List handoffs (a named session's summary plus archive): name, title, state, revision, last "
                    "author and time, sizes, and how many items wait on Jak. Open ones by default. " + PROTOCOL,
        input_schema={
            "type": "object",
            "properties": {
                "state": {"type": "string", "enum": ["open", "closed", "all"]},
                "query": {"type": "string", "maxLength": 200, "description": "Only names or titles containing this."},
            },
            "additionalProperties": False,
        },
        func=tool_list_handoffs,
        scope=HANDOFF_READ,
        audit_args=("state",),  # the query is redacted in the audit log
    ),
    McpTool(
        name="get_handoff",
        title="Read a session handoff",
        description="Read one handoff's summary, its revision (needed to save), the newest archive seq and the "
                    "archive's size against its cap. tail=N also returns the newest N archive entries (up to "
                    f"{store.TAIL_MAX}, about 64 KiB). Read get_archive only when the summary isn't enough. " + PROTOCOL,
        input_schema={
            "type": "object",
            "properties": {"name": NAME, "tail": {"type": "integer", "minimum": 0, "maximum": store.TAIL_MAX}},
            "required": ["name"],
            "additionalProperties": False,
        },
        func=tool_get_handoff,
        scope=HANDOFF_READ,
    ),
    McpTool(
        name="get_archive",
        title="Read a handoff's archive",
        description="Archive entries in seq order from from_seq, at most limit entries and max_bytes of text "
                    f"(default {store.READ_DEFAULT // 1024} KiB, at most {store.READ_CAP // 1024} KiB; always at "
                    "least one entry). Returns next_seq to continue from.",
        input_schema={
            "type": "object",
            "properties": {
                "name": NAME,
                "from_seq": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": store.PAGE_MAX},
                "max_bytes": {"type": "integer", "minimum": 1, "maximum": store.READ_CAP},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        func=tool_get_archive,
        scope=HANDOFF_READ,
    ),
    McpTool(
        name="search_handoffs",
        title="Search session handoffs",
        description="Keyword (BM25) search over handoff names, titles and summaries, and over archive entries "
                    "with include_archive (the newest 8 MiB of entries). Returns names, seq numbers and short "
                    "excerpts.",
        input_schema={
            "type": "object",
            "properties": {"query": {"type": "string", "maxLength": 500}, "include_archive": {"type": "boolean"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        func=tool_search_handoffs,
        scope=HANDOFF_READ,
        audit_args=("include_archive",),  # the query is redacted in the audit log
    ),
    McpTool(
        name="save_handoff",
        title="Save a session handoff",
        description=(
            "Create a handoff (revision 0 and a summary) or save to one. A new summary, title, state or "
            "waiting_on_jak needs the revision you last read; if someone saved in between it is refused, so "
            "re-read, merge and save again. The replaced summary goes into the archive. append adds one archive "
            f"entry (up to {store.MAX_CALL // 1024} KiB) and needs no revision. Summary up to "
            f"{store.MAX_SUMMARY // 1024} KiB. The archive is capped at {store.ARCHIVE_CAP:,} bytes (about 300k "
            f"tokens): an append over it is refused; shrink to about {store.SHRINK_TARGET:,} bytes with "
            "rewrite_archive first. " + PROTOCOL + " " + DATA_RULE
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": NAME,
                "revision": {"type": "integer", "minimum": 0, "description": "From get_handoff; 0 creates."},
                "summary": {"type": "string", "description": "Current state, decisions, open items. Markdown."},
                "append": {"type": "string", "description": "One archive entry: the detail."},
                "title": {"type": "string", "maxLength": store.MAX_TITLE},
                "state": {"type": "string", "enum": list(store.STATES)},
                "waiting_on_jak": {"type": "array", "maxItems": store.MAX_WAITING,
                                   "items": {"type": "string", "maxLength": store.MAX_WAITING_ITEM},
                                   "description": "Open items waiting on Jak (replaces the list; [] clears it)."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        func=tool_save_handoff,
        scope=HANDOFF_WRITE,
        read_only=False,
        audit_args=False,  # the text never goes to the audit log, saved or refused
    ),
    McpTool(
        name="rewrite_archive",
        title="Shrink a handoff's archive",
        description=(
            "Replace archive entries from_seq..to_seq with one condensed entry holding text, or cut them when text "
            "is empty. Needs the current revision. The replaced entries are kept whole in a backup that only the "
            "owner can restore; seq numbers are never reused. Use it when an append is refused for size: condense "
            f"the oldest entries until the archive is about {store.SHRINK_TARGET:,} bytes. " + DATA_RULE
        ),
        input_schema={
            "type": "object",
            "properties": {
                "name": NAME,
                "revision": {"type": "integer", "minimum": 1},
                "from_seq": {"type": "integer", "minimum": 1},
                "to_seq": {"type": "integer", "minimum": 1},
                "text": {"type": "string", "description": "The condensed account; empty or absent cuts."},
            },
            "required": ["name", "revision", "from_seq", "to_seq"],
            "additionalProperties": False,
        },
        func=tool_rewrite_archive,
        scope=HANDOFF_WRITE,
        read_only=False,
        audit_args=False,
    ),
]
