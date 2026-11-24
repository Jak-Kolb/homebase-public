"""Ground the hub chat in the notes library (notes.py): pick passages, build the prompt, cite.

Used by chat.py for the admin account only (the notes library is admin-only). Nothing here
calls the model. Retrieval is the same stemmed BM25 search the notes page and the notes MCP
use, over heading/paragraph sections of each note.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from urllib.parse import quote

from study_hub.notes import NotesStore, Section

MAX_SOURCES = 5
SOURCE_CHARS = 1800          # per passage (sections are already <= ~1800 characters)
BUDGET_CHARS = 9000          # all passages together, about 2,250 tokens
RELATIVE_CUTOFF = 0.25       # drop weak hits scoring under 25% of the best one
TUTOR_RANDOM_SECTIONS = 2    # "quiz me" with nothing matching: quiz from random passages

ANSWER_RULES = (
    "Jak's own study notes are below as numbered passages. Answer from these notes first and "
    "cite the passages you use inline with their numbers in square brackets, like [1] or [2][3]. "
    "Cite only numbers listed below. If the notes answer only part of the question, answer that "
    "part from them, then add the rest after a line that starts with \"Beyond your notes:\". If "
    "the passages turn out not to answer the question, start with \"Your notes don't cover this.\" "
    "and then give a general answer after \"General answer:\". Never say something is in the "
    "notes when it isn't."
)

MISS_RULES = (
    "Jak keeps study notes in this hub, but none of them match this question{scope}. If he is "
    "asking about subject material, start your reply with \"Your notes don't cover this.\" and "
    "then answer after \"General answer:\". If he is asking about the current page or his own "
    "work, just answer."
)

TUTOR_RULES = (
    "Tutor mode is on: quiz Jak Socratically from his notes, one question at a time.\n"
    "- If his message is not an answer to a question you just asked (for example \"quiz me\", a "
    "topic, or \"next\"), ask exactly one clear question that the passages below answer. Don't "
    "give the answer away. End with the source, like \"(from [2])\", and stop.\n"
    "- If he is answering your last question, grade it against the passage that question came "
    "from. Start with \"Correct.\", \"Partly correct.\" or \"Not quite.\", explain in two or three "
    "sentences what the note says and cite it, then ask the next question.\n"
    "- If he asks for a hint, give one without the answer. If he says he doesn't know, explain the "
    "answer from the notes, cite it, and ask an easier question.\n"
    "- Base questions and grading only on the passages. Keep it short and encouraging."
)

TUTOR_EMPTY = (
    "Tutor mode is on, but there are no notes{scope} to quiz from. Say so in one sentence and "
    "offer to quiz him from general knowledge instead."
)


def note_url(path: str) -> str:
    """The notes page link that opens one note (static/notes.js routes on #view=)."""
    return "/notes#view=" + quote(path, safe="")


@dataclass(frozen=True)
class Source:
    n: int
    path: str
    subject: str
    title: str
    where: str

    def public(self) -> dict:
        return {
            "n": self.n,
            "path": self.path,
            "subject": self.subject,
            "title": self.title,
            "where": self.where,
            "url": note_url(self.path),
        }


@dataclass
class Grounding:
    """What the notes add to one chat turn. active=False means no notes in scope: the
    chat behaves exactly as it did before notes existed (no prompt text, no event)."""

    active: bool = False
    subject: str | None = None
    tutor: bool = False
    sources: list[Source] = field(default_factory=list)
    prompt: str = ""

    @property
    def covered(self) -> bool:
        return bool(self.sources)

    def event(self) -> dict:
        return {
            "subject": self.subject,
            "tutor": self.tutor,
            "covered": self.covered,
            "sources": [s.public() for s in self.sources],
        }


def resolve_subject(store: NotesStore, *candidates: object) -> str | None:
    """First candidate naming an existing subject (case-insensitive), as the folder spells it."""
    existing = {name.lower(): name for name in store.subjects()}
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            hit = existing.get(raw.strip().lower())
            if hit:
                return hit
    return None


def _pick_hits(store: NotesStore, query: str, subject: str | None) -> list[Section]:
    hits = store.search(query, subject, MAX_SOURCES * 2)
    if not hits:
        return []
    floor = hits[0].score * RELATIVE_CUTOFF
    chosen: list[Section] = []
    seen: set[tuple[str, str, str]] = set()
    used = 0
    for hit in hits:
        s = hit.section
        key = (s.path, s.where, s.text[:200])
        if hit.score < floor or key in seen:
            continue
        cost = min(len(s.text), SOURCE_CHARS)
        if chosen and used + cost > BUDGET_CHARS:
            break
        seen.add(key)
        chosen.append(s)
        used += cost
        if len(chosen) >= MAX_SOURCES:
            break
    return chosen


def build_grounding(
    store: NotesStore,
    query: str,
    subject: str | None = None,
    tutor: bool = False,
    rng: random.Random | None = None,
) -> Grounding:
    if not store.notes(subject):
        if tutor:
            scope = f" in {subject}" if subject else ""
            # Notes exist elsewhere or not at all; tutor mode still needs to say why it can't quiz.
            if store.notes():
                return Grounding(True, subject, True, [], TUTOR_EMPTY.format(scope=scope))
        return Grounding(subject=subject, tutor=tutor)

    sections = _pick_hits(store, query, subject)
    if not sections and tutor:
        pool = store.sections(subject)
        if pool:
            sections = (rng or random).sample(pool, min(TUTOR_RANDOM_SECTIONS, len(pool)))

    scope = f" in {subject}" if subject else ""
    sources = [Source(i, s.path, s.subject, s.title, s.where) for i, s in enumerate(sections, 1)]
    if not sources:
        return Grounding(True, subject, tutor, [], MISS_RULES.format(scope=scope))

    blocks = []
    for src, section in zip(sources, sections):
        where = f" > {section.where}" if section.where else ""
        text = section.text if len(section.text) <= SOURCE_CHARS else section.text[:SOURCE_CHARS] + " [...]"
        blocks.append(f"[{src.n}] {section.title}{where} ({section.path})\n{text}")
    rules = TUTOR_RULES if tutor else ANSWER_RULES
    prompt = f"{rules}\n\nNotes passages{scope}:\n\n" + "\n\n".join(blocks)
    return Grounding(True, subject, tutor, sources, prompt)
