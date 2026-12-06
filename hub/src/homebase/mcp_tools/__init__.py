"""MCP tool registry. One module per area; each exports TOOLS, a list of McpTool.

To add tools, register them in a plugin. See plugins/README.md, "Adding MCP tools".
Every tool declares a scope; an agent sees and can call only the tools its scopes allow.
Tool functions run in a worker thread, must validate their own arguments, and return
errors as (message, True) rather than raising. Anything that is not read-only must set
read_only=False.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from homebase.api_tokens import SCOPES, active_scopes
from homebase.board import BoardStore
from homebase.config import Config
from homebase.notes import NotesStore


@dataclass(frozen=True)
class ToolContext:
    """What a tool call can use. Extend with new shared services as areas need them."""

    notes: NotesStore
    caller: str = "-"  # 'api:<token name>' or 'oauth:<client id>'
    board: BoardStore | None = None
    cfg: Config | None = None
    # The calling agent's scopes (api_tokens.SCOPES), for tools whose output depends on them.
    scopes: frozenset[str] = frozenset()
    # Tools may set meta["results"] (a count) for the audit log. Never echo raw
    # arguments such as search queries back in responses; the audit log keeps them.
    meta: dict = field(default_factory=dict)
    # Extra MCP content blocks (e.g. board images) sent after the text.
    content: list = field(default_factory=list)


ToolFunc = Callable[[ToolContext, dict], tuple[str, bool]]


@dataclass(frozen=True)
class McpTool:
    name: str
    title: str
    description: str
    input_schema: dict
    func: ToolFunc
    # The one scope (api_tokens.SCOPES) a caller needs; tools/list hides the tool from others.
    scope: str
    read_only: bool = True
    annotations: dict = field(default_factory=dict)
    # If set, only these agent profiles see and can call the tool, whatever scopes others hold.
    agents: frozenset[str] | None = None

    # What the opt-in audit log keeps of the arguments: all (True), none (False), or only the named keys, with
    # every other key's value replaced by "[redacted]".
    audit_args: bool | tuple[str, ...] = True
    # Compatibility grants stay pinned to the named legacy identities.
    alternate_grants: tuple[tuple[str, frozenset[str]], ...] = ()

    def has_scope(self, agent) -> bool:
        return self.scope in agent.scopes or any(
            scope in agent.scopes and agent.name in names for scope, names in self.alternate_grants
        )

    def allows(self, agent) -> bool:
        return self.has_scope(agent) and (self.agents is None or agent.name in self.agents)

    def spec(self) -> dict:
        hints = {
            "readOnlyHint": self.read_only,
            "destructiveHint": False,
            "idempotentHint": self.read_only,
            "openWorldHint": False,
            **self.annotations,
        }
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": hints,
        }


def load_tools(registry=None) -> dict[str, McpTool]:
    """Core tools (notes, board, handoffs) plus every plugin's (homebase.plugins)."""
    from homebase import plugins
    from homebase.mcp_tools import board, handoffs, notes

    registry = registry if registry is not None else plugins.active()
    valid_scopes = active_scopes(registry)
    tools: dict[str, McpTool] = {}
    for tool in [*notes.TOOLS, *board.TOOLS, *handoffs.TOOLS, *registry.mcp_tools]:
        if tool.name in tools:
            raise ValueError(f"duplicate MCP tool name: {tool.name}")
        if tool.scope not in valid_scopes:
            raise ValueError(f"MCP tool {tool.name} has unknown scope {tool.scope!r}")
        tools[tool.name] = tool
    return tools
