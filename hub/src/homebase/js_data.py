"""Read the data in a study file written as JavaScript, without running it.

Node's vm is not a security boundary, and these files can come from a folder bots write. This reads only
top-level `const NAME = value` declarations whose values are plain data: strings, numbers, true, false, null,
arrays, objects, earlier names and their fields, spreads, string joins, Object.assign and .filter(Boolean),
and NAME.push(...). Any other declaration is skipped.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_DEPTH = 64
MAX_ITEMS = 200_000
MAX_STR_BYTES = 2 << 20  # one string
MAX_TOTAL_STR_BYTES = 8 << 20  # every string made or referred to, added up over the whole file
MAX_WALK = 1_000_000  # steps spent measuring referred-to values
_TOKEN = re.compile(r"""
    (?P<space>\s+|//[^\n]*|/\*.*?(?:\*/|\Z))
  | (?P<string>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)
  | (?P<number>0[xX][0-9a-fA-F]+|(?:\d[\d_]*(?:\.[\d_]*)?|\.\d+)(?:[eE][+-]?\d+)?)
  | (?P<name>[A-Za-z_$][\w$]*)
  | (?P<op>\.\.\.|=>|.)
""", re.S | re.X)
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\n": ""}
_DECL = ("const", "let", "var")


class _Skip(Exception):
    pass


def _tokens(text: str) -> list[tuple[str, str]]:
    out = []
    for m in _TOKEN.finditer(text):
        kind = m.lastgroup
        if kind != "space":
            out.append((kind, m.group()))
    return out


def _string(raw: str) -> str:
    body = raw[1:-1]
    if raw[0] == "`" and "${" in body:
        raise _Skip
    if "\\" not in body:
        return body
    out, i = [], 0
    while i < len(body):
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        e = body[i + 1]
        i += 2
        if e == "u" and body[i:i + 1] == "{":
            end = body.find("}", i)
            try:
                out.append(chr(int(body[i + 1:end], 16)))
            except (ValueError, OverflowError):
                raise _Skip from None
            i = end + 1
        elif e in "ux":
            n = 4 if e == "u" else 2
            try:
                out.append(chr(int(body[i:i + n], 16)))
            except ValueError:
                raise _Skip from None
            i += n
        else:
            out.append(_ESCAPES.get(e, e))
    text = "".join(out)
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _number(raw: str) -> int | float:
    raw = raw.replace("_", "")
    if raw[:2].lower() == "0x":
        return int(raw, 16)
    value = float(raw)
    return int(value) if value.is_integer() and abs(value) < 2**53 else value


def _str_bytes(text: str) -> int:
    return len(text.encode("utf-8", "surrogatepass"))


def _truthy(value: Any) -> bool:
    return isinstance(value, (list, dict)) or bool(value)


class _Reader:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.t, self.i, self.names, self.sizes, self.items = tokens, 0, {}, {}, 0
        self.str_bytes, self.walked, self.over = 0, 0, False

    def peek(self, ahead: int = 0) -> tuple[str, str]:
        j = self.i + ahead
        return self.t[j] if j < len(self.t) else ("end", "")

    def take(self, want: str | None = None) -> tuple[str, str]:
        tok = self.peek()
        if tok[0] == "end" or (want is not None and tok[1] != want):
            raise _Skip
        self.i += 1
        return tok

    def count(self, n: int = 1) -> None:
        self.items += n
        if self.items > MAX_ITEMS:
            raise _Skip

    def charge_str(self, text: str) -> None:
        """Count a string that was just made (a literal, a key or a join)."""
        size = _str_bytes(text)
        self.str_bytes += size
        if size > MAX_STR_BYTES or self.str_bytes > MAX_TOTAL_STR_BYTES:
            self.over = True
            raise _Skip

    def charge_value(self, value: Any) -> None:
        """Count every string inside a value that a name refers to, once for each reference.

        Lists and objects can share parts, so the expanded size can be far bigger than memory shows;
        the caps stop the walk long before a later json.dumps would write it all out.
        """
        stack: list[tuple[Any, frozenset[int]]] = [(value, frozenset())]
        while stack:
            item, path = stack.pop()
            self.walked += 1
            if self.walked > MAX_WALK:
                self.over = True
                raise _Skip
            if isinstance(item, str):
                self.charge_str(item)
            elif isinstance(item, (list, dict)):
                if id(item) in path:
                    raise _Skip  # a cycle, as from CARDS.push(CARDS)
                inner = path | {id(item)}
                if isinstance(item, dict):
                    for key in item:
                        self.charge_str(key)
                    stack.extend((v, inner) for v in item.values())
                else:
                    stack.extend((v, inner) for v in item)

    def value(self, depth: int = 0) -> Any:
        if depth > MAX_DEPTH:
            raise _Skip
        self.count()
        out = self.atom(depth)
        while self.peek()[1] == "+":
            self.take()
            more = self.atom(depth)
            if not (isinstance(out, str) and isinstance(more, str)):
                raise _Skip
            out += more
            self.charge_str(out)
        return out

    def atom(self, depth: int) -> Any:
        kind, text = self.take()
        if kind == "string":
            made = _string(text)
            self.charge_str(made)
            return made
        if kind == "number":
            return _number(text)
        if text in ("-", "+") and self.peek()[0] == "number":
            n = _number(self.take()[1])
            return -n if text == "-" else n
        if text == "[":
            return self.array(depth + 1)
        if text == "{":
            return self.obj(depth + 1)
        if kind != "name":
            raise _Skip
        if text in ("true", "false", "null", "undefined"):
            return {"true": True, "false": False}.get(text)
        if text == "Object" and self.peek()[1] == "." and self.peek(1)[1] == "assign":
            self.i += 2
            self.take("(")
            merged: dict[str, Any] = {}
            while self.peek()[1] != ")":
                part = self.value(depth + 1)
                if not isinstance(part, dict):
                    raise _Skip
                self.count(len(part))
                merged.update(part)
                if self.peek()[1] != ")":
                    self.take(",")
            self.take(")")
            return merged
        if text not in self.names:
            raise _Skip
        found = self.names[text]
        while self.peek()[1] == "." and isinstance(found, dict) and self.peek(1)[0] == "name":
            key = self.peek(1)[1]
            if key not in found:
                raise _Skip
            found = found[key]
            self.i += 2
        self.count(self.sizes.get(text, 1))
        self.charge_value(found)
        if self.peek()[1] == "." and [self.peek(k)[1] for k in range(1, 5)] == ["filter", "(", "Boolean", ")"]:
            if not isinstance(found, list):
                raise _Skip
            self.i += 5
            self.count(len(found))
            return [v for v in found if _truthy(v)]
        return found

    def array(self, depth: int) -> list[Any]:
        out: list[Any] = []
        while self.peek()[1] != "]":
            if self.peek()[1] == ",":
                out.append(None)
                self.count()
            elif self.peek()[1] == "...":
                self.take()
                part = self.value(depth)
                if not isinstance(part, list):
                    raise _Skip
                self.count(len(part))
                out.extend(part)
            else:
                out.append(self.value(depth))
            if self.peek()[1] != "]":
                self.take(",")
        self.take("]")
        return out

    def obj(self, depth: int) -> dict[str, Any]:
        out: dict[str, Any] = {}
        while self.peek()[1] != "}":
            if self.peek()[1] == "...":
                self.take()
                part = self.value(depth)
                if not isinstance(part, dict):
                    raise _Skip
                self.count(len(part))
                out.update(part)
            else:
                kind, text = self.take()
                if kind == "string":
                    key = _string(text)
                    self.charge_str(key)
                elif kind == "number":
                    key = str(_number(text))
                elif kind == "name":
                    key = text
                else:
                    raise _Skip
                if kind == "name" and self.peek()[1] in (",", "}") and key in self.names:
                    out[key] = self.names[key]
                    self.charge_value(out[key])
                else:
                    self.take(":")
                    out[key] = self.value(depth)
            if self.peek()[1] != "}":
                self.take(",")
        self.take("}")
        return out

    def run(self) -> dict[str, Any]:
        while self.i < len(self.t):
            kind, text = self.take()
            if kind == "name" and isinstance(self.names.get(text), list) and \
                    [self.peek(k)[1] for k in range(3)] == [".", "push", "("]:
                start = self.i
                self.i += 3
                try:
                    added: list[Any] = []
                    while self.peek()[1] != ")":
                        if self.peek()[1] == "...":
                            self.take()
                            part = self.value()
                            if not isinstance(part, list):
                                raise _Skip
                            added.extend(part)
                        else:
                            added.append(self.value())
                        if self.peek()[1] != ")":
                            self.take(",")
                    self.take(")")
                    self.count(len(added))
                    self.names[text].extend(added)
                    self.sizes[text] += len(added)
                except (_Skip, RecursionError, ValueError):
                    self.i = start
                    if self.items > MAX_ITEMS:
                        break
                continue
            if kind != "name" or text not in _DECL or self.peek()[0] != "name" or self.peek(1)[1] != "=":
                continue
            name = self.peek()[1]
            start, before = self.i, self.items
            self.i += 2
            try:
                value = self.value()
                after = self.peek()
                if not (after[0] == "end" or after[1] == ";" or (after[0] == "name" and after[1] in _DECL)):
                    raise _Skip
            except (_Skip, RecursionError, ValueError):
                self.i = start
                if self.items > MAX_ITEMS:
                    break
                continue
            self.names[name] = value
            self.sizes[name] = self.items - before
        return {} if self.over else self.names


def read_collections(text: str, names: tuple[str, ...]) -> dict[str, Any]:
    """{name: value or None} for each of NAMES."""
    found = _Reader(_tokens(text[:8 << 20])).run()
    out: dict[str, Any] = {}
    for name in names:
        try:
            out[name] = json.loads(json.dumps(found.get(name)))
        except (ValueError, RecursionError):
            out[name] = None
    return out
