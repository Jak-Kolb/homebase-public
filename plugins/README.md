# Plugins

A plugin is a Python module with a `register(reg)` function. List plugin modules in
`HOMEBASE_PLUGINS` (comma-separated) and make sure they are importable (for example with
`PYTHONPATH`). The hooks are documented at the top of `hub/src/homebase/plugins.py`:

1. MCP scopes and tools: `add_scope`, `add_mcp_tools`
2. Web routes and header links: `add_routes`, `add_mcp_routes`, `add_nav`
3. Doors and caller identity for the MCP server: `add_door`, `add_bearer`, `add_peer_identity`
4. Startup and background tasks: `on_startup`, `on_mcp_startup`

`hello_plugin.py` is a small working example.
