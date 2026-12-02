"""Ground the hub chat in the notes library (notes.py): pick passages, build the prompt, cite.

Used by chat.py for the admin account only (the notes library is admin-only). Nothing here
calls the model. Retrieval is the same stemmed BM25 search the notes page and the notes MCP
use, over heading/paragraph sections of each note.
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import quote

from homebase.notes import NoteError, NotesStore, Section
from homebase.retrieval import tokenize

MAX_SOURCES = 5
SOURCE_CHARS = 1800          # per passage (sections are already <= ~1800 characters)
BUDGET_CHARS = 9000          # all passages together, about 2,250 tokens
RELATIVE_CUTOFF = 0.25       # drop weak hits scoring under 25% of the best one
TUTOR_RANDOM_SECTIONS = 2    # "quiz me" with nothing matching: quiz from random passages
SUMMARY_SOURCES = 8          # "summarize chapter 14": evenly spaced passages across that material
SUMMARY_SOURCE_CHARS = 1500
OUTLINE_CHARS = 2000         # the material's section headings, in order

# Requests for an overview of a whole material rather than a fact in it.
SUMMARY_RE = re.compile(
    r"\b(summar(y|ies|i[sz]e\w*)|overview|recap|outline|gist|tl;?dr|main (points|ideas|topics)|"
    r"key (points|ideas|topics|takeaways)|what(?:'s| is) (?:it|this|this \w+) about|go over|walk me through)\b",
    re.I,
)
# "this chapter", "the current reading", "what I'm looking at": the material open in the viewer.
HERE_RE = re.compile(
    r"\b(this|current|the open|this whole)\s+(chapter|material|reading|pdf|document|doc|file|note|notes|"
    r"lecture|article|paper|book|handout|slides?|text|section|page)\b|\bwhat i'?m (reading|viewing|looking at)\b",
    re.I,
)
FILLER = {"summarize", "summarise", "summary", "overview", "recap", "outline", "give", "me", "please",
          "quick", "short", "brief", "main", "points", "key", "ideas", "it", "up", "for", "just", "tell",
          "chapter", "material", "reading", "document", "pdf", "notes", "note", "whole", "here", "go", "over",
          "materials", "have", "access", "see", "read", "know", "got", "there", "any", "anything"}

ANSWER_RULES = (
    "The learner's study notes are below as numbered passages. Answer from these notes first and "
    "cite the passages you use inline with their numbers in square brackets, like [1] or [2][3]. "
    "Cite only numbers listed below. If the notes answer only part of the question, answer that "
    "part from them, then add the rest after a line that starts with \"Beyond your notes:\". If "
    "the passages turn out not to answer the question, start with \"Your notes don't cover this.\" "
    "and then give a general answer after \"General answer:\". Never say something is in the "
    "notes when it isn't."
)

MISS_RULES = (
    "This hub has study notes, but none of them match this question{scope}. If they are "
    "asking about subject material, start your reply with \"Your notes don't cover this.\" and "
    "then answer after \"General answer:\". If they are asking about the current page or their own "
    "work, just answer."
)

TUTOR_RULES = (
    "Tutor mode is on: quiz the learner Socratically from the notes, one question at a time.\n"
    "- If their message is not an answer to a question you just asked (for example \"quiz me\", a "
    "topic, or \"next\"), ask exactly one clear question that the passages below answer. Don't "
    "give the answer away. End with the source, like \"(from [2])\", and stop.\n"
    "- If they are answering your last question, grade it against the passage that question came "
    "from. Start with \"Correct.\", \"Partly correct.\" or \"Not quite.\", explain in two or three "
    "sentences what the note says and cite it, then ask the next question.\n"
    "- If they ask for a hint, give one without the answer. If they say they don't know, explain the "
    "answer from the notes, cite it, and ask an easier question.\n"
    "- Base questions and grading only on the passages. Keep it short and encouraging."
)

SUMMARY_RULES = (
    "The learner asked about one of the materials, \"{title}\". Below are its section headings and "
    "numbered passages spread evenly across the whole material. Answer from them (for a summary: "
    "the main topics in order and the key ideas), citing passages inline like [1] or [2][3]. "
    "Cite only numbers listed below. These passages are from the material they asked about, so do "
    "not say their notes don't cover it; if parts seem to be missing from the excerpts, say the "
    "answer is based on excerpts."
)

FOCUS_NOTE = "The passages below all come from \"{title}\", the material they is asking about."

PENDING_RULES = (
    "The learner asked about \"{title}\", one of the materials, but its text is still being prepared for "
    "the tutor. Say so in one sentence and suggest asking again in a minute; then answer generally "
    "if you can."
)

TUTOR_EMPTY = (
    "Tutor mode is on, but there are no notes{scope} to quiz from. Say so in one sentence and "
    "offer to quiz them from general knowledge instead."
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


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (text or "").lower()))


def named_material(store: NotesStore, message: str) -> str | None:
    """Path of the material the message names by title or file name ("chapter 14", "ch. 14",
    "CHAPTER 14.pdf"); the longest name wins so "chapter 1" never claims "chapter 14"."""
    said = " " + re.sub(r"\b(ch|chap|chpt)\s+(?=\d)", "chapter ", _words(message)) + " "
    best, best_len = None, 0
    for info in store.notes():
        for name in {info.title, PurePosixPath(info.path).stem}:
            words = _words(name)
            # One plain word ("notes", "lecture") is too common to mean a material.
            if not words or (" " not in words and not any(c.isdigit() for c in words) and len(words) < 10):
                continue
            if f" {words} " in said and len(words) > best_len:
                best, best_len = info.path, len(words)
    return best


def wants_summary(message: str) -> bool:
    """An overview request, or a bare mention like "do you have chapter 14 in materials?"."""
    if SUMMARY_RE.search(message or ""):
        return True
    return not [t for t in tokenize(message) if t not in FILLER and not t.isdigit()]


def pick_focus(store: NotesStore, message: str, current: object = None) -> str | None:
    """The one material this turn is about, if any: a material named in the message, else the
    material open in the viewer when the message points at it ("this chapter") or is a bare
    "summarize this"."""
    named = named_material(store, message)
    if named:
        return named
    if not isinstance(current, str) or not current.strip():
        return None
    try:
        path = store.info(current.strip()).path
    except (NoteError, OSError, ValueError):
        return None
    if HERE_RE.search(message or ""):
        return path
    if wants_summary(message) and not [t for t in tokenize(message) if t not in FILLER]:
        return path
    return None


def _spread(pool: list[Section], count: int) -> list[Section]:
    if len(pool) <= count:
        return list(pool)
    step = (len(pool) - 1) / (count - 1)
    return [pool[round(i * step)] for i in range(count)]


def _outline(pool: list[Section]) -> str:
    heads: list[str] = []
    for s in pool:
        if s.where and (not heads or heads[-1] != s.where):
            heads.append(s.where)
    text = "; ".join(heads)
    return text if len(text) <= OUTLINE_CHARS else text[:OUTLINE_CHARS] + " ..."


def _focused(
    store: NotesStore, query: str, target: str, subject: str | None, tutor: bool, summary: bool,
    rng: random.Random | None,
) -> Grounding | None:
    pool = [s for s in store.sections() if s.path == target]
    try:
        info = store.info(target)
    except (NoteError, OSError):
        return None
    title = info.title or PurePosixPath(target).stem
    if not pool:
        if info.index_status == "indexing":
            return Grounding(True, subject, tutor, [], PENDING_RULES.format(title=title))
        return None
    per = SOURCE_CHARS
    # Tiny sections (a converter's "File: ..." header, a lone heading) make poor samples.
    body = [s for s in pool if len(s.text) >= 200] or pool
    if summary and not tutor:
        sections, per = _spread(body, SUMMARY_SOURCES), SUMMARY_SOURCE_CHARS
    else:
        hits = [h for h in store.search(query, None, len(store.sections())) if h.section.path == target]
        sections = _choose(hits)
        if not sections:
            sections = ((rng or random).sample(pool, min(TUTOR_RANDOM_SECTIONS, len(pool))) if tutor
                        else _spread(body, MAX_SOURCES))
    sources = [Source(i, s.path, s.subject, s.title, s.where) for i, s in enumerate(sections, 1)]
    blocks = []
    for src, section in zip(sources, sections):
        where = f" > {section.where}" if section.where else ""
        text = section.text if len(section.text) <= per else section.text[:per] + " [...]"
        blocks.append(f"[{src.n}] {section.title}{where} ({section.path})\n{text}")
    if tutor:
        rules = TUTOR_RULES + "\n" + FOCUS_NOTE.format(title=title)
    elif summary:
        outline = _outline(pool)
        rules = SUMMARY_RULES.format(title=title) + (f"\n\nSection headings, in order: {outline}" if outline else "")
    else:
        rules = ANSWER_RULES + "\n" + FOCUS_NOTE.format(title=title)
    prompt = f"{rules}\n\nNotes passages from {title}:\n\n" + "\n\n".join(blocks)
    return Grounding(True, subject, tutor, sources, prompt)


def _pick_hits(store: NotesStore, query: str, subject: str | None) -> list[Section]:
    return _choose(store.search(query, subject, MAX_SOURCES * 2))


def _choose(hits: list) -> list[Section]:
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
    focus: str | None = None,
    summary: bool = False,
) -> Grounding:
    if focus:
        # One material named or open ("summarize chapter 14", "this chapter"): read from it
        # directly instead of ranking it against every other chapter.
        focused = _focused(store, query, focus, subject, tutor, summary, rng)
        if focused is not None:
            return focused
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
