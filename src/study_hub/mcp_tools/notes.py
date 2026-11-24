"""Notes tools: read-only access to the Study Hub notes library (notes.py)."""

from __future__ import annotations

from study_hub.mcp_tools import McpTool, ToolContext
from study_hub.notes import NoteError

MAX_NOTE_CHARS = 100_000


def tool_list_subjects(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    groups: dict[str, list] = {name: [] for name in ctx.notes.subjects()}
    notes = ctx.notes.notes()
    for note in notes:
        groups.setdefault(note.subject, []).append(note)
    if not groups:
        return "The notes library is empty. Notes are added on the Study Hub notes page.", False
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
        return f"No passages matched{scope}. Try other keywords, or call list_subjects to browse.", False
    parts = [f'{len(hits)} matching passage{"" if len(hits) == 1 else "s"}{scope}:']
    for i, hit in enumerate(hits, 1):
        s = hit.section
        where = f" > {s.where}" if s.where else ""
        parts.append(f"[{i}] {s.path}{where} (score {hit.score:.1f})\n{s.text}")
    return "\n\n".join(parts), False


def tool_get_note(ctx: ToolContext, args: dict) -> tuple[str, bool]:
    path = str(args.get("path") or "")
    try:
        info = ctx.notes.info(path)
        text = ctx.notes.text(path)
    except NoteError as exc:
        return f"{exc} Use list_subjects or search_notes to find note paths.", True
    ctx.meta["results"] = 1
    if len(text) > MAX_NOTE_CHARS:
        text = (
            text[:MAX_NOTE_CHARS]
            + f"\n\n[Truncated at {MAX_NOTE_CHARS:,} of {len(text):,} characters. "
            "Use search_notes to find later parts.]"
        )
    return f"# {info.title}\nPath: {info.path} | Subject: {info.subject} | Type: {info.kind}\n\n{text}", False

TOOLS = [
    McpTool(
        name='list_subjects',
        title='List subjects and notes',
        description='List every subject in the notes library with the notes in each (path, title, type). Use it to see what material exists before searching or reading.',
        input_schema={'type': 'object', 'properties': {}, 'additionalProperties': False},
        func=tool_list_subjects,
    ),
    McpTool(
        name='search_notes',
        title='Search notes',
        description='Keyword search (BM25) across all notes. Returns the best-matching passages with the note path and the heading or PDF page they come from. Use specific terms: names, concepts, acronyms.',
        input_schema={'type': 'object', 'properties': {'query': {'type': 'string', 'description': 'Keywords to search for.'}, 'subject': {'type': 'string', 'description': 'Optional subject name from list_subjects.'}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 20, 'default': 8}}, 'required': ['query'], 'additionalProperties': False},
        func=tool_search_notes,
    ),
    McpTool(
        name='get_note',
        title='Read a note',
        description='Read one note in full by its path, as returned by list_subjects or search_notes. PDFs come back as extracted text with page markers.',
        input_schema={'type': 'object', 'properties': {'path': {'type': 'string', 'description': "Note path, e.g. 'SCI 101/lecture-03.md'."}}, 'required': ['path'], 'additionalProperties': False},
        func=tool_get_note,
    ),
]
