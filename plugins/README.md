# Plugins

A plugin is a Python module with a `register(reg)` function. List plugin modules in
`HOMEBASE_PLUGINS` (comma-separated) and make sure they are importable (for example with
`PYTHONPATH`). The hooks are documented at the top of `hub/src/homebase/plugins.py`:

1. MCP scopes and tools: `add_scope`, `add_mcp_tools`
2. Web routes and tabs: `add_routes`, `add_mcp_routes`, `add_nav` (a tab is listed on the Access
   page by itself; only the admin, and accounts given it there, can open its pages, and the core
   enforces that)
3. Doors and caller identity for the MCP server: `add_door`, `add_bearer`, `add_peer_identity`
4. Startup and background tasks: `on_startup`, `on_mcp_startup`

## Adding MCP tools

The built-in MCP tools cover notes and the board. Add extra tools in a plugin. In
the plugin's `register(reg)` function, call `reg.add_scope` to define a permission
and `reg.add_mcp_tools` with a list of `McpTool` objects. Each tool declares a name,
an input schema, a handler, the scope it requires and its `kind`, which says whose callers may have it:

- `GENERAL`: works only on the caller's own account's data (`ctx.notes`, `ctx.board`). Every account's.
- `CONNECTED`: needs an outside account (`service`). Another account's callers have it once that account has connected
  its own; `ctx.credential` is that login, never the hub owner's.
- `MODEL`: the hub owner's local model. Another account's while the owner lets it use that model.
- `OWNER`: reaches the hub owner's machine, bots or research. Nobody else sees it. A tool without a kind counts as this.

Handlers validate arguments
and return `(text, is_error)`. Set `read_only=False` for tools that change state.

See [hello_plugin.py](hello_plugin.py) for a complete registration. With
`HOMEBASE_MCP=1` in `.env`, start the hub from `hub/` with
`PYTHONPATH=../plugins HOMEBASE_PLUGINS=hello_plugin uv run homebase`. Grant the
client's token `hello:read` with
`uv run homebase-admin mcp-token grant my-agent hello:read`, using the same plugin
environment for the admin command.
