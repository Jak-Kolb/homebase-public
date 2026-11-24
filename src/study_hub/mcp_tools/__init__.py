"""MCP tool registry. One module per area; each exports TOOLS, a list of McpTool.

To add an area (b2t runs, jobs, an agent notes board, ...): create
study_hub/mcp_tools/<area>.py with functions `(ctx: ToolContext, args: dict) -> (text, is_error)`
and a TOOLS list, then add the module to AREAS below. Tool functions run in a worker
thread, must validate their own arguments, and return errors as (message, True) rather
than raising. Anything that is not read-only must set read_only=False; see README
"Adding MCP tools" before adding one.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from study_hub.board import BoardStore
from study_hub.config import Config
from study_hub.notes import NotesStore


@dataclass(frozen=True)
class ToolContext:
    """What a tool call can use. Extend with new shared services as areas need them."""

    notes: NotesStore
    caller: str = "-"  # 'api:<token name>' or 'oauth:<client id>'
    board: BoardStore | None = None
    # 'private' on the tailnet door (an extra host, never Funnel traffic), else 'public'.
    door: str = "public"
    cfg: Config | None = None
    # Tools may set meta["results"] (a count) for the audit log. Never echo raw
    # arguments such as search queries back in responses; the audit log keeps them.
    meta: dict = field(default_factory=dict)


ToolFunc = Callable[[ToolContext, dict], tuple[str, bool]]


@dataclass(frozen=True)
class McpTool:
    name: str
    title: str
    description: str
    input_schema: dict
    func: ToolFunc
    read_only: bool = True
    # A token scope the caller must hold (e.g. "board:write"). Scoped tools also only
    # work through a private (tailnet) door, never over Funnel, and are hidden from
    # tools/list for callers that cannot use them.
    scope: str | None = None
    annotations: dict = field(default_factory=dict)
    # Hidden from tools/list and refused on the public (Funnel) host; tailnet door only.
    private_only: bool = False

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


def load_tools() -> dict[str, McpTool]:
    from study_hub.mcp_tools import b2t, board, llm, notes, ops

    areas = [notes, b2t, ops, board, llm]  # add new area modules here
    tools: dict[str, McpTool] = {}
    for area in areas:
        for tool in area.TOOLS:
            if tool.name in tools:
                raise ValueError(f"duplicate MCP tool name: {tool.name}")
            tools[tool.name] = tool
    return tools
