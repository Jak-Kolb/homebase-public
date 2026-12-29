"""Notes tools: read-only access to the homebase notes library (notes.py)."""

from __future__ import annotations

from homebase.mcp_tools import GENERAL, McpTool, ToolContext
import re

from homebase.api_tokens import NOTES_READ
from homebase.convert import slice_range
from homebase.notes import NoteError

MAX_NOTE_CHARS = 100_000


_PAGE_WHERE = re.compile(r"^page\s+(\d+)\b", re.I)
_SLIDE_WHERE = re.compile(r"^Slide\s+(\d+)\s*(?::\s*(.*))?$", re.I)


def format_where(where: str) -> str:
    """Turn a section heading into a clear page, slide, or heading label."""
    where = (where or "").strip()
    if not where:
        return ""
    match = _PAGE_WHERE.match(where)
    if match:
        return f"page {match.group(1)}"
    match = _SLIDE_WHERE.match(where)
    if match:
        title = (match.group(2) or "").strip()
        return f"slide {match.group(1)}" + (f": {title}" if title else "")
    return where




def tool_list_subjects(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    groups: dict[str, list] = {name: [] for name in ctx.notes.subjects()}
    notes = ctx.notes.notes()
    for note in notes:
        groups.setdefault(note.subject, []).append(note)
    if not groups:
        return "The notes library is empty. Notes are added on the homebase notes page.", False
    ctx.meta["results"] = len(notes)
    lines = [f"Notes library: {len(groups)} subjects, {len(notes)} notes.", ""]
    for subject, items in groups.items():
        lines.append(f"## {subject} ({len(items)} note{'' if len(items) == 1 else 's'})")
        lines.extend(f"- {n.path} | {n.title} | {n.kind}" for n in items)
        lines.append("")
    return "\n".join(lines).strip(), False


def tool_search_notes(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    query = str(args.get("query") or "").strip()
    if not query:
        return "query is required.", True
    subject = str(args.get("subject") or "").strip() or None
    try:
        limit = max(1, min(20, int(args.get("limit") or 8)))
    except (TypeError, ValueError):
        limit = 8
    subjects = ctx.notes.subjects()
    if subject and subject.lower() not in {s.lower() for s in subjects}:
        return f'No subject named "{subject}". Subjects: {", ".join(subjects) or "none yet"}.', True
    scope = f" in {subject}" if subject else ""
    hits = ctx.notes.search(query, subject, limit)
    ctx.meta["results"] = len(hits)
    if not hits:
        return f"No passages matched{scope}. Try other keywords or a synonym, or call list_subjects to browse.", False
    parts = [f'{len(hits)} matching passage{"" if len(hits) == 1 else "s"}{scope}:']
    for i, hit in enumerate(hits, 1):
        s = hit.section
        label = format_where(s.where)
        where = f" > {label}" if label else ""
        parts.append(f"[{i}] {s.path}{where} (score {hit.score:.1f})\n{s.text}")
    return "\n\n".join(parts), False


def _int_arg(args: dict, name: str) -> int | None:
    if name not in args or args.get(name) in (None, ""):
        return None
    try:
        value = int(args[name])
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number.") from None
    if value < 1:
        raise ValueError(f"{name} must be 1 or greater.")
    return value


def tool_get_note(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    path = str(args.get("path") or "")
    try:
        start = _int_arg(args, "start")
        end = _int_arg(args, "end")
    except ValueError as exc:
        return str(exc), True
    if start is not None and end is not None and end < start:
        return "end must be greater than or equal to start.", True
    try:
        info = ctx.notes.info(path)
        text = ctx.notes.text(path)
    except NoteError as exc:
        return f"{exc} Use list_subjects or search_notes to find note paths.", True
    text, range_error = slice_range(text, start, end)
    if range_error:
        return range_error, True
    ctx.meta["results"] = 1
    header = (
        f"# {info.title}\n"
        f"Original file: {info.path} | Type: {info.kind} | Subject: {info.subject}\n"
        "The body below is derived Markdown for this original.\n"
    )
    if len(text) > MAX_NOTE_CHARS:
        text = (
            text[:MAX_NOTE_CHARS]
            + f"\n\n[Truncated at {MAX_NOTE_CHARS:,} of {len(text):,} characters. "
            "Use search_notes to find later parts, or get_note with start and end.]"
        )
    return header + "\n" + text, False


TOOLS = [
    McpTool(
        name='list_subjects',
        title='List subjects and notes',
        description=(
            "List every subject and the notes in each (path, title, original type). "
            "Call this first to see what exists and to get subject names for search_notes. "
            "Legacy .doc/.ppt files may appear here but be unindexed."
        ),
        input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
        func=tool_list_subjects,
        scope=NOTES_READ,
        kind=GENERAL,
    ),
    McpTool(
        name='search_notes',
        title='Search notes',
        description=(
            "BM25 keyword search over the derived Markdown of every indexed note "
            "(PDF pages, PowerPoint slides, Word, sheets, OCR'd images, and text). "
            "Returns short passages with the note path and the page, slide, or heading they came from. "
            "Prefer distinctive keywords; pass subject to restrict the search; if results are empty, "
            "rephrase or try a synonym."
        ),
        input_schema={
            'type': 'object',
            'properties': {
                'query': {
                    'type': 'string',
                    'description': (
                        "Focused keywords: names, concepts, acronyms. Avoid long sentences. "
                        "If nothing matches, try a synonym or a shorter query."
                    ),
                },
                'subject': {
                    'type': 'string',
                    'description': "Optional subject name from list_subjects. Limits the search to one course or collection.",
                },
                'limit': {
                    'type': 'integer',
                    'minimum': 1,
                    'maximum': 20,
                    'default': 8,
                    'description': "Maximum number of passages to return (1-20, default 8).",
                },
            },
            'required': ['query'],
            'additionalProperties': False,
        },
        func=tool_search_notes,
        scope=NOTES_READ,
        kind=GENERAL,
    ),
    McpTool(
        name='get_note',
        title='Read a note',
        description=(
            "Read the derived Markdown of one note, including the original path and type. "
            "For long PDFs or PowerPoint decks, pass start and end to fetch only that page or "
            "slide range instead of the whole file. Cite the path and the page or slide."
        ),
        input_schema={
            'type': 'object',
            'properties': {
                'path': {
                    'type': 'string',
                    'description': "Note path from list_subjects or search_notes, e.g. 'SCI 101/lecture-03.md' or 'CHEM 201/slides.pptx'.",
                },
                'start': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': "First page or slide to include (1-based). Use this for large PDFs and decks.",
                },
                'end': {
                    'type': 'integer',
                    'minimum': 1,
                    'description': "Last page or slide to include (inclusive). Omit to read through the end.",
                },
            },
            'required': ['path'],
            'additionalProperties': False,
        },
        func=tool_get_note,
        scope=NOTES_READ,
        kind=GENERAL,
    ),
]
