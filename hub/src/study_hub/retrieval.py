"""Keyword retrieval over a tool's study files (no GPU, no embeddings)."""

from __future__ import annotations

import json
import logging
import math
import re
import subprocess
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("study_hub.retrieval")

TOKEN_RE = re.compile(r"[a-z0-9]+", re.I)
STOPWORDS = {
    "a", "an", "the", "of", "and", "or", "to", "in", "on", "for", "vs", "versus",
    "is", "are", "was", "were", "be", "been", "being", "do", "does", "did", "what",
    "which", "who", "whom", "how", "when", "where", "why", "with", "that", "this",
    "these", "those", "it", "its", "as", "by", "from", "at", "into", "about",
    "than", "then", "so", "if", "not", "no", "yes", "can", "could", "should",
    "would", "may", "might", "your", "you", "we", "they", "their", "our",
}
NAMED_COLLECTIONS = (
    "CARDS",
    "QUIZ",
    "CLAIMS",
    "STUDIES",
    "CASES",
    "REGION_ITEMS",
    "THEORIES",
    "HINTS",
    "SECTIONS",
    "ABBR",
    "FIG_REGIONS",
    "FIG_SETS",
)


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    title: str
    text: str
    kind: str

    def blob(self) -> str:
        return f"{self.title}\n{self.text}"


def approx_tokens(text: str) -> int:
    return max(0, (len(text) + 3) // 4)


def tokenize(text: str) -> list[str]:
    tokens = [t.lower() for t in TOKEN_RE.findall(text or "")]
    return [t for t in tokens if t not in STOPWORDS and len(t) > 1]


class BM25:
    def __init__(self, documents: list[list[str]], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self.documents = documents
        self.n = len(documents)
        self.tf = [Counter(doc) for doc in documents]
        self.df: Counter[str] = Counter()
        for bag in self.tf:
            for term in bag:
                self.df[term] += 1
        lengths = [len(doc) for doc in documents]
        self.doc_len = lengths
        self.avgdl = (sum(lengths) / self.n) if self.n else 0.0

    def score(self, query: list[str], index: int) -> float:
        if not query or self.n == 0:
            return 0.0
        bag = self.tf[index]
        dl = self.doc_len[index] or 1
        total = 0.0
        for term in query:
            freq = bag.get(term)
            if not freq:
                continue
            df = self.df[term]
            idf = math.log(1.0 + (self.n - df + 0.5) / (df + 0.5))
            denom = freq + self.k1 * (1.0 - self.b + self.b * dl / (self.avgdl or 1.0))
            total += idf * (freq * (self.k1 + 1.0)) / denom
        return total

    def ranked(self, query: list[str]) -> list[tuple[int, float]]:
        scored = [(i, self.score(query, i)) for i in range(self.n)]
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored


@dataclass
class RetrievalIndex:
    chunks: list[Chunk]
    bm25: BM25
    signature: tuple[tuple[str, int], ...]


_INDEX_CACHE: dict[tuple[str, tuple[tuple[str, int], ...]], RetrievalIndex] = {}


def resolve_tool_file(tool_dir: Path, rel: str) -> Path | None:
    path = (tool_dir / rel).resolve()
    try:
        path.relative_to(tool_dir.resolve())
    except ValueError:
        log.warning("ignoring retrieval file outside tool directory: %s", rel)
        return None
    if not path.is_file():
        log.warning("retrieval file missing: %s", path)
        return None
    return path


def load_chunks_from_file(path: Path) -> list[Chunk]:
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        return chunks_from_data(data, source=path.name)
    if suffix == ".js":
        data = _load_js_collections(path)
        return chunks_from_data(data, source=path.name)
    text = path.read_text(encoding="utf-8", errors="replace")
    return [Chunk(chunk_id=f"{path.name}:text", title=path.name, text=text, kind="file")]


def _load_js_collections(path: Path) -> dict[str, Any]:
    try:
        data = _load_js_with_node(path)
        if data:
            return data
        log.info("node parse returned no collections for %s; trying a simple extractor", path.name)
    except Exception as exc:
        log.info("node parse failed for %s (%s); trying a simple extractor", path.name, exc)
    return _load_js_arrays_fallback(path)


def _load_js_with_node(path: Path) -> dict[str, Any]:
    script = r"""
const fs = require('fs');
const vm = require('vm');
const file = process.argv[1];
const names = process.argv.slice(2);
const code = fs.readFileSync(file, 'utf8');
const exportLine = 'globalThis.__STUDY_HUB_EXPORT__ = {' +
  names.map((n) => n + ': (typeof ' + n + ' !== "undefined" ? ' + n + ' : null)').join(',') +
  '};';
const sandbox = {};
vm.createContext(sandbox);
vm.runInContext(code + '\n' + exportLine, sandbox, {timeout: 5000, displayErrors: true, filename: file});
process.stdout.write(JSON.stringify(sandbox.__STUDY_HUB_EXPORT__ || {}));
"""
    result = subprocess.run(
        ["node", "-e", script, str(path), *NAMED_COLLECTIONS],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return json.loads(result.stdout or "{}")


def _load_js_arrays_fallback(path: Path) -> dict[str, Any]:
    """Parse `const NAME = [ ... JSON-compatible ... ];` assignments only."""
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r"//.*?$", "", text, flags=re.M)
    out: dict[str, Any] = {}
    for match in re.finditer(r"\bconst\s+([A-Z][A-Z0-9_]*)\s*=\s*(\[)", text):
        name = match.group(1)
        start = match.start(2)
        end = _match_brackets(text, start)
        if end is None:
            continue
        raw = text[start:end]
        try:
            out[name] = json.loads(raw)
        except json.JSONDecodeError:
            continue
    return out


def _match_brackets(text: str, start: int) -> int | None:
    opener = text[start]
    closer = {"[": "]", "{": "}"}[opener]
    depth = 0
    i = start
    in_str = None
    escape = False
    while i < len(text):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                in_str = None
        elif ch in "'\"":
            in_str = ch
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def chunks_from_data(data: Any, source: str = "data") -> list[Chunk]:
    if isinstance(data, list):
        return [c for i, item in enumerate(data) if (c := _chunk_unknown("item", item, i, source))]
    if not isinstance(data, dict):
        return []
    if "chunks" in data and isinstance(data["chunks"], list):
        return chunks_from_data(data["chunks"], source)
    chunks: list[Chunk] = []
    for name, value in data.items():
        if name == "EXAM":
            continue
        if isinstance(value, list):
            for i, item in enumerate(value):
                chunk = _chunk_named(name, item, i, source)
                if chunk:
                    chunks.append(chunk)
        elif isinstance(value, dict):
            if value and all(isinstance(v, (dict, str)) for v in value.values()):
                for i, (key, item) in enumerate(value.items()):
                    chunk = _chunk_named(name, item, i, source, key_hint=str(key))
                    if chunk:
                        chunks.append(chunk)
    return chunks


def _chunk_named(name: str, item: Any, index: int, source: str, key_hint: str | None = None) -> Chunk | None:
    kind = name.lower().rstrip("s")
    if name == "CARDS" or name.startswith("CARDS"):
        return _chunk_card(item, index, source)
    if name == "QUIZ" or name.startswith("QUIZ"):
        return _chunk_quiz(item, index, source)
    if name == "CLAIMS":
        return _chunk_claim(item, index, source, key_hint)
    if name == "ABBR":
        if key_hint is None:
            return None
        return Chunk(
            chunk_id=f"{source}:abbr:{key_hint}",
            title=f"Abbreviation: {key_hint}",
            text=f"{key_hint} = {item}",
            kind="abbr",
        )
    if name == "SECTIONS":
        if key_hint is None:
            return None
        return Chunk(
            chunk_id=f"{source}:section:{key_hint}",
            title=f"Section {key_hint}",
            text=f"{key_hint}: {item}",
            kind="section",
        )
    return _chunk_unknown(kind, item, index, source, key_hint)


def _chunk_card(item: Any, index: int, source: str) -> Chunk | None:
    if not isinstance(item, (list, tuple)) or len(item) < 3:
        return _chunk_unknown("card", item, index, source)
    ch, title, body = item[0], str(item[1]), str(item[2])
    return Chunk(
        chunk_id=f"{source}:card:{index}",
        title=f"Card (Ch {ch}): {title}",
        text=f"{title}\n{body}",
        kind="card",
    )


def _chunk_quiz(item: Any, index: int, source: str) -> Chunk | None:
    if not isinstance(item, (list, tuple)) or len(item) < 2:
        return _chunk_unknown("quiz", item, index, source)
    ch = item[0]
    question = str(item[1])
    opts = item[2] if len(item) > 2 else []
    answer = item[3] if len(item) > 3 else None
    takeaway = item[4] if len(item) > 4 else ""
    section = item[6] if len(item) > 6 else ""
    notes = item[7] if len(item) > 7 else []
    lines = [f"Question (Ch {ch} {section}): {question}".strip()]
    if isinstance(opts, list):
        for i, option in enumerate(opts):
            mark = " (correct)" if answer == i else ""
            lines.append(f"- {option}{mark}")
    if takeaway:
        lines.append(f"Takeaway: {takeaway}")
    if isinstance(notes, list):
        lines.extend(str(n) for n in notes if n)
    elif notes:
        lines.append(str(notes))
    return Chunk(
        chunk_id=f"{source}:quiz:{index}",
        title=f"Quiz (Ch {ch}): {question[:100]}",
        text="\n".join(lines),
        kind="quiz",
    )


def _chunk_claim(item: Any, index: int, source: str, key_hint: str | None) -> Chunk | None:
    if isinstance(item, dict):
        model = item.get("model") or ""
        text = item.get("text") or ""
        cid = key_hint or str(item.get("id") or index)
        return Chunk(
            chunk_id=f"{source}:claim:{cid}",
            title=f"Claim {cid} ({model})".strip(),
            text=f"{model}: {text}".strip(": "),
            kind="claim",
        )
    return _chunk_unknown("claim", item, index, source, key_hint)


def _chunk_unknown(kind: str, item: Any, index: int, source: str, key_hint: str | None = None) -> Chunk | None:
    if isinstance(item, str):
        if not item.strip():
            return None
        label = key_hint or f"{kind} {index}"
        return Chunk(chunk_id=f"{source}:{kind}:{label}", title=str(label), text=item, kind=kind)
    if isinstance(item, dict):
        title = (
            item.get("cite")
            or item.get("name")
            or item.get("region")
            or item.get("title")
            or item.get("id")
            or key_hint
            or f"{kind} {index}"
        )
        parts: list[str] = []
        for key, value in item.items():
            if value in (None, "", [], {}):
                continue
            if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
                parts.append(f"{key}: " + "; ".join(value))
            elif isinstance(value, (str, int, float)):
                parts.append(f"{key}: {value}")
        if not parts:
            return None
        return Chunk(
            chunk_id=f"{source}:{kind}:{item.get('id', key_hint or index)}",
            title=str(title),
            text="\n".join(parts),
            kind=kind,
        )
    if isinstance(item, (list, tuple)):
        text = "\n".join(str(x) for x in item if x not in (None, ""))
        if not text.strip():
            return None
        return Chunk(
            chunk_id=f"{source}:{kind}:{index}",
            title=f"{kind} {index}",
            text=text,
            kind=kind,
        )
    return None


def build_index(paths: list[Path]) -> RetrievalIndex:
    signature = tuple((str(path), path.stat().st_mtime_ns) for path in paths)
    chunks: list[Chunk] = []
    for path in paths:
        chunks.extend(load_chunks_from_file(path))
    documents = [tokenize(chunk.blob()) for chunk in chunks]
    return RetrievalIndex(chunks=chunks, bm25=BM25(documents), signature=signature)


def index_for_files(tool_id: str, paths: list[Path]) -> RetrievalIndex:
    signature = tuple((str(path), path.stat().st_mtime_ns) for path in paths)
    key = (tool_id, signature)
    cached = _INDEX_CACHE.get(key)
    if cached and cached.signature == signature:
        return cached
    built = build_index(paths)
    _INDEX_CACHE[key] = built
    return built


def select_chunks(index: RetrievalIndex, query: str, budget_tokens: int) -> list[Chunk]:
    tokens = tokenize(query)
    if not tokens or not index.chunks:
        return []
    chosen: list[Chunk] = []
    used = 0
    for i, score in index.bm25.ranked(tokens):
        if score <= 0:
            break
        chunk = index.chunks[i]
        formatted = format_chunk(chunk)
        cost = approx_tokens(formatted)
        if chosen and used + cost > budget_tokens:
            continue
        if not chosen and cost > budget_tokens:
            truncated = formatted[: max(80, budget_tokens * 4)] + "\n[truncated]"
            return [Chunk(chunk_id=chunk.chunk_id, title=chunk.title, text=truncated, kind=chunk.kind)]
        chosen.append(chunk)
        used += cost
        if used >= budget_tokens:
            break
    return chosen


def format_chunk(chunk: Chunk) -> str:
    return f"### {chunk.title}\n{chunk.text}".strip()


def retrieve(tool_id: str, tool_dir: Path, rel_files: list[str], query: str, budget_tokens: int) -> str:
    paths = [p for rel in rel_files if (p := resolve_tool_file(tool_dir, rel))]
    if not paths:
        return ""
    index = index_for_files(tool_id, paths)
    chosen = select_chunks(index, query, budget_tokens)
    if not chosen:
        return ""
    return "\n\n".join(format_chunk(chunk) for chunk in chosen)
