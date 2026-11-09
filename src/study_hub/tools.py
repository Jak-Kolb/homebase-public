"""Tool registry: load tools/*/tool.toml and describe the adapter contract types."""

from __future__ import annotations

import importlib
import importlib.util
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from study_hub.auth import User


class ToolError(Exception):
    pass


@dataclass(frozen=True)
class ChatConfig:
    enabled: bool = True
    system_prompt: str = ""
    history_limit: int = 40
    context_hook: str | None = None
    context_files: tuple[str, ...] = ()
    reasoning_effort: str = "low"
    widget: bool = True


@dataclass(frozen=True)
class Tool:
    id: str
    name: str
    description: str
    kind: str  # "static" | "app"
    directory: Path
    root: Path | None = None
    adapter: str | None = None
    sort: int = 100
    enabled: bool = True
    chat: ChatConfig = field(default_factory=ChatConfig)
    raw: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "kind": self.kind,
            "chat_enabled": self.chat.enabled,
        }


@dataclass(frozen=True)
class ToolContext:
    """Per-request context handed to an app-tool adapter.

    The hub middleware has already authenticated the user. Adapters must
    write all per-user state under ``data_dir`` and must not set process-global
    environment variables (see SPEC.md, "App adapter interface").
    """

    tool: Tool
    user: User
    data_dir: Path
    request: web.Request

    @property
    def tool_id(self) -> str:
        return self.tool.id


CtxFactory = Callable[[web.Request], ToolContext]
MountFn = Callable[[web.Application, str, CtxFactory], None]


def load_tools(tools_dir: Path) -> list[Tool]:
    if not tools_dir.is_dir():
        return []
    tools: list[Tool] = []
    for entry in sorted(tools_dir.iterdir()):
        toml_path = entry / "tool.toml"
        if not entry.is_dir() or not toml_path.is_file():
            continue
        tools.append(_parse_tool(entry, toml_path))
    tools.sort(key=lambda t: (t.sort, t.id))
    return [t for t in tools if t.enabled]


def get_tool(tools: list[Tool], tool_id: str) -> Tool | None:
    return next((t for t in tools if t.id == tool_id), None)


def _parse_tool(directory: Path, toml_path: Path) -> Tool:
    data = tomllib.loads(toml_path.read_text())
    tool_id = str(data.get("id") or directory.name)
    kind = str(data.get("kind", "")).strip()
    if kind not in {"static", "app"}:
        raise ToolError(f"{toml_path}: kind must be 'static' or 'app', got {kind!r}")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ToolError(f"{toml_path}: name is required")

    root = data.get("root")
    root_path = Path(str(root)).expanduser()
    if not root_path.is_absolute():
        root_path = (directory / root_path).resolve()
    else:
        root_path = root_path.resolve()

    adapter = data.get("adapter")
    if kind == "static":
        adapter = None
    elif not adapter:
        # Convention: tools/<id>/adapter.py exposing mount()
        adapter = "adapter:mount"

    chat_raw = data.get("chat") or {}
    raw_files = chat_raw.get("context_files") or []
    if isinstance(raw_files, str):
        raw_files = [raw_files]
    effort = str(chat_raw.get("reasoning_effort") or "low").strip().lower()
    if effort not in {"low", "medium", "high"}:
        effort = "low"
    hook = chat_raw.get("context_hook")
    chat = ChatConfig(
        enabled=bool(chat_raw.get("enabled", True)),
        system_prompt=str(chat_raw.get("system_prompt") or ""),
        history_limit=int(chat_raw.get("history_limit") or 40),
        context_hook=str(hook) if hook else None,
        context_files=tuple(str(x) for x in raw_files),
        reasoning_effort=effort,
        widget=bool(chat_raw.get("widget", True)),
    )
    return Tool(
        id=tool_id,
        name=name,
        description=str(data.get("description") or ""),
        kind=kind,
        directory=directory,
        root=root_path if kind == "static" else directory,
        adapter=str(adapter) if adapter else None,
        sort=int(data.get("sort") or 100),
        enabled=bool(data.get("enabled", True)),
        chat=chat,
        raw=data,
    )


def resolve_callable(tool: Tool, spec: str) -> Any:
    """Load ``module:attr`` or ``adapter:attr`` (the latter from tools/<id>/adapter.py)."""
    if ":" not in spec:
        raise ToolError(f"invalid callable spec {spec!r}; expected module:attribute")
    module_name, attr = spec.split(":", 1)
    if module_name == "adapter":
        path = tool.directory / "adapter.py"
        if not path.is_file():
            raise ToolError(f"no adapter.py in {tool.directory}")
        # Unique module name so two tools don't collide in sys.modules.
        qualname = f"study_hub_tool_{tool.id}_adapter"
        if qualname in sys.modules:
            module = sys.modules[qualname]
        else:
            loaded = importlib.util.spec_from_file_location(qualname, path)
            if loaded is None or loaded.loader is None:
                raise ToolError(f"could not load {path}")
            module = importlib.util.module_from_spec(loaded)
            sys.modules[qualname] = module
            loaded.loader.exec_module(module)
    else:
        module = importlib.import_module(module_name)
    try:
        return getattr(module, attr)
    except AttributeError as exc:
        raise ToolError(f"{spec} not found") from exc
