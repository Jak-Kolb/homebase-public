"""Highlights and text notes on Materials originals (the PDF viewer on /notes).

Each row belongs to one material, identified by its notes-library path, and one page.
Positions are normalized to the page (0..1 from the top-left), so they survive zoom
and the compressed viewing copy, which keeps page geometry. A highlight has one or
more rects [x, y, w, h] and the quoted text; a sticky note has a single point
[x, y, 0, 0]. Either kind may carry note text. Admin web session only (server.py).
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass

from homebase.auth import iso, now
from homebase.db import Database

KINDS = ("highlight", "note")
COLORS = ("yellow", "green", "blue", "pink")
MAX_RECTS = 200
MAX_QUOTE_CHARS = 4000
MAX_NOTE_CHARS = 20000
MAX_PAGE = 100000


class AnnotationError(ValueError):
    """Bad input or a missing annotation. The message is safe to show."""


@dataclass
class Annotation:
    id: int
    path: str
    page: int
    kind: str
    color: str
    rects: list[list[float]]
    quote: str
    note: str
    created_at: str
    updated_at: str
    user_id: int | None = None

    def public(self) -> dict:
        return asdict(self)


def _row(row) -> Annotation:
    return Annotation(
        id=row["id"],
        path=row["path"],
        page=row["page"],
        kind=row["kind"],
        color=row["color"],
        rects=json.loads(row["rects"]),
        quote=row["quote"],
        note=row["note"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        user_id=row["user_id"],
    )


def check_color(color) -> str:
    color = color or "yellow"
    if color not in COLORS:
        raise AnnotationError("color must be one of: " + ", ".join(COLORS) + ".")
    return color


def check_note(note) -> str:
    if note is None:
        return ""
    if not isinstance(note, str):
        raise AnnotationError("note must be text.")
    if len(note) > MAX_NOTE_CHARS:
        raise AnnotationError(f"note is over {MAX_NOTE_CHARS} characters.")
    return note.strip()


def _unit(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AnnotationError("rects must hold numbers between 0 and 1.")
    if value < -0.001 or value > 1.001:
        raise AnnotationError("rects must hold numbers between 0 and 1.")
    return round(min(max(float(value), 0.0), 1.0), 5)


def check_rects(kind: str, rects) -> list[list[float]]:
    if not isinstance(rects, list) or not rects or len(rects) > MAX_RECTS:
        raise AnnotationError(f"rects must be a list of 1 to {MAX_RECTS} [x, y, w, h] boxes.")
    out = []
    for rect in rects:
        if not isinstance(rect, list) or len(rect) != 4:
            raise AnnotationError("each rect is [x, y, w, h].")
        out.append([_unit(v) for v in rect])
    if kind == "note":
        x, y = out[0][0], out[0][1]
        return [[x, y, 0.0, 0.0]]
    if any(w <= 0 or h <= 0 for _, _, w, h in out):
        raise AnnotationError("highlight rects need a positive width and height.")
    return out


class AnnotationStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    # Every method is scoped to one user: another user's rows are invisible (and so "not found").

    def list(self, path: str, *, user_id: int | None = None) -> list[Annotation]:
        with self.db.connect() as conn:
            if user_id is None:
                rows = conn.execute(
                    "SELECT * FROM material_annotations WHERE path = ? ORDER BY page, id", (path,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM material_annotations WHERE path = ? AND user_id = ? ORDER BY page, id", (path, user_id)
                ).fetchall()
        return [_row(r) for r in rows]

    def get(self, ann_id: int, *, user_id: int | None = None) -> Annotation | None:
        with self.db.connect() as conn:
            if user_id is None:
                row = conn.execute(
                    "SELECT * FROM material_annotations WHERE id = ?", (ann_id,)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM material_annotations WHERE id = ? AND user_id = ?", (ann_id, user_id)
                ).fetchone()
        return _row(row) if row else None

    def create(self, path: str, page, kind, rects, color=None, quote=None, note=None, *, user_id: int) -> Annotation:
        if kind not in KINDS:
            raise AnnotationError("kind must be highlight or note.")
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= MAX_PAGE:
            raise AnnotationError("page must be a page number.")
        color = check_color(color)
        rects = check_rects(kind, rects)
        quote = " ".join(str(quote or "").split())[:MAX_QUOTE_CHARS]
        note = check_note(note)
        if kind == "note" and not note:
            raise AnnotationError("A note needs some text.")
        stamp = iso(now())
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO material_annotations (path, page, kind, color, rects, quote, note, created_at, updated_at, user_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (path, page, kind, color, json.dumps(rects), quote, note, stamp, stamp, user_id),
            )
            row = conn.execute("SELECT * FROM material_annotations WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _row(row)

    def update(self, ann_id: int, *, user_id: int, color=None, note=None) -> Annotation:
        current = self.get(ann_id, user_id=user_id)
        if current is None:
            raise AnnotationError("No such annotation.")
        color = check_color(color) if color is not None else current.color
        note = check_note(note) if note is not None else current.note
        if current.kind == "note" and not note:
            raise AnnotationError("A note needs some text; delete it instead.")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE material_annotations SET color = ?, note = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (color, note, iso(now()), ann_id, user_id),
            )
            row = conn.execute("SELECT * FROM material_annotations WHERE id = ?", (ann_id,)).fetchone()
        return _row(row)

    def delete(self, ann_id: int, *, user_id: int) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute("DELETE FROM material_annotations WHERE id = ? AND user_id = ?", (ann_id, user_id))
        return cur.rowcount > 0
