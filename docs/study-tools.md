# Study tools

A study tool is a folder with a `tool.toml`, in `hub/tools/` or in a folder listed in
`HOMEBASE_TOOLS_EXTRA_DIR` (keep your own material there, outside git). Restart the hub after
adding one. People need the "study tools" area on the Access page to open tools, and "Ask" for the
Ask panel inside them.

Tool pages have no hub header, so the hub can add a "← homebase" link to them. Put an empty
`<span data-homebase-home></span>` where it should go (for example at the start of the tool's top
bar) and it takes the bar's font and colour. A tool without the spot gets no link.

    id = "gettysburg-quiz"         # optional; defaults to the folder name. One URL segment: a-z 0-9 _ - (else skipped)
    name = "Gettysburg Address quiz"
    description = "A short practice quiz."
    kind = "static"                # serve files from root
    root = "www"                   # relative to the tool folder, or ~/... or $VARIABLE/...
    sort = 10
    # allow_inline_scripts = true  # only if the page needs inline <script>; loosens CSP for /t/<id>/ only
    # admin_only = true            # the hub's admin alone sees and opens it: 403 for every other account on all of
    #                              # /t/<id>/ (adapter routes too) and /api/tools|chat/<id>/

    [chat]
    enabled = true
    widget = true                  # show the Ask panel beside the page
    system_prompt = """You are a tutor for this quiz."""
    context_files = ["README.md"]  # small notes the tutor always sees
    retrieval_files = []           # large banks searched per question instead of sent whole

Pages can use `localStorage` normally: homebase stores each user's copy on the server, so progress
follows them between devices and accounts never see each other's.

`examples/tools/gettysburg-quiz` is a complete static example. As an admin, choose
**Try the example quiz** on the home page's first-run card. The quiz appears under
**Tools** immediately. You can also copy the example folder into a tool directory
and restart the hub.

Use `kind = "static"` for HTML, CSS and JavaScript served from `root`. Use
`kind = "app"` with a trusted Python `adapter.py` when the tool needs server-side
routes. The adapter's `mount(app, prefix, ctx_factory)` registers routes under
`/t/<id>/`. Use `ctx_factory(request).data_dir` for per-user tool data.

[Plugins](../plugins/README.md) extend the hub itself with features such as MCP
tools, navigation links and startup hooks.
