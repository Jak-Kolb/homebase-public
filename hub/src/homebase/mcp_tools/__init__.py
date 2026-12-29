"""MCP tool registry. One module per area; each exports TOOLS, a list of McpTool.

To add tools, register them in a plugin. See plugins/README.md, "Adding MCP tools".
Every tool declares a scope; an agent sees and can call only the tools its scopes allow. It also declares its kind
(KINDS): whose callers may have it at all.
Tool functions run in a worker thread, must validate their own arguments, and return
errors as (message, True) rather than raising. Anything that is not read-only must set
read_only=False.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from homebase.api_tokens import SCOPES, active_scopes, effective_scopes
from homebase.board import BoardStore
from homebase.config import Config
from homebase.notes import NotesStore


# What a tool reaches, and so whose callers may have it (McpTool.open_to).
GENERAL = "general"  # the caller's own account's data: its notes, and ctx.board (its space). Every account's callers
CONNECTED = "connected"  # an outside account (McpTool.service). Another account's callers once it has connected its own
MODEL = "model"  # the hub owner's model. Another account's callers while the owner lets it use that model
OWNER = "owner"  # the hub owner's machine, bots, research or accounts. The hub owner's callers alone
KINDS = (GENERAL, CONNECTED, MODEL, OWNER)


@dataclass(frozen=True)
class ToolContext:
    """What a tool call can use. Extend with new shared services as areas need them."""

    notes: NotesStore
    caller: str = "-"  # 'api:<token name>' or 'oauth:<client id>'
    board: BoardStore | None = None
    cfg: Config | None = None
    # The calling agent's scopes (api_tokens.SCOPES), for tools whose output depends on them.
    scopes: frozenset[str] = frozenset()
    # The caller belongs to the hub's owner, whose settings (webhook names, shared code folder) these are.
    home: bool = True
    # A CONNECTED tool's login for another account than the hub owner's: that account's own, or "" without one.
    credential: str = field(default="", repr=False)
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
    # One of KINDS. A tool that names none counts as OWNER, and the tests refuse it (test_tool_kinds.py).
    kind: str = ""
    service: str = ""  # for CONNECTED: the outside account it needs, one of connections.SERVICES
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
        eff = effective_scopes(agent.scopes)
        return self.scope in eff or any(
            scope in eff and agent.name in names for scope, names in self.alternate_grants
        )

    def allows(self, agent) -> bool:
        return self.has_scope(agent) and (self.agents is None or agent.name in self.agents)

    def open_to(self, agent, home: bool, account=None, connected=frozenset()) -> bool:
        """Whether AGENT may use it. HOME: the caller belongs to the hub's owner (spaces.Spaces.is_home). Any other
        caller's ACCOUNT, and the services it has CONNECTED, decide for the kinds that need them."""
        return self.allows(agent) and (
            home or self.kind == GENERAL or (self.kind == CONNECTED and self.service in connected)
            or (self.kind == MODEL and account is not None and account.can("local_model")))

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


def _paged(tool):
    """Bound text returned by old and new clients, including full/history reads."""
    from dataclasses import replace

    properties = dict(tool.input_schema["properties"])
    properties.update(page_offset={"type":"integer","minimum":0},
                      page_chars={"type":"integer","minimum":100,"maximum":8000,"default":4000})

    def read(ctx, args):
        args = dict(args)
        start, limit = args.pop("page_offset", 0), args.pop("page_chars", 4000)
        if type(start) != int or type(limit) != int or start < 0 or limit < 100:
            return "Invalid page offset or size.", True
        limit = min(limit, 8000)
        text, error = tool.func(ctx, args)
        if len(text)-start <= limit:
            return text[start:], error
        end = start + limit - 48
        return text[start:end]+f"\\n[next page_offset={end}]", error

    return replace(tool, input_schema=dict(tool.input_schema,properties=properties), func=read)


def load_tools(registry=None) -> dict[str, McpTool]:
    """Core tools (notes, board, work, approvals, handoffs, github) plus every plugin's (homebase.plugins)."""
    from homebase import plugins
    from homebase.mcp_tools import approvals, board, bot_handoffs, github, handoffs, jobs, notes, talk, work

    registry = registry if registry is not None else plugins.active()
    valid_scopes = active_scopes(registry)
    tools: dict[str, McpTool] = {}
    for tool in [*notes.TOOLS, *talk.TOOLS, *jobs.TOOLS, *board.TOOLS, *work.TOOLS, *approvals.TOOLS, *handoffs.TOOLS, *bot_handoffs.TOOLS, *github.TOOLS, *registry.mcp_tools]:
        if tool.name in tools:
            raise ValueError(f"duplicate MCP tool name: {tool.name}")
        if tool.scope not in valid_scopes:
            raise ValueError(f"MCP tool {tool.name} has unknown scope {tool.scope!r}")
        if tool.kind and tool.kind not in KINDS:
            raise ValueError(f"MCP tool {tool.name} has unknown kind {tool.kind!r}")
        if tool.name in {"get_post","read_board","get_digest","list_work","list_work_handoffs","get_work_handoff",
                         "list_memory","get_memory","get_archive","search_memory","list_handoffs","get_handoff","search_handoffs"}:
            tool = _paged(tool)
        tools[tool.name] = tool
    return tools
